import json
import time

from sqlalchemy import select

from boxd.assistants.groups import add_to_power_users
from boxd.auth.api_keys import create_app as create_api_app
from boxd.auth.users import create_user
from boxd.chatgate.openwebui import read_env
from boxd.db import Database
from boxd.db.tables import App
from boxd.engines import FakeEngine
from boxd.engines.base import EngineError
from boxd.gateway.router import _CallTrace, _tee
from boxd.main import create_app
from boxd.models.aliases import set_alias
from boxd.traces.recorder import unpack
from boxd.traces.tables import Call, Feedback, TraceSession
from remote_deploy_shared import HardwareProfile

USER = {"role": "user", "content": "what's the weather in Paris?"}
TOOL_CALL = {
    "role": "assistant",
    "content": "",
    "tool_calls": [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "weather", "arguments": '{"city":"Paris"}'},
        }
    ],
}
TOOLS = [{"type": "function", "function": {"name": "weather", "parameters": {}}}]


async def chat(box, messages, key=None, headers=None, **extra):
    r = await box.client.post(
        "/v1/chat/completions",
        json={"model": "assistant", "messages": messages, **extra},
        headers={"Authorization": f"Bearer {key or box.key}", **(headers or {})},
    )
    assert r.status_code == 200, r.text
    return r


async def stored(box):
    await box.app.state.recorder.flush()
    async with box.app.state.traces.session() as s:
        sessions = list(await s.scalars(select(TraceSession).order_by(TraceSession.started_at)))
        calls = list(await s.scalars(select(Call).order_by(Call.started_at)))
    return sessions, calls


def open_webui_key(box) -> str:
    return read_env(box.app.state.settings.open_webui_env_path)["OPENAI_API_KEY"]


async def chat_user(box, email: str = "ana@clinic.test") -> dict[str, str]:
    """A Power user Open WebUI names in its calls (boxd checks Chat access, SPEC §13.2)."""
    async with box.db.session() as s:
        user = await create_user(s, email, "correct horse", "user", must_change=False)
        await add_to_power_users(s, user)
        await s.commit()
    return {"X-OpenWebUI-User-Email": email}


async def test_non_streamed_call_is_recorded(box):
    r = await chat(box, [USER], temperature=0.2)
    sessions, calls = await stored(box)
    assert len(sessions) == 1 and len(calls) == 1
    call = calls[0]
    assert call.id == r.headers["x-box-call-id"]
    assert (call.alias, call.model, call.kind, call.status) == (
        "assistant",
        "qwen2.5:0.5b",
        "chat",
        "ok",
    )
    assert (call.prompt_tokens, call.completion_tokens) == (5, 3)
    assert unpack(call.request_zst)["temperature"] == 0.2
    assert unpack(call.response_zst)["choices"][0]["message"]["content"].startswith("echo:")
    assert sessions[0].preview == USER["content"]
    assert sessions[0].call_count == 1


async def test_stream_is_reassembled_and_usage_recorded(box):
    box.engine.replies.append(TOOL_CALL)
    async with box.client.stream(
        "POST",
        "/v1/chat/completions",
        json={"model": "assistant", "messages": [USER], "stream": True, "tools": TOOLS},
        headers=box.auth,
    ) as r:
        raw = (await r.aread()).decode()
    # The usage chunk boxd asked for is not passed to a client that didn't ask for it.
    assert '"usage"' not in raw and raw.rstrip().endswith("[DONE]")
    assert box.engine.requests[-1][1]["stream_options"] == {"include_usage": True}
    _, calls = await stored(box)
    response = unpack(calls[0].response_zst)
    assert response["choices"][0]["message"]["tool_calls"][0]["function"] == {
        "name": "weather",
        "arguments": '{"city":"Paris"}',
    }
    assert calls[0].prompt_tokens == 5 and calls[0].status == "ok"

    async with box.client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "assistant",
            "messages": [USER],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        headers=box.auth,
    ) as r:
        assert '"usage"' in (await r.aread()).decode()


