"""``System`` never follows a symlink when it sets modes and owners (files in ``data/``
are written by root into a directory the ``box`` user can write to)."""

import errno
import getpass
import http.server
import os
import socketserver
import stat
import tempfile
import threading
from pathlib import Path

import pytest
from bm_testing import FakeRunner

from box_manager import health, paths
from box_manager.system import System

ME = getpass.getuser()


@pytest.fixture
def sysroot(tmp_path):
    runner = FakeRunner()
    root = tmp_path / "root"
    root.mkdir()
    return System(root, runner), runner, tmp_path


def test_write_replaces_a_symlink_instead_of_following_it(sysroot):
    system, runner, tmp = sysroot
    victim = tmp / "shadow"
    victim.write_text("root:secret\n")
    victim.chmod(0o640)
    target = system.path(paths.DEVICE_IDENTITY)
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)
    assert system.write(paths.DEVICE_IDENTITY, "{}", 0o600, owner="box")
    assert not target.is_symlink() and target.read_text() == "{}"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert victim.read_text() == "root:secret\n" and stat.S_IMODE(victim.stat().st_mode) == 0o640
    assert runner.ran("chown", "box", str(paths.DEVICE_IDENTITY))


def test_unchanged_fast_path_does_not_trust_a_symlink(sysroot):
    """Same content and mode through a symlink: still replaced, never chowned through."""
    system, _, tmp = sysroot
    victim = tmp / "victim"
    victim.write_text("same")
    victim.chmod(0o640)
    target = system.path(paths.BOXD_SETTINGS)
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)
    assert system.write(paths.BOXD_SETTINGS, "same", 0o640, owner="box") is True
    assert not target.is_symlink()
    assert system.write(paths.BOXD_SETTINGS, "same", 0o640, owner="box") is False


def test_unchanged_fast_path_does_not_trust_a_hard_link(sysroot):
    system, _, tmp = sysroot
    target = system.path(paths.BOXD_SETTINGS)
    target.parent.mkdir(parents=True)
    target.write_text("same")
    target.chmod(0o640)
    os.link(target, tmp / "other-name")
    assert system.write(paths.BOXD_SETTINGS, "same", 0o640, owner="box") is True
    assert target.stat().st_nlink == 1


def test_real_mode_sets_owner_on_the_fd_not_the_path(sysroot, monkeypatch):
    """On a box (``is_real``) ownership goes through fchown before the rename; a by-path
    chown must never follow a symlink."""
    system, _, tmp = sysroot
    system.is_real = True
    fchowned: list[int] = []
    real_fchown = os.fchown

    def fchown(fd, uid, gid):
        fchowned.append(fd)
        real_fchown(fd, uid, gid)

    def chown(path, uid, gid, *, follow_symlinks=True):
        assert not follow_symlinks, f"chown followed a symlink at {path}"

    monkeypatch.setattr(os, "fchown", fchown)
    monkeypatch.setattr(os, "chown", chown)
    victim = tmp / "victim"
    victim.write_text("x")
    target = system.path(paths.DEVICE_IDENTITY)
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)
    system.write(paths.DEVICE_IDENTITY, "{}", 0o600, owner=ME)
    assert len(fchowned) == 1 and not target.is_symlink()
    system.write(paths.DEVICE_IDENTITY, "{}", 0o600, owner=ME)  # unchanged: lchown by path
    system.mkdir(paths.DATA, 0o750, owner=ME)
    assert len(fchowned) == 2


def test_in_place_fallback_never_writes_through_a_symlink(sysroot, monkeypatch):
    """EBUSY (bind-mounted /etc/hosts in a container): rewrite in place, O_NOFOLLOW."""
    system, _, tmp = sysroot

    def busy(src, dst):
        raise OSError(errno.EBUSY, "Device or resource busy")

    target = system.path("/etc/hosts")
    target.parent.mkdir(parents=True)
    target.write_text("old\n")
    monkeypatch.setattr(os, "replace", busy)
    assert system.write("/etc/hosts", "new\n", 0o644)
    assert target.read_text() == "new\n"
    assert [p.name for p in target.parent.iterdir()] == ["hosts"]  # temp file cleaned up

    victim = tmp / "victim"
    victim.write_text("keep\n")
    target.unlink()
    target.symlink_to(victim)
    with pytest.raises(OSError):
        system.write("/etc/hosts", "new\n", 0o644)
    assert victim.read_text() == "keep\n"


def test_mkdir_refuses_a_symlink(sysroot):
    system, runner, tmp = sysroot
    elsewhere = tmp / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    data = system.path(paths.DATA)
    data.parent.mkdir(parents=True)
    data.symlink_to(elsewhere)
    with pytest.raises(OSError):
        system.mkdir(paths.DATA, 0o755, owner="box")
    assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o700
    assert not runner.ran("chown")
    data.unlink()
    system.mkdir(paths.DATA, 0o750, owner="box")
    assert stat.S_IMODE(data.stat().st_mode) == 0o750 and runner.ran("chown", "box")


# ── Open WebUI health over its unix socket ───────────────────────────────────


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"status":true}' if self.path == "/health" else b"{}"
        self.send_response(200 if self.path == "/health" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _UnixHTTP(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        sock, _ = super().get_request()
        return sock, ("local", 0)  # BaseHTTPRequestHandler wants a (host, port)


@pytest.fixture
def short_root():
    """Unix socket paths are limited to ~107 bytes: a short root under /tmp."""
    with tempfile.TemporaryDirectory(prefix="bm-", dir="/tmp") as d:
        yield Path(d)


@pytest.fixture
def open_webui(short_root):
    system = System(short_root, FakeRunner())
    sock = system.path(paths.OPEN_WEBUI_SOCKET)
    sock.parent.mkdir(parents=True)
    server = _UnixHTTP(str(sock), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield system, sock
    server.shutdown()
    server.server_close()


def test_health_checks_open_webui_on_its_socket(open_webui):
    _, sock = open_webui
    ok = health.check_open_webui(sock)
    assert ok.ok and "status" in ok.detail
    down = health.check_open_webui(sock.with_name("nope.sock"))
    assert not down.ok and "not reachable" in down.detail


async def test_install_self_test_uses_the_socket(open_webui):
    import json

    from box_manager.install.runner import Env, Installer
    from box_manager.install.state import InstallState
    from remote_deploy_shared.hardware import HardwareProfile

    system, _ = open_webui
    system.runner.on("runuser", out=json.dumps({"ok": True, "latency_ms": 3}) + "\n")

    async def no_sleep(_s):
        return None

    env = Env(detect=lambda: HardwareProfile(os="linux", arch="arm64", accelerator="cpu"),
              sleep=no_sleep)  # fmt: skip
    assert env.open_webui_transport is None  # the real unix-socket transport
    installer = Installer(system, InstallState(mode="local"), env)
    outcome = await installer.step_self_test()
    assert outcome.status == "ok" and "Open WebUI healthy" in outcome.message


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses any directory")
def test_boxctl_health_without_access_to_the_socket(open_webui):
    """support-ro can't enter the box-owned 0700 directory: report the unit's state."""
    from box_manager import boxctl

    system, sock = open_webui
    sock.parent.chmod(0)
    try:
        checks = {c["name"]: c for c in boxctl._health(system)["checks"]}
    finally:
        sock.parent.chmod(0o700)
    assert checks["open-webui"]["ok"] and "HTTP check needs root" in checks["open-webui"]["detail"]
