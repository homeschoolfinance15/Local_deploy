"""The install chain (SPEC §6.3). Every step is idempotent; finished steps are skipped when
an install resumes (after a reboot, a failure, or a re-run of the same command).

Required steps stop the install when they fail (result ``failed``; re-running resumes
there). Optional ones never stop it; they end as ``warning`` / ``failed`` / ``skipped`` and
the result is ``ready_with_warnings``. box-manager's daemon retries the optional ones that
can be retried (remote access).
"""

import asyncio
import json
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from box_manager import __version__, health, paths, units
from box_manager.access import Access
from box_manager.install.state import InstallState, StateStore, StepRecord
from box_manager.manager_state import ManagerStateStore
from box_manager.platform.linux import Linux
from box_manager.release import ReleaseError, ReleaseSource, install_component, trusted_keys
from box_manager.system import CommandError, System
from box_manager.tailscale import Tailscale
from remote_deploy_shared.catalog import CATEGORY_ALIASES
from remote_deploy_shared.client import DeviceAPIError, DeviceClient
from remote_deploy_shared.detect import detect_hardware
from remote_deploy_shared.device import (
    ComponentVersions,
    EnrollRequest,
    InstallProgress,
    InstallResult,
    StepStatus,
)
from remote_deploy_shared.hardware import HardwareProfile


@dataclass(frozen=True)
class Step:
    name: str
    required: bool = False


STEPS = [
    Step("detect", required=True),
    Step("enroll", required=True),
    Step("layout", required=True),
    Step("release", required=True),
    # After release: its NVIDIA driver reboot resumes through /opt/…/manager/current.
    Step("prerequisites"),
    Step("services", required=True),
    Step("always_on", required=True),
    Step("assignment", required=True),
    Step("hostname"),
    Step("tailscale"),
    Step("wifi"),
    Step("ssh"),
    Step("firewall"),
    Step("admin_user", required=True),
    Step("models", required=True),  # the default chat model; the others are optional
    Step("self_test", required=True),
]
RELEASE_COMPONENTS = ("box-manager", "boxd", "open-webui", "ollama")  # required
OPTIONAL_COMPONENTS = ("tailscale",)


class StepFailed(Exception):
    pass


class Outcome:
    def __init__(self, message: str, status: StepStatus = StepStatus.ok):
        self.message = message
        self.status = status


class Reboot(Exception):
    """The step needs a reboot; the resume unit continues the install afterwards."""


@dataclass
class Env:
    """Things tests replace."""

    detect: Callable[[], HardwareProfile]
    cc_transport: httpx.AsyncBaseTransport | None = None
    http_transport: httpx.AsyncBaseTransport | None = None  # Ollama / boxd (TCP)
    open_webui_transport: httpx.AsyncBaseTransport | None = None  # else its unix socket
    release_transport: httpx.BaseTransport | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    out: Callable[[str], None] = lambda line: print(line, flush=True)  # journal, pipes
    hostname: Callable[[], str] = socket.gethostname
    poll_interval: float = 30.0
    wait_timeout: float = 120.0  # services coming up


def default_env(system: System) -> Env:
    return Env(detect=lambda: detect_hardware(system.path(paths.INSTALL_ROOT)))


ICONS = {
    StepStatus.ok: "✓",
    StepStatus.warning: "!",
    StepStatus.failed: "✗",
    StepStatus.skipped: "-",
    StepStatus.running: "…",
}


