"""``box-manager run``: the root daemon (ARCHITECTURE §4).

- Admin socket (``remote_deploy_shared.manager``): the allow-listed actions boxd may ask
  for. Owned by the ``box`` user, mode 0600. No "run command".
- Update check-in every 15 minutes (always on; box ID + versions + the latest update
  attempt): refreshes the operator's SSH keys and applies the release the CC wants, inside
  the update window (``updater.py``, SPEC §11.3).
- Remote-access retry: while Tailscale isn't set up, ask the CC for a key at each check-in.
- Health: restart failed services; refresh the console status screen (SPEC §7.5).

While an install is still running, only the socket and the status screen run.
"""

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from box_manager import __version__, paths, units
from box_manager.access import Access
from box_manager.install.state import InstallState, StateStore, StepRecord
from box_manager.manager_state import ManagerState, ManagerStateStore
from box_manager.platform.linux import Linux
from box_manager.release import installed_version, trusted_keys
from box_manager.system import CommandError, System
from box_manager.tailscale import Tailscale
from box_manager.updater import UpdateFailed, Updater, in_window, retry_delay, running_version
from remote_deploy_shared.client import DeviceAPIError, DeviceClient, DeviceRevoked
from remote_deploy_shared.detect import lan_ip
from remote_deploy_shared.device import (
    CheckinRequest,
    CheckinResponse,
    ComponentVersions,
    InstallProgress,
    InstallResult,
    StepStatus,
    SupportAccess,
    TunnelStatus,
    UpdateReport,
    UpdateState,
)
from remote_deploy_shared.manager import (
    ACTION_FAILED,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    METHODS,
    PARSE_ERROR,
    AddonLogs,
    AddonLogsRequest,
    AddonRef,
    AddonSetEnabled,
    AddonsStatus,
    ComponentState,
    ComponentStatus,
    ManagerStatus,
    Ok,
    Restart,
    SetSshPassword,
    SetWifi,
    SupportAccessAction,
    SupportSessions,
    TunnelAction,
)
from remote_deploy_shared.release import is_release_version, newer

log = logging.getLogger("box_manager")

CHECKIN_INTERVAL = 15 * 60
REVOKED_INTERVAL = 30 * 60
HEALTH_INTERVAL = 60
NO_ADDONS = "This box-manager version can't run add-ons yet: update the box."
SOON = 5.0  # check in again right after an update attempt, to report it
SERVICES = ("ollama.service", "boxd.service", "open-webui.service")


