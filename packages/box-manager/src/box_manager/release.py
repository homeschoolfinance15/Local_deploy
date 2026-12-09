"""Where releases come from, and installing a component from one (SPEC §11).

A release is a ``manifest.json`` (``ReleaseManifest``) next to its artifacts: a local
directory (bench USB stick, dev, tests) or an HTTPS base URL. Artifact URLs may be relative
to the manifest. Nothing is trusted until the manifest's ed25519 signature
(``manifest.json.sig``) checks out against a trusted release key (``trusted_keys``); every
file is then SHA-256-checked against the manifest before it's unpacked.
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
import zstandard

from box_manager import paths
from box_manager.system import System
from remote_deploy_shared import signing
from remote_deploy_shared.hardware import HardwareProfile
from remote_deploy_shared.release import MAX_MANIFEST_BYTES, ComponentArtifact, ReleaseManifest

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


def trusted_keys(system: System) -> list[str]:
    """Built-in release keys + any given at install with ``--release-pubkey`` (root-owned
    file; dev and the test container)."""
    extra = (system.read(paths.RELEASE_KEYS) or "").split()
    return [*signing.RELEASE_PUBLIC_KEYS, *extra]


def this_platform() -> str:
    os_name = {"Linux": "linux", "Darwin": "darwin"}.get(platform.system(), "linux")
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
        platform.machine().lower(), "amd64"
    )
    return f"{os_name}-{arch}"


class ReleaseSource:
    def __init__(
        self,
        location: str,
        *,
        keys: list[str],
        signature_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.location = location
        self.is_url = location.startswith(("http://", "https://"))
        self.keys = keys
        self._signature_url = signature_url
        self._http = httpx.Client(transport=transport, timeout=60, follow_redirects=True)
        self._manifest: ReleaseManifest | None = None
        self.signature_key: str | None = None  # id of the key that signed the manifest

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

    @property
    def signature_url(self) -> str:
        return self._signature_url or self.manifest_url + signing.SIGNATURE_SUFFIX

    def manifest(self) -> ReleaseManifest:
        """The manifest, once its signature checks out (before it is even parsed)."""
        if self._manifest is None:
            raw = self._read(self.manifest_url, MAX_MANIFEST_BYTES)
            sig = self._read(self.signature_url, signing.MAX_SIGNATURE_FILE)
            try:
                key = signing.verify(raw, sig, self.keys)
            except signing.SignatureError as e:
                raise ReleaseError(f"Release signature check failed: {e}") from e
            try:
                self._manifest = ReleaseManifest.model_validate(json.loads(raw))
            except ValueError as e:
                raise ReleaseError(f"Release manifest is not valid: {e}") from e
            self.signature_key = key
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
                        if art.size is not None and f.tell() > art.size:
                            break  # longer than the manifest says: the checksum fails below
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

    def _read(self, url: str, limit: int) -> bytes:
        what = "signature" if url.endswith(signing.SIGNATURE_SUFFIX) else "manifest"
        if self.is_url:
            try:
                with self._http.stream("GET", url) as r:
                    if r.status_code != 200:
                        raise ReleaseError(f"Release {what}: HTTP {r.status_code} from {url}")
                    data = b""
                    for chunk in r.iter_bytes():
                        data += chunk
                        if len(data) > limit:
                            raise ReleaseError(f"Release {what} is too large: {url}")
                    return data
            except httpx.HTTPError as e:
                raise ReleaseError(f"Can't reach the release server: {e}") from e
        try:
            with open(url, "rb") as f:
                data = f.read(limit + 1)
        except OSError as e:
            raise ReleaseError(f"Can't read the release {what} {url}: {e.strerror}") from e
        if len(data) > limit:
            raise ReleaseError(f"Release {what} is too large: {url}")
        return data


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def install_component(system: System, component: str, archive: Path, version: str) -> bool:
    """Unpack into ``<component>/versions/<version>/`` and point ``current`` at it.
    Returns False if that version was already current."""
    if installed_version(system, component) == version and unpacked(system, component, version):
        return False
    unpack_component(system, component, archive, version)
    switch(system, component, version)
    return True


def unpacked(system: System, component: str, version: str) -> bool:
    return system.path(paths.versions_dir(component) / safe_name(version, "version")).is_dir()


def unpack_component(system: System, component: str, archive: Path, version: str) -> None:
    """Unpack into ``<component>/versions/<version>/`` (if not there yet); ``current`` is
    left alone, so the running version is untouched until ``switch``."""
    safe_name(version, f"{component} version")
    versions = paths.versions_dir(component)
    target = versions / version
    if not system.path(target).is_dir():
        system.mkdir(versions)
        with tempfile.TemporaryDirectory(dir=system.path(versions), prefix=".unpack-") as tmp:
            out = Path(tmp) / "x"
            out.mkdir()
            _extract(archive, out)
            entries = list(out.iterdir())
            # Bundles have one top-level folder (boxd-0.1.0-linux-arm64/); Ollama's official
            # tarball has bin/ + lib/ at the top. Strip a single wrapper folder.
            src = entries[0] if len(entries) == 1 and entries[0].is_dir() else out
            src.rename(system.path(target))
        system.path(target).chmod(0o755)


ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _extract(archive: Path, out: Path) -> None:
    """Unpack a .tar.gz / .tgz, or a .tar.zst (Ollama's official builds since 0.13; the
    bundled Python 3.12's tarfile can't read zstd, so it's streamed through zstandard)."""
    with archive.open("rb") as f:
        zstd = f.read(4) == ZSTD_MAGIC
        f.seek(0)
        if not zstd:
            with tarfile.open(fileobj=f) as tar:
                tar.extractall(out, filter="data")
            return
        with (
            zstandard.ZstdDecompressor().stream_reader(f) as stream,
            tarfile.open(fileobj=stream, mode="r|") as tar,
        ):
            tar.extractall(out, filter="data")


def switch(system: System, component: str, version: str) -> None:
    """Point ``<component>/current`` at an unpacked version (atomic)."""
    safe_name(version, f"{component} version")
    system.symlink(paths.current(component), f"versions/{version}")  # relative: any root


def prune(system: System, component: str, keep: set[str]) -> list[str]:
    """Remove unpacked versions not in ``keep`` (the current one is always kept)."""
    keep = {*keep, installed_version(system, component) or ""}
    versions = system.path(paths.versions_dir(component))
    removed = []
    if versions.is_dir():
        for d in versions.iterdir():
            if (
                d.is_dir()
                and not d.is_symlink()
                and not d.name.startswith(".")
                and d.name not in keep
            ):
                shutil.rmtree(d)
                removed.append(d.name)
    return removed


def _link_target(system: System, link) -> str | None:
    p = system.path(link)
    return str(p.readlink()) if p.is_symlink() else None


def installed_version(system: System, component: str) -> str | None:
    target = _link_target(system, paths.current(component))
    return target.rstrip("/").rsplit("/", 1)[-1] if target else None
