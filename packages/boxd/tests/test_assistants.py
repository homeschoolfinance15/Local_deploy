"""Milestone 8 (SPEC §13.2): groups, assistants as boxd models with access checks, forms,
My assistants."""

import sqlite3
from datetime import date, timedelta

import pytest
from alembic import command
from sqlalchemy import select

from boxd.assistants import usage
from boxd.assistants.assistants import with_instructions
from boxd.assistants.forms import FieldIn, FormIn, render
from boxd.assistants.items import ModelSettings, apply_settings, clean_settings
from boxd.chatgate.openwebui import check_socket_path, read_env
from boxd.db import alembic_config, migrate
from boxd.db.tables import App, Form, UsageDaily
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
        assert conn.execute("SELECT model_settings FROM forms").fetchall() == []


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
    r = await admin.post(
        "/api/ui/forms",
        json={"name": "Letter", "slug": "letter", "template": "Write to {{who}}.",
              "fields": [{"key": "who", "label": "To"}], "group_ids": []},
    )  # fmt: skip
    assert r.status_code == 201, r.text

    mine = (await staff.get("/api/ui/my")).json()
    assert [a["slug"] for a in mine["assistants"]] == ["front-desk"]
    assert mine["assistants"][0]["preview"] is False
    assert mine["forms"] == [] and mine["plain_chat"] is False

    assert (await ivy.get("/api/ui/my")).json() == {
        "assistants": [], "forms": [], "plain_chat": False,
    }  # fmt: skip

    mine = (await admin.get("/api/ui/my")).json()
    assert [(a["slug"], a["preview"]) for a in mine["assistants"]] == [("front-desk", True)]
    assert [(f["slug"], f["preview"]) for f in mine["forms"]] == [("letter", True)]
    assert mine["plain_chat"] is True

    assert (await staff.get("/api/ui/assistants")).status_code == 403


# ── forms ─────────────────────────────────────────────────────────────────────
LETTER = {
    "name": "Patient letter",
    "slug": "patient-letter",
    "description": "Drafts a letter to a patient.",
    "base_model": "assistant",
    "instructions": "Write warm, short letters.",
    "fields": [
        {"key": "patient", "label": "Patient name"},
        {"key": "topic", "label": "Topic", "type": "dropdown", "options": ["Recall", "Bill"]},
        {"key": "notes", "label": "Notes", "type": "long_text", "required": False},
    ],
    "template": "Letter to {{patient}} about {{ topic }}. Notes: {{notes}}",
}


def test_render_inserts_values_once():
    form = Form(
        template="Hi {{a}}, {{b}}",
        fields=[
            {"key": "a", "label": "A", "type": "text", "required": True, "options": []},
            {"key": "b", "label": "B", "type": "text", "required": False, "options": []},
        ],
    )
    assert render(form, {"a": "{{b}}", "b": "x"}) == "Hi {{b}}, x", "values aren't expanded"
    with pytest.raises(ValueError, match="Fill in 'A'"):
        render(form, {"a": " "})


async def test_form_validation(box, admin):
    for change, why in [
        ({"template": "Hi {{nobody}}"}, "placeholder isn't a field"),
        ({"fields": []}, "no fields"),
        ({"fields": [{"key": "Bad Key", "label": "x"}]}, "bad key"),
        ({"fields": [{"key": "a", "label": "x"}, {"key": "a", "label": "y"}]}, "duplicate key"),
        ({"fields": [{"key": "a", "label": "x", "type": "dropdown"}]}, "dropdown w/o options"),
        ({"slug": "Bad"}, "bad id"),
    ]:
        r = await admin.post("/api/ui/forms", json={**LETTER, **change})
        assert r.status_code == 400, why
    FormIn(**LETTER)  # the model itself accepts it
    assert FieldIn(key="a", label="b").type == "text"


