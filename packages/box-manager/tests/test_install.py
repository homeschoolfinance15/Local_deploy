import json
import stat

import httpx
import pytest
from bm_testing import FakeRunner, GiB, LocalSide, make_release, write_manifest

from box_manager import paths
from box_manager.install.runner import Env, Installer
from box_manager.install.state import InstallState, StateStore
from box_manager.system import Result, System
from remote_deploy_shared.device import (
    BoxConfig,
    EnrollResponse,
    InstallResult,
    ModelPlan,
    StepStatus,
    TailscaleJoin,
    WifiConfig,
)
from remote_deploy_shared.hardware import HardwareProfile

HW = HardwareProfile(os="linux", arch="arm64", accelerator="cpu", cpu_cores=8,
                     ram_bytes=32 * GiB, disk_total_bytes=500 * GiB)  # fmt: skip
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD op@laptop"


def box_config(**kw) -> BoxConfig:
    base = dict(
        config_version=1, box_name="acme-dental", client_name="Acme Dental",
        machine_type="custom_pc", admin_email="it@acme.test", admin_temp_password="abcd-efgh-jkmn",
        models=ModelPlan(preload=["qwen2.5:0.5b", "all-minilm"],
                         defaults={"chat": "qwen2.5:0.5b", "embed": "all-minilm"}),
        support_keys=[KEY],
    )  # fmt: skip
    return BoxConfig(**(base | kw))


class FakeCC:
    def __init__(self, config: BoxConfig | None, tailscale: TailscaleJoin | None = None):
        self.config = config
        self.assigned_after = 0  # unassigned: box-config polls before it's assigned
        self.tailscale = tailscale
        self.assign_code: str | None = None
        self.bad_remote_access = False
        self.progress: list[dict] = []
        self.enrolled: dict | None = None
        self.box_config_polls = 0
        self.on_poll = lambda: None

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/device/enroll":
            self.enrolled = json.loads(request.content)
            resp = EnrollResponse(
                device_id="dev-1", device_token="dt_secret", config=self.config,
                tailscale=self.tailscale,
                tailscale_error=None if self.tailscale else "no Tailscale credentials in the CC",
                assign_code=self.assign_code,
            )  # fmt: skip
            return httpx.Response(200, json=resp.model_dump(mode="json"))
        assert request.headers["authorization"] == "Bearer dt_secret"
        if path == "/device/progress":
            self.progress.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        if path == "/device/box-config":
            self.box_config_polls += 1
            self.on_poll()
            if self.box_config_polls <= self.assigned_after:
                detail = {"code": "not_assigned", "message": "Not assigned"}
                return httpx.Response(409, json={"detail": detail})
            return httpx.Response(200, json=box_config().model_dump(mode="json"))
        if path == "/device/remote-access":
            if self.bad_remote_access:
                return httpx.Response(200, json={"tailscale": "not an object"})
            return httpx.Response(200, json={"tailscale": None, "error": "no credentials"})
        return httpx.Response(404)

    def results(self) -> list[str]:
        return [p["result"] for p in self.progress if p.get("result")]

    def step(self, name: str) -> dict:
        return [p for p in self.progress if p["step"] == name][-1]


@pytest.fixture
def machine(tmp_path):
    runner = FakeRunner()
    runner.on("runuser", fn=lambda cmd, inp: boxd_cli(cmd))
    system = System(tmp_path / "root", runner)
    (tmp_path / "root").mkdir()
    return system, runner


def boxd_cli(cmd: list[str]) -> Result:
    args = cmd[cmd.index("--") + 2 :]
    if args[:2] == ["users", "create"]:
        return Result(0, "Created admin it@acme.test. Temporary password …\nabcd-efgh-jkmn\n")
    if args[0] == "selftest":
        return Result(0, json.dumps({"ok": True, "detail": "answered", "latency_ms": 42}) + "\n")
    return Result(0, "")


def env_for(cc: FakeCC, local: LocalSide, lines: list[str] | None = None) -> Env:
    async def no_sleep(_s):
        return None

    return Env(
        detect=lambda: HW,
        cc_transport=httpx.MockTransport(cc.handler),
        http_transport=local.transport(),
        open_webui_transport=local.transport(),
        sleep=no_sleep,
        out=(lines.append if lines is not None else lambda _s: None),
        hostname=lambda: "ubuntu-bench",
        poll_interval=0,
        wait_timeout=1,
    )


