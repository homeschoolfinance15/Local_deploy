"""Milestone 8 (SPEC §13.2): groups, assistants as boxd models with access checks,
My assistants."""

import sqlite3
from datetime import date, timedelta

import pytest
from alembic import command
from sqlalchemy import select

from boxd.assistants import usage
from boxd.assistants.assistants import with_instructions
from boxd.assistants.items import ModelSettings, apply_settings, clean_settings
from boxd.chatgate.openwebui import check_socket_path, read_env
from boxd.db import alembic_config, migrate
from boxd.db.tables import UsageDaily
from boxd.traces.recorder import unpack
from boxd.traces.tables import Call, TraceSession

FRONT_DESK = {
    "name": "Front desk",
    "slug": "front-desk",
    "base_model": "assistant",
    "instructions": "You answer for Acme Dental's front desk.",
    "welcome": "Ask me about appointments.",
    "starters": ["When are you open?", "  "],
}


def owui_key(box) -> str:
    return read_env(box.app.state.settings.open_webui_env_path)["OPENAI_API_KEY"]


async def chat(box, model, email=None, key=None, path="/v1/chat/completions", **extra):
    headers = {"Authorization": f"Bearer {key or owui_key(box)}"}
    if email:
        headers["X-OpenWebUI-User-Email"] = email
    body = {"model": model, **extra}
    if path != "/v1/embeddings":
        body.setdefault("messages", [{"role": "user", "content": "hi"}])
    else:
        body["input"] = "hi"
    return await box.client.post(path, json=body, headers=headers)


async def user_id(box, admin, email):
    users = (await admin.get("/api/ui/users")).json()
    return next(u["id"] for u in users if u["email"] == email)


@pytest.fixture
async def setup(box, admin):
    """Group "Front office" with staff@; assistant front-desk shared with it; ivy@ in no
    group; admin@ is the logged-in admin (Power users by default)."""
    staff = await box.login_as("staff@box.test")
    ivy = await box.login_as("ivy@box.test")
    staff_id = await user_id(box, admin, "staff@box.test")
    r = await admin.post("/api/ui/groups", json={"name": "Front office", "member_ids": [staff_id]})
    assert r.status_code == 201, r.text
    group = r.json()
    r = await admin.post("/api/ui/assistants", json={**FRONT_DESK, "group_ids": [group["id"]]})
    assert r.status_code == 201, r.text
    yield {"staff": staff, "ivy": ivy, "group": group, "assistant": r.json()}
    await staff.aclose()
    await ivy.aclose()


# ── migration ─────────────────────────────────────────────────────────────────
def test_migration_puts_existing_users_in_power_users(tmp_path):
    db = tmp_path / "box.db"
    db.parent.mkdir(exist_ok=True)
    command.upgrade(alembic_config(db), "0003")
    with sqlite3.connect(db) as conn:
        for i, role in enumerate(("admin", "user"), 1):
            conn.execute(
                "INSERT INTO users VALUES (?, ?, 'x', ?, 0, '2026-01-01 00:00:00')",
                (i, f"u{i}@x.test", role),
            )
    migrate(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id, name, builtin FROM groups").fetchall() == [
            (1, "Power users", 1)
        ]
        assert conn.execute("SELECT user_id FROM group_members ORDER BY 1").fetchall() == [
            (1,),
            (2,),
        ]


