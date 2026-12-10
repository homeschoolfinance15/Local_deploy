"""Model catalog (operator-verified models) and the fit check against a box's hardware.

The seed catalog (``catalog.yaml`` next to this file) ships with both boxd and the Command
Center: the CC starts its own editable copy from it, and boxd uses it until it has fetched
the CC's published catalog. The same fit rules filter the New box wizard in the CC and label
cards on the box's Models page.
"""

import re
from enum import StrEnum
from functools import cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ByteSize, Field, field_validator, model_validator

from remote_deploy_shared.hardware import HardwareProfile

GB = 1024**3
MAX_ENTRIES = 300  # a catalog travels to boxes in one response (≤ 1 MiB)


class Category(StrEnum):
    chat = "chat"
    embed = "embed"


# The alias apps use for each category's default model (SPEC §8.2).
CATEGORY_ALIASES: dict[Category, str] = {Category.chat: "assistant", Category.embed: "embed"}

# Engine capability a model needs to serve a category (Ollama's /api/show "capabilities").
CATEGORY_CAPABILITY: dict[Category, str] = {
    Category.chat: "completion",
    Category.embed: "embedding",
}

# Ollama library names ("qwen2.5:7b", "library/x", "user/model:tag") and Hugging Face GGUF
# repos ("hf.co/user/repo:Q4_K_M"). Anything else (URLs, paths, spaces) is rejected.
_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
MODEL_REF_RE = re.compile(
    rf"^(?:(?:hf\.co|huggingface\.co)/{_NAME}/{_NAME}|(?:{_NAME}/)?{_NAME})(?::[A-Za-z0-9._-]+)?$"
)


def is_valid_model_ref(ref: str) -> bool:
    return bool(MODEL_REF_RE.match(ref)) and ".." not in ref and len(ref) <= 200


class CatalogEntry(BaseModel):
    """One verified model. ``ref`` is what the engine pulls (Ollama tag or ``hf.co/…``)."""

    ref: str = Field(max_length=200)
    name: str = Field(max_length=100)  # display name, e.g. "Qwen 2.5 7B"
    category: Category
    summary: str = Field(max_length=500)  # plain language: what it's good for
    # Byte counts; YAML may write them as "4.7GB" (decimal) or "4GiB".
    size_bytes: ByteSize = Field(gt=0)  # download / disk size
    min_memory_bytes: ByteSize = Field(gt=0)  # memory needed loaded (weights + default context)
    context_tokens: int = Field(default=0, ge=0)
    languages: list[str] = Field(default_factory=list, max_length=30)
    license: str = Field(default="", max_length=100)
    speed: int = Field(default=2, ge=1, le=3)  # 1 slow … 3 fast (relative, for cards)
    quality: int = Field(default=2, ge=1, le=3)  # 1 basic … 3 best

    @field_validator("ref")
    @classmethod
    def _valid_ref(cls, v: str) -> str:
        if not is_valid_model_ref(v):
            raise ValueError(f"not a valid model reference: {v!r}")
        return v


class Catalog(BaseModel):
    """The seed file shipped with boxd and the CC, or the CC's published catalog
    (``GET /device/catalog``)."""

    version: str = Field(max_length=64)
    entries: list[CatalogEntry] = Field(max_length=MAX_ENTRIES)
    # Per category, the preferred default models, best first. A box is offered the first
    # one that fits its hardware.
    defaults: dict[Category, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> "Catalog":
        seen: set[str] = set()
        for e in self.entries:
            key = normalize_ref(e.ref)
            if key in seen:
                raise ValueError(f"{e.ref} is in the catalog twice")
            seen.add(key)
        for category, refs in self.defaults.items():
            for ref in refs:
                entry = self.entry(ref)
                if entry is None or entry.category != category:
                    raise ValueError(f"default {ref} is not a {category} model in the catalog")
        return self

    def entry(self, ref: str) -> CatalogEntry | None:
        wanted = normalize_ref(ref)
        return next((e for e in self.entries if normalize_ref(e.ref) == wanted), None)

    def suggested_default(self, category: Category, hw: HardwareProfile) -> CatalogEntry | None:
        """The first preferred default that fits comfortably, else the first tight one."""
        candidates = [e for ref in self.defaults.get(category, []) if (e := self.entry(ref))]
        for wanted in (Fit.fits, Fit.tight):
            for entry in candidates:
                if fit(entry, hw).fit == wanted:
                    return entry
        return None


def normalize_ref(ref: str) -> str:
    """``qwen2.5`` → ``qwen2.5:latest`` (how Ollama names it), so refs compare equal."""
    return ref if ":" in ref.rsplit("/", 1)[-1] else f"{ref}:latest"


class Fit(StrEnum):
    fits = "fits"
    tight = "tight"  # loads, but leaves little room (slower, or crowds out other models)
    wont_fit = "wont_fit"


class FitResult(BaseModel):
    fit: Fit
    reason: str = ""


# Memory kept free for the OS, boxd and Open WebUI when models share system memory.
SYSTEM_RESERVE_BYTES = 3 * GB
TIGHT_RATIO = 0.75


def model_memory_budget(hw: HardwareProfile) -> int:
    """Memory models can use: VRAM on dedicated GPUs, else system memory minus a reserve."""
    if hw.dedicated_gpu_memory:
        return int(hw.vram_bytes * 0.95)
    return max(hw.model_memory_bytes - SYSTEM_RESERVE_BYTES, 0)


def fit(entry: CatalogEntry, hw: HardwareProfile, installed: bool = False) -> FitResult:
    """Does ``entry`` fit this box? Disk only matters if it still has to be downloaded."""
    if not installed and hw.disk_free_bytes and entry.size_bytes > hw.disk_free_bytes:
        return FitResult(fit=Fit.wont_fit, reason="Not enough free disk space.")
    budget = model_memory_budget(hw)
    where = "GPU memory" if hw.dedicated_gpu_memory else "memory"
    if entry.min_memory_bytes > budget:
        return FitResult(fit=Fit.wont_fit, reason=f"Needs more {where} than this box has.")
    if entry.min_memory_bytes > budget * TIGHT_RATIO:
        return FitResult(fit=Fit.tight, reason=f"Uses most of this box's {where}.")
    return FitResult(fit=Fit.fits)


SEED_CATALOG = Path(__file__).with_name("catalog.yaml")


def load_catalog(path: Path = SEED_CATALOG) -> Catalog:
    return Catalog.model_validate(yaml.safe_load(path.read_text()))


@cache
def seed_catalog() -> Catalog:
    return load_catalog()
