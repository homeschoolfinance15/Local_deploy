"""Test helpers for box-manager (on pytest's pythonpath): a recording command runner that
behaves like a fresh Ubuntu machine, release builders and a fake local HTTP side."""

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx
import zstandard

from box_manager.system import Result
from remote_deploy_shared import signing

GiB = 1024**3
# Release key for tests (conftest.py trusts it): every test release is signed with it.
TEST_KEY, TEST_PUBKEY = signing.generate()


class FakeRunner:
    """Records every command. Defaults behave like a working Ubuntu box: users exist once
    ``useradd`` ran, packages are installed, services are active. ``on()`` overrides."""

    def __init__(self):
        self.calls: list[tuple[list[str], str | None]] = []
        self.users: set[str] = set()
        self.groups: set[str] = {"sudo", "video", "systemd-journal", "adm"}
        self.rules: list[tuple[tuple[str, ...], Callable[[list[str], str | None], Result]]] = []

    def on(self, *prefix: str, rc: int = 0, out: str = "", err: str = "", fn=None) -> None:
        handler = fn or (lambda cmd, inp: Result(rc, out, err))
        self.rules.insert(0, (prefix, handler))

    def __call__(self, cmd: Sequence[str], input: str | None, timeout: float) -> Result:
        cmd = list(cmd)
        self.calls.append((cmd, input))
        for prefix, handler in self.rules:
            if tuple(cmd[: len(prefix)]) == prefix:
                return handler(cmd, input)
        return self._default(cmd)

    def _default(self, cmd: list[str]) -> Result:
        match cmd:
            case ["id", "-u", name]:
                return Result(
                    0 if name in self.users else 1, "1000\n" if name in self.users else ""
                )
            case ["useradd", *_, name]:
                self.users.add(name)
                return Result(0, "")
            case ["getent", "group", group]:
                return Result(0 if group in self.groups else 2, "")
            case ["dpkg-query", "-W", "-f=${Status}", _]:
                return Result(0, "install ok installed")
            case ["systemctl", "is-active", _]:
                return Result(0, "active\n")
            case ["lspci", *_]:
                return Result(0, "00:02.0 VGA compatible controller [0300]: Intel UHD\n")
        return Result(0, "")

    # assertions
    def commands(self) -> list[str]:
        return [" ".join(c) for c, _ in self.calls]

    def ran(self, *prefix: str) -> bool:
        return any(tuple(c[: len(prefix)]) == prefix for c, _ in self.calls)

    def input_of(self, *prefix: str) -> str | None:
        for c, inp in self.calls:
            if tuple(c[: len(prefix)]) == prefix:
                return inp
        return None


def tarball(path: Path, files: dict[str, str | bytes], top: str | None = None) -> Path:
    """A .tar.gz (or .tar.zst, by the name) with ``files`` (name → content), optionally
    under one top folder."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(f"{top}/{name}" if top else name)
            info.size = len(data)
            info.mode = 0o755 if "/bin/" in f"/{name}" or name.startswith("bin/") else 0o644
            tar.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    if path.name.endswith(".zst"):
        path.write_bytes(zstandard.ZstdCompressor().compress(raw))
    else:
        path.write_bytes(gzip.compress(raw))
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_release(
    dest: Path,
    release: str = "0.1.0",
    *,
    platform: str = "linux-arm64",
    tailscale: bool = True,
    versions: dict[str, str] | None = None,
    notes: str = "",
) -> Path:
    """A local release directory (manifest.json + artifacts) like build/release.py makes.
    ``versions`` overrides component versions (default 0.1.0 / 0.14.0 / 0.13.0 / 1.90.0)."""
    dest.mkdir(parents=True, exist_ok=True)
    v = {"box-manager": "0.1.0", "boxd": "0.1.0", "open-webui": "0.14.0", "ollama": "0.13.0",
         "tailscale": "1.90.0", **(versions or {})}  # fmt: skip
    arts = {
        "box-manager": (v["box-manager"], {"bin/box-manager": "#!/bin/sh\n",
                        "bin/boxctl": "#!/bin/sh\n", "BUNDLE.json": "{}"},
                        f"box-manager-{v['box-manager']}-{platform}"),
        "boxd": (v["boxd"], {"bin/boxd": f"#!/bin/sh\n# boxd {v['boxd']}\n", "BUNDLE.json": "{}"},
                 f"boxd-{v['boxd']}-{platform}"),
        "open-webui": (v["open-webui"], {"bin/open-webui": "#!/bin/sh\n"},
                       f"open-webui-{v['open-webui']}-{platform}"),
        "ollama": (v["ollama"], {"bin/ollama": "#!/bin/sh\n", "lib/ollama/x.so": "x"}, None),
    }  # fmt: skip
    if tailscale:
        ts = {"tailscale": "#!/bin/sh\n", "tailscaled": "#!/bin/sh\n"}
        arts["tailscale"] = (v["tailscale"], ts, f"tailscale_{v['tailscale']}_arm64")
    components = {}
    for name, (version, files, top) in arts.items():
        ext = "tar.zst" if name == "ollama" else "tar.gz"  # as upstream ships them
        f = tarball(dest / f"{name}-{version}-{platform}.{ext}", files, top)
        key = f"{platform}-cpu" if name == "ollama" else platform
        components[name] = {key: {"version": version, "url": f.name, "sha256": sha256(f)}}
    manifest = {"release": release, "components": components, "catalog": "seed-1",
                "notes": notes}  # fmt: skip
    write_manifest(dest, manifest)
    return dest


def write_manifest(dest: Path, manifest: dict, key: str | None = None) -> None:
    """manifest.json + its signature (the test key unless ``key`` is given)."""
    body = json.dumps(manifest, indent=2).encode()
    (dest / "manifest.json").write_bytes(body)
    (dest / "manifest.json.sig").write_text(signing.sign(body, key or TEST_KEY))


class LocalSide:
    """The box's own HTTP services as the installer sees them: Ollama, boxd, Open WebUI."""

    def __init__(self):
        self.pulled: list[str] = []
        self.fail_pull: set[str] = set()
        self.open_webui_ok = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.13.0"})
        if path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if path == "/health":
            return httpx.Response(200 if self.open_webui_ok else 503, json={"status": True})
        if path == "/api/pull":
            model = json.loads(request.content)["model"]
            if model in self.fail_pull:
                return httpx.Response(
                    200,
                    text=json.dumps({"error": "pull model manifest: file does not exist"}) + "\n",
                )
            self.pulled.append(model)
            lines = [{"status": "pulling", "total": 100, "completed": c} for c in (10, 50, 100)]
            lines.append({"status": "success"})
            return httpx.Response(200, text="".join(json.dumps(x) + "\n" for x in lines))
        return httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
