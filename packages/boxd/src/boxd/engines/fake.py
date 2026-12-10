"""In-memory engine for tests and for running boxd with no Ollama (``engine = "fake"``).

Answers by echoing the last user message, in OpenAI format, streaming or not. Tests can
queue scripted assistant messages (e.g. with tool calls) in ``replies``.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from boxd.engines.base import (
    EngineError,
    InstalledModel,
    PullProgress,
    RunningModel,
    normalize_model_name,
)

EMBEDDING_HINTS = ("embed", "minilm", "bge")


class FakeEngine:
    name = "fake"

    def __init__(self, installed: list[str] | None = None):
        self.installed = {normalize_model_name(m) for m in (installed or ["qwen2.5:0.5b"])}
        self.loaded: dict[str, bool] = {}  # model -> pinned
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.down = False  # simulate Ollama not running
        self.pull_gate: asyncio.Event | None = None  # set by tests to hold a download midway
        self.replies: list[dict[str, Any]] = []  # scripted assistant messages, used in order
        self.created: list[tuple[str, str]] = []  # (name, digest) of GGUF imports

    def _up(self) -> None:
        if self.down:
            raise EngineError(503, "fake engine is down", "engine_unavailable")

    def _check(self, model: str | None) -> str:
        if not model or normalize_model_name(model) not in self.installed:
            raise EngineError(
                404, f'model "{model}" not found, try pulling it first', "model_not_found"
            )
        return model

    async def version(self) -> str:
        return "fake"

    async def list_installed(self) -> list[InstalledModel]:
        self._up()
        return [InstalledModel(m, 1_000_000) for m in sorted(self.installed)]

    async def running(self) -> list[RunningModel]:
        self._up()
        return [RunningModel(m, 1_000_000, 1_000_000) for m in self.loaded]

    async def load(self, model: str, pin: bool) -> None:
        self._up()
        self.loaded[self._check(model)] = pin

    async def unload(self, model: str) -> None:
        self.loaded.pop(model, None)

    async def capabilities(self, model: str) -> list[str]:
        self._up()
        self._check(model)
        if any(h in model for h in EMBEDDING_HINTS):
            return ["embedding"]
        return ["completion", "tools"]

    async def pull(self, ref: str) -> AsyncIterator[PullProgress]:
        """Any ref downloads, except ones starting with ``missing``."""
        self._up()
        yield PullProgress("pulling manifest")
        if ref.rsplit("/", 1)[-1].startswith("missing"):
            raise EngineError(400, "pull model manifest: file does not exist")
        total = 1000
        yield PullProgress("pulling aaa", digest="sha256:aaa", completed=0, total=total)
        yield PullProgress("pulling aaa", digest="sha256:aaa", completed=total // 2, total=total)
        if self.pull_gate is not None:
            await self.pull_gate.wait()
        yield PullProgress("pulling aaa", digest="sha256:aaa", completed=total, total=total)
        yield PullProgress("verifying sha256 digest")
        self.installed.add(normalize_model_name(ref))
        yield PullProgress("success")

    async def create_from_file(
        self, name: str, path: Path, digest: str
    ) -> AsyncIterator[PullProgress]:
        """Any GGUF file installs (checks the magic only); ``self.created`` records them."""
        self._up()
        data = await asyncio.to_thread(path.read_bytes)
        size = len(data)
        yield PullProgress("copying", digest=digest, completed=0, total=size)
        if self.pull_gate is not None:
            await self.pull_gate.wait()
        yield PullProgress("copying", digest=digest, completed=size, total=size)
        if data[:4] != b"GGUF":
            raise EngineError(400, "invalid file magic")
        yield PullProgress("parsing GGUF")
        self.installed.add(normalize_model_name(name))
        self.created.append((name, digest))
        yield PullProgress("success")

    async def delete(self, model: str) -> None:
        self._up()
        name = normalize_model_name(model)
        if name not in self.installed:
            raise EngineError(404, f"model '{model}' not found", "model_not_found")
        self.installed.discard(name)
        self.loaded.pop(model, None)

    def _reply(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.replies and "messages" in body:
            return {"role": "assistant", "content": "", **self.replies.pop(0)}
        return {"role": "assistant", "content": self._reply_text(body)}

    @staticmethod
    def _reply_text(body: dict[str, Any]) -> str:
        if "messages" in body:
            users = [m for m in body["messages"] if m.get("role") == "user"]
            content = users[-1].get("content", "") if users else ""
            return f"echo: {content}"
        return f"echo: {body.get('prompt', '')}"

    async def request(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((path, body))
        model = self._check(body.get("model"))
        created = int(time.time())
        if path == "/v1/embeddings":
            inputs = body.get("input", [])
            inputs = [inputs] if isinstance(inputs, str) else inputs
            return {
                "object": "list",
                "model": model,
                "data": [
                    {"object": "embedding", "index": i, "embedding": [0.1, 0.2, 0.3]}
                    for i in range(len(inputs))
                ],
                "usage": {"prompt_tokens": len(inputs), "total_tokens": len(inputs)},
            }
        text = self._reply_text(body)
        usage = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
        if path == "/v1/completions":
            return {
                "id": "cmpl-fake",
                "object": "text_completion",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "text": text, "finish_reason": "stop"}],
                "usage": usage,
            }
        message = self._reply(body)
        return {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                    "message": message,
                }
            ],
            "usage": usage,
        }

    async def open_stream(self, path: str, body: dict[str, Any]) -> AsyncIterator[bytes]:
        self.requests.append((path, body))
        model = self._check(body.get("model"))
        message = self._reply(body)
        words = message["content"].split(" ") if message["content"] else []
        tool_calls = message.get("tool_calls") or []
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

        def event(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> bytes:
            chunk = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                **extra,
            }
            return f"data: {json.dumps(chunk)}\n\n".encode()

        async def chunks() -> AsyncIterator[bytes]:
            yield event({"role": "assistant", "content": ""})
            for i, word in enumerate(words):
                yield event({"content": word if i == 0 else " " + word})
            for i, call in enumerate(tool_calls):
                fn = call["function"]
                half = len(fn["arguments"]) // 2
                head = {"id": call.get("id"), "type": "function", "function": {"name": fn["name"]}}
                yield event({"tool_calls": [{"index": i, **head}]})
                yield event(
                    {
                        "tool_calls": [
                            {"index": i, "function": {"arguments": fn["arguments"][:half]}}
                        ]
                    }
                )
                yield event(
                    {
                        "tool_calls": [
                            {"index": i, "function": {"arguments": fn["arguments"][half:]}}
                        ]
                    }
                )
            yield event({}, "tool_calls" if tool_calls else "stop")
            if include_usage:
                usage = {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
                chunk = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model}
                yield f"data: {json.dumps({**chunk, 'choices': [], 'usage': usage})}\n\n".encode()
            yield b"data: [DONE]\n\n"

        return chunks()

    async def aclose(self) -> None:
        pass