def test_migration_0005_adds_empty_model_settings(tmp_path):
    db = tmp_path / "box.db"
    command.upgrade(alembic_config(db), "0004")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO assistants (slug, name, base_model, instructions, welcome, starters,"
            " enabled, created_at, updated_at) VALUES ('a', 'A', 'assistant', '', '', '[]', 1,"
            " '2026-01-01', '2026-01-01')"
        )
    migrate(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT model_settings FROM assistants").fetchall() == [("{}",)]


def test_migration_0007_drops_forms_but_keeps_their_traces_app(tmp_path):
    db = tmp_path / "box.db"
    command.upgrade(alembic_config(db), "0006")
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO forms (id, slug, name, base_model, instructions, description, fields,"
            " template, enabled, created_at, updated_at) VALUES (1, 'f', 'F', 'assistant', '',"
            " '', '[]', 'x', 1, '2026-01-01', '2026-01-01')"
        )
        conn.execute("INSERT INTO form_groups VALUES (1, 1)")
        conn.execute(
            "INSERT INTO apps (name, preset, key_prefix, key_hash, recording, retention_days,"
            " disabled, created_at) VALUES ('Forms', 'forms', 'x', 'x', 1, 30, 0, '2026-01-01')"
        )
        for kind in ("form", "assistant"):
            conn.execute(f"INSERT INTO usage_daily VALUES ('2026-01-01', '{kind}', 1, 0, 2, 0)")
    migrate(db)
    with sqlite3.connect(db) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not tables & {"forms", "form_groups"}
        assert conn.execute("SELECT kind FROM usage_daily").fetchall() == [("assistant",)]
        assert conn.execute("SELECT name FROM apps").fetchall() == [("Forms",)]


# ── groups ────────────────────────────────────────────────────────────────────
async def test_groups_api(box, admin):
    groups = (await admin.get("/api/ui/groups")).json()
    assert [(g["name"], g["builtin"]) for g in groups] == [("Power users", True)]
    power = groups[0]
    me = await user_id(box, admin, "admin@box.test")
    assert power["member_ids"] == [me], "admins join Power users"

    for bad in ("", "Everyone", "admins", "A, B", "Zoë", "x" * 65):
        r = await admin.post("/api/ui/groups", json={"name": bad})
        assert r.status_code == 400, bad
    r = await admin.post("/api/ui/groups", json={"name": "  Billing  team ", "description": "$"})
    assert r.status_code == 201 and r.json()["name"] == "Billing team"
    billing = r.json()
    assert (await admin.post("/api/ui/groups", json={"name": "billing TEAM"})).status_code == 400

    assert (
        await admin.patch(f"/api/ui/groups/{power['id']}", json={"name": "X"})
    ).status_code == 400
    assert (await admin.delete(f"/api/ui/groups/{power['id']}")).status_code == 409

    # Users: a new user joins no group; a new admin and a promoted user join Power users.
    r = await admin.post("/api/ui/users", json={"email": "u@box.test"})
    u = r.json()["user"]
    assert u["group_ids"] == []
    r = await admin.post("/api/ui/users", json={"email": "a2@box.test", "role": "admin"})
    assert r.json()["user"]["group_ids"] == [power["id"]]
    r = await admin.post(
        "/api/ui/users", json={"email": "a3@box.test", "role": "admin", "group_ids": []}
    )
    assert r.json()["user"]["group_ids"] == [], "explicit groups win"
    r = await admin.patch(f"/api/ui/users/{u['id']}", json={"role": "admin"})
    assert r.json()["group_ids"] == [power["id"]]
    r = await admin.patch(f"/api/ui/users/{u['id']}", json={"group_ids": [billing["id"]]})
    assert r.json()["group_ids"] == [billing["id"]] and r.json()["role"] == "admin"
    assert (
        await admin.patch(f"/api/ui/users/{u['id']}", json={"group_ids": [999]})
    ).status_code == 400
    # Admins may change their own groups (not their role).
    r = await admin.patch(f"/api/ui/users/{me}", json={"group_ids": []})
    assert r.status_code == 200 and r.json()["group_ids"] == []

    r = await admin.patch(f"/api/ui/groups/{billing['id']}", json={"member_ids": [me]})
    assert r.json()["member_ids"] == [me]
    assert (await admin.delete(f"/api/ui/groups/{billing['id']}")).status_code == 200
    r = await admin.patch(f"/api/ui/users/{u['id']}", json={})
    assert r.json()["group_ids"] == []

    # The hidden Open WebUI admin's domain can't be used for a real account.
    r = await admin.post("/api/ui/users", json={"email": "box-service@box.invalid"})
    assert r.status_code == 400

    staff = await box.login_as("staff@box.test")
    assert (await staff.get("/api/ui/groups")).status_code == 403
    await staff.aclose()


# ── assistants: admin page ───────────────────────────────────────────────────
async def test_assistant_validation(box, admin):
    ok = dict(FRONT_DESK)
    for change, why in [
        ({"slug": "Front Desk"}, "uppercase/space"),
        ({"slug": "-x"}, "starts with dash"),
        ({"slug": "assistant"}, "an alias"),
        ({"slug": "qwen2.5"}, "dots"),
        ({"slug": "llama3-1", "base_model": "nomic-embed-text"}, "embedding base"),
        ({"base_model": "not-installed"}, "unknown base"),
        ({"starters": ["a", "b", "c", "d", "e"]}, "too many starters"),
        ({"instructions": "x" * 20_001}, "too long"),
        ({"name": " "}, "no name"),
        ({"group_ids": [999]}, "unknown group"),
    ]:
        r = await admin.post("/api/ui/assistants", json={**ok, **change})
        assert r.status_code == 400, why

    # An installed model's name is taken too (llama3.1:8b is installed in the fake engine).
    box.engine.installed.add("helper:latest")
    assert (
        await admin.post("/api/ui/assistants", json={**ok, "slug": "helper"})
    ).status_code == 400

    r = await admin.post("/api/ui/assistants", json={**ok, "base_model": "llama3.1:8b"})
    assert r.status_code == 201
    a = r.json()
    assert a["starters"] == ["When are you open?"] and a["group_ids"] == []
    assert (await admin.post("/api/ui/assistants", json=ok)).status_code == 400, "id taken"

    # The id is fixed; everything else can change.
    r = await admin.put(
        f"/api/ui/assistants/{a['id']}",
        json={**ok, "slug": "other", "name": "Desk", "enabled": False, "base_model": "llama3.1:8b"},
    )
    assert r.json()["slug"] == "front-desk" and r.json()["name"] == "Desk"
    assert r.json()["enabled"] is False

    # Its base model can't be removed while the assistant uses it.
    r = await admin.delete("/api/ui/models/llama3.1:8b")
    assert r.status_code == 409 and "Desk" in r.json()["detail"]

    choices = (await admin.get("/api/ui/assistants/base-models")).json()
    names = [m["name"] for m in choices["models"]]
    assert names[0] == "assistant" and "llama3.1:8b" in names
    assert "nomic-embed-text" not in names

    assert (await admin.delete(f"/api/ui/assistants/{a['id']}")).status_code == 200
    assert (await admin.get("/api/ui/assistants")).json() == []


# ── assistants in the gateway ────────────────────────────────────────────────
async def test_assistant_is_served_with_its_instructions(box, admin, setup):
    r = await chat(box, "front-desk", key=box.key)  # an app key: no person, no check
    assert r.status_code == 200, r.text
    path, sent = box.engine.requests[-1]
    assert sent["model"] == "qwen2.5:0.5b", "the base alias's model answers"
    assert sent["messages"][0] == {"role": "system", "content": FRONT_DESK["instructions"]}

    # Merged in front of the request's own system message.
    r = await chat(
        box, "front-desk", key=box.key,
        messages=[{"role": "system", "content": "Be brief."}, {"role": "user", "content": "x"}],
    )  # fmt: skip
    assert box.engine.requests[-1][1]["messages"][0]["content"] == (
        f"{FRONT_DESK['instructions']}\n\nBe brief."
    )

    # Traces: alias = the assistant, agent label assistant:<id>, body as the model saw it.
    await box.app.state.recorder.flush()
    async with box.app.state.traces.session() as s:
        calls = list(await s.scalars(select(Call).order_by(Call.started_at)))
        sessions = list(await s.scalars(select(TraceSession)))
    assert {c.alias for c in calls} == {"front-desk"}
    assert {t.agent_label for t in sessions} == {"assistant:front-desk"}

    # Only chat completions.
    for path in ("/v1/completions", "/v1/embeddings"):
        r = await chat(box, "front-desk", key=box.key, path=path, prompt="x")
        assert r.status_code == 400, path

    # Listed as a model; gone when switched off.
    models = await box.client.get("/v1/models", headers=box.auth)
    assert "front-desk" in [m["id"] for m in models.json()["data"]]
    a = setup["assistant"]
    await admin.put(f"/api/ui/assistants/{a['id']}", json={**FRONT_DESK, "enabled": False})
    assert (await chat(box, "front-desk", key=box.key)).status_code == 404
    models = await box.client.get("/v1/models", headers=box.auth)
    assert "front-desk" not in [m["id"] for m in models.json()["data"]]


async def test_open_webui_background_tasks_skip_instructions(box, setup):
    title = [{"role": "user", "content": "### Task:\nGenerate a concise title"}]
    r = await chat(box, "front-desk", "staff@box.test", messages=title)
    assert r.status_code == 200
    assert box.engine.requests[-1][1]["messages"] == title


async def test_assistant_model_settings(box, admin, setup):
    a = setup["assistant"]
    assert a["model_settings"] == {"temperature": None, "top_p": None, "max_tokens": None}
    for bad in ({"temperature": 2.5}, {"top_p": 0}, {"max_tokens": 0}, {"max_tokens": 10**6}):
        r = await admin.put(f"/api/ui/assistants/{a['id']}",
                            json={**FRONT_DESK, "model_settings": bad})  # fmt: skip
        assert r.status_code == 400, bad
    settings = {"temperature": 0.2, "max_tokens": 300}
    r = await admin.put(f"/api/ui/assistants/{a['id']}",
                        json={**FRONT_DESK, "group_ids": [setup["group"]["id"]],
                              "model_settings": settings})  # fmt: skip
    assert r.status_code == 200, r.text
    assert r.json()["model_settings"] == {**settings, "top_p": None}

    # The assistant's settings replace the request's; others pass through.
    r = await chat(box, "front-desk", "staff@box.test", temperature=1.5,
                   max_completion_tokens=5000, top_p=0.9)  # fmt: skip
    assert r.status_code == 200, r.text
    sent = box.engine.requests[-1][1]
    assert (sent["temperature"], sent["max_tokens"], sent["top_p"]) == (0.2, 300, 0.9)
    assert "max_completion_tokens" not in sent
    # Recorded as the model saw it.
    await box.app.state.recorder.flush()
    async with box.app.state.traces.session() as s:
        call = await s.scalar(select(Call).order_by(Call.started_at.desc()))
    assert unpack(call.request_zst)["temperature"] == 0.2

    # Chat's background tasks keep the plain model and their own settings.
    title = [{"role": "user", "content": "### Task:\nGenerate a concise title"}]
    await chat(box, "front-desk", "staff@box.test", messages=title, max_tokens=50)
    assert box.engine.requests[-1][1]["max_tokens"] == 50


def test_model_settings_pieces():
    assert clean_settings(ModelSettings()) == {}
    assert clean_settings(ModelSettings(temperature=0, top_p=1)) == {"temperature": 0, "top_p": 1}
    with pytest.raises(ValueError, match="Temperature"):
        clean_settings(ModelSettings(temperature=float("nan")))
    body = {"model": "m", "max_completion_tokens": 9, "temperature": 1}
    assert apply_settings(body, {}) is body
    assert apply_settings(body, {"temperature": 0.1}) == {**body, "temperature": 0.1}
    assert apply_settings(body, {"max_tokens": 5}) == {
        "model": "m",
        "temperature": 1,
        "max_tokens": 5,
    }


async def test_chat_access_is_checked_by_boxd(box, admin, setup):
    """SPEC §13.2: boxd refuses Chat requests itself, not only Open WebUI."""
    staff, ivy, admin_email = "staff@box.test", "ivy@box.test", "admin@box.test"
    expect = [
        ("front-desk", staff, 200),  # in a group it's shared with
        ("front-desk", ivy, 403),  # in no such group
        ("front-desk", admin_email, 200),  # admins can try everything
        ("front-desk", None, 403),  # Chat must name the person
        ("front-desk", "nobody@box.test", 403),  # unknown person
        ("assistant", staff, 403),  # the plain model needs Power users
        ("assistant", admin_email, 200),
        ("qwen2.5:0.5b", staff, 404),  # not callable at all under default_only
    ]
    for model, email, status in expect:
        r = await chat(box, model, email)
        assert r.status_code == status, (model, email, r.text)
        if status == 403:
            assert r.json()["error"]["code"] == "model_access_denied"

    # Document search names no person: the embedding alias is exempt.
    async with box.db.session() as s:
        from boxd.models.aliases import set_alias

        await set_alias(s, "embed", "nomic-embed-text", "embed")
        await s.commit()
    assert (await chat(box, "embed", path="/v1/embeddings")).status_code == 200

    # Joining Power users opens the plain model; leaving the group closes the assistant.
    groups = (await admin.get("/api/ui/groups")).json()
    power = next(g for g in groups if g["builtin"])
    staff_id = await user_id(box, admin, staff)
    await admin.patch(f"/api/ui/users/{staff_id}", json={"group_ids": [power["id"]]})
    assert (await chat(box, "assistant", staff)).status_code == 200
    assert (await chat(box, "front-desk", staff)).status_code == 403

    # Other apps aren't checked: their key is the access.
    assert (await chat(box, "front-desk", key=box.key)).status_code == 200

    # A model list for Chat: chat aliases + assistants (Open WebUI filters per person).
    r = await box.client.get("/v1/models", headers={"Authorization": f"Bearer {owui_key(box)}"})
    assert [m["id"] for m in r.json()["data"]] == ["assistant", "front-desk"]


# ── My assistants ────────────────────────────────────────────────────────────
async def test_my_assistants(box, admin, setup):
    staff, ivy = setup["staff"], setup["ivy"]
    mine = (await staff.get("/api/ui/my")).json()
    assert [a["slug"] for a in mine["assistants"]] == ["front-desk"]
    assert mine["assistants"][0]["preview"] is False
    assert mine["plain_chat"] is False

    assert (await ivy.get("/api/ui/my")).json() == {
        "assistants": [],
        "plain_chat": False,
        "addons": [],
    }

    mine = (await admin.get("/api/ui/my")).json()
    assert [(a["slug"], a["preview"]) for a in mine["assistants"]] == [("front-desk", True)]
    assert mine["plain_chat"] is True

    assert (await staff.get("/api/ui/assistants")).status_code == 403


# ── pieces ────────────────────────────────────────────────────────────────────
def test_with_instructions():
    user = {"role": "user", "content": "x"}
    assert with_instructions([user], "") == [user]
    assert with_instructions([user], "I") == [{"role": "system", "content": "I"}, user]
    parts = [{"type": "text", "text": "S"}]
    merged = with_instructions([{"role": "system", "content": parts}, user], "I")
    assert merged[0]["content"] == [{"type": "text", "text": "I"}, *parts]
    assert with_instructions([{"role": "system", "content": " "}], "I")[0]["content"] == "I"
    assert with_instructions("not a list", "I") == "not a list"


def test_socket_path_limit(tmp_path):
    check_socket_path(tmp_path / "s.sock")
    with pytest.raises(ValueError, match="at most 107"):
        check_socket_path(tmp_path / ("x" * 120) / "open-webui.sock")


# ── usage (totals per assistant) ───────────────────────────────────────────
async def test_usage_is_counted(box, admin, setup):
    a = setup["assistant"]
    for _ in range(2):
        assert (await chat(box, "front-desk", "staff@box.test")).status_code == 200
    assert (await chat(box, "front-desk", "admin@box.test")).status_code == 200
    assert (await chat(box, "front-desk", key=box.key)).status_code == 200  # an app
    title = [{"role": "user", "content": "### Task:\nGenerate a concise title"}]
    await chat(box, "front-desk", "staff@box.test", messages=title)  # not counted
    await chat(box, "front-desk", "ivy@box.test")  # refused: not counted
    await chat(box, "assistant", "staff@box.test")  # not an assistant: not counted
    box.engine.installed.discard("qwen2.5:0.5b")
    assert (await chat(box, "front-desk", "staff@box.test")).status_code != 200

    r = await admin.get("/api/ui/usage/assistant")
    assert r.status_code == 200, r.text
    u = r.json()[str(a["id"])]
    assert (u["calls"], u["errors"], u["people"]) == (5, 1, 2), "the app isn't a person"
    assert u["days"][-1] == 5 and sum(u["days"]) == 5 and len(u["days"]) == 30
    assert u["last_used"] == date.today().isoformat()
    assert (await setup["staff"].get("/api/ui/usage/assistant")).status_code == 403

    # Deleting the assistant deletes its counts.
    await admin.delete(f"/api/ui/assistants/{a['id']}")
    assert (await admin.get("/api/ui/usage/assistant")).json() == {}


async def test_usage_summary_window_and_pruning(box):
    db = box.app.state.db
    today = date.today()
    async with db.session() as s:
        for days_ago, user, calls in ((0, 1, 2), (29, 2, 1), (30, 3, 7), (500, 4, 9)):
            day = (today - timedelta(days=days_ago)).isoformat()
            s.add(UsageDaily(day=day, kind="assistant", item_id=9, user_id=user, calls=calls,
                             errors=0))  # fmt: skip
        s.add(UsageDaily(day=today.isoformat(), kind="other", item_id=9, user_id=1, calls=1,
                         errors=1))  # fmt: skip
        await s.commit()
        u = (await usage.summary(s, "assistant", today))[9]
    assert (u["calls"], u["people"]) == (3, 2), "day 30 and older are outside the window"
    assert u["days"][0] == 1 and u["days"][-1] == 2
    assert u["last_used"] == today.isoformat()

    counter = usage.UsageCounter(db)
    counter.record("assistant", 9, None, ok=True)
    await counter.flush()  # also removes days older than KEEP_DAYS
    async with db.session() as s:
        days = sorted(await s.scalars(select(UsageDaily.day).where(UsageDaily.item_id == 9)))
        u = (await usage.summary(s, "assistant", today))[9]
    assert (today - timedelta(days=500)).isoformat() not in days
    assert (u["calls"], u["people"]) == (4, 2)


async def test_usage_counts_survive_a_failed_write(box):
    class Broken:
        def session(self):
            raise RuntimeError("database is locked")

    counter = usage.UsageCounter(Broken())
    counter.record("assistant", 1, 5, ok=False)
    with pytest.raises(RuntimeError):
        await counter.flush()
    counter.db = box.app.state.db
    await counter.flush()
    async with box.app.state.db.session() as s:
        row = await s.scalar(select(UsageDaily))
    assert (row.kind, row.item_id, row.user_id, row.calls, row.errors) == ("assistant", 1, 5, 1, 1)


async def test_assistant_collections_are_checked(admin):
    base = {"name": "Docs", "slug": "docs"}
    r = await admin.post("/api/ui/assistants", json={**base, "collections": ["a b"]})
    assert r.status_code == 400 and "collection" in r.text
    r = await admin.post("/api/ui/assistants",
                         json={**base, "collections": [f"kb-{i}" for i in range(21)]})  # fmt: skip
    assert r.status_code == 400 and "at most 20" in r.text
    r = await admin.post("/api/ui/assistants",
                         json={**base, "collections": ["kb-2", " kb-1 ", "kb-2", ""]})  # fmt: skip
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["collections"] == ["kb-1", "kb-2"]
    r = await admin.put(f"/api/ui/assistants/{a['id']}", json={**base, "collections": []})
    assert r.json()["collections"] == []
    assert (await admin.get("/api/ui/assistants")).json()[0]["collections"] == []