async def test_form_run(box, admin, setup):
    r = await admin.post("/api/ui/forms", json={**LETTER, "group_ids": [setup["group"]["id"]]})
    assert r.status_code == 201, r.text
    staff, ivy = setup["staff"], setup["ivy"]

    page = (await staff.get("/api/ui/forms/run/patient-letter")).json()
    assert page["name"] == "Patient letter" and len(page["fields"]) == 3
    assert "template" not in page and "instructions" not in page
    # Not shared with ivy: it doesn't exist for her.
    assert (await ivy.get("/api/ui/forms/run/patient-letter")).status_code == 404
    r = await ivy.post("/api/ui/forms/run/patient-letter", json={"values": {}})
    assert r.status_code == 404

    values = {"patient": "Ana", "topic": "Recall"}
    assert (await staff.post("/api/ui/forms/run/patient-letter",
                             json={"values": {"patient": "Ana"}})).status_code == 400  # fmt: skip
    r = await staff.post("/api/ui/forms/run/patient-letter",
                         json={"values": {**values, "topic": "Other"}})  # fmt: skip
    assert r.status_code == 400, "not a dropdown option"

    r = await staff.post("/api/ui/forms/run/patient-letter", json={"values": values})
    assert r.status_code == 200, r.text
    assert r.json()["answer"] == "echo: Letter to Ana about Recall. Notes: "
    path, sent = box.engine.requests[-1]
    assert path == "/v1/chat/completions" and sent["model"] == "qwen2.5:0.5b"
    assert sent["messages"][0] == {"role": "system", "content": "Write warm, short letters."}
    assert "temperature" not in sent

    form = (await admin.get("/api/ui/forms")).json()[0]
    r = await admin.put(f"/api/ui/forms/{form['id']}",
                        json={**LETTER, "group_ids": [setup["group"]["id"]],
                              "model_settings": {"temperature": 0.7, "top_p": 0.5}})  # fmt: skip
    assert r.status_code == 200, r.text
    assert (await staff.post("/api/ui/forms/run/patient-letter",
                             json={"values": values})).status_code == 200  # fmt: skip
    sent = box.engine.requests[-1][1]
    assert (sent["temperature"], sent["top_p"]) == (0.7, 0.5)
    r = await admin.put(f"/api/ui/forms/{form['id']}",
                        json={**LETTER, "model_settings": {"temperature": -1}})  # fmt: skip
    assert r.status_code == 400

    # Recorded under the built-in Forms app, labelled with the form and the person.
    await box.app.state.recorder.flush()
    async with box.db.session() as s:
        forms_app = await s.scalar(select(App).where(App.preset == "forms"))
    async with box.app.state.traces.session() as s:
        t = await s.scalar(select(TraceSession).where(TraceSession.app_id == forms_app.id))
    assert (t.agent_label, t.end_user) == ("form:patient-letter", "staff@box.test")

    # Switched off: gone.
    form = (await admin.get("/api/ui/forms")).json()[0]
    await admin.put(f"/api/ui/forms/{form['id']}", json={**LETTER, "enabled": False})
    assert (await staff.get("/api/ui/forms/run/patient-letter")).status_code == 404

    r = await admin.put(
        f"/api/ui/forms/{form['id']}", json={**LETTER, "group_ids": [setup["group"]["id"]]}
    )
    assert r.json()["enabled"] is True
    box.engine.installed.discard("qwen2.5:0.5b")  # the engine refuses the call
    r = await staff.post("/api/ui/forms/run/patient-letter", json={"values": values})
    assert r.status_code == 503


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


# ── usage (totals per assistant and form) ────────────────────────────────────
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


async def test_form_usage_is_counted(box, admin, setup):
    r = await admin.post("/api/ui/forms", json={**LETTER, "group_ids": [setup["group"]["id"]]})
    form = r.json()
    values = {"patient": "Ana", "topic": "Recall"}
    for _ in range(3):
        r = await setup["staff"].post("/api/ui/forms/run/patient-letter", json={"values": values})
        assert r.status_code == 200
    await setup["staff"].post("/api/ui/forms/run/patient-letter", json={"values": {}})  # 400
    u = (await admin.get("/api/ui/usage/form")).json()[str(form["id"])]
    assert (u["calls"], u["errors"], u["people"]) == (3, 0, 1)


async def test_usage_summary_window_and_pruning(box):
    db = box.app.state.db
    today = date.today()
    async with db.session() as s:
        for days_ago, user, calls in ((0, 1, 2), (29, 2, 1), (30, 3, 7), (500, 4, 9)):
            day = (today - timedelta(days=days_ago)).isoformat()
            s.add(UsageDaily(day=day, kind="assistant", item_id=9, user_id=user, calls=calls,
                             errors=0))  # fmt: skip
        s.add(UsageDaily(day=today.isoformat(), kind="form", item_id=9, user_id=1, calls=1,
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
    counter.record("form", 1, 5, ok=False)
    with pytest.raises(RuntimeError):
        await counter.flush()
    counter.db = box.app.state.db
    await counter.flush()
    async with box.app.state.db.session() as s:
        row = await s.scalar(select(UsageDaily))
    assert (row.kind, row.item_id, row.user_id, row.calls, row.errors) == ("form", 1, 5, 1, 1)
