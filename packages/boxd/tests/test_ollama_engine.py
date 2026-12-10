"""OllamaEngine against a mocked Ollama HTTP API (no Ollama needed).

Response shapes were checked against a real Ollama 0.40.21.
"""

import hashlib
import json

import httpx
import pytest

from boxd.engines import EngineError, OllamaEngine

CAPS = {"qwen2.5:0.5b": ["completion", "tools"], "all-minilm": ["embedding"]}


def fake_ollama(calls: list[tuple[str, dict]]) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        calls.append((req.url.path, body))
        model = body.get("model")
        match req.url.path:
            case "/api/show":
                if model not in CAPS:
                    return httpx.Response(404, json={"error": f"model '{model}' not found"})
                return httpx.Response(200, json={"capabilities": CAPS[model]})
            case "/api/generate":
                if "completion" not in CAPS[model]:
                    return httpx.Response(
                        400, json={"error": f'"{model}" does not support generate'}
                    )
                return httpx.Response(200, json={"model": model, "done": True})
            case "/api/embed":
                return httpx.Response(200, json={"model": model, "embeddings": []})
            case "/api/pull":
                if model == "nope:1b":
                    lines = [{"status": "pulling manifest"}, {"error": "file does not exist"}]
                else:
                    lines = [
                        {"status": "pulling manifest"},
                        {"status": "pulling a1", "digest": "sha256:a1", "total": 10},
                        {
                            "status": "pulling a1",
                            "digest": "sha256:a1",
                            "total": 10,
                            "completed": 10,
                        },
                        {"status": "success"},
                    ]
                ndjson = b"".join(json.dumps(x).encode() + b"\n" for x in lines)
                return httpx.Response(200, stream=httpx.ByteStream(ndjson))
            case "/api/delete":
                if model not in CAPS:
                    return httpx.Response(404, json={"error": f"model '{model}' not found"})
                return httpx.Response(200)
            case "/v1/chat/completions":
                if model not in CAPS:
                    err = {"message": f'model "{model}" not found', "type": "api_error"}
                    return httpx.Response(404, json={"error": err})
                if body.get("stream"):
                    sse = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
                    return httpx.Response(
                        200,
                        stream=httpx.ByteStream(sse),
                        headers={"content-type": "text/event-stream"},
                    )
                return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})
        return httpx.Response(404, text="404 page not found")

    return httpx.MockTransport(handler)


@pytest.fixture
def calls() -> list[tuple[str, dict]]:
    return []


@pytest.fixture
async def engine(calls):
    e = OllamaEngine(transport=fake_ollama(calls))
    yield e
    await e.aclose()


async def test_load_chat_model_uses_generate(engine, calls):
    await engine.load("qwen2.5:0.5b", pin=True)
    assert calls[-1] == (
        "/api/generate",
        {"model": "qwen2.5:0.5b", "stream": False, "keep_alive": -1},
    )


async def test_load_and_unload_embedding_model_use_embed(engine, calls):
    await engine.load("all-minilm", pin=True)
    assert calls[-1] == ("/api/embed", {"model": "all-minilm", "input": [], "keep_alive": -1})
    await engine.unload("all-minilm")
    assert calls[-1][1]["keep_alive"] == 0


async def test_load_unknown_model(engine):
    with pytest.raises(EngineError) as e:
        await engine.load("nope", pin=True)
    assert e.value.status == 404
    assert e.value.code == "model_not_found"


async def test_openai_style_error_message_is_unwrapped(engine):
    with pytest.raises(EngineError) as e:
        await engine.request("/v1/chat/completions", {"model": "nope"})
    assert e.value.message == 'model "nope" not found'


async def test_stream_error_raised_before_iteration(engine):
    with pytest.raises(EngineError) as e:
        await engine.open_stream("/v1/chat/completions", {"model": "nope", "stream": True})
    assert e.value.status == 404


async def test_stream_passthrough(engine):
    chunks = await engine.open_stream(
        "/v1/chat/completions", {"model": "qwen2.5:0.5b", "stream": True}
    )
    data = b"".join([c async for c in chunks])
    assert data.endswith(b"data: [DONE]\n\n")