async def test_agent_loop_is_one_session(box):
    box.engine.replies.append(TOOL_CALL)
    await chat(box, [USER], tools=TOOLS)
    tool_result = {"role": "tool", "tool_call_id": "call_1", "content": "sunny, 21°C"}
    second = [USER, TOOL_CALL, tool_result]
    r2 = await chat(box, second, tools=TOOLS)
    reply2 = r2.json()["choices"][0]["message"]
    await chat(box, [*second, reply2, {"role": "user", "content": "and tomorrow?"}])
    await chat(box, [{"role": "user", "content": "unrelated question"}])

    sessions, calls = await stored(box)
    assert len(sessions) == 2
    assert [c.session_id for c in calls[:3]] == [sessions[0].id] * 3
    assert calls[1].parent_id == calls[0].id and calls[2].parent_id == calls[1].id
    assert sessions[0].call_count == 3
    assert calls[3].session_id == sessions[1].id and calls[3].parent_id is None


async def test_prefix_matching_stays_within_an_app(box):
    async with box.db.session() as s:
        _, other_key = await create_api_app(s, "My harness", "other")
        await s.commit()
    r = await chat(box, [USER])
    reply = r.json()["choices"][0]["message"]
    await chat(box, [USER, reply, {"role": "user", "content": "thanks"}], key=other_key)
    sessions, _ = await stored(box)
    assert len(sessions) == 2


async def test_session_header_tags_and_agent(box):
    h = {"X-Session-Id": "job-42", "X-Box-Tags": "billing, urgent", "X-Box-Agent": "planner"}
    await chat(box, [{"role": "user", "content": "plan it"}], headers=h)
    await chat(box, [{"role": "user", "content": "do step 1"}], headers={**h, "X-Box-Tags": "x"})
    sessions, _ = await stored(box)
    assert len(sessions) == 1
    t = sessions[0]
    assert (t.external_id, t.agent_label, t.call_count) == ("job-42", "planner", 2)
    assert t.tags == ["billing", "urgent", "x"]


async def test_open_webui_chat_id_and_background_calls(box):
    key = open_webui_key(box)
    person = await chat_user(box)
    owui = {"X-OpenWebUI-Chat-Id": "chat-1", **person}
    await chat(box, [{"role": "user", "content": "hello"}], key=key, headers=owui)
    title = [{"role": "user", "content": "### Task:\nGenerate a concise, 3-5 word title"}]
    await chat(box, title, key=key, headers=owui)
    # A task call without a chat id gets its own background session.
    await chat(box, title, key=key, headers=person)
    sessions, calls = await stored(box)
    assert [c.kind for c in calls] == ["chat", "background", "background"]
    chat_session = next(t for t in sessions if t.external_id == "chat-1")
    assert chat_session.end_user == "ana@clinic.test"
    assert chat_session.call_count == 2 and not chat_session.background
    assert sum(t.background for t in sessions) == 1


async def test_recording_off_records_nothing(box, admin):
    async with box.db.session() as s:
        app_id = await s.scalar(select(App.id).where(App.name == "Hermes"))
    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"recording": False})
    assert r.json()["recording"] is False
    r = await chat(box, [USER])
    _, calls = await stored(box)
    assert calls == []
    r = await box.client.post(
        "/v1/box/feedback",
        json={"call_id": r.headers["x-box-call-id"], "rating": 1},
        headers=box.auth,
    )
    assert r.status_code == 404
    assert "recording" in r.json()["error"]["message"]


async def test_embeddings_recorded_without_vectors(box, admin):
    async with box.db.session() as s:
        await set_alias(s, "embed", "nomic-embed-text")
        await s.commit()
    r = await box.client.post(
        "/v1/embeddings",
        json={"model": "embed", "input": ["a", "b"]},
        headers=box.auth,
    )
    assert r.status_code == 200
    sessions, calls = await stored(box)
    assert sessions == [] and calls[0].kind == "embedding" and calls[0].session_id is None
    assert unpack(calls[0].response_zst)["data"] == [
        {"index": 0, "dimensions": 3},
        {"index": 1, "dimensions": 3},
    ]
    tree = (await admin.get("/api/ui/traces/tree")).json()
    assert tree[0]["models"][0]["embedding_calls"] == 1


