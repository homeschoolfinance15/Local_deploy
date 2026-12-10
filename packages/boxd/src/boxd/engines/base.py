"""Engine interface (ARCHITECTURE §3.1). Ollama in v1; Whisper / vLLM slot in later."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass
class InstalledModel:
    name: str
    size_bytes: int


@dataclass
class RunningModel:
    name: str
    size_bytes: int
    vram_bytes: int


@dataclass
class PullProgress:
    """One progress event of a model download. Layers download one after another; each has
    its own ``digest`` and byte counts. Events without a digest are phase changes."""

    status: str
    digest: str | None = None
    completed: int = 0
    total: int = 0


class EngineError(Exception):
    """The engine refused or failed a request. ``status`` is the HTTP status to return."""

    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


class Engine(Protocol):
    name: str

    async def version(self) -> str: ...

    async def list_installed(self) -> list[InstalledModel]: ...

    async def running(self) -> list[RunningModel]: ...

    async def load(self, model: str, pin: bool) -> None:
        """Load into memory. ``pin`` keeps it loaded until unloaded."""

    async def unload(self, model: str) -> None: ...

    def pull(self, ref: str) -> AsyncIterator[PullProgress]:
        """Download a model (``qwen2.5:7b``, ``hf.co/user/repo:Q4_K_M``). Raises EngineError
        while iterating if the download fails. Re-pulling resumes a partial download."""

    def create_from_file(self, name: str, path: Path, digest: str) -> AsyncIterator[PullProgress]:
        """Install a local GGUF file as model ``name`` (``digest`` = ``sha256:<hex>`` of the
        file). Progress as with ``pull`` (copying the file, then the engine's own steps);
        raises EngineError while iterating if it fails. The caller deletes the file."""

    async def delete(self, model: str) -> None: ...

    async def capabilities(self, model: str) -> list[str]:
        """What an installed model can do, e.g. ``["completion", "tools"]`` or ``["embedding"]``."""

    async def request(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """Forward a non-streaming OpenAI-compatible request (``path`` like ``/v1/embeddings``)."""

    async def open_stream(self, path: str, body: dict[str, Any]) -> AsyncIterator[bytes]:
        """Start a streaming request. Raises EngineError *before* returning if the engine
        rejects it, so the gateway can still send a proper error status. The returned
        iterator yields raw SSE bytes and must be fully consumed or closed (``aclose``).
        """

    async def aclose(self) -> None: ...


def normalize_model_name(name: str) -> str:
    """Ollama treats ``llama3.1`` and ``llama3.1:latest`` as the same model."""
    return name if ":" in name else f"{name}:latest"