def claim_state(release) -> InstallState:
    return InstallState(mode="claim", cc_url="https://cc.test", release=str(release),
                        claim_code="ACME-AAAA-BBBB")  # fmt: skip


async def test_full_install_with_claim_code(machine, tmp_path):
    system, runner = machine
    release = make_release(tmp_path / "release")
    cc, local, lines = (
        FakeCC(box_config(wifi=WifiConfig(ssid="AcmeWiFi", password="hunter22"))),
        LocalSide(),
        [],
    )
    (system.path("/sys/class/net/wlan0/wireless")).mkdir(parents=True)
    runner.on("systemctl", "is-active", "NetworkManager.service", rc=3, out="inactive\n")
    state = claim_state(release)
    result = await Installer(system, state, env_for(cc, local, lines)).run()

    # Tailscale skipped (no key) → Ready with warnings, never a failure
    assert result == InstallResult.ready_with_warnings, lines
    assert cc.results() == ["ready_with_warnings"]
    assert cc.step("tailscale")["status"] == "skipped"
    assert "no credentials" in cc.step("tailscale")["message"]
    assert (
        cc.enrolled["claim_code"] == "ACME-AAAA-BBBB" and cc.enrolled["hostname"] == "ubuntu-bench"
    )
    # detect ran before enrollment: its progress was sent once there was a token
    assert [p["step"] for p in cc.progress][:2] == ["detect", "enroll"]

    # release: unpacked into versions/<v>, current → relative link
    link = system.path(paths.current("boxd"))
    assert link.readlink().as_posix() == "versions/0.1.0"
    assert (link / "bin" / "boxd").read_text() == "#!/bin/sh\n# boxd 0.1.0\n"
    assert (system.path(paths.current("ollama")) / "bin" / "ollama").exists()  # no wrapper dir
    assert (system.path(paths.current("tailscale")) / "tailscaled").exists()
    assert not system.exists(paths.DOWNLOADS)  # cleaned at the end

    # identity for boxd, owned by box, private
    ident = system.path(paths.DEVICE_IDENTITY)
    assert json.loads(ident.read_text()) == {"device_id": "dev-1", "device_token": "dt_secret"}
    assert stat.S_IMODE(ident.stat().st_mode) == 0o600
    assert runner.ran("chown", "box", str(paths.DEVICE_IDENTITY))
    settings = system.read(paths.BOXD_SETTINGS)
    assert 'box_name = "acme-dental"' in settings and 'cc_url = "https://cc.test"' in settings

    # services, always-on, users, ssh, firewall
    assert (system.path(paths.SYSTEMD / "boxd.service")).read_text().count(
        "CAP_NET_BIND_SERVICE"
    ) == 2
    assert runner.ran("systemctl", "enable", "--now", "ollama.service", "boxd.service")
    assert runner.ran("systemctl", "mask", "sleep.target")
    assert runner.ran("useradd", "--system", "--user-group")
    assert {"box", "admin", "support", "support-ro"} <= runner.users
    assert runner.ran("sshd", "-t") and runner.ran("ufw", "--force", "enable")
    assert runner.ran("visudo", "-cf")
    assert runner.ran("mkdir", "-p", "/run/sshd") or system.path("/run/sshd").is_dir()
    # Ubuntu 24.04: sshd is socket-activated; the socket must be listening
    assert runner.ran("systemctl", "enable", "--now", "ssh.socket")
    assert system.path("/usr/local/bin/boxctl").readlink() == paths.boxctl_bin()
    # support access not granted at order time → key files empty
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == ""

    # hostname + mDNS, Wi-Fi saved for the client's site (netplan, private file)
    assert runner.ran("hostnamectl", "set-hostname", "acme-dental")
    netplan = system.path(paths.NETPLAN_WIFI)
    assert "AcmeWiFi" in netplan.read_text() and stat.S_IMODE(netplan.stat().st_mode) == 0o600
    assert runner.ran("netplan", "generate")

    # admin from the CC's temp password; models pulled; aliases set; self-test
    assert runner.input_of("runuser", "-u", "box", "--", str(paths.boxd_bin()), "users") == (
        "abcd-efgh-jkmn\n"
    )
    assert local.pulled == ["qwen2.5:0.5b", "all-minilm"]
    assert any(c.endswith("aliases set assistant qwen2.5:0.5b --category chat --config "
                          f"{paths.BOXD_SETTINGS}") for c in runner.commands())  # fmt: skip
    assert runner.ran("runuser", "-u", "box", "--", str(paths.boxd_bin()), "selftest")

    # secrets are gone from the saved state; the state file is root-only
    saved = StateStore(system).load()
    assert saved.result == InstallResult.ready_with_warnings
    assert saved.config.admin_temp_password is None and saved.config.wifi.password == ""
    assert saved.claim_code is None
    assert stat.S_IMODE(system.path(paths.INSTALL_STATE).stat().st_mode) == 0o600
    assert "; signed (key " in saved.steps["release"].message and saved.signature_checked


