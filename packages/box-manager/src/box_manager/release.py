"""Where releases come from, and installing a component from one (SPEC §11).

A release is a ``manifest.json`` (``ReleaseManifest``) next to its artifacts: a local
directory (bench USB stick, dev, tests) or an HTTPS base URL. Artifact URLs may be relative
to the manifest. Every file is SHA-256-checked before it's unpacked.

Milestone 7 adds the ed25519 signature check on the manifest (``manifest.json.sig``, public
key built into box-manager); until then ``signature_checked`` is False and the install
records that.
"""

import hashlib
import json
import platform
import re
import shutil
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urljoin

import httpx

from box_manager import paths
from box_manager.system import System
from remote_deploy_shared.hardware import HardwareProfile
from remote_deploy_shared.release import ComponentArtifact, ReleaseManifest

# Components with one build per accelerator; the rest only vary by OS + CPU.
PER_ACCELERATOR = {"ollama"}
# Versions and artifact file names become path components under /opt: one plain name each.
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")


class ReleaseError(Exception):
    pass


def safe_name(value: str, what: str) -> str:
    if not SAFE_NAME.fullmatch(value) or ".." in value:
        raise ReleaseError(f"The release manifest has an invalid {what}: {value[:80]!r}")
    return value


def platform_keys(hw: HardwareProfile, component: str) -> list[str]:
    """Keys to try, best first (an accelerator build falls back to the CPU one)."""
    base = f"{hw.os}-{hw.arch}"
    if component not in PER_ACCELERATOR:
        return [base]
    keys = [f"{base}-{hw.accelerator}"]
    return keys if hw.accelerator == "cpu" else [*keys, f"{base}-cpu"]


def this_platform() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system(), "linux")
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), "amd64"
    )
    return f"{os_name}-{arch}"


class ReleaseSource:
    def __init__(self, location: str, *, transport: httpx.BaseTransport | None = None):
        self.location = location
        self.is_url = location.startswith(("http://", "https://"))
        self._http = httpx.Client(transport=transport, timeout=60, follow_redirects=True)
        self._manifest: ReleaseManifest | None = None
        self.signature_checked = False  # milestone 7

    def close(self) -> None:
        self._http.close()

    @property
    def manifest_url(self) -> str:
        if self.is_url:
            return (
                self.location
                if self.location.endswith(".json")
                else urljoin(self.location.rstrip("/") + "/", "manifest.json")
            )
        p = Path(self.location)
        return str(p if p.suffix == ".json" else p / "manifest.json")

    def manifest(self) -> ReleaseManifest:
        if self._manifest is None:
            raw = self._read(self.manifest_url)
            try:
                self._manifest = ReleaseManifest.model_validate(json.loads(raw))
            except ValueError as e:
                raise ReleaseError(f"Release manifest is not valid: {e}") from e
        return self._manifest

    def artifact(self, component: str, hw: HardwareProfile) -> ComponentArtifact | None:
        m = self.manifest()
        for key in platform_keys(hw, component):
            if a := m.artifact(component, key):
                return a
        return None

    def download(self, art: ComponentArtifact, dest_dir: Path) -> Path:
        """Fetch (or copy) one artifact into ``dest_dir`` and check its SHA-256."""
        url = self._resolve(art.url)
        name = safe_name(url.rstrip("/").rsplit("/", 1)[-1], "file name")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        if dest.exists() and _sha256(dest) == art.sha256:
            return dest  # resumed install: already downloaded
        tmp = dest.with_name(f".{name}.part")
        if self.is_url:
            with self._http.stream("GET", url) as r:
                if r.status_code != 200:
                    raise ReleaseError(f"Download failed ({r.status_code}): {url}")
                with tmp.open("wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
        else:
            try:
                shutil.copyfile(url, tmp)
            except OSError as e:
                raise ReleaseError(f"Can't read {url}: {e.strerror}") from e
        got = _sha256(tmp)
        if got != art.sha256:
            tmp.unlink(missing_ok=True)
            raise ReleaseError(f"Checksum mismatch for {name} (got {got[:12]}…)")
        tmp.replace(dest)
        return dest

    def _resolve(self, url: str) -> str:
        if url.startswith(("http://", "https://", "/")):
            return url
        if self.is_url:
            return urljoin(self.manifest_url, url)
        return str(Path(self.manifest_url).parent / url)

    def _read(self, url: str) -> bytes:
        if self.is_url:
            try:
                r = self._http.get(url)
            except httpx.HTTPError as e:
                raise ReleaseError(f"Can't reach the release server: {e}") from e
            if r.status_code != 200:
                raise ReleaseError(f"Release manifest: HTTP {r.status_code} from {url}")
            return r.content
        try:
            return Path(url).read_bytes()
        except OSError as e:
            raise ReleaseError(f"Can't read the release manifest {url}: {e.strerror}") from e


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def install_component(system: System, component: str, archive: Path, version: str) -> bool:
    """Unpack into ``<component>/versions/<version>/`` and point ``current`` at it.
    Returns False if that version was already current."""
    safe_name(version, f"{component} version")
    versions = paths.versions_dir(component)
    target = versions / version
    link = paths.current(component)
    rel = f"versions/{version}"  # relative: works under any root
    if system.path(target).is_dir() and _link_target(system, link) == rel:
        return False
    if not system.path(target).is_dir():
        system.mkdir(versions)
        with tempfile.TemporaryDirectory(dir=system.path(versions), prefix=".unpack-") as tmp:
            out = Path(tmp) / "x"
            out.mkdir()
            with tarfile.open(archive) as tar:
                tar.extractall(out, filter="data")
            entries = list(out.iterdir())
            # Bundles have one top-level folder (boxd-0.1.0-linux-arm64/); Ollama's official
            # tarball has bin/ + lib/ at the top. Strip a single wrapper folder.
            src = entries[0] if len(entries) == 1 and entries[0].is_dir() else out
            src.rename(system.path(target))
        system.path(target).chmod(0o755)
    system.symlink(link, rel)
    return True


def _link_target(system: System, link) -> str | None:
    p = system.path(link)
    return str(p.readlink()) if p.is_symlink() else None


def installed_version(system: System, component: str) -> str | None:
    target = _link_target(system, paths.current(component))
    return target.rstrip("/").rsplit("/", 1)[-1] if target else None
