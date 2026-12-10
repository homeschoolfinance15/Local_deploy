import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from bm_testing import FakeRunner

from box_manager import boxctl, paths
from box_manager.daemon import CHECKIN_INTERVAL, REVOKED_INTERVAL, Manager
from box_manager.install.state import InstallState, StateStore, StepRecord
from box_manager.manager_state import ManagerStateStore
from box_manager.system import System
from remote_deploy_shared.device import BoxConfig, InstallResult, TailscaleJoin

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD op"
TS_STATUS = ("--socket=/run/tailscale/tailscaled.sock", "status")


def installed_state() -> InstallState:
    return InstallState(
        mode="claim", cc_url="https://cc.test", release="/r", device_id="dev-1",
        device_token="dt_secret", release_version="0.1.0", result=InstallResult.ready_with_warnings,
        config=BoxConfig(config_version=1, box_name="acme-dental", client_name="Acme",
                         machine_type="custom_pc", admin_email="it@acme.test"),
        steps={"tailscale": StepRecord(status="skipped", message="no key"),
               "ssh": StepRecord(status="ok", message="accounts")},
        tailscale_error="no Tailscale credentials in the CC",
    )  # fmt: skip


@pytest.fixture
def mgr(tmp_path):
    runner = FakeRunner()
    runner.users |= {"box", "admin", "support", "support-ro"}
    system = System(tmp_path / "r", runner)
    system.path("/").mkdir(parents=True)
    StateStore(system).save(installed_state())
    return Manager(system), system, runner


async def call(sock: str, method: str, params: dict | None = None) -> dict:
    reader, writer = await asyncio.open_unix_connection(sock)
    req = {"jsonrpc": "2.0", "id": 7, "method": method}
    if params is not None:
        req["params"] = params
    writer.write(json.dumps(req).encode() + b"\n")
    await writer.drain()
    resp = json.loads(await reader.readline())
    writer.close()
    await writer.wait_closed()
    return resp


async def test_socket_actions(mgr):
    manager, system, runner = mgr
    server = await manager.start_socket()
    sock = str(system.path(paths.SOCKET))
    try:
        st = (await call(sock, "status"))["result"]
        assert st["install_result"] == "ready_with_warnings"
        assert st["tunnel"] == "not_set_up" and st["support_access"] == "revoked"
        assert st["components"]["tailscale"] == {
            "state": "not_set_up",
            "detail": "no Tailscale credentials in the CC",
        }
        assert st["services"]["boxd"] == "active"
        assert st["ssh_command"] == "ssh admin@acme-dental.local"
        assert runner.ran("chown", "box", str(paths.SOCKET))  # boxd's user owns the socket

        r = await call(sock, "run_command", {"cmd": "id"})
        assert r["error"]["code"] == -32601  # not on the allow-list
        r = await call(sock, "set_ssh_password", {"password": "short"})
        assert r["error"]["code"] == -32602
        r = await call(sock, "support_access", {"action": "grant"})
        assert "No operator key" in r["error"]["message"]

        m = ManagerStateStore(system).load()
        m.support_keys = [KEY]
        ManagerStateStore(system).save(m)
        r = await call(sock, "support_access", {"action": "grant"})
        assert r["result"]["ok"] and system.read(paths.SSH_KEYS_DIR / "support.keys") == KEY + "\n"
        assert (await call(sock, "status"))["result"]["support_access"] == "granted"
        await call(sock, "support_access", {"action": "revoke"})
        assert system.read(paths.SSH_KEYS_DIR / "support.keys") == ""

        r = await call(sock, "set_ssh_password", {"password": "client-pass-123"})
        assert r["result"]["ok"] and runner.input_of("chpasswd") == "admin:client-pass-123\n"
        r = await call(sock, "restart", {"service": "open-webui"})
        assert r["result"]["ok"] and runner.ran("systemctl", "restart", "open-webui.service")
        r = await call(sock, "restart", {"service": "sshd"})
        assert r["error"]["code"] == -32602
        r = await call(sock, "tunnel", {"action": "connect"})
        assert "isn't set up" in r["error"]["message"]

        reader, writer = await asyncio.open_unix_connection(sock)
        writer.write(b"garbage\n")
        assert json.loads(await reader.readline())["error"]["code"] == -32700
        writer.close()
    finally:
        server.close()
        await server.wait_closed()


def fake_cc(keys: list[str], tailscale: TailscaleJoin | None = None, status: int = 200):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if status != 200:
            return httpx.Response(status, json={"detail": {"code": "x", "message": "revoked"}})
        if request.url.path == "/device/checkin":
            body = json.loads(request.content)
            # box ID + versions + the latest update attempt only (SPEC §12.2)
            assert set(body) == {"versions", "update"}
            return httpx.Response(200, json={"support_keys": keys})
        if request.url.path == "/device/remote-access":
            if tailscale:
                return httpx.Response(200, json={"tailscale": tailscale.model_dump()})
            return httpx.Response(200, json={"error": "no credentials"})
        return httpx.Response(200, json={"ok": True})

    return httpx.MockTransport(handler), seen