async def test_required_failure_stops_and_resume_continues(machine, tmp_path):
    system, _ = machine
    release = make_release(tmp_path / "release")
    cc, local = FakeCC(box_config()), LocalSide()
    local.fail_pull.add("qwen2.5:0.5b")  # the default chat model: required
    state = claim_state(release)
    env = env_for(cc, local)
    assert await Installer(system, state, env).run() == InstallResult.failed
    assert cc.results() == ["failed"]
    assert cc.step("models")["status"] == "failed" and cc.step("models")["required"]
    assert "self_test" not in state.steps

    # fixed (e.g. network back) → resume picks up at models; enrollment isn't repeated
    local.fail_pull.clear()
    cc.enrolled = None
    resumed = StateStore(system).load()
    assert await Installer(system, resumed, env).run() == InstallResult.ready_with_warnings
    assert cc.enrolled is None
    assert cc.results() == ["failed", "ready_with_warnings"]


def test_rerunning_the_same_command(machine, tmp_path):
    """The claim code is burned at enrollment: re-running the get.sh line must resume a
    failed install and must not enroll again after a finished one."""
    import argparse

    from box_manager.cli import AlreadyInstalled, _fingerprint, new_state

    system, _ = machine
    store = StateStore(system)
    args = argparse.Namespace(claim="ACME-AAAA-BBBB", enrollment_key=None, local=None,
                              cc="https://cc.test", release="/r")  # fmt: skip
    old = claim_state("/r")
    old.credential = _fingerprint("acme-aaaa-bbbb")
    old.device_token = "tok"
    for result in (None, InstallResult.failed):
        old.result = result
        store.save(old)
        assert new_state(args, store).device_token == "tok"
    old.result = InstallResult.ready_with_warnings
    store.save(old)
    with pytest.raises(AlreadyInstalled):
        new_state(args, store)
    args.claim = "ACME-CCCC-DDDD"  # a new code = a new install
    assert new_state(args, store).device_token is None


async def test_resume_after_ready_retries_failed_optional_steps(machine, tmp_path):
    system, runner = machine
    release = make_release(tmp_path / "release")
    cfg = box_config()
    cfg.wifi = WifiConfig(ssid="Clinic", password="wifi-secret")
    cc, local = FakeCC(cfg), LocalSide()
    runner.on("sshd", rc=255, err="Missing privilege separation directory")
    state = claim_state(release)
    env = env_for(cc, local)
    assert await Installer(system, state, env).run() == InstallResult.ready_with_warnings
    assert state.steps["ssh"].status == "failed" and state.secrets_wiped
    runner.on("sshd", rc=0)
    resumed = StateStore(system).load()
    resumed.steps["wifi"].status = StepStatus.failed  # pretend: must not reuse the wiped password
    assert await Installer(system, resumed, env).run() == InstallResult.ready_with_warnings
    assert resumed.steps["ssh"].status == "ok"
    assert resumed.steps["wifi"].status == "skipped"
    assert cc.results()[-1] == "ready_with_warnings"