async def test_unreachable_is_503():
    e = OllamaEngine("http://127.0.0.1:9")  # nothing listens on the discard port
    try:
        with pytest.raises(EngineError) as err:
            await e.version()
        assert err.value.status == 503
        assert err.value.code == "engine_unavailable"
    finally:
        await e.aclose()


async def test_pull_progress_and_errors(engine):
    events = [p async for p in engine.pull("qwen2.5:0.5b")]
    assert events[0].status == "pulling manifest"
    assert events[2].digest == "sha256:a1" and events[2].completed == events[2].total == 10
    assert events[-1].status == "success"
    with pytest.raises(EngineError, match="file does not exist"):
        async for _ in engine.pull("nope:1b"):
            pass


async def test_capabilities_cached_and_delete(engine, calls):
    assert await engine.capabilities("all-minilm") == ["embedding"]
    assert await engine.capabilities("all-minilm:latest") == ["embedding"]
    assert [c for c, _ in calls].count("/api/show") == 1
    await engine.delete("all-minilm")
    with pytest.raises(EngineError) as e:
        await engine.delete("missing:1b")
    assert e.value.status == 404


def blob_ollama(blobs: dict[str, bytes], calls: list[str]) -> httpx.MockTransport:
    """Ollama's blob + create endpoints: a blob must be uploaded before create uses it."""

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.method} {req.url.path}")
        if req.url.path.startswith("/api/blobs/"):
            digest = req.url.path.rsplit("/", 1)[-1]
            if req.method == "HEAD":
                return httpx.Response(200 if digest in blobs else 404)
            if "sha256:" + hashlib.sha256(req.content).hexdigest() != digest:
                return httpx.Response(400, json={"error": "digest mismatch"})
            blobs[digest] = req.content
            return httpx.Response(201)
        if req.url.path == "/api/create":
            body = json.loads(req.content)
            assert body["stream"] is True and body["model"] == "mine:v1"
            digest = body["files"]["model.gguf"]
            if digest not in blobs:
                lines = [{"error": f"blob {digest} not found"}]
            elif not blobs[digest].startswith(b"GGUF"):
                lines = [{"status": "parsing GGUF"}, {"error": "invalid file magic"}]
            else:
                lines = [{"status": "parsing GGUF"}, {"status": "writing manifest"}]
                lines.append({"status": "success"})
            ndjson = b"".join(json.dumps(x).encode() + b"\n" for x in lines)
            return httpx.Response(200, stream=httpx.ByteStream(ndjson))
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_create_from_file(tmp_path):
    data = b"GGUF" + b"\0" * 3_000_000
    path = tmp_path / "m.gguf"
    path.write_bytes(data)
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    blobs: dict[str, bytes] = {}
    calls: list[str] = []
    engine = OllamaEngine(transport=blob_ollama(blobs, calls))
    events = [p async for p in engine.create_from_file("mine:v1", path, digest)]
    assert blobs[digest] == data
    assert calls == [f"HEAD /api/blobs/{digest}", f"POST /api/blobs/{digest}", "POST /api/create"]
    copies = [e for e in events if e.status == "copying"]
    assert copies[-1].completed == copies[-1].total == len(data)
    assert [e.status for e in events if e.status != "copying"] == [
        "parsing GGUF",
        "writing manifest",
        "success",
    ]
    assert all(e.digest is None for e in events if e.status != "copying")

    # Ollama already has the blob (e.g. a retry): no second copy.
    calls.clear()
    _ = [p async for p in engine.create_from_file("mine:v1", path, digest)]
    assert calls == [f"HEAD /api/blobs/{digest}", "POST /api/create"]

    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"nope")
    bad_digest = "sha256:" + hashlib.sha256(b"nope").hexdigest()
    with pytest.raises(EngineError, match="invalid file magic"):
        async for _ in engine.create_from_file("mine:v1", bad, bad_digest):
            pass
    with pytest.raises(EngineError, match="digest mismatch"):
        async for _ in engine.create_from_file("mine:v1", bad, "sha256:" + "0" * 64):
            pass
    await engine.aclose()