async def test_checkin_refreshes_keys_and_retries_remote_access(mgr):
    manager, system, runner = mgr
    # Tailscale installed but not joined
    system.write(paths.tailscale_bin(), "#!/bin/sh\n", 0o755)
    status = {"BackendState": "NeedsLogin"}
    runner.on(str(paths.tailscale_bin()), *TS_STATUS, fn=lambda c, i: _json(status))
    m = ManagerStateStore(system).load()
    m.support_granted = True
    ManagerStateStore(system).save(m)

    manager.cc_transport, seen = fake_cc([KEY])
    assert await manager.checkin_once() == CHECKIN_INTERVAL
    assert seen == ["/device/checkin", "/device/remote-access"]
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == KEY + "\n"  # granted → updated
    assert ManagerStateStore(system).load().remote_access_error == "no credentials"

    # the operator adds Tailscale credentials in the CC: next check-in joins
    join = TailscaleJoin(auth_key="tskey-auth-later", hostname="acme-dental")
    manager.cc_transport, seen = fake_cc([KEY], tailscale=join)

    def up(cmd, inp):
        status.update(BackendState="Running", Self={"TailscaleIPs": ["100.64.0.9"]})
        return _json({})

    runner.on(str(paths.tailscale_bin()), "--socket=/run/tailscale/tailscaled.sock", "up", fn=up)
    await manager.checkin_once()
    assert StateStore(system).load().steps["tailscale"].status == "ok"
    assert "/device/progress" in seen  # the CC's install view shows it
    assert (manager.status()).components["tailscale"].state == "ok"

    manager.cc_transport, _ = fake_cc([], status=401)
    assert await manager.checkin_once() == REVOKED_INTERVAL


def _json(obj):
    from box_manager.system import Result

    return Result(0, json.dumps(obj))


def test_console_screen(mgr):
    manager, system, _ = mgr
    db = system.path(paths.DATA / "box.db")
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE aliases (name TEXT, category TEXT, model TEXT)")
        c.execute("INSERT INTO aliases VALUES ('assistant', 'chat', 'qwen2.5:7b')")
    manager.health_once()
    text = system.read(paths.ISSUE)
    assert "acme-dental  -  Remote Deploy AI box" in text
    assert "http://acme-dental.local:3000" in text and "qwen2.5:7b" in text
    assert "boxd active" in text
    public = json.loads(system.read(paths.PUBLIC_STATUS))
    assert public["install_result"] == "ready_with_warnings" and "support_keys" not in public


def test_boxctl_restricted(mgr, monkeypatch, capsys):
    _, system, runner = mgr
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "boxctl restart boxd")
    assert boxctl.restricted(system) == 1
    assert "Not allowed" in capsys.readouterr().err
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -c id")
    assert boxctl.restricted(system) == 1
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "boxctl logs boxd -n 5 --json")
    boxctl.restricted(system)
    assert runner.ran("journalctl", "--no-pager", "-u", "boxd.service", "-n", "5")
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "status --json")
    Manager(system).write_public_status()
    assert boxctl.restricted(system) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["install_result"] == "ready_with_warnings" and out["services"]["boxd"] == "active"


def test_tunnel_not_set_up_while_tailscaled_is_down(mgr):
    """Tailscale is in the release but was never joined, and tailscaled isn't running:
    that's "not set up", not "unknown"."""
    manager, system, runner = mgr
    ts = system.path(paths.tailscale_bin())
    ts.parent.mkdir(parents=True)
    ts.write_text("")
    runner.on(str(paths.tailscale_bin()), rc=1, err="failed to connect to local tailscaled")
    assert manager.status().tunnel == "not_set_up"
    st = installed_state()
    st.steps["tailscale"] = StepRecord(status="ok", message="joined")
    StateStore(system).save(st)
    assert manager.status().tunnel == "unknown"  # joined once, daemon down now


async def test_revoke_during_checkin_stays_revoked(mgr):
    """The check-in awaits the CC without the lock; a revoke in the meantime must win (and
    a rotated operator key must not re-grant access)."""
    manager, system, _ = mgr
    store = ManagerStateStore(system)
    m = store.load()
    m.support_keys, m.support_granted = [KEY], True
    store.save(m)
    manager.access.grant([KEY])
    started, release = asyncio.Event(), asyncio.Event()
    new_key = KEY.replace(" op", " op-rotated")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/checkin":
            started.set()
            await release.wait()
            return httpx.Response(200, json={"support_keys": [new_key]})
        return httpx.Response(200, json={"ok": True})

    manager.cc_transport = httpx.MockTransport(handler)
    checkin = asyncio.create_task(manager.checkin_once())
    await started.wait()
    revoke = {"jsonrpc": "2.0", "id": 1, "method": "support_access",
              "params": {"action": "revoke"}}  # fmt: skip
    r = await asyncio.wait_for(manager.handle(json.dumps(revoke).encode()), 5)
    assert r["result"]["ok"]  # not blocked by the in-flight check-in
    release.set()
    assert await checkin == CHECKIN_INTERVAL

    m = store.load()
    assert m.support_granted is False and m.support_keys == [new_key]
    assert m.last_checkin_at and m.last_checkin_error is None
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == ""
    assert not manager.access.granted()


