"""Release manifest (SPEC §11.2): what one release contains, per component and platform.

CI writes ``manifest.json`` and signs it (``manifest.json.sig``, :mod:`signing`); boxes and
the Command Center only act on a manifest whose signature checks out.
"""

import re
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 1 << 20
MAX_NOTES = 20_000

# Release versions: semantic versions, optionally with a pre-release part (1.6.0,
# 1.7.0-rc.1). Also a path component on the box, so nothing else is allowed.
RELEASE_RE = re.compile(
    r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(-[0-9A-Za-z.]{1,32})?"
)
ReleaseVersion = Annotated[str, StringConstraints(max_length=48)]


def is_release_version(value: str) -> bool:
    return RELEASE_RE.fullmatch(value) is not None


def release_key(value: str) -> tuple:
    """Sort key: 1.10.0 > 1.9.0, and 1.7.0 > 1.7.0-rc.2 > 1.7.0-rc.1 (numeric parts compare
    as numbers, as in semver). Raises ValueError for anything else."""
    m = RELEASE_RE.fullmatch(value)
    if not m:
        raise ValueError(f"not a release version: {value[:60]!r}")
    core = (int(m[1]), int(m[2]), int(m[3]))
    if not m[4]:
        return (*core, 1, ())
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in m[4][1:].split("."))
    return (*core, 0, parts)


def newer(a: str, b: str | None) -> bool:
    """``a`` is a later release than ``b`` (anything beats no version / a bad one)."""
    if b is None:
        return True
    try:
        kb = release_key(b)
    except ValueError:
        return True
    return release_key(a) > kb


class ComponentArtifact(BaseModel):
    version: str = Field(max_length=128)
    url: str = Field(max_length=2048)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int | None = Field(default=None, ge=0)  # bytes; lets the box check free disk first


class ReleaseManifest(BaseModel):
    """Signed by CI; verified by box-manager before anything is installed (SPEC §11.2).

    ``components`` maps component name ("box-manager", "boxd", "open-webui", "ollama",
    "tailscale") to a platform-key map. Bundles use ``{os}-{arch}``; ollama uses
    ``{os}-{arch}-{accel}``.
    """

    release: ReleaseVersion
    components: dict[str, dict[str, ComponentArtifact]]
    catalog: str = Field(max_length=64)
    min_protocol: int = 1
    notes: str = Field(default="", max_length=MAX_NOTES)

    @field_validator("release")
    @classmethod
    def _release(cls, v: str) -> str:
        if not is_release_version(v):
            raise ValueError("release must be a version like 1.6.0 or 1.7.0-rc.1")
        return v

    def artifact(self, component: str, platform_key: str) -> ComponentArtifact | None:
        return self.components.get(component, {}).get(platform_key)