async def test_engine_error_after_resolution_is_recorded(box, monkeypatch):
    async def broken(path, body):
        raise EngineError(500, "model runner crashed")

    monkeypatch.setattr(box.engine, "request", broken)
    r = await box.client.post(
        "/v1/chat/completions", json={"model": "assistant", "messages": [USER]}, headers=box.auth
    )
    assert r.status_code == 500
    _, calls = await stored(box)
    assert (calls[0].status, calls[0].error) == ("error", "model runner crashed")
    assert calls[0].response_zst is None


class _Request:
    """Just enough of a Starlette request for _CallTrace."""

    def __init__(self, box):
        self.app = box.app
        self.headers = {}
        self.state = type("S", (), {"call_id": "11111111-2222-3333-4444-555555555555"})()


async def test_client_disconnect_records_aborted(box):
    async with box.db.session() as s:
        app = await s.scalar(select(App).where(App.name == "Hermes"))
    body = {"model": "assistant", "messages": [USER], "stream": True}
    upstream = await box.engine.open_stream(
        "/v1/chat/completions", {**body, "model": "qwen2.5:0.5b"}
    )
    trace = _CallTrace(_Request(box), app, "/v1/chat/completions", body, "qwen2.5:0.5b")
    tee = _tee(upstream, trace, body, client_wants_usage=False)
    first = await anext(tee)
    assert first.startswith(b"data: ")
    await tee.aclose()  # what Starlette does when the client goes away
    _, calls = await stored(box)
    assert calls[0].status == "aborted"


