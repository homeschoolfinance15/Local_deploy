"""Settings → Access: boxd ↔ the real box-manager daemon over a unix socket (box-manager's
system commands go to a recorder, so nothing on the host changes)."""

import pytest
from bm_testing import FakeRunner

from box_manager import paths
from box_manager.daemon import Manager
from box_manager.install.state import InstallState, StateStore
from box_manager.manager_state import ManagerStateStore
from box_manager.system import System
from boxd.manager_client import DevManager, ManagerClient
from remote_deploy_shared.device import BoxConfig, InstallResult

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD op"


@pytest.fixture
async def manager(tmp_path):
    runner = FakeRunner()
    runner.users |= {"box", "admin", "support", "support-ro"}
    system = System(tmp_path / "m", runner)
    system.path("/").mkdir()
    StateStore(system).save(
        InstallState(
            mode="claim", result=InstallResult.ready, release_version="0.1.0",
            config=BoxConfig(config_version=1, box_name="acme-dental", client_name="Acme",
                             machine_type="custom_pc", admin_email="it@acme.test"),
        )
    )  # fmt: skip
    ms = ManagerStateStore(system).load()
    ms.support_keys = [KEY]
    ManagerStateStore(system).save(ms)
    mgr = Manager(system)
    server = await mgr.start_socket()
    yield system, runner, system.path(paths.SOCKET)
    server.close()
    await server.wait_closed()


async def test_access_controls(box, admin, manager):
    system, runner, sock = manager
    box.app.state.manager = box.app.state.sync.manager = ManagerClient(sock)
    st = (await admin.get("/api/ui/access")).json()
    assert st["available"] and st["support_access"] == "revoked"
    assert st["ssh_command"] == "ssh admin@acme-dental.local" and st["support_key_available"]

    r = await admin.post("/api/ui/access/support", json={"action": "grant"})
    assert r.status_code == 200 and "granted" in r.json()["message"]
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == KEY + "\n"
    assert (await admin.get("/api/ui/access")).json()["support_access"] == "granted"
    await admin.post("/api/ui/access/support", json={"action": "revoke"})
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == ""

    r = await admin.post("/api/ui/access/ssh-password", json={"password": "short"})
    assert r.status_code == 422
    r = await admin.post("/api/ui/access/ssh-password", json={"password": "my-ssh-pass-1"})
    assert r.status_code == 200 and runner.input_of("chpasswd") == "admin:my-ssh-pass-1\n"

    r = await admin.post("/api/ui/access/tunnel", json={"action": "connect"})
    assert r.status_code == 400 and "isn't set up" in r.json()["detail"]
    assert (await admin.get("/api/ui/access/sessions")).json() == {"sessions": []}

    # Heartbeats carry box-manager's view
    hb = await box.app.state.sync.build_heartbeat()
    assert hb.tunnel == "not_set_up" and hb.support_access == "revoked"


async def test_access_is_admin_only_and_handles_missing_manager(box, admin, tmp_path):
    user = await box.login_as("staff@box.test", "user")
    assert (await user.get("/api/ui/access")).status_code == 403
    await user.aclose()
    box.app.state.manager = box.app.state.sync.manager = ManagerClient(tmp_path / "no.sock")
    st = (await admin.get("/api/ui/access")).json()
    assert st["available"] is False
    r = await admin.post("/api/ui/access/support", json={"action": "grant"})
    assert r.status_code == 503
    hb = await box.app.state.sync.build_heartbeat()
    assert hb.tunnel == "unknown" and hb.support_access == "unknown"


async def test_dev_manager_stub(box, admin):
    box.app.state.manager = DevManager("test-box")
    assert (await admin.get("/api/ui/access")).json()["tunnel"] == "connected"
    await admin.post("/api/ui/access/tunnel", json={"action": "disconnect"})
    assert (await admin.get("/api/ui/access")).json()["tunnel"] == "off"
    sessions = (await admin.get("/api/ui/access/sessions")).json()["sessions"]
    assert sessions[0]["user"] == "support-ro"
