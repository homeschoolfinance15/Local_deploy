"""Updates (SPEC §11.3): download + verify, switch with health checks, rollback, self-update."""

import json
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from bm_testing import TEST_PUBKEY, FakeRunner, make_release, write_manifest

from box_manager import paths, units
from box_manager.daemon import CHECKIN_INTERVAL, SOON, Manager
from box_manager.install.state import InstallState, StateStore
from box_manager.manager_state import ManagerStateStore
from box_manager.platform.linux import Linux
from box_manager.release import ReleaseSource, install_component, installed_version
from box_manager.system import Result, System
from box_manager.updater import UpdateFailed, Updater, in_window, retry_delay
from remote_deploy_shared import signing
from remote_deploy_shared.device import (
    BoxConfig,
    InstallResult,
    UpdateState,
    UpdateWindow,
)
from remote_deploy_shared.hardware import HardwareProfile

HW = HardwareProfile(os="linux", arch="arm64", accelerator="cpu")
NOON = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


class Box:
    """An installed box under a temp root: release 0.1.0, three databases, health
    checks answered from which boxd version is current."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.runner = FakeRunner()
        self.runner.users |= {"box", "admin", "support", "support-ro"}
        self.sys = System(tmp_path / "root", self.runner)
        self.sys.path("/").mkdir(parents=True)
        rel = make_release(tmp_path / "rel-0.1.0")
        src = ReleaseSource(str(rel), keys=[TEST_PUBKEY])
        for c in ("box-manager", "boxd", "open-webui", "ollama", "tailscale"):
            art = src.artifact(c, HW)
            install_component(self.sys, c, src.download(art, tmp_path / "dl"), art.version)
        self.data = self.sys.path(paths.DATA)
        (self.data / "open-webui").mkdir(parents=True)
        self.write_dbs("v1")
        StateStore(self.sys).save(
            InstallState(
                mode="claim", cc_url="https://cc.test", release=str(rel), device_id="dev-1",
                device_token="dt", release_version="0.1.0", hardware=HW,
                result=InstallResult.ready,
                config=BoxConfig(config_version=1, box_name="acme", client_name="Acme",
                                 machine_type="custom_pc", admin_email="it@acme.test"),
            )
        )  # fmt: skip
        self.broken: set[str] = set()  # boxd versions whose /healthz fails
        self.open_webui_ok = True
        self.chat_ok = True
        # Starting services "migrates" the databases, like a new boxd / Open WebUI would.
        self.runner.on("systemctl", "start", fn=self._start)
        selftest = ("runuser", "-u", "box", "--", str(paths.boxd_bin()), "selftest")
        self.runner.on(*selftest, fn=lambda c, i: Result(0, json.dumps({"ok": self.chat_ok})))
        self.ticks = 0.0

    def write_dbs(self, tag: str) -> None:
        (self.data / "box.db").write_text(f"box {tag}")
        (self.data / "traces.db").write_text(f"traces {tag}")
        (self.data / "open-webui" / "webui.db").write_text(f"webui {tag}")

    def dbs(self) -> tuple[str, str, str]:
        return (
            (self.data / "box.db").read_text(),
            (self.data / "traces.db").read_text(),
            (self.data / "open-webui" / "webui.db").read_text(),
        )

    def _start(self, cmd, inp):
        if installed_version(self.sys, "boxd") != "0.1.0":
            self.write_dbs("migrated")
        return Result(0, "")

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/healthz":
            ok = installed_version(self.sys, "boxd") not in self.broken
            return httpx.Response(200 if ok else 500)
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.13.0"})
        if path == "/health":
            return httpx.Response(200 if self.open_webui_ok else 503)
        return httpx.Response(404)

    def clock(self) -> float:
        self.ticks += 10
        return self.ticks

    def updater(self, **kw) -> Updater:
        t = httpx.MockTransport(self.handler)
        return Updater(self.sys, Linux(self.sys), keys=[TEST_PUBKEY], http_transport=t,
                       open_webui_transport=t, sleep=lambda s: None, clock=self.clock,
                       health_timeout=30, disk_free=kw.pop("disk_free", lambda p: 100 << 30),
                       **kw)  # fmt: skip

    def release(self, version: str, **versions: str) -> str:
        versions = {k.replace("_", "-"): v for k, v in versions.items()}
        rel = make_release(
            self.tmp / f"rel-{version}", version, notes=f"New in {version}", versions=versions
        )
        return str(rel)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


# ── window and back-off ──────────────────────────────────────────────────────


def test_update_window():
    w = UpdateWindow(start="02:00", end="05:00", timezone="UTC")
    assert in_window(w, datetime(2026, 1, 1, 3, 0, tzinfo=UTC))
    assert not in_window(w, datetime(2026, 1, 1, 5, 0, tzinfo=UTC))
    night = UpdateWindow(start="22:00", end="04:00", timezone="UTC")  # crosses midnight
    assert in_window(night, datetime(2026, 1, 1, 23, 30, tzinfo=UTC))
    assert in_window(night, datetime(2026, 1, 1, 1, 0, tzinfo=UTC))
    assert not in_window(night, NOON)
    # local time: 02:30 in New York is 07:30 UTC
    ny = UpdateWindow(start="02:00", end="05:00", timezone="America/New_York")
    assert in_window(ny, datetime(2026, 1, 1, 7, 30, tzinfo=UTC))
    assert in_window(None, NOON)
    assert in_window(UpdateWindow(start="03:00", end="03:00"), NOON)  # all day
    assert in_window(UpdateWindow(start="11:00", end="13:00", timezone="Nowhere/X"), NOON)
    assert retry_delay(1) == timedelta(minutes=15) and retry_delay(3) == timedelta(hours=1)
    assert retry_delay(50) == timedelta(hours=24)


# ── Updater ──────────────────────────────────────────────────────────────────


def test_update_switches_changed_components_after_backup(box):
    up = box.updater()
    rel = box.release("0.2.0", boxd="0.2.0", ollama="0.13.5")
    plan = up.prepare("0.2.0", rel, None, HW)
    assert plan.changes == {"boxd": ("0.1.0", "0.2.0"), "ollama": ("0.13.0", "0.13.5")}
    assert plan.notes == "New in 0.2.0"
    # unpacked next to the running version; nothing switched yet
    assert box.sys.path(paths.versions_dir("boxd") / "0.2.0" / "bin" / "boxd").exists()
    assert installed_version(box.sys, "boxd") == "0.1.0"

    summary = up.apply(plan, "0.1.0")
    assert "boxd 0.1.0 → 0.2.0" in summary and "ollama 0.13.0 → 0.13.5" in summary
    assert installed_version(box.sys, "boxd") == "0.2.0"
    assert installed_version(box.sys, "ollama") == "0.13.5"
    assert installed_version(box.sys, "open-webui") == "0.14.0"  # unchanged
    cmds = box.runner.commands()
    stop = cmds.index("systemctl stop open-webui.service boxd.service ollama.service")
    start = cmds.index("systemctl start ollama.service boxd.service open-webui.service")
    assert stop < start
    # the databases were copied (root only) before the switch
    backups = list(box.sys.path(paths.BACKUPS).iterdir())
    assert len(backups) == 1 and backups[0].name.startswith("0.1.0-")
    assert (backups[0] / "box.db").read_text() == "box v1"
    assert (backups[0] / "open-webui__webui.db").read_text() == "webui v1"
    assert oct(backups[0].stat().st_mode & 0o777) == "0o700"
    assert box.dbs()[0] == "box migrated"  # the new version's start migrated them
    # both versions kept for now (prune keeps current + previous)
    assert {d.name for d in box.sys.path(paths.versions_dir("boxd")).iterdir()} == {
        "0.1.0",
        "0.2.0",
    }


def test_failed_health_check_rolls_back_and_restores_databases(box):
    up = box.updater()
    box.broken.add("0.2.0")
    plan = up.prepare("0.2.0", box.release("0.2.0", boxd="0.2.0"), None, HW)
    with pytest.raises(
        UpdateFailed, match=r"Health check failed.*boxd.*rolled back to 0\.1\.0"
    ) as e:
        up.apply(plan, "0.1.0")
    assert e.value.rolled_back
    assert installed_version(box.sys, "boxd") == "0.1.0"
    assert box.dbs() == ("box v1", "traces v1", "webui v1")  # pre-update copies restored
    assert box.runner.ran("systemctl", "start", "boxd.service")


def test_only_checks_that_passed_before_must_pass_after(box):
    up = box.updater()
    box.open_webui_ok = False  # already down before the update: not the update's fault
    plan = up.prepare("0.2.0", box.release("0.2.0", boxd="0.2.0"), None, HW)
    up.apply(plan, "0.1.0")
    assert installed_version(box.sys, "boxd") == "0.2.0"

    # …but a chat that worked before must work after
    box.chat_ok = True
    plan = up.prepare("0.3.0", box.release("0.3.0", boxd="0.3.0"), None, HW)
    calls = iter([True])  # passes before the switch, fails after
    box.runner.on("runuser", "-u", "box", "--", str(paths.boxd_bin()), "selftest",
                  fn=lambda c, i: Result(0, json.dumps({"ok": next(calls, False),
                                                        "detail": "no model"})))  # fmt: skip
    with pytest.raises(UpdateFailed, match="chat: no model"):
        up.apply(plan, "0.2.0")
    assert installed_version(box.sys, "boxd") == "0.2.0"


def test_bad_signature_or_wrong_release_changes_nothing(box):
    up = box.updater()
    rel = box.release("0.2.0", boxd="0.2.0")
    other, _ = signing.generate()
    manifest = json.loads((box.tmp / "rel-0.2.0" / "manifest.json").read_text())
    write_manifest(box.tmp / "rel-0.2.0", manifest, key=other)
    with pytest.raises(UpdateFailed, match="signature check failed"):
        up.prepare("0.2.0", rel, None, HW)
    write_manifest(box.tmp / "rel-0.2.0", manifest)
    with pytest.raises(UpdateFailed, match=r"manifest is release 0\.2\.0, not 0\.3\.0"):
        up.prepare("0.3.0", rel, None, HW)
    assert not box.sys.path(paths.versions_dir("boxd") / "0.2.0").exists()
    with pytest.raises(UpdateFailed, match="Not enough disk space"):
        manifest["components"]["boxd"]["linux-arm64"]["size"] = 10 << 30
        write_manifest(box.tmp / "rel-0.2.0", manifest)
        box.updater(disk_free=lambda p: 5 << 30).prepare("0.2.0", rel, None, HW)


def test_backup_refuses_a_symlinked_database_folder(box, tmp_path):
    """box owns data/: a planted symlink must not make root copy (and later restore)
    some other file, e.g. /etc/shadow."""
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "webui.db").write_text("root's secret")
    owui = box.data / "open-webui"
    for f in owui.iterdir():
        f.unlink()
    owui.rmdir()
    owui.symlink_to(secret)
    up = box.updater()
    plan = up.prepare("0.2.0", box.release("0.2.0", boxd="0.2.0"), None, HW)
    with pytest.raises(UpdateFailed, match="Backing up the databases failed") as e:
        up.apply(plan, "0.1.0")
    assert not e.value.rolled_back
    assert installed_version(box.sys, "boxd") == "0.1.0"
    assert box.runner.ran("systemctl", "start", "boxd.service")  # services back up
    backups = box.sys.path(paths.BACKUPS)
    assert not any("secret" in f.read_text() for f in backups.rglob("*") if f.is_file())


def test_restore_replaces_a_planted_symlink_instead_of_following_it(box, tmp_path):
    up = box.updater()
    folder = up.backup("0.1.0")
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    (box.data / "box.db").unlink()
    (box.data / "box.db").symlink_to(outside)
    (box.data / "traces.db-wal").write_text("left by the failed version")
    up.restore(folder)
    assert outside.read_text() == "untouched"
    assert not (box.data / "box.db").is_symlink()
    assert box.dbs() == ("box v1", "traces v1", "webui v1")
    assert not (box.data / "traces.db-wal").exists()  # not in the backup: removed
    assert box.runner.ran("chown", "box", str(paths.DATA / "box.db"))
    # only the newest two backups are kept
    for _ in range(3):
        up.backup("0.1.0")
    assert len(list(box.sys.path(paths.BACKUPS).iterdir())) == 2


def test_self_update_switches_and_keeps_previous(box):
    up = box.updater()
    plan = up.prepare("0.2.0", box.release("0.2.0", box_manager="0.2.0"), None, HW)
    assert plan.changes == {"box-manager": ("0.1.0", "0.2.0")}
    assert up.apply(plan, "0.1.0")  # no services to switch
    assert not box.runner.ran("systemctl", "stop")
    assert up.self_update(plan, "0.1.0")
    assert installed_version(box.sys, "box-manager") == "0.2.0"
    prev = box.sys.path(paths.MANAGER_PREVIOUS)
    assert prev.readlink().as_posix() == "versions/0.1.0"
    assert up.pending_self_update() == {"from": "0.1.0", "to": "0.2.0", "release": "0.2.0",
                                        "from_release": "0.1.0"}  # fmt: skip


def test_rollback_unit_is_plain_shell_and_guarded():
    text = units.box_manager_rollback()
    assert f"ConditionPathExists={paths.SELF_UPDATE_PENDING}" in text
    assert "t=$$(readlink previous)" in text and '"$$t"' in text  # systemd: $$ → $
    assert "mv -T .current.rollback current" in text
    unit = units.box_manager()
    assert "OnFailure=box-manager-rollback.service" in unit and "StartLimitBurst=5" in unit
    assert "box-manager-rollback.service" in units.all_units()


# ── the daemon: check-in → update ────────────────────────────────────────────


def cc(box: Box, desired: str | None, rel: str | None, **extra):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/checkin":
            seen.append(json.loads(request.content))
            return httpx.Response(200, json={"desired_release": desired, "manifest_url": rel,
                                             "support_keys": [], **extra})  # fmt: skip
        return httpx.Response(200, json={})

    return httpx.MockTransport(handler), seen


def manager(box: Box, transport, now=NOON) -> Manager:
    return Manager(box.sys, cc_transport=transport, updater=box.updater(), now=lambda: now,
                   sleep=lambda s: None)  # fmt: skip


async def test_checkin_applies_the_desired_release_and_reports_it(box):
    rel = box.release("0.2.0", boxd="0.2.0")
    t, seen = cc(box, "0.2.0", rel, window=None)
    m = manager(box, t)
    assert await m.checkin_once() == SOON
    assert installed_version(box.sys, "boxd") == "0.2.0"
    st = StateStore(box.sys).load()
    assert st.release_version == "0.2.0" and st.versions.boxd == "0.2.0"
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.ok and ms.release_notes == "New in 0.2.0"
    assert not box.sys.exists(paths.DOWNLOADS / "0.2.0")
    status = m.status()
    assert status.release == "0.2.0" and status.release_notes == "New in 0.2.0"
    # the next check-in reports it; desired == current → nothing to do
    assert await m.checkin_once() == CHECKIN_INTERVAL
    assert seen[-1]["update"]["state"] == "ok" and seen[-1]["versions"]["release"] == "0.2.0"


async def test_checkin_respects_window_downgrades_and_update_now(box):
    rel = box.release("0.2.0", boxd="0.2.0")
    window = {"start": "02:00", "end": "05:00", "timezone": "UTC"}
    t, _ = cc(box, "0.2.0", rel, window=window)
    m = manager(box, t)
    assert await m.checkin_once() == CHECKIN_INTERVAL  # noon: outside the window
    assert installed_version(box.sys, "boxd") == "0.1.0"
    # the operator pressed "Update now" in the CC
    m.cc_transport, _ = cc(box, "0.2.0", rel, window=window, update_now=True)
    assert await m.checkin_once() == SOON
    assert installed_version(box.sys, "boxd") == "0.2.0"
    # never a downgrade, even when asked
    old = box.release("0.1.5", boxd="0.1.5")
    m.cc_transport, _ = cc(box, "0.1.5", old, update_now=True)
    assert await m.checkin_once() == CHECKIN_INTERVAL
    assert installed_version(box.sys, "boxd") == "0.2.0"


async def test_failed_update_backs_off_until_update_now(box):
    box.broken.add("0.2.0")
    rel = box.release("0.2.0", boxd="0.2.0")
    t, seen = cc(box, "0.2.0", rel)
    m = manager(box, t)
    assert await m.checkin_once() == SOON
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.rolled_back and ms.update_failures == 1
    assert ms.update_retry_at == NOON + timedelta(minutes=15)
    assert StateStore(box.sys).load().release_version == "0.1.0"
    stops = box.runner.commands().count("systemctl stop open-webui.service boxd.service")
    # next check-in: reported, not retried yet
    assert await m.checkin_once() == CHECKIN_INTERVAL
    assert seen[-1]["update"]["state"] == "rolled_back"
    assert box.runner.commands().count("systemctl stop open-webui.service boxd.service") == stops
    # boxctl update --now retries at once, skipping the back-off
    assert m.update_now().ok
    assert await m.checkin_once() == SOON
    assert ManagerStateStore(box.sys).load().update_failures == 2
    assert not ManagerStateStore(box.sys).load().update_now
    # later, after the back-off, a fixed release goes through
    box.broken.clear()
    m.now = lambda: NOON + timedelta(hours=2)
    assert await m.checkin_once() == SOON
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.ok and ms.update_failures == 0


async def test_download_failure_is_reported_without_touching_services(box):
    t, _ = cc(box, "0.2.0", str(box.tmp / "missing"))
    m = manager(box, t)
    assert await m.checkin_once() == SOON
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.failed and "Can't read" in ms.update.message
    assert not box.runner.ran("systemctl", "stop")


async def test_self_update_exits_and_the_new_version_confirms(box, monkeypatch):
    rel = box.release("0.2.0", boxd="0.2.0", box_manager="0.2.0")
    t, _ = cc(box, "0.2.0", rel)
    m = manager(box, t)
    assert await m.checkin_once() == SOON
    assert m.stopping.is_set()  # run() returns; systemd starts manager/current
    assert installed_version(box.sys, "box-manager") == "0.2.0"
    assert ManagerStateStore(box.sys).load().update.state == UpdateState.applying

    # the new version starts: confirms, rewrites units, clears the marker
    monkeypatch.setattr("box_manager.daemon.running_version", lambda: "0.2.0")
    new = manager(box, t)
    new.startup()
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.ok and "box-manager 0.2.0 running" in ms.update.message
    assert not box.sys.exists(paths.SELF_UPDATE_PENDING)
    assert box.sys.exists(paths.SYSTEMD / "box-manager-rollback.service")


async def test_self_update_that_never_started_is_reported_after_the_rollback(box, monkeypatch):
    rel = box.release("0.2.0", box_manager="0.2.0")
    t, _ = cc(box, "0.2.0", rel)
    await manager(box, t).checkin_once()
    # the rollback unit switched current back; the old version starts and notices
    os.replace(box.sys.path(paths.MANAGER_PREVIOUS), box.sys.path(paths.current("box-manager")))
    monkeypatch.setattr("box_manager.daemon.running_version", lambda: "0.1.0")
    old = manager(box, t)
    old.startup()
    ms = ManagerStateStore(box.sys).load()
    assert ms.update.state == UpdateState.rolled_back
    assert "box-manager 0.2.0 didn't start; back on 0.1.0" in ms.update.message
    assert StateStore(box.sys).load().release_version == "0.1.0"  # retried after back-off
    assert not box.sys.exists(paths.SELF_UPDATE_PENDING)


async def test_boxctl_update_now_goes_through_the_socket(box, monkeypatch, capsys):
    import asyncio

    from box_manager import boxctl

    m = manager(box, cc(box, None, None)[0])
    m._loop = asyncio.get_running_loop()
    server = await m.start_socket()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    try:
        args = boxctl.build_parser().parse_args(["update", "--now", "--json"])
        assert await asyncio.to_thread(boxctl.run, args, box.sys) == 0
    finally:
        server.close()
        await server.wait_closed()
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert ManagerStateStore(box.sys).load().update_now
    assert m._wake.is_set()  # the check-in loop wakes up now
    # without --now: the latest attempt, from box-manager's public status
    m.write_public_status()
    assert boxctl.run(boxctl.build_parser().parse_args(["update", "--json"]), box.sys) == 0
    assert json.loads(capsys.readouterr().out) == {"release": "0.1.0", "update": "none yet"}


def test_install_trusts_extra_release_keys(tmp_path):
    from box_manager.cli import trust_release_keys
    from box_manager.release import trusted_keys

    system = System(tmp_path)
    _, dev = signing.generate()
    trust_release_keys(system, [dev])
    trust_release_keys(system, [dev])  # once
    assert system.read(paths.RELEASE_KEYS) == dev + "\n"
    assert trusted_keys(system) == [TEST_PUBKEY, dev]
    with pytest.raises(SystemExit, match="--release-pubkey: public key"):
        trust_release_keys(system, ["c2hvcnQ="])
