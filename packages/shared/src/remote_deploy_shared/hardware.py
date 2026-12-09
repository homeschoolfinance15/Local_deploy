from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, Field


def clipped(limit: int) -> Any:
    """A ``str`` type that truncates to ``limit`` characters instead of failing validation.
    For free text a box reports (CPU model, error messages…): the sender never breaks on an
    odd value, and the receiver never stores an unbounded one."""
    return Annotated[str, BeforeValidator(lambda v: v[:limit] if isinstance(v, str) else v)]


MAX_GPUS = 64


class OSName(StrEnum):
    linux = "linux"
    darwin = "darwin"


class Arch(StrEnum):
    amd64 = "amd64"
    arm64 = "arm64"


class Accelerator(StrEnum):
    cuda = "cuda"
    rocm = "rocm"
    metal = "metal"
    cpu = "cpu"


class HardwareProfile(BaseModel):
    """What a box is made of. Detected at install, reported at enroll, used for model fit."""

    os: OSName
    os_version: clipped(100) = ""
    arch: Arch
    accelerator: Accelerator
    cpu_model: clipped(200) = ""
    cpu_cores: int = 0
    ram_bytes: int = 0
    gpu_names: list[clipped(200)] = Field(default_factory=list, max_length=MAX_GPUS)
    # Dedicated VRAM summed over GPUs; 0 on unified-memory machines (Apple Silicon, DGX Spark).
    vram_bytes: int = 0
    unified_memory: bool = False
    disk_total_bytes: int = 0
    disk_free_bytes: int = 0

    @property
    def platform_key(self) -> str:
        """Key for boxd / box-manager bundles, e.g. ``linux-arm64``."""
        return f"{self.os}-{self.arch}"

    @property
    def engine_platform_key(self) -> str:
        """Key for accelerator-specific bundles (Ollama), e.g. ``linux-amd64-cuda``."""
        return f"{self.os}-{self.arch}-{self.accelerator}"

    @property
    def dedicated_gpu_memory(self) -> bool:
        """Models load into a GPU's own VRAM (not memory shared with the system)."""
        return (
            not self.unified_memory and self.accelerator != Accelerator.cpu and self.vram_bytes > 0
        )

    @property
    def model_memory_bytes(self) -> int:
        """Memory a model can be loaded into: unified memory, else VRAM, else RAM (CPU)."""
        return self.vram_bytes if self.dedicated_gpu_memory else self.ram_bytes