async def test_optional_model_failure_is_a_warning(machine, tmp_path):
    system, _ = machine
    cc, local = FakeCC(box_config()), LocalSide()
    local.fail_pull.add("all-minilm")
    state = claim_state(make_release(tmp_path / "release"))
    assert await Installer(system, state, env_for(cc, local)).run() == (
        InstallResult.ready_with_warnings
    )
    assert state.steps["models"].status == "warning"
    assert "all-minilm" in state.steps["models"].message


async def test_support_access_granted_at_order_time(machine, tmp_path):
    system, _ = machine
    from remote_deploy_shared.device import BoxSettings

    cfg = box_config(settings=BoxSettings(support_access=True))
    cc = FakeCC(cfg, tailscale=TailscaleJoin(auth_key="tskey-auth-1", hostname="acme-dental"))
    runner = machine[1]
    me = {"TailscaleIPs": ["100.64.0.7"], "DNSName": "acme-dental.tail1.ts.net."}
    ts_status = json.dumps({"BackendState": "Running", "Self": me})
    runner.on(
        str(paths.tailscale_bin()),
        "--socket=/run/tailscale/tailscaled.sock",
        "status",
        out=ts_status,
    )
    state = claim_state(make_release(tmp_path / "release"))
    result = await Installer(system, state, env_for(cc, LocalSide())).run()
    assert result == InstallResult.ready, state.warnings()
    assert system.read(paths.SSH_KEYS_DIR / "support.keys") == KEY + "\n"
    assert system.read(paths.SSH_KEYS_DIR / "support-ro.keys") == KEY + "\n"
    up = next(c for c in runner.commands() if " up --auth-key=" in c)
    assert "--hostname=acme-dental" in up and "--advertise-tags=tag:box" in up
    assert "tskey-auth-1" not in up and "--auth-key=file:" in up  # never on the command line
    assert "100.64.0.7" in state.steps["tailscale"].message
    assert StateStore(system).load().tailscale is None  # single-use key not kept


async def test_unassigned_machine_waits_for_assignment(machine, tmp_path):
    system, runner = machine
    cc = FakeCC(None)
    cc.assigned_after = 3
    state = InstallState(mode="unassigned", cc_url="https://cc.test",
                         release=str(make_release(tmp_path / "release")),
                         enrollment_key="uek_x")  # fmt: skip
    result = await Installer(system, state, env_for(cc, LocalSide())).run()
    assert result == InstallResult.ready_with_warnings
    assert cc.enrolled["enrollment_key"] == "uek_x"
    waiting = [p for p in cc.progress if p["step"] == "assignment" and p["status"] == "running"
               and "Waiting" in p.get("message", "")]  # fmt: skip
    assert len(waiting) == 1 and cc.box_config_polls == 4
    # boxd ran as "box" before assignment, then got its real name and a restart
    assert 'box_name = "acme-dental"' in system.read(paths.BOXD_SETTINGS)
    assert runner.ran("systemctl", "restart", "boxd.service")
    assert state.steps["assignment"].message == "acme-dental for Acme Dental"


async def test_nvidia_driver_install_reboots_and_resumes(machine, tmp_path):
    system, runner = machine
    runner.on("lspci", out="01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102\n")
    runner.on("nvidia-smi", rc=9)
    cc = FakeCC(box_config())
    state = claim_state(make_release(tmp_path / "release"))
    env = env_for(cc, LocalSide())
    await Installer(system, state, env).run()
    assert runner.ran("ubuntu-drivers", "install") or any(
        "ubuntu-drivers install" in c for c in runner.commands()
    )
    assert runner.ran("systemctl", "reboot")
    unit = system.read(paths.SYSTEMD / "remote-deploy-install.service")
    assert unit is not None
    # The resume unit runs a box-manager that exists at reboot time (not the /tmp bootstrap
    # copy get.sh ran from, which is gone after the reboot).
    exec_start = next(x for x in unit.splitlines() if x.startswith("ExecStart="))
    exe = exec_start.removeprefix("ExecStart=").split()[0]
    assert exe == str(paths.box_manager_bin()) and system.path(exe).is_file()
    saved = StateStore(system).load()
    assert saved.reboot_pending and saved.result is None
    assert saved.done("release") and "services" not in saved.steps  # services after reboot

    # after the reboot the driver works; the resume unit continues the install
    runner.on("nvidia-smi", rc=0)
    assert await Installer(system, saved, env).run() == InstallResult.ready_with_warnings
    assert not system.exists(paths.SYSTEMD / "remote-deploy-install.service")
    assert runner.commands().count("systemctl reboot") == 1


