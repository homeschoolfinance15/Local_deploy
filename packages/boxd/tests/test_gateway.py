import json

from sqlalchemy import select

from boxd.db.tables import App
from boxd.models.aliases import ModelPolicy, set_policy

CHAT = {"model": "assistant", "messages": [{"role": "user", "content": "hello box"}]}


async def test_rejects_missing_and_bad_keys(box):
    r = await box.client.post("/v1/chat/completions", json=CHAT)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    assert r.headers["x-box-call-id"]

    r = await box.client.post(
        "/v1/chat/completions", json=CHAT, headers={"Authorization": "Bearer sk-box-nope"}
    )
    assert r.status_code == 401


async def test_disabled_app_is_rejected(box):
    async with box.db.session() as s:
        (await s.scalar(select(App).where(App.name == "Hermes"))).disabled = True
        await s.commit()
    r = await box.client.post("/v1/chat/completions", json=CHAT, headers=box.auth)
    assert r.status_code == 401


async def test_chat_resolves_alias(box):
    r = await box.client.post("/v1/chat/completions", json=CHAT, headers=box.auth)
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "echo: hello box"
    assert r.headers["x-box-call-id"]
    path, body = box.engine.requests[-1]
    assert path == "/v1/chat/completions"
    assert body["model"] == "qwen2.5:0.5b"


async def test_chat_streaming_passes_sse_through(box):
    async with box.client.stream(
        "POST", "/v1/chat/completions", json={**CHAT, "stream": True}, headers=box.auth
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        raw = (await r.aread()).decode()
    events = [line[6:] for line in raw.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]"
    text = "".join(json.loads(e)["choices"][0]["delta"].get("content", "") for e in events[:-1])
    assert text == "echo: hello box"


async def test_default_only_policy_blocks_other_models(box):
    r = await box.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "llama3.1:8b"}, headers=box.auth
    )
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "model_not_found"
    assert "assistant" in err["message"]


async def test_any_installed_policy(box):
    async with box.db.session() as s:
        await set_policy(s, ModelPolicy.any_installed)
        await s.commit()
    r = await box.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "llama3.1:8b"}, headers=box.auth
    )
    assert r.status_code == 200
    r = await box.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "nomic-embed-text"}, headers=box.auth
    )
    assert r.status_code == 200, "untagged name should match ':latest'"
    r = await box.client.post(
        "/v1/chat/completions", json={**CHAT, "model": "not-installed"}, headers=box.auth
    )
    assert r.status_code == 404


async def test_models_list_follows_policy(box):
    r = await box.client.get("/v1/models", headers=box.auth)
    assert [m["id"] for m in r.json()["data"]] == ["assistant"]
    async with box.db.session() as s:
        await set_policy(s, ModelPolicy.any_installed)
        await s.commit()
    r = await box.client.get("/v1/models", headers=box.auth)
    assert {m["id"] for m in r.json()["data"]} >= {"assistant", "llama3.1:8b"}


async def test_completions_and_embeddings(box):
    r = await box.client.post(
        "/v1/completions", json={"model": "assistant", "prompt": "hi"}, headers=box.auth
    )
    assert r.json()["choices"][0]["text"] == "echo: hi"
    r = await box.client.post(
        "/v1/embeddings",
        json={"model": "assistant", "input": ["a", "b"], "stream": True},
        headers=box.auth,
    )
    assert r.status_code == 200
    assert len(r.json()["data"]) == 2


async def test_bad_bodies(box):
    r = await box.client.post(
        "/v1/chat/completions",
        content=b"not json",
        headers={**box.auth, "content-type": "application/json"},
    )
    assert r.status_code == 400
    for body in ({"messages": []}, {"model": 123}, {"model": " "}, {"model": None}):
        r = await box.client.post("/v1/chat/completions", json=body, headers=box.auth)
        assert r.status_code == 400, body
        assert "'model'" in r.json()["error"]["message"]


async def test_bad_model_under_any_installed_policy(box):
    async with box.db.session() as s:
        await set_policy(s, ModelPolicy.any_installed)
        await s.commit()
    r = await box.client.post("/v1/chat/completions", json={"model": 123}, headers=box.auth)
    assert r.status_code == 400


async def test_unknown_v1_endpoints_are_openai_404s(box):
    for method, path in [("POST", "/v1/audio/transcriptions"), ("GET", "/v1/nope")]:
        r = await box.client.request(method, path, headers=box.auth)
        assert r.status_code == 404, (method, path)
        assert r.json()["error"]["code"] == "unknown_url"
        assert r.headers["x-box-call-id"]


async def test_engine_error_is_openai_shaped(box):
    # Alias points at a model the engine no longer has.
    box.engine.installed.discard("qwen2.5:0.5b")
    r = await box.client.post("/v1/chat/completions", json=CHAT, headers=box.auth)
    assert r.status_code == 404
    assert set(r.json()["error"]) >= {"message", "type", "code"}


async def test_models_list_is_503_when_engine_is_down(box):
    async with box.db.session() as s:
        await set_policy(s, ModelPolicy.any_installed)
        await s.commit()
    box.engine.down = True
    r = await box.client.get("/v1/models", headers=box.auth)
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "server_error" and r.json()["error"]["message"]


async def test_oversized_request_body_is_413(box, monkeypatch):
    monkeypatch.setattr("boxd.gateway.router.MAX_BODY_BYTES", 1000)
    big = {**CHAT, "messages": [{"role": "user", "content": "x" * 2000}]}
    r = await box.client.post("/v1/chat/completions", json=big, headers=box.auth)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"
    assert box.engine.requests == []

    async def chunked():  # no Content-Length: counted while reading
        for _ in range(4):
            yield b" " * 400

    r = await box.client.post("/v1/chat/completions", content=chunked(), headers=box.auth)
    assert r.status_code == 413
    r = await box.client.post(
        "/v1/box/feedback", content=b"{" + b" " * 2000 + b"}", headers=box.auth
    )
    assert r.status_code == 413
    r = await box.client.post("/v1/chat/completions", json=CHAT, headers=box.auth)
    assert r.status_code == 200