class Manager:
    def __init__(
        self,
        system: System,
        *,
        cc_transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        updater: Updater | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.sys = system
        self.linux = Linux(system)
        self.access = Access(system, self.linux)
        self.tailscale = Tailscale(system, self.linux)
        self.install_store = StateStore(system)
        self.mstore = ManagerStateStore(system)
        self.cc_transport = cc_transport
        self.sleep = sleep
        self.now = now
        self.updater = updater or Updater(system, self.linux, keys=trusted_keys(system))
        self._lock = asyncio.Lock()  # one root action at a time
        self._issue = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()  # check in now (update_now)
        self.stopping = asyncio.Event()  # exit so systemd starts the new version

    # ── state helpers ────────────────────────────────────────────────────────

    def install_state(self) -> InstallState | None:
        try:
            return self.install_store.load()
        except (ValueError, ValidationError):
            return None

    def installed(self) -> bool:
        st = self.install_state()
        return st is not None and st.result in (InstallResult.ready,
                                                InstallResult.ready_with_warnings)  # fmt: skip

    def _client(self, st: InstallState) -> DeviceClient | None:
        if not st.cc_url or not st.device_token:
            return None
        return DeviceClient(st.cc_url, st.device_token, transport=self.cc_transport,
                            user_agent=f"box-manager/{__version__}")  # fmt: skip

    # ── actions ──────────────────────────────────────────────────────────────

    def status(self) -> ManagerStatus:
        st = self.install_state()
        m = self.mstore.load()
        tunnel, ip, name = self.tailscale.status()
        components: dict[str, ComponentStatus] = {}
        if st:
            for comp in ("tailscale", "wifi", "ssh", "firewall"):
                rec = st.steps.get(comp)
                components[comp] = _component(rec, st.tailscale_error if comp == "tailscale"
                                              else None)  # fmt: skip
        if tunnel == TunnelStatus.connected:
            components["tailscale"] = ComponentStatus(state=ComponentState.ok, detail=ip or "")
        elif tunnel == TunnelStatus.off:
            components["tailscale"] = ComponentStatus(state=ComponentState.off)
        elif m.remote_access_error and "tailscale" in components:
            components["tailscale"].detail = m.remote_access_error
        ts = components.get("tailscale")
        if tunnel == TunnelStatus.unknown and ts and ts.state == ComponentState.not_set_up:
            tunnel = TunnelStatus.not_set_up  # never joined: tailscaled may not even run
        box_name = st.config.box_name if st and st.config else None
        return ManagerStatus(
            version=__version__,
            install_result=st.result if st else None,
            tunnel=tunnel,
            tailscale_ip=ip,
            tailscale_name=name,
            support_access=SupportAccess.granted
            if self.access.granted()
            else SupportAccess.revoked,
            support_key_available=bool(m.support_keys),
            components=components,
            services={u.removesuffix(".service"): self.linux.unit_state(u) for u in SERVICES},
            ssh_command=f"ssh {paths.ADMIN_USER}@{box_name}.local" if box_name else "",
            release=st.release_version if st else None,
            release_notes=m.release_notes,
            updated_at=m.updated_at,
            update=m.update,
        )

    def set_ssh_password(self, p: SetSshPassword) -> Ok:
        self.access.set_admin_password(p.password)
        return Ok(message="SSH password changed for admin.")

    def set_wifi(self, p: SetWifi) -> Ok:
        return Ok(message=self.linux.configure_wifi(p.ssid, p.password))

    def tunnel(self, p: TunnelAction) -> Ok:
        m = self.mstore.load()
        if p.action == "disconnect":
            self.tailscale.disconnect()
            m.tunnel_disconnected = True
            msg = "Tunnel off: the operator can't reach the box. Updates still work."
        else:
            self.tailscale.connect()
            m.tunnel_disconnected = False
            msg = "Tunnel connected."
        self.mstore.save(m)
        return Ok(message=msg)

    def support_access(self, p: SupportAccessAction) -> Ok:
        m = self.mstore.load()
        if p.action == "grant":
            self.access.grant(m.support_keys)
            m.support_granted = True
            msg = "Support access granted: the operator can log in with their key."
        else:
            self.access.revoke()
            m.support_granted = False
            msg = "Support access revoked."
        self.mstore.save(m)
        return Ok(message=msg)

    def support_sessions(self) -> SupportSessions:
        return SupportSessions(sessions=self.access.sessions())

    def restart(self, p: Restart) -> Ok:
        self.linux.restart(f"{p.service}.service")
        return Ok(message=f"{p.service} restarted.")

    def update_now(self) -> Ok:
        m = self.mstore.load()
        m.update_now = True
        self.mstore.save(m)
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._wake.set)
        return Ok(message="Checking in now; the release the Command Center wants (if newer) "
                          "is applied outside the update window.")  # fmt: skip

    # ── add-ons (SPEC §19.2; the runtime arrives with the next step) ────────────

    def addons_status(self) -> AddonsStatus:
        return AddonsStatus()

    def addon_logs(self, p: AddonLogsRequest) -> AddonLogs:
        raise CommandError(["add-ons"], 1, NO_ADDONS)

    def addon_restart(self, p: AddonRef) -> Ok:
        raise CommandError(["add-ons"], 1, NO_ADDONS)

    def addon_set_enabled(self, p: AddonSetEnabled) -> Ok:
        raise CommandError(["add-ons"], 1, NO_ADDONS)

    # ── socket ───────────────────────────────────────────────────────────────

    async def handle(self, raw: bytes) -> dict[str, Any]:
        """One JSON-RPC request line → response object."""
        rid: Any = None
        try:
            req = json.loads(raw)
            if not isinstance(req, dict):
                raise ValueError
        except ValueError:
            return _error(None, PARSE_ERROR, "Not a JSON object.")
        rid = req.get("id")
        method = req.get("method")
        if not isinstance(method, str):
            return _error(rid, INVALID_REQUEST, "Missing method.")
        if method not in METHODS:
            return _error(rid, METHOD_NOT_FOUND, f"Unknown method {method!r}.")
        params_model, _ = METHODS[method]
        args: list[BaseModel] = []
        if params_model is not None:
            try:
                args.append(params_model.model_validate(req.get("params") or {}))
            except ValidationError as e:
                return _error(rid, INVALID_PARAMS, e.errors()[0]["msg"])
        try:
            async with self._lock:
                result = await asyncio.to_thread(getattr(self, method), *args)
        except CommandError as e:
            return _error(rid, ACTION_FAILED, str(e))
        except Exception as e:  # never kill the daemon over one request
            log.exception("socket action %s failed", method)
            return _error(rid, ACTION_FAILED, f"{type(e).__name__}: {e}")
        return {"jsonrpc": "2.0", "id": rid, "result": result.model_dump(mode="json")}

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while line := await reader.readline():
                resp = await self.handle(line)
                writer.write(json.dumps(resp).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def start_socket(self) -> asyncio.Server:
        path = self.sys.path(paths.SOCKET)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self._on_connection, path=str(path),
                                                 limit=64 * 1024)  # fmt: skip
        path.chmod(0o600)
        if self.sys.user_exists(paths.BOX_USER):
            self.sys.chown(paths.SOCKET, paths.BOX_USER)
        return server

    # ── background work ──────────────────────────────────────────────────────

    async def checkin_once(self) -> float:
        """Returns seconds until the next check-in.

        The network calls run without ``self._lock`` (they can take ~20 s and the client's
        actions must not wait). The result is applied afterwards under the lock, to a fresh
        load of the state, touching only what the check-in owns: a "Revoke support access"
        that happened meanwhile stays revoked."""
        st = self.install_state()
        if st is None or not self.installed():
            return CHECKIN_INTERVAL
        cc = self._client(st)
        if cc is None:
            return CHECKIN_INTERVAL
        keys: list[str] | None = None
        error: str | None = None
        interval = CHECKIN_INTERVAL
        resp: CheckinResponse | None = None
        report = self.mstore.load().update
        try:
            async with cc:
                resp = await cc.checkin(CheckinRequest(versions=self.versions(st), update=report))
                keys = resp.support_keys
                await self._retry_remote_access(cc)
        except DeviceRevoked as e:
            error, interval = e.message, REVOKED_INTERVAL
        except DeviceAPIError as e:
            error = e.message
        async with self._lock:
            m = self.mstore.load()
            if keys is not None:
                m.last_checkin_at = _now()
                if keys != m.support_keys:
                    m.support_keys = keys
                    if m.support_granted:  # new / rotated operator key (fresh: not revoked)
                        await asyncio.to_thread(self._refresh_keys, m)
            m.last_checkin_error = error
            self.mstore.save(m)
        if resp is not None and await self._maybe_update(resp, st):
            return SOON
        return interval

    # ── updates (SPEC §11.3) ─────────────────────────────────────────────────

    async def _maybe_update(self, resp: CheckinResponse, st: InstallState) -> bool:
        """Apply the CC's desired release if it's newer, inside the window (or "update
        now"), and not a release that just failed (back-off). True if an attempt ran."""
        desired, current = resp.desired_release, st.release_version
        m = self.mstore.load()
        local_now = m.update_now  # boxctl update --now: also skips the failure back-off
        if not desired or desired == current or not resp.manifest_url:
            if local_now:
                await self._save_manager(update_now=False)
            return False
        if not is_release_version(desired) or not newer(desired, current):
            log.warning("not updating to %s: older than %s (no downgrades)", desired, current)
            return False
        now = self.now()
        failed_before = (
            m.update is not None
            and m.update.release == desired
            and m.update.state in (UpdateState.failed, UpdateState.rolled_back)
        )
        if failed_before and not local_now and m.update_retry_at and now < m.update_retry_at:
            return False
        if not (local_now or resp.update_now) and not in_window(resp.window, now):
            return False
        await self.apply_update(desired, resp.manifest_url, resp.signature_url, st)
        return True

    async def _save_manager(self, **fields: Any) -> None:
        async with self._lock:
            m = self.mstore.load()
            for k, v in fields.items():
                setattr(m, k, v)
            self.mstore.save(m)

    def _report(self, release: str, state: UpdateState, message: str = "") -> UpdateReport:
        return UpdateReport(release=release, state=state, message=message[:500], at=self.now())

    async def apply_update(
        self, release: str, manifest_url: str, signature_url: str | None, st: InstallState
    ) -> UpdateState:
        """Download + verify (no lock), then switch with health checks and rollback (under
        the action lock). Ends with an exit for a box-manager self-update."""
        from_release = st.release_version
        async with self._lock:
            m = self.mstore.load()
            if m.update is None or m.update.release != release:
                m.update_failures, m.update_retry_at = 0, None  # a new target: fresh back-off
            m.update = self._report(release, UpdateState.downloading)
            m.update_now = False
            self.mstore.save(m)
        log.info("updating %s → %s", from_release, release)
        assert st.hardware is not None
        try:
            plan = await asyncio.to_thread(
                self.updater.prepare, release, manifest_url, signature_url, st.hardware
            )
        except (UpdateFailed, OSError) as e:
            return await self._update_failed(release, UpdateState.failed, str(e))
        async with self._lock:
            m = self.mstore.load()
            m.update = self._report(release, UpdateState.applying, plan.summary())
            self.mstore.save(m)
            try:
                summary = await asyncio.to_thread(self.updater.apply, plan, from_release)
            except UpdateFailed as e:
                state = UpdateState.rolled_back if e.rolled_back else UpdateState.failed
                return await self._update_failed(release, state, str(e), locked=True)
            fresh = self.install_state() or st
            fresh.release_version = plan.release
            fresh.versions = self.versions(fresh)
            self.install_store.save(fresh)
            m = self.mstore.load()
            m.release_notes = plan.notes
            m.updated_at = self.now()
            self.sys.remove(paths.DOWNLOADS / release)
            if self.updater.self_update(plan, from_release):
                new = plan.changes["box-manager"][1]
                msg = f"{summary}; restarting into box-manager {new}"
                m.update = self._report(release, UpdateState.applying, msg)
                self.mstore.save(m)
                self.stopping.set()  # systemd starts the new version (Restart=always)
                return UpdateState.applying
            m.update = self._report(release, UpdateState.ok, summary)
            m.update_failures, m.update_retry_at = 0, None
            self.mstore.save(m)
        log.info("updated to %s: %s", release, summary)
        return UpdateState.ok

    async def _update_failed(
        self, release: str, state: UpdateState, message: str, locked: bool = False
    ) -> UpdateState:
        log.error("update to %s %s: %s", release, state.value, message)

        def record() -> None:
            m = self.mstore.load()
            m.update_failures += 1
            m.update_retry_at = self.now() + retry_delay(m.update_failures)
            m.update = self._report(release, state, message)
            self.mstore.save(m)

        if locked:
            record()
        else:
            async with self._lock:
                record()
        return state

    def startup(self) -> None:
        """At daemon start on an installed box: bring the units up to this version's
        (a self-update can change them) and settle a pending self-update."""
        if not self.installed():
            return
        self.linux.install_units(units.all_units())
        pending = self.updater.pending_self_update()
        if pending is None:
            return
        running = running_version() or __version__
        m = self.mstore.load()
        release = str(pending.get("release") or "")[:40] or "?"
        if running == pending.get("to"):
            m.update = self._report(release, UpdateState.ok, f"box-manager {running} running")
            m.update_failures, m.update_retry_at = 0, None
            log.info("self-update to box-manager %s confirmed", running)
        else:
            msg = f"box-manager {pending.get('to')} didn't start; back on {running}"
            m.update = self._report(release, UpdateState.rolled_back, msg)
            m.update_failures += 1
            m.update_retry_at = self.now() + retry_delay(m.update_failures)
            st = self.install_state()
            if st is not None and isinstance(pending.get("from_release"), str):
                st.release_version = pending["from_release"]
                self.install_store.save(st)
            log.error(msg)
        self.mstore.save(m)
        self.updater.clear_self_update()

    def _refresh_keys(self, m: ManagerState) -> None:
        if m.support_keys:
            self.access.grant(m.support_keys)
        else:
            self.access.revoke()

    def versions(self, st: InstallState) -> ComponentVersions:
        return ComponentVersions(
            release=st.release_version,
            box_manager=__version__,
            boxd=installed_version(self.sys, "boxd"),
            open_webui=installed_version(self.sys, "open-webui"),
            ollama=installed_version(self.sys, "ollama"),
        )

    def _save_remote_access_error(self, error: str | None) -> None:
        """Under ``self._lock``."""
        m = self.mstore.load()
        m.remote_access_error = error
        self.mstore.save(m)

    async def _retry_remote_access(self, cc: DeviceClient) -> None:
        if not self.tailscale.installed or self.mstore.load().tunnel_disconnected:
            return
        if self.tailscale.status()[0] != TunnelStatus.not_set_up:
            return
        resp = await cc.remote_access()
        join = resp.tailscale
        async with self._lock:
            if join is None:
                self._save_remote_access_error(resp.error)
                return
            if self.mstore.load().tunnel_disconnected:  # the client turned it off meanwhile
                return
            try:
                await asyncio.to_thread(self.tailscale.start_daemon)
                await asyncio.to_thread(self.tailscale.join, join)
            except CommandError as e:
                self._save_remote_access_error(str(e))
                return
            self._save_remote_access_error(None)
            _, ip, name = self.tailscale.status()
            msg = f"Joined the tailnet as {name or join.hostname} ({ip})"
            st = self.install_state()
            if st is not None:
                st.steps["tailscale"] = StepRecord(status=StepStatus.ok, message=msg)
                st.tailscale_error = None
                self.install_store.save(st)
        with contextlib.suppress(DeviceAPIError):
            await cc.progress(InstallProgress(step="tailscale", status=StepStatus.ok,
                                              message=msg))  # fmt: skip
        log.info(msg)

    def health_once(self) -> None:
        if self.installed():
            for unit in SERVICES:
                if self.linux.unit_state(unit) == "failed":
                    log.warning("%s failed; restarting", unit)
                    self.sys.run("systemctl", "reset-failed", unit, check=False)
                    self.sys.run("systemctl", "restart", unit, check=False)
        self.write_public_status()
        self.refresh_console()

    def write_public_status(self) -> ManagerStatus:
        status = self.status()
        data = status.model_dump(mode="json")
        if code := self.assign_code():
            data["assign_code"] = code  # only while unassigned (SPEC §6.2)
        self.sys.write(paths.PUBLIC_STATUS, json.dumps(data, indent=2), 0o644)
        return status

    def assign_code(self) -> str | None:
        """The code the operator types in the CC to assign this (USB-enrolled) machine:
        proof they're looking at this machine. Shown here only, never sent back."""
        st = self.install_state()
        if st is None or st.config is not None:
            return None
        return st.assign_code

    def refresh_console(self) -> None:
        text = self.console_text()
        if text != self._issue:
            self._issue = text
            self.sys.write(paths.ISSUE, text)
            self.sys.run("agetty", "--reload", check=False)

    def console_text(self) -> str:
        """The status screen above the console login prompt (SPEC §7.5)."""
        st = self.install_state()
        name = st.config.box_name if st and st.config else None
        ip = lan_ip()
        tunnel, ts_ip, _ = self.tailscale.status()
        services = " · ".join(
            f"{u.removesuffix('.service')} {self.linux.unit_state(u)}" for u in SERVICES
        )
        code = st.assign_code if st and not st.config else None
        if name:
            title = f"{name}  -  Remote Deploy AI box"
            panel = f"http://{name}.local" + (f"   (http://{ip})" if ip else "")
            chat = f"http://{name}.local:3000"
        else:
            title = "New machine, not assigned to a client yet  -  Remote Deploy"
            panel = f"http://{ip}" if ip else "-"
            chat = "-"
        ts = f"connected ({ts_ip})" if tunnel == TunnelStatus.connected else tunnel.value
        if st is None:
            release = "-"
        else:
            result = st.result.value if st.result else "installing…"
            release = f"{st.release_version or '-'}   install: {result}"
        rows = [f"  {title}", ""]
        if code:
            rows += [
                f"  Assign code:    {code}",
                "                  (type it in the Command Center when you assign this machine)",
                "",
            ]
        rows += [
            f"  Control panel:  {panel}",
            f"  Chat:           {chat}",
            f"  Services:       {services}",
            f"  Default model:  {self._default_model() or 'not set'}",
            f"  Network:        LAN {ip or 'not connected'} · Tailscale {ts.replace('_', ' ')}",
            f"  Release:        {release}",
            "",
            "  Log in as 'admin' (the client's SSH account).",
            "",
        ]
        # Values come from box.db (box-owned) and the CC: no control characters (escape
        # sequences, line breaks); agetty expands backslash escapes in issue files.
        rows = [_printable(r) for r in rows]
        return "\n".join(rows).replace("\\", "\\\\") + "\n"

    def _default_model(self) -> str | None:
        db = self.sys.path(paths.DATA / "box.db")
        try:  # box-owned directory: only a plain file (a FIFO would hang this loop)
            if not stat.S_ISREG(os.lstat(db).st_mode):
                return None
        except OSError:
            return None
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as c:
                row = c.execute("SELECT model FROM aliases WHERE name = 'assistant'").fetchone()
        except sqlite3.Error:
            return None
        return str(row[0])[:80] if row and row[0] else None

    async def _every(self, fn: Callable[[], Any], interval: float) -> None:
        while True:
            try:
                result = fn()
                if asyncio.iscoroutine(result):
                    result = await result
                wait = result if isinstance(result, (int, float)) else interval
            except Exception:
                log.exception("background task failed")
                wait = interval
            await self.sleep(wait)

    async def _checkin_loop(self) -> None:
        """Like ``_every`` but ``update_now`` wakes it early."""
        while True:
            try:
                wait = await self.checkin_once()
            except Exception:
                log.exception("check-in failed")
                wait = CHECKIN_INTERVAL
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)

    async def run(self) -> None:
        """Until ``stopping`` (a self-update: systemd restarts into the new version)."""
        self._loop = asyncio.get_running_loop()
        try:
            await asyncio.to_thread(self.startup)
        except (CommandError, OSError):
            log.exception("startup (units, self-update check) failed")
        server = await self.start_socket()
        log.info("box-manager %s listening on %s", running_version() or __version__, paths.SOCKET)
        tasks = [
            asyncio.create_task(self._checkin_loop()),
            asyncio.create_task(
                self._every(lambda: asyncio.to_thread(self.health_once), HEALTH_INTERVAL)
            ),
        ]
        try:
            async with server:
                await self.stopping.wait()
                log.info("exiting so systemd starts the new box-manager")
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _component(rec: StepRecord | None, error: str | None) -> ComponentStatus:
    if rec is None:
        return ComponentStatus(state=ComponentState.not_set_up)
    state = {
        StepStatus.ok: ComponentState.ok,
        StepStatus.warning: ComponentState.ok,
        StepStatus.failed: ComponentState.failed,
    }.get(rec.status, ComponentState.not_set_up)
    return ComponentStatus(state=state, detail=error or rec.message)


def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


def _now() -> str:
    return datetime.now(UTC).isoformat()