class Installer:
    def __init__(self, system: System, state: InstallState, env: Env | None = None):
        self.sys = system
        self.state = state
        self.env = env or default_env(system)
        self.store = StateStore(system)
        self.linux = Linux(system)
        self.access = Access(system, self.linux)
        self.tailscale = Tailscale(system, self.linux)
        self._cc: DeviceClient | None = None
        self._unsent: list[InstallProgress] = []

    # ── running ──────────────────────────────────────────────────────────────

    async def run(self) -> InstallResult:
        self.state.reboot_pending = False
        self.state.result = None
        self.save()
        try:
            for step in STEPS:
                if self.state.done(step.name):
                    continue
                if not await self._run_step(step):
                    return await self._finish(InstallResult.failed)
            warnings = self.state.warnings()
            return await self._finish(
                InstallResult.ready_with_warnings if warnings else InstallResult.ready
            )
        except Reboot:
            return InstallResult.failed  # not finished; resumes after the reboot
        finally:
            if self._cc:
                await self._cc.aclose()

    async def _run_step(self, step: Step) -> bool:
        await self._report(InstallProgress(step=step.name, status=StepStatus.running,
                                           required=step.required))  # fmt: skip
        try:
            outcome = await getattr(self, f"step_{step.name}")()
        except Reboot:
            raise
        except (StepFailed, CommandError, ReleaseError, DeviceAPIError, OSError) as e:
            outcome = Outcome(str(e) or type(e).__name__, StepStatus.failed)
        except (httpx.HTTPError, ValueError) as e:  # ValueError: an invalid CC/Ollama answer
            outcome = Outcome(f"{type(e).__name__}: {e}", StepStatus.failed)
        self.state.steps[step.name] = StepRecord(
            status=outcome.status, message=outcome.message, required=step.required
        )
        self.save()
        self.env.out(f"  {ICONS[outcome.status]} {step.name}: {outcome.message}")
        await self._report(InstallProgress(step=step.name, status=outcome.status,
                                           message=outcome.message[:2000],
                                           required=step.required))  # fmt: skip
        return not (step.required and outcome.status == StepStatus.failed)

    async def _finish(self, result: InstallResult) -> InstallResult:
        self.state.result = result
        if result != InstallResult.failed:
            self._wipe_secrets()
            self.linux.disable("remote-deploy-install.service")
            self.sys.remove(paths.SYSTEMD / "remote-deploy-install.service")
            self.sys.remove(paths.DOWNLOADS)
        self.save()
        await self._report(InstallProgress(step="report", status=StepStatus.ok, result=result))
        return result

    def _wipe_secrets(self) -> None:
        """The CC deletes them at Ready too (SPEC §6.3 step 13)."""
        cfg = self.state.config
        if cfg:
            cfg.admin_temp_password = None
            if cfg.wifi:
                cfg.wifi.password = ""
        self.state.tailscale = None
        self.state.secrets_wiped = True

    def save(self) -> None:
        self.store.save(self.state)

    # ── CC ───────────────────────────────────────────────────────────────────

    def _client(self) -> DeviceClient | None:
        if not self.state.cc_url:
            return None
        if self._cc is None:
            self._cc = DeviceClient(
                self.state.cc_url, self.state.device_token,
                transport=self.env.cc_transport, user_agent=f"box-manager/{__version__}",
            )  # fmt: skip
        return self._cc

    async def _report(self, p: InstallProgress) -> None:
        """Best effort: the install never waits for the CC. Steps before enrollment are
        sent once there's a token."""
        if not self.state.device_token or not self.state.cc_url:
            if p.status != StepStatus.running:
                self._unsent.append(p)
            return
        cc = self._client()
        assert cc is not None
        for item in [*self._unsent, p]:
            try:
                await cc.progress(item)
            except DeviceAPIError as e:
                self.env.out(f"    (Command Center didn't get the progress update: {e.message})")
                break
        self._unsent.clear()

    # ── steps ────────────────────────────────────────────────────────────────

    async def step_detect(self) -> Outcome:
        hw = self.env.detect()
        self.state.hardware = hw
        gpu = ", ".join(hw.gpu_names) or "no GPU"
        mem = hw.ram_bytes / 1024**3
        return Outcome(
            f"{hw.os} {hw.arch}, {hw.accelerator}, {gpu}, {mem:.0f} GB "
            f"{'unified memory' if hw.unified_memory else 'RAM'}"
        )

    async def step_enroll(self) -> Outcome:
        st = self.state
        if st.mode == "local":
            return Outcome("Local mode: no Command Center", StepStatus.skipped)
        if st.device_token:
            return Outcome(f"Already enrolled as {st.device_id}")
        assert st.hardware is not None and st.cc_url
        st.hostname_at_enroll = self.env.hostname()
        async with DeviceClient(st.cc_url, transport=self.env.cc_transport,
                                user_agent=f"box-manager/{__version__}") as cc:  # fmt: skip
            resp = await cc.enroll(
                EnrollRequest(
                    claim_code=st.claim_code,
                    enrollment_key=st.enrollment_key,
                    hardware=st.hardware,
                    hostname=st.hostname_at_enroll,
                    versions=ComponentVersions(box_manager=__version__),
                )
            )
        st.device_id, st.device_token = resp.device_id, resp.device_token
        st.config, st.tailscale, st.tailscale_error = (
            resp.config,
            resp.tailscale,
            resp.tailscale_error,
        )
        st.assign_code = resp.assign_code if resp.config is None else None
        st.claim_code = st.enrollment_key = None
        self.save()
        for w in resp.warnings:
            self.env.out(f"    warning: {w}")
        if st.config is None:
            return Outcome(f"Enrolled as {st.device_id}: new machine, waiting for assignment")
        return Outcome(f"Enrolled as {st.config.box_name} for {st.config.client_name}")

    async def step_prerequisites(self) -> Outcome:
        notes = []
        if self.linux.nvidia_gpu_present() and not self.linux.nvidia_driver_working():
            if self.linux.is_dgx_os():
                raise StepFailed("NVIDIA GPU found but nvidia-smi fails (DGX OS driver issue)")
            self.env.out("    Installing the NVIDIA driver (several minutes)…")
            self.linux.install_nvidia_driver()
            self.state.steps["prerequisites"] = StepRecord(
                status=StepStatus.ok, message="NVIDIA driver installed; rebooted"
            )
            await self._reboot("Rebooting to load the NVIDIA driver; the install continues")
        hw = self.state.hardware
        if hw and hw.accelerator == "rocm" and not self.linux.amd_kfd_present():
            return Outcome("AMD GPU found but /dev/kfd is missing (ROCm)", StepStatus.warning)
        if self.linux.nvidia_gpu_present():
            notes.append("NVIDIA driver working")
        return Outcome(", ".join(notes) or "Nothing to install")

    async def _reboot(self, message: str) -> None:
        exe = paths.box_manager_bin()
        if not self.sys.exists(exe):  # the resume unit would fail with 203/EXEC
            raise StepFailed(f"Can't reboot and resume: {exe} isn't installed yet")
        self.linux.install_units({"remote-deploy-install.service": units.install_resume()})
        self.sys.run("systemctl", "enable", "remote-deploy-install.service")
        self.state.reboot_pending = True
        self.save()
        await self._report(InstallProgress(step="prerequisites", status=StepStatus.ok,
                                           message=message))  # fmt: skip
        self.env.out(f"  {message}")
        self.sys.run("systemctl", "reboot")
        raise Reboot

    async def step_layout(self) -> Outcome:
        self.linux.ensure_service_user()
        self.sys.mkdir(paths.INSTALL_ROOT, 0o755)
        self.sys.mkdir(paths.DATA, 0o750, owner=paths.BOX_USER)
        self.sys.mkdir(paths.MODELS, 0o755, owner=paths.BOX_USER)
        self.sys.mkdir(paths.STATE, 0o700)
        self._write_identity()
        return Outcome(f"{paths.INSTALL_ROOT}, service user '{paths.BOX_USER}'")

    def _write_identity(self) -> None:
        if self.state.device_token:
            body = json.dumps(
                {"device_id": self.state.device_id, "device_token": self.state.device_token}
            )
            self.sys.write(paths.DEVICE_IDENTITY, body, 0o600, owner=paths.BOX_USER)

    async def step_release(self) -> Outcome:
        hw = self.state.hardware
        assert hw is not None
        src = ReleaseSource(self.state.release, keys=trusted_keys(self.sys),
                            transport=self.env.release_transport)  # fmt: skip
        try:
            manifest = src.manifest()
            installed, missing_optional = {}, []
            for component in RELEASE_COMPONENTS + OPTIONAL_COMPONENTS:
                art = src.artifact(component, hw)
                if art is None:
                    if component in OPTIONAL_COMPONENTS:
                        missing_optional.append(component)
                        continue
                    raise StepFailed(f"The release has no {component} build for this machine")
                self.env.out(f"    {component} {art.version}")
                archive = await asyncio.to_thread(src.download, art, self.sys.path(paths.DOWNLOADS))
                await asyncio.to_thread(
                    install_component, self.sys, component, archive, art.version
                )
                installed[component] = art.version
        finally:
            src.close()
        self.state.release_version = manifest.release
        self.state.signature_checked = src.signature_key is not None
        self.state.versions = ComponentVersions(
            release=manifest.release,
            boxd=installed.get("boxd"),
            box_manager=installed.get("box-manager"),
            open_webui=installed.get("open-webui"),
            ollama=installed.get("ollama"),
        )
        for cmd in ("box-manager", "boxctl"):  # on PATH for admin/support and the docs
            self.sys.symlink(f"/usr/local/bin/{cmd}", paths.current("box-manager") / "bin" / cmd)
        parts = ", ".join(f"{k} {v}" for k, v in installed.items())
        msg = f"Release {manifest.release}: {parts}"
        if missing_optional:
            msg += f" (not in this release: {', '.join(missing_optional)})"
        msg += f"; signed (key {src.signature_key})"
        return Outcome(msg)

    def _boxd_settings(self) -> str:
        cfg = self.state.config
        lines = [
            "# Written by box-manager. boxd settings (see boxd/settings.py).",
            f'box_name = "{cfg.box_name if cfg else "box"}"',
            f'data_dir = "{paths.DATA}"',
            f'manager_socket = "{paths.SOCKET}"',
        ]
        if self.state.cc_url:
            lines.append(f'cc_url = "{self.state.cc_url}"')
        return "\n".join(lines) + "\n"

    async def step_services(self) -> Outcome:
        self.sys.write(paths.BOXD_SETTINGS, self._boxd_settings(), 0o640, owner=paths.BOX_USER)
        self.linux.install_units(units.all_units())
        self.linux.enable_now(*units.SERVICES)
        # Pick up a new release on a re-run (enable --now doesn't restart running units).
        self.linux.restart("ollama.service", "boxd.service", "open-webui.service")
        await self._wait_http("Ollama", "http://127.0.0.1:11434/api/version")
        await self._wait_http("boxd", "http://127.0.0.1:80/healthz")
        return Outcome("ollama, boxd, open-webui, box-manager enabled and running")

    async def _wait_http(
        self,
        name: str,
        url: str,
        within: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        deadline = time.monotonic() + (within or self.env.wait_timeout)
        last = ""
        transport = transport or self.env.http_transport
        async with httpx.AsyncClient(timeout=5, transport=transport) as c:
            while True:
                try:
                    r = await c.get(url)
                    if r.status_code == 200:
                        return
                    last = f"HTTP {r.status_code}"
                except httpx.HTTPError as e:
                    last = type(e).__name__
                if time.monotonic() > deadline:
                    raise StepFailed(f"{name} didn't come up ({last})")
                await self.env.sleep(2)

    async def step_always_on(self) -> Outcome:
        warnings = self.linux.always_on()
        msg = "Sleep off, journald capped, security updates on, kernel + driver held"
        if warnings:
            return Outcome(f"{msg}; {'; '.join(warnings)}", StepStatus.warning)
        return Outcome(msg)

    async def step_assignment(self) -> Outcome:
        st = self.state
        if st.config is None:
            cc = self._client()
            assert cc is not None
            told = False
            while st.config is None:
                try:
                    st.config = await cc.box_config()
                except DeviceAPIError as e:
                    if e.code != "not_assigned":
                        self.env.out(f"    (Command Center: {e.message}; retrying)")
                    elif not told:
                        told = True
                        msg = "Waiting for the operator to assign this machine to a client"
                        self.env.out(f"    {msg}…")
                        self._show_assign_code()
                        # Not the assign code: the CC must only learn it from the operator.
                        await self._report(InstallProgress(step="assignment",
                                                           status=StepStatus.running,
                                                           message=msg, required=True))  # fmt: skip
                    await self.env.sleep(self.env.poll_interval)
            st.assign_code = None
            self.save()
            if self.sys.write(
                paths.BOXD_SETTINGS, self._boxd_settings(), 0o640, owner=paths.BOX_USER
            ):
                self.linux.restart("boxd.service")
        cfg = st.config
        return Outcome(f"{cfg.box_name} for {cfg.client_name}")

    def _show_assign_code(self) -> None:
        code = self.state.assign_code
        if not code:
            return
        bar = "    " + "=" * 72
        self.env.out(bar)
        self.env.out(f"    Assign code: {code} — type it in the Command Center when you "
                     "assign this machine")  # fmt: skip
        self.env.out(bar)

    async def step_hostname(self) -> Outcome:
        assert self.state.config
        name = self.state.config.box_name
        self.linux.set_hostname(name)
        self.linux.enable_mdns()
        return Outcome(f"{name}.local")

    async def step_tailscale(self) -> Outcome:
        if not self.tailscale.installed:
            return Outcome("Tailscale isn't in this release", StepStatus.skipped)
        self.tailscale.start_daemon()
        join = self.state.tailscale
        if join is None and self.state.cc_url:
            cc = self._client()
            assert cc is not None
            resp = await cc.remote_access()
            join, self.state.tailscale_error = resp.tailscale, resp.error
        if join is None:
            why = self.state.tailscale_error or "Remote access not set up: no Tailscale key"
            return Outcome(why, StepStatus.skipped)
        self.state.tailscale = None  # single-use, whatever happens next
        self.save()
        self.tailscale.join(join)
        state, ip, name = self.tailscale.status()
        return Outcome(f"Joined the tailnet as {name or join.hostname} ({ip or state})")

    async def step_wifi(self) -> Outcome:
        wifi = self.state.config.wifi if self.state.config else None
        if wifi is None:
            return Outcome("Ethernet only (no Wi-Fi in the order)")  # not a warning
        if self.state.secrets_wiped:
            return Outcome("The Wi-Fi password was deleted at Ready; the client can set "
                           "Wi-Fi in Settings", StepStatus.skipped)  # fmt: skip
        return Outcome(self.linux.configure_wifi(wifi.ssid, wifi.password))

    async def step_ssh(self) -> Outcome:
        cfg = self.state.config
        assert cfg
        self.access.setup_accounts()
        mstore = ManagerStateStore(self.sys)
        mstate = mstore.load()
        mstate.support_keys = cfg.support_keys
        granted = cfg.settings.support_access and bool(cfg.support_keys)
        if granted:
            self.access.grant(cfg.support_keys)
        mstate.support_granted = granted
        mstore.save(mstate)
        note = "support access granted" if granted else "support access not granted"
        if cfg.settings.support_access and not cfg.support_keys:
            note = "support access wanted, but the CC has no operator key"
            return Outcome(f"admin, support, support-ro; {note}", StepStatus.warning)
        return Outcome(f"admin, support, support-ro; {note}")

    async def step_firewall(self) -> Outcome:
        self.linux.firewall()
        return Outcome("Private networks: SSH, 80, 3000, mDNS; Tailscale: SSH; rest blocked")

    def _boxd(self, *args: str, input: str | None = None, check: bool = True):
        return self.sys.run(
            "runuser", "-u", paths.BOX_USER, "--", str(paths.boxd_bin()), *args,
            "--config", str(paths.BOXD_SETTINGS), input=input, check=check, timeout=600,
        )  # fmt: skip

    async def step_admin_user(self) -> Outcome:
        cfg = self.state.config
        assert cfg
        r = self._boxd(
            "users", "create", cfg.admin_email, "--admin", "--password-stdin", "--if-no-admin",
            input=(cfg.admin_temp_password or "") + "\n",
        )  # fmt: skip
        if "already exists" in r.stdout:
            return Outcome("An admin already exists (reinstall); kept")
        if not cfg.admin_temp_password:
            return Outcome(
                f"{cfg.admin_email} created with a random password (the CC had none): "
                "reset it with boxd users reset-password",
                StepStatus.warning,
            )
        return Outcome(f"{cfg.admin_email}, temporary password from the setup card")

    async def step_models(self) -> Outcome:
        cfg = self.state.config
        assert cfg
        chat = cfg.models.defaults.get("chat")
        problems = []
        for ref in cfg.models.preload:
            try:
                await self._pull(ref)
            except (StepFailed, httpx.HTTPError) as e:
                if ref == chat:
                    raise StepFailed(f"Default chat model {ref}: {e}") from e
                problems.append(f"{ref}: {e}")
        for category, ref in cfg.models.defaults.items():
            if any(p.startswith(f"{ref}:") for p in problems):
                continue
            alias = CATEGORY_ALIASES[category]
            self._boxd("aliases", "set", alias, ref, "--category", str(category))
        done = ", ".join(cfg.models.preload)
        if problems:
            return Outcome(f"{done}; failed: {'; '.join(problems)}", StepStatus.warning)
        return Outcome(f"{done}; defaults set")

    async def _pull(self, ref: str) -> None:
        """``POST /api/pull`` with progress lines, reported every 10 %."""
        last_pct = -10
        timeout = httpx.Timeout(60, read=600)
        body = {"model": ref, "stream": True}
        async with (
            httpx.AsyncClient(timeout=timeout, transport=self.env.http_transport) as c,
            c.stream("POST", "http://127.0.0.1:11434/api/pull", json=body) as r,
        ):
            if r.status_code != 200:
                raise StepFailed(f"Ollama answered HTTP {r.status_code}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    raise StepFailed(
                        f"Ollama sent an invalid progress line: {line[:100]}"
                    ) from None
                if err := msg.get("error"):
                    raise StepFailed(err)
                total, done = msg.get("total"), msg.get("completed")
                numbers = all(isinstance(x, (int, float)) for x in (total, done))
                if not (numbers and total and done) or int(100 * done / total) < last_pct + 10:
                    continue
                last_pct = int(100 * done / total)
                text = f"Downloading {ref}: {last_pct}%"
                self.env.out(f"    {text}")
                progress = InstallProgress(
                    step="models", status=StepStatus.running, message=text, required=True
                )
                await self._report(progress)

    async def step_self_test(self) -> Outcome:
        r = self._boxd("selftest", check=False)
        try:
            result = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            result = {"ok": False, "detail": (r.stderr or r.stdout).strip()[-300:]}
        if not result.get("ok"):
            raise StepFailed(f"Chat through the gateway failed: {result.get('detail')}")
        msg = f"Chat through the gateway OK ({result.get('latency_ms')} ms)"
        try:
            # Open WebUI listens on a unix socket only (no TCP port for local processes).
            sock = str(self.sys.path(paths.OPEN_WEBUI_SOCKET))
            transport = self.env.open_webui_transport or httpx.AsyncHTTPTransport(uds=sock)
            await self._wait_http("Open WebUI", f"{health.OPEN_WEBUI_URL}/health", within=180,
                                  transport=transport)  # fmt: skip
        except StepFailed as e:
            return Outcome(f"{msg}; {e}", StepStatus.warning)
        return Outcome(f"{msg}; Open WebUI healthy")
