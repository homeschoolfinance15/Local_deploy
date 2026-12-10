"""Ollama engine. Ollama listens on localhost only; boxd is its only client."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from boxd.engines.base import (
    EngineError,
    InstalledModel,
    PullProgress,
    RunningModel,
    normalize_model_name,
)

# Generations can run for minutes: no read timeout on inference, short ones elsewhere.
INFERENCE_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=30.0, pool=30.0)
ADMIN_TIMEOUT = httpx.Timeout(30.0, connect=5.0)
# Loading a large model from disk can take a while.
LOAD_TIMEOUT = httpx.Timeout(600.0, connect=5.0)
# Pull progress arrives every few hundred ms; a long silence means a stuck download.
PULL_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=30.0, pool=30.0)
# Ollama checks the whole file's SHA-256 before answering a blob upload.
BLOB_TIMEOUT = httpx.Timeout(connect=5.0, read=1800.0, write=60.0, pool=30.0)
FILE_CHUNK = 1024**2
PROGRESS_EVERY = 0.5  # seconds between copy progress events


def _error_message(resp: httpx.Response) -> str:
    """Ollama returns ``{"error": "..."}`` natively and ``{"error": {"message": ...}}`` on /v1."""
    try:
        err = resp.json().get("error")
    except (json.JSONDecodeError, AttributeError):
        return resp.text or resp.reason_phrase
    if isinstance(err, dict):
        return str(err.get("message", err))
    return str(err) if err else resp.reason_phrase


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code >= 400:
        code = "model_not_found" if resp.status_code == 404 else None
        raise EngineError(resp.status_code, _error_message(resp), code)


class OllamaEngine:
    name = "ollama"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        transport: httpx.AsyncBaseTransport | None = None,  # tests inject a MockTransport
    ):
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=ADMIN_TIMEOUT, transport=transport
        )
        self._capabilities: dict[str, list[str]] = {}  # model -> capabilities (cache)

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except httpx.TransportError as e:
            raise EngineError(503, f"Ollama is not reachable: {e}", "engine_unavailable") from e
        _raise_for_status(resp)
        return resp

    async def version(self) -> str:
        return (await self._call("GET", "/api/version")).json()["version"]

    async def list_installed(self) -> list[InstalledModel]:
        data = (await self._call("GET", "/api/tags")).json()
        return [InstalledModel(m["name"], m.get("size", 0)) for m in data.get("models", [])]

    async def running(self) -> list[RunningModel]:
        data = (await self._call("GET", "/api/ps")).json()
        return [
            RunningModel(m["name"], m.get("size", 0), m.get("size_vram", 0))
            for m in data.get("models", [])
        ]

    async def capabilities(self, model: str) -> list[str]:
        key = normalize_model_name(model)
        if key not in self._capabilities:
            show = (await self._call("POST", "/api/show", json={"model": model})).json()
            self._capabilities[key] = list(show.get("capabilities") or ["completion"])
        return self._capabilities[key]

    async def pull(self, ref: str) -> AsyncIterator[PullProgress]:
        self._capabilities.pop(normalize_model_name(ref), None)
        req = self._client.build_request(
            "POST", "/api/pull", json={"model": ref, "stream": True}, timeout=PULL_TIMEOUT
        )
        async for p in self._progress(req, "Download interrupted"):
            yield p

    async def _progress(self, req: httpx.Request, interrupted: str) -> AsyncIterator[PullProgress]:
        """Ollama's streamed progress lines (pull, create) as PullProgress events."""
        try:
            resp = await self._client.send(req, stream=True)
        except httpx.TransportError as e:
            raise EngineError(503, f"Ollama is not reachable: {e}", "engine_unavailable") from e
        try:
            if resp.status_code >= 400:
                await resp.aread()
                _raise_for_status(resp)
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if err := event.get("error"):  # Ollama reports failures in-stream with 200
                    raise EngineError(400, str(err))
                yield PullProgress(
                    status=event.get("status", ""),
                    digest=event.get("digest"),
                    completed=event.get("completed", 0),
                    total=event.get("total", 0),
                )
        except httpx.TransportError as e:
            raise EngineError(503, f"{interrupted}: {e}", "engine_unavailable") from e
        finally:
            await resp.aclose()

    async def create_from_file(
        self, name: str, path: Path, digest: str
    ) -> AsyncIterator[PullProgress]:
        """Upload the file as a blob (skipped if Ollama has it), then create the model."""
        self._capabilities.pop(normalize_model_name(name), None)
        size = (await asyncio.to_thread(path.stat)).st_size
        try:
            have = await self._client.head(f"/api/blobs/{digest}")
        except httpx.TransportError as e:
            raise EngineError(503, f"Ollama is not reachable: {e}", "engine_unavailable") from e
        if have.status_code != 200:
            sent = 0

            async def body() -> AsyncIterator[bytes]:
                nonlocal sent
                f = await asyncio.to_thread(path.open, "rb")
                try:
                    while chunk := await asyncio.to_thread(f.read, FILE_CHUNK):
                        sent += len(chunk)
                        yield chunk
                finally:
                    f.close()

            upload = asyncio.create_task(
                self._call(
                    "POST",
                    f"/api/blobs/{digest}",
                    content=body(),
                    headers={"Content-Length": str(size)},
                    timeout=BLOB_TIMEOUT,
                )
            )
            try:
                while not upload.done():
                    await asyncio.wait({upload}, timeout=PROGRESS_EVERY)
                    yield PullProgress("copying", digest=digest, completed=sent, total=size)
                upload.result()
            finally:
                if not upload.done():
                    upload.cancel()
                    with suppress(asyncio.CancelledError, EngineError):
                        await upload
        yield PullProgress("copying", digest=digest, completed=size, total=size)
        req = self._client.build_request(
            "POST",
            "/api/create",
            json={"model": name, "files": {"model.gguf": digest}, "stream": True},
            timeout=PULL_TIMEOUT,
        )
        async for p in self._progress(req, "Import interrupted"):
            yield PullProgress(p.status)  # its layers aren't the file: keep the copy's bytes

    async def delete(self, model: str) -> None:
        self._capabilities.pop(normalize_model_name(model), None)
        await self._call("DELETE", "/api/delete", json={"model": model})

    async def _set_keep_alive(self, model: str, keep_alive: int | str) -> None:
        """Load (or unload, keep_alive=0) a model without running inference.

        An empty ``/api/generate`` does this for chat models, but embedding-only models
        reject generate, so they get an empty ``/api/embed`` instead.
        """
        caps = await self.capabilities(model)
        if "completion" in caps:
            path, body = "/api/generate", {"model": model, "stream": False}
        else:
            path, body = "/api/embed", {"model": model, "input": []}
        body["keep_alive"] = keep_alive
        await self._call("POST", path, json=body, timeout=LOAD_TIMEOUT)

    async def load(self, model: str, pin: bool) -> None:
        await self._set_keep_alive(model, -1 if pin else "5m")

    async def unload(self, model: str) -> None:
        await self._set_keep_alive(model, 0)

    async def request(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        resp = await self._call("POST", path, json=body, timeout=INFERENCE_TIMEOUT)
        return resp.json()

    async def open_stream(self, path: str, body: dict[str, Any]) -> AsyncIterator[bytes]:
        req = self._client.build_request("POST", path, json=body, timeout=INFERENCE_TIMEOUT)
        try:
            resp = await self._client.send(req, stream=True)
        except httpx.TransportError as e:
            raise EngineError(503, f"Ollama is not reachable: {e}", "engine_unavailable") from e
        if resp.status_code >= 400:
            await resp.aread()
            await resp.aclose()
            _raise_for_status(resp)

        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_raw():
                    yield chunk
            finally:
                await resp.aclose()

        return chunks()

    async def aclose(self) -> None:
        await self._client.aclose()