def test_tailscale_join_saves_flags_and_reconnect_repeats_them(mgr):
    manager, system, runner = mgr
    system.write(paths.tailscale_bin(), "#!/bin/sh\n", 0o755)
    ts = (str(paths.tailscale_bin()), "--socket=/run/tailscale/tailscaled.sock")
    key_seen: list[str | None] = []

    def up(cmd, inp):
        for arg in cmd:
            if arg.startswith("--auth-key=file:"):  # the key file exists while `up` runs
                f = Path(arg.removeprefix("--auth-key=file:"))
                key_seen.extend([f.read_text(), oct(f.stat().st_mode & 0o777)])
        return _json({})

    runner.on(*ts, "up", fn=up)
    join = TailscaleJoin(auth_key="tskey-auth-secret", hostname="acme-dental",
                         tags=["tag:box", "tag:client-acme"],
                         login_server="https://hs.test")  # fmt: skip
    manager.tailscale.join(join)
    assert key_seen == ["tskey-auth-secret", "0o600"]
    assert not system.exists(paths.STATE / "tailscale-auth-key")  # removed right after
    saved = ManagerStateStore(system).load().tailscale
    assert saved.hostname == "acme-dental" and saved.login_server == "https://hs.test"
    assert "tskey" not in system.read(paths.MANAGER_STATE)
    assert not any("tskey-auth-secret" in c for c in runner.commands())

    runner.on(*ts, "status", out=json.dumps({"BackendState": "Stopped", "Self": {}}))
    manager.tailscale.connect()
    reconnect = [c for c in runner.commands() if " up " in c][-1]
    for flag in (
        "--hostname=acme-dental",
        "--advertise-tags=tag:box,tag:client-acme",
        "--accept-dns=false",
        "--ssh=false",
        "--login-server=https://hs.test",
    ):
        assert flag in reconnect
    assert "--auth-key" not in reconnect


def test_reconnect_without_saved_flags_uses_tailscale_status(mgr):
    """Boxes joined before the flags were saved."""
    manager, system, runner = mgr
    system.write(paths.tailscale_bin(), "#!/bin/sh\n", 0o755)
    me = {"HostName": "acme-dental", "Tags": ["tag:box"]}
    runner.on(str(paths.tailscale_bin()), *TS_STATUS,
              out=json.dumps({"BackendState": "Stopped", "Self": me}))  # fmt: skip
    manager.tailscale.connect()
    up = [c for c in runner.commands() if " up " in c][-1]
    assert "--hostname=acme-dental" in up and "--advertise-tags=tag:box" in up


def test_assign_code_on_console_and_status_while_unassigned(mgr):
    manager, system, _ = mgr
    st = installed_state()
    st.config, st.result, st.assign_code = None, None, "K7Q2M4"
    StateStore(system).save(st)
    manager.health_once()
    text = system.read(paths.ISSUE)
    assert "Assign code:    K7Q2M4" in text and "not assigned" in text
    assert json.loads(system.read(paths.PUBLIC_STATUS))["assign_code"] == "K7Q2M4"

    st.config = installed_state().config  # assigned: the code is gone everywhere
    StateStore(system).save(st)
    manager.health_once()
    assert "K7Q2M4" not in system.read(paths.ISSUE)
    assert "assign_code" not in json.loads(system.read(paths.PUBLIC_STATUS))


def test_console_screen_sanitises_values(mgr):
    manager, system, _ = mgr
    db = system.path(paths.DATA / "box.db")
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE aliases (name TEXT, category TEXT, model TEXT)")
        c.execute("INSERT INTO aliases VALUES ('assistant', 'chat', ?)",
                  ("evil\x1b[2J\nroot login: \\x",))  # fmt: skip
    text = manager.console_text()
    assert "\x1b" not in text and "\nroot login" not in text
    assert "evil?[2J?root login: \\\\x" in text  # agetty escapes doubled


def test_console_screen_ignores_a_fifo_db(mgr):
    import os

    manager, system, _ = mgr
    db = system.path(paths.DATA / "box.db")
    db.parent.mkdir(parents=True)
    os.mkfifo(db)  # would block sqlite's open forever
    assert manager._default_model() is None


def test_every_allowed_action_has_a_handler(mgr):
    from remote_deploy_shared.manager import METHODS

    manager, _, _ = mgr
    assert all(callable(getattr(manager, m, None)) for m in METHODS)


async def test_addon_actions_before_the_runtime(mgr):
    manager, _, _ = mgr

    async def ask(method, params=None):
        req = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return await manager.handle(json.dumps(req).encode())

    assert (await ask("addons_status"))["result"] == {"addons": []}
    r = await ask("addon_restart", {"id": "hello-box"})
    assert "can't run add-ons yet" in r["error"]["message"]
    r = await ask("addon_logs", {"id": "../etc"})
    assert r["error"]["code"] == -32602  # not an add-on id