async def test_feedback_api(box):
    r1 = await chat(box, [USER], headers={"X-Session-Id": "conv-9"})
    call_id = r1.headers["x-box-call-id"]
    r = await box.client.post(
        "/v1/box/feedback", json={"call_id": call_id, "rating": "good"}, headers=box.auth
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["session_id"]
    # By the app's own session id; a correction without call_id fixes the last answer.
    r = await box.client.post(
        "/v1/box/feedback",
        json={"session_id": "conv-9", "rating": -1, "correction": "It's sunny in Paris."},
        headers=box.auth,
    )
    assert r.json()["session_id"] == session_id
    async with box.app.state.traces.session() as s:
        t = await s.get(TraceSession, session_id)
        rows = list(await s.scalars(select(Feedback).order_by(Feedback.id)))
    assert t.rating == -1
    assert [f.rating for f in rows] == [1, None, -1] or [f.rating for f in rows] == [1, -1, None]
    fix = next(f for f in rows if f.correction_json)
    assert fix.call_id == call_id and fix.correction_json["content"] == "It's sunny in Paris."

    for bad, status in [
        ({}, 400),
        ({"call_id": call_id}, 400),
        ({"call_id": call_id, "rating": 5}, 400),
        ({"call_id": "nope", "rating": 1}, 404),
    ]:
        r = await box.client.post("/v1/box/feedback", json=bad, headers=box.auth)
        assert r.status_code == status, (bad, r.text)
        assert r.json()["error"]["message"]


async def test_feedback_cannot_touch_another_apps_calls(box):
    async with box.db.session() as s:
        _, other_key = await create_api_app(s, "Other", "other")
        await s.commit()
    r = await chat(box, [USER])
    r = await box.client.post(
        "/v1/box/feedback",
        json={"call_id": r.headers["x-box-call-id"], "rating": 1},
        headers={"Authorization": f"Bearer {other_key}"},
    )
    assert r.status_code == 404


async def test_training_data_api(box, admin):
    await chat(box, [{"role": "user", "content": "first"}], headers={"X-Box-Agent": "coder"})
    await chat(box, [{"role": "user", "content": "second"}], headers={"X-Box-Tags": "keep"})
    await chat(
        box,
        [{"role": "user", "content": "### Task: title"}],
        key=open_webui_key(box),
        headers=await chat_user(box),
    )
    await box.app.state.recorder.flush()

    tree = (await admin.get("/api/ui/traces/tree")).json()
    assert [a["app_name"] for a in tree] == ["Hermes"], "background-only sessions are hidden"
    model = tree[0]["models"][0]
    assert (model["model"], model["sessions"]) == ("qwen2.5:0.5b", 2)
    assert model["agents"] == [{"agent": "coder", "sessions": 1}]
    tree = (await admin.get("/api/ui/traces/tree", params={"background": "include"})).json()
    assert {a["app_name"] for a in tree} == {"Hermes", "Open WebUI"}

    page = (await admin.get("/api/ui/traces/sessions", params={"limit": 1})).json()
    assert page["sessions"][0]["preview"] == "second" and page["next_cursor"]
    page2 = (
        await admin.get(
            "/api/ui/traces/sessions", params={"limit": 1, "cursor": page["next_cursor"]}
        )
    ).json()
    assert page2["sessions"][0]["preview"] == "first" and page2["next_cursor"] is None
    tagged = (await admin.get("/api/ui/traces/sessions", params={"tag": "keep"})).json()
    assert [t["preview"] for t in tagged["sessions"]] == ["second"]
    found = (await admin.get("/api/ui/traces/sessions", params={"q": "fir"})).json()
    assert [t["preview"] for t in found["sessions"]] == ["first"]
    assert (await admin.get("/api/ui/traces/tags")).json() == ["keep"]

    sid = page["sessions"][0]["id"]
    detail = (await admin.get(f"/api/ui/traces/sessions/{sid}")).json()
    assert detail["app_name"] == "Hermes"
    call = detail["calls"][0]
    assert call["request"]["messages"][0]["content"] == "second"
    assert call["response"]["choices"][0]["message"]["content"] == "echo: second"

    r = await admin.patch(f"/api/ui/traces/sessions/{sid}", json={"rating": 1, "tags": ["a", "a"]})
    assert r.json()["rating"] == 1 and r.json()["tags"] == ["a"]
    r = await admin.put(f"/api/ui/traces/calls/{call['id']}/correction", json={"content": "Better"})
    assert r.status_code == 200
    stats = (await admin.get("/api/ui/traces/stats")).json()
    assert stats == {"sessions": 2, "calls": 2, "good": 1, "bad": 0, "reviewed": 1}
    good = (await admin.get("/api/ui/traces/sessions", params={"rating": "good"})).json()
    assert [t["id"] for t in good["sessions"]] == [sid]
    detail = (await admin.get(f"/api/ui/traces/sessions/{sid}")).json()
    assert detail["calls"][0]["correction"]["content"] == "Better"

    r = await admin.delete(f"/api/ui/traces/calls/{call['id']}/correction")
    assert r.status_code == 204
    r = await admin.patch(f"/api/ui/traces/sessions/{sid}", json={"rating": None})
    assert r.json()["rating"] is None
    assert (await admin.get("/api/ui/traces/stats")).json()["reviewed"] == 0

    assert (await admin.delete(f"/api/ui/traces/sessions/{sid}")).status_code == 204
    assert (await admin.get(f"/api/ui/traces/sessions/{sid}")).status_code == 404
    _, calls = await stored(box)
    assert all(c.session_id != sid for c in calls), "calls are deleted with their session"


async def test_training_data_is_admin_only(box):
    user = await box.login_as("user@box.test", "user")
    assert (await user.get("/api/ui/traces/tree")).status_code == 403
    assert (await user.get("/api/ui/traces/export")).status_code == 403
    await user.aclose()


async def test_finetune_export_applies_corrections_and_keeps_tools(box, admin):
    box.engine.replies.append(TOOL_CALL)
    r1 = await chat(box, [USER], tools=TOOLS)
    tool_result = {"role": "tool", "tool_call_id": "call_1", "content": "sunny"}
    r2 = await chat(box, [USER, TOOL_CALL, tool_result], tools=TOOLS)
    # A regenerated last answer: a second branch of the same conversation.
    await chat(box, [USER, TOOL_CALL, tool_result], tools=TOOLS)
    await box.app.state.recorder.flush()
    fixed_call = {**TOOL_CALL, "tool_calls": [{**TOOL_CALL["tool_calls"][0], "id": "call_9"}]}
    r = await admin.put(
        f"/api/ui/traces/calls/{r1.headers['x-box-call-id']}/correction",
        json={"content": "Checking.", "tool_calls": fixed_call["tool_calls"]},
    )
    assert r.status_code == 200
    r = await admin.put(
        f"/api/ui/traces/calls/{r2.headers['x-box-call-id']}/correction",
        json={"content": "Sunny, enjoy!"},
    )

    r = await admin.get("/api/ui/traces/export", params={"format": "finetune"})
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    lines = [json.loads(line) for line in r.text.splitlines()]
    assert len(lines) == 2, "the first call is continued; both later answers are leaves"
    for line in lines:
        assert line["tools"] == TOOLS
        msgs = line["messages"]
        assert msgs[1] == {
            "role": "assistant",
            "content": "Checking.",
            "tool_calls": fixed_call["tool_calls"],
        }
        assert msgs[2]["role"] == "tool"
    assert {line["messages"][-1]["content"] for line in lines} == {
        "Sunny, enjoy!",
        "echo: what's the weather in Paris?",
    }

    raw = (await admin.get("/api/ui/traces/export", params={"format": "raw"})).text.splitlines()
    session = json.loads(raw[0])
    assert len(session["calls"]) == 3 and session["calls"][0]["request"]["tools"] == TOOLS
    assert sum(1 for f in session["feedback"] if f["correction"]) == 2


async def test_export_filters_and_skips_failed_calls(box, admin):
    await chat(box, [{"role": "user", "content": "keep me"}])
    await chat(
        box,
        [{"role": "user", "content": "### Task: title"}],
        key=open_webui_key(box),
        headers=await chat_user(box),
    )
    await box.app.state.recorder.flush()
    r = await admin.get("/api/ui/traces/export")
    assert [json.loads(x)["messages"][0]["content"] for x in r.text.splitlines()] == ["keep me"]
    r = await admin.get("/api/ui/traces/export", params={"background": "only"})
    assert len(r.text.splitlines()) == 1


async def test_retention_deletes_old_sessions(box, admin):
    await chat(box, [USER])
    await chat(box, [USER], headers={"X-Session-Id": "s2"})
    await box.app.state.recorder.flush()
    async with box.db.session() as s:
        app_id = await s.scalar(select(App.id).where(App.name == "Hermes"))
    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"retention_days": 7})
    assert r.status_code == 400
    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"retention_days": 30})
    assert r.json()["retention_days"] == 30

    recorder = box.app.state.recorder
    assert await recorder.apply_retention() == 0
    assert await recorder.apply_retention(now=time.time() + 31 * 86400) == 2
    sessions, calls = await stored(box)
    assert sessions == [] and calls == []

    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"retention_days": None})
    assert r.json()["retention_days"] is None


async def test_recorder_writes_queued_calls_on_shutdown(settings, monkeypatch):
    """Calls still queued at shutdown are written before the databases close."""
    monkeypatch.setattr("boxd.main.KEEP_LOADED_DELAYS", ())
    hardware = HardwareProfile(os="linux", arch="arm64", accelerator="cpu", cpu_cores=4)
    app = create_app(settings, engine=FakeEngine(), hardware=hardware)
    async with app.router.lifespan_context(app):
        async with app.state.db.session() as s:
            hermes, _ = await create_api_app(s, "Hermes", "hermes")
            await s.commit()
        for i in range(3):
            req = _Request(type("B", (), {"app": app})())
            req.state.call_id = f"call-{i}"
            body = {"model": "assistant", "messages": [{"role": "user", "content": str(i)}]}
            _CallTrace(req, hermes, "/v1/chat/completions", body, "m").done(body, "ok", None)
    db = Database(settings.traces_db_path)
    async with db.session() as s:
        assert len(list(await s.scalars(select(Call)))) == 3
    await db.dispose()