async def test_reboot_refused_without_box_manager_in_opt(machine, tmp_path):
    """Defence for a future step order: never reboot into a resume unit that can't start."""
    system, runner = machine
    runner.on("lspci", out="01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102\n")
    runner.on("nvidia-smi", rc=9)
    installer = Installer(system, claim_state("/r"), env_for(FakeCC(box_config()), LocalSide()))
    from box_manager.install.runner import StepFailed

    with pytest.raises(StepFailed, match="isn't installed yet"):
        await installer.step_prerequisites()
    assert not runner.ran("systemctl", "reboot")


async def test_unassigned_machine_shows_assign_code(machine, tmp_path):
    system, _ = machine
    cc = FakeCC(None)
    cc.assign_code = "K7Q2M4"
    cc.assigned_after = 2
    seen_while_waiting: list[str | None] = []
    cc.on_poll = lambda: seen_while_waiting.append(StateStore(system).load().assign_code)
    lines: list[str] = []
    state = InstallState(mode="unassigned", cc_url="https://cc.test",
                         release=str(make_release(tmp_path / "release")),
                         enrollment_key="uek_x")  # fmt: skip
    result = await Installer(system, state, env_for(cc, LocalSide(), lines)).run()
    assert result == InstallResult.ready_with_warnings
    shown = [x for x in lines if "Assign code: K7Q2M4" in x]
    assert len(shown) == 1 and "type it in the Command Center" in shown[0]
    assert seen_while_waiting[0] == "K7Q2M4"  # root-only state while waiting
    # never sent back to the CC: it's the operator's out-of-band proof
    assert "K7Q2M4" not in json.dumps(cc.progress)
    assert StateStore(system).load().assign_code is None  # dropped once assigned


async def test_invalid_cc_answer_fails_only_that_step(machine, tmp_path):
    system, _ = machine
    cc = FakeCC(box_config())
    cc.bad_remote_access = True  # remote-access answer doesn't validate (ValueError)
    state = claim_state(make_release(tmp_path / "release"))
    result = await Installer(system, state, env_for(cc, LocalSide())).run()
    assert result == InstallResult.ready_with_warnings
    assert state.steps["tailscale"].status == "failed"
    assert state.steps["self_test"].status == "ok"


async def test_hardware_mismatch_fails_enroll(machine, tmp_path):
    system, _ = machine

    def handler(request):
        detail = {"code": "hardware_mismatch", "message": "Expected a DGX Spark"}
        return httpx.Response(409, json={"detail": detail})

    env = env_for(FakeCC(None), LocalSide())
    env.cc_transport = httpx.MockTransport(handler)
    state = claim_state(make_release(tmp_path / "release"))
    assert await Installer(system, state, env).run() == InstallResult.failed
    assert state.steps["enroll"].message == "Expected a DGX Spark"
    assert state.claim_code == "ACME-AAAA-BBBB"  # kept: the code is still valid


async def test_release_checksum_mismatch_fails(machine, tmp_path):
    system, _ = machine
    release = make_release(tmp_path / "release")
    m = json.loads((release / "manifest.json").read_text())
    m["components"]["boxd"]["linux-arm64"]["sha256"] = "0" * 64
    write_manifest(release, m)  # signed: only the file itself is wrong
    state = claim_state(release)
    assert await Installer(system, state, env_for(FakeCC(box_config()), LocalSide())).run() == (
        InstallResult.failed
    )
    assert "Checksum mismatch for boxd" in state.steps["release"].message


def test_wifi_with_networkmanager(machine):
    from box_manager.platform.linux import Linux

    system, runner = machine
    system.path("/sys/class/net/wlp2s0/wireless").mkdir(parents=True)
    msg = Linux(system).configure_wifi("Office", "pw-123456")
    assert "NetworkManager" in msg
    add = next(c for c in runner.commands() if c.startswith("nmcli connection add"))
    assert "ssid Office" in add and "wifi-sec.psk pw-123456" in add and "ifname wlp2s0" in add
    assert not system.exists(paths.NETPLAN_WIFI)
