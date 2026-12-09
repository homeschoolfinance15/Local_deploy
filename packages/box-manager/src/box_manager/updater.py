"""Applying a release the Command Center asked for (SPEC §11.3, ARCHITECTURE §4.3).

``prepare`` (no lock, nothing running is touched): verify the manifest's signature, download
this platform's changed components, check each SHA-256, unpack them next to the current
versions. ``apply`` (under the daemon's action lock): note which health checks pass now,
stop Open WebUI and boxd (and the other changed services), back up the databases to a
root-only directory, switch the ``current`` links, start everything, and wait until every
check that passed before passes again. Any failure there switches the links back, restores
the databases and restarts: the box ends up as it was. box-manager's own new version is
switched last (``self_update``); the daemon then exits and systemd starts the new one.

Never a downgrade: the daemon only applies a release newer than the installed one, because
database migrations only go forward (a rollback restores the pre-update copies instead).
"""

import json
import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from box_manager import health, paths
from box_manager.platform.linux import Linux
from box_manager.release import (
    ReleaseError,
    ReleaseSource,
    installed_version,
    prune,
    safe_name,
    switch,
    unpack_component,
    unpacked,
)
from box_manager.system import CommandError, System
from remote_deploy_shared.device import UpdateWindow
from remote_deploy_shared.hardware import HardwareProfile

log = logging.getLogger("box_manager.updater")

REQUIRED = ("box-manager", "boxd", "open-webui", "ollama")
# The service each component runs as (box-manager restarts itself; see self_update).
UNITS = {
    "ollama": "ollama.service",
    "boxd": "boxd.service",
    "open-webui": "open-webui.service",
    "tailscale": "tailscaled.service",
}
START_ORDER = ("ollama", "boxd", "open-webui", "tailscale")
KEEP_BACKUPS = 2
DISK_MARGIN = 512 * 1024**2
GiB = 1024**3
# A failed release is retried after 15 min, 30 min, … up to a day (or at once on "Update
# now"): a broken download isn't fetched again every check-in.
RETRY_FIRST = timedelta(minutes=15)
RETRY_MAX = timedelta(hours=24)


class UpdateFailed(Exception):
    def __init__(self, message: str, rolled_back: bool = False):
        super().__init__(message)
        self.rolled_back = rolled_back


@dataclass
class Plan:
    release: str
    notes: str
    # component → (installed version or None, new version); only what changes
    changes: dict[str, tuple[str | None, str]] = field(default_factory=dict)

    @property
    def services(self) -> list[str]:
        return [c for c in START_ORDER if c in self.changes]

    def summary(self) -> str:
        if not self.changes:
            return "no component changes"
        return ", ".join(f"{c} {old or '-'} → {new}" for c, (old, new) in self.changes.items())


def in_window(window: UpdateWindow | None, now: datetime) -> bool:
    """``now`` (aware) is inside the box's local update window. No window = any time; a
    window may cross midnight (22:00-04:00); start == end means all day. An unknown time
    zone counts as UTC."""
    if window is None:
        return True
    try:
        tz = ZoneInfo(window.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    local = now.astimezone(tz)
    minute = local.hour * 60 + local.minute
    start = int(window.start[:2]) * 60 + int(window.start[3:])
    end = int(window.end[:2]) * 60 + int(window.end[3:])
    if start == end:
        return True
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def retry_delay(failures: int) -> timedelta:
    return min(RETRY_FIRST * (2 ** min(max(failures - 1, 0), 10)), RETRY_MAX)


def running_version() -> str | None:
    """The ``manager/versions/<v>`` folder this code runs from (None outside a bundle)."""
    parts = Path(__file__).resolve().parts
    for i in range(len(parts) - 2):
        if parts[i] == "manager" and parts[i + 1] == "versions":
            return parts[i + 2]
    return None


class Updater:
    def __init__(
        self,
        system: System,
        linux: Linux,
        *,
        keys: list[str],
        release_transport: httpx.BaseTransport | None = None,
        http_transport: httpx.BaseTransport | None = None,  # boxd + Ollama (TCP)
        open_webui_transport: httpx.BaseTransport | None = None,  # else its unix socket
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        health_timeout: float = 240,
        disk_free: Callable[[Path], int] | None = None,
    ):
        self.sys = system
        self.linux = linux
        self.keys = keys
        self.release_transport = release_transport
        self.http_transport = http_transport
        self.open_webui_transport = open_webui_transport
        self.sleep = sleep
        self.clock = clock
        self.health_timeout = health_timeout
        self.disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)

    # ── prepare: download, verify, unpack (nothing running changes) ──────────

    def prepare(
        self,
        release: str,
        manifest_url: str,
        signature_url: str | None,
        hw: HardwareProfile,
    ) -> Plan:
        safe_name(release, "release version")
        src = ReleaseSource(manifest_url, keys=self.keys, signature_url=signature_url,
                            transport=self.release_transport)  # fmt: skip
        try:
            manifest = src.manifest()
            if manifest.release != release:
                raise UpdateFailed(
                    f"The manifest is release {manifest.release}, not {release} as the "
                    "Command Center said"
                )
            plan = Plan(release=release, notes=manifest.notes)
            arts = {}
            for component in (*REQUIRED, "tailscale"):
                art = src.artifact(component, hw)
                current = installed_version(self.sys, component)
                if art is None:
                    if component in REQUIRED:
                        raise UpdateFailed(f"Release {release} has no {component} build for "
                                           "this machine")  # fmt: skip
                    continue
                if component == "tailscale" and current is None:
                    continue  # never installed here: not the updater's job
                if current == art.version and unpacked(self.sys, component, art.version):
                    continue
                plan.changes[component] = (current, art.version)
                arts[component] = art
            need = sum(3 * (a.size or 0) for a in arts.values())  # archive + unpacked
            free = self.disk_free(self.sys.path(paths.INSTALL_ROOT))
            if need and free < need + DISK_MARGIN:
                raise UpdateFailed(f"Not enough disk space for release {release}: needs about "
                                   f"{_gib(need)}, {_gib(free)} free")  # fmt: skip
            downloads = self.sys.path(paths.DOWNLOADS / release)
            for component, art in arts.items():
                log.info("update %s: downloading %s %s", release, component, art.version)
                archive = src.download(art, downloads)
                unpack_component(self.sys, component, archive, art.version)
        except ReleaseError as e:
            raise UpdateFailed(str(e)) from e
        finally:
            src.close()
        return plan

    # ── apply: switch versions with health checks and rollback ───────────────

    def apply(self, plan: Plan, from_release: str | None) -> str:
        """Switch every changed service component; returns a summary. Raises UpdateFailed
        (``rolled_back`` set once something had changed and was put back)."""
        if not plan.services:
            return plan.summary()
        before = self.health()
        required = {name for name, (ok, _) in before.items() if ok} | {"boxd"}
        units = ["open-webui.service", "boxd.service"]  # stopped for a consistent backup
        units += [UNITS[c] for c in plan.services if UNITS[c] not in units]
        log.info("update %s: %s; stopping %s", plan.release, plan.summary(), " ".join(units))
        self.linux.stop(*units)
        try:
            backup = self.backup(from_release)
        except (OSError, UpdateFailed) as e:
            self._start(units)
            raise UpdateFailed(f"Backing up the databases failed: {e}") from e
        old = {c: prev for c, (prev, _) in plan.changes.items() if c in plan.services}
        try:
            for c in plan.services:
                switch(self.sys, c, plan.changes[c][1])
            self._start(units)
            self.wait_healthy(required)
        except (UpdateFailed, CommandError, OSError) as e:
            log.error("update %s failed: %s; rolling back", plan.release, e)
            self.rollback(units, old, backup)
            raise UpdateFailed(f"{e}; rolled back to {from_release or 'the previous release'}",
                               rolled_back=True) from e  # fmt: skip
        for c in plan.services:
            prune(self.sys, c, keep={plan.changes[c][1], *(v for v in [old.get(c)] if v)})
        return plan.summary()

    def rollback(self, units: list[str], old: dict[str, str | None], backup: Path) -> None:
        """Best effort, every step: a failing step is logged and the next one still runs
        (the original failure is what gets reported)."""
        steps: list[tuple[str, Callable[[], object]]] = [
            ("stop", lambda: self.linux.stop(*units)),
            *((f"switch {c}", lambda c=c, v=v: switch(self.sys, c, v)) for c, v in old.items()
              if v),
            ("restore databases", lambda: self.restore(backup)),
            ("start", lambda: self._start(units, check=False)),
            ("health", lambda: self.wait_healthy({"boxd"})),
        ]  # fmt: skip
        for name, step in steps:
            try:
                step()
            except (UpdateFailed, CommandError, OSError, ValueError) as e:
                log.error("rollback step %s: %s", name, e)

    def _start(self, units: list[str], check: bool = True) -> None:
        order = [UNITS[c] for c in START_ORDER if UNITS[c] in units]
        self.sys.run("systemctl", "start", *order, timeout=180, check=check)

    # ── database backups ─────────────────────────────────────────────────────

    def backup(self, from_release: str | None) -> Path:
        """Copy the databases (services stopped) into a new root-only backup folder."""
        files = [f for db in paths.DATABASES for f in (db, _wal(db))]
        size = sum(self._size(f) for f in files)
        free = self.disk_free(self.sys.path(paths.INSTALL_ROOT))
        if free < size + DISK_MARGIN:
            raise UpdateFailed(f"Not enough disk space to back up the databases: needs "
                               f"{_gib(size)}, {_gib(free)} free")  # fmt: skip
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        name = f"{safe_name(from_release, 'release') if from_release else 'unknown'}-{stamp}"
        folder = paths.BACKUPS / name
        self.sys.mkdir(paths.BACKUPS, 0o700)
        self.sys.mkdir(folder, 0o700)
        saved = []
        for f in files:
            if self.sys.copy_out(f, folder / _backup_name(f)):
                saved.append(str(f))
        self.sys.write(folder / "backup.json", json.dumps({"files": saved}, indent=2), 0o600)
        self._prune_backups()
        log.info("databases backed up to %s", folder)
        return PurePosixPath(folder)  # type: ignore[return-value]

    def restore(self, folder: Path) -> None:
        saved = set(json.loads(self.sys.read(PurePosixPath(folder) / "backup.json") or "{}")
                    .get("files", []))  # fmt: skip
        for db in paths.DATABASES:
            for f in (db, _wal(db), PurePosixPath(f"{db}-shm")):
                if str(f) in saved:
                    self.sys.copy_in(PurePosixPath(folder) / _backup_name(f), f, 0o600,
                                     paths.BOX_USER)  # fmt: skip
                else:
                    self.sys.unlink_in(f)  # made by the failed version: not ours to keep
        log.info("databases restored from %s", folder)

    def _size(self, f: PurePosixPath) -> int:
        try:
            p = self.sys.path(f)
            return p.lstat().st_size if p.is_file() and not p.is_symlink() else 0
        except OSError:
            return 0

    def _prune_backups(self) -> None:
        root = self.sys.path(paths.BACKUPS)
        folders = sorted((d for d in root.iterdir() if d.is_dir() and not d.is_symlink()),
                         key=lambda d: d.name.rsplit("-", 1)[-1])  # fmt: skip
        for d in folders[:-KEEP_BACKUPS]:
            shutil.rmtree(d)

    # ── health ───────────────────────────────────────────────────────────────

    def health(self) -> dict[str, tuple[bool, str]]:
        """boxd, Ollama, Open WebUI, and one chat through the gateway (SPEC §11.3 step 4)."""
        sock = self.sys.path(paths.OPEN_WEBUI_SOCKET)
        checks = {c.name: (c.ok, c.detail) for c in health.check_all(
            transport=self.http_transport, open_webui_socket=sock,
            open_webui=self.open_webui_transport)}  # fmt: skip
        checks["chat"] = self._selftest() if checks["boxd"][0] else (False, "boxd is down")
        return checks

    def _selftest(self) -> tuple[bool, str]:
        r = self.sys.run(
            "runuser", "-u", paths.BOX_USER, "--", str(paths.boxd_bin()), "selftest",
            "--config", str(paths.BOXD_SETTINGS), check=False, timeout=300,
        )  # fmt: skip
        try:
            result = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return False, (r.stderr or r.stdout).strip()[-200:] or f"exit {r.returncode}"
        return bool(result.get("ok")), str(result.get("detail") or "")[:200]

    def wait_healthy(self, required: set[str]) -> None:
        deadline = self.clock() + self.health_timeout
        while True:
            checks = self.health()
            failing = {n: checks[n][1] for n in sorted(required) if not checks.get(n, (0,))[0]}
            if not failing:
                return
            if self.clock() > deadline:
                detail = "; ".join(f"{n}: {d or 'failing'}" for n, d in failing.items())
                raise UpdateFailed(f"Health check failed after the switch ({detail})")
            self.sleep(5)

    # ── box-manager itself (SPEC §11.3 step 5) ───────────────────────────────

    def self_update(self, plan: Plan, from_release: str | None) -> bool:
        """Point ``manager/current`` at the new version, keeping the old one as
        ``manager/previous`` with a pending marker. The caller then exits; systemd starts
        the new version, which confirms at startup (``Manager.startup``). If it can't start,
        systemd's OnFailure unit switches back (units.box_manager_rollback)."""
        change = plan.changes.get("box-manager")
        if change is None:
            return False
        old, new = change
        if old:
            self.sys.symlink(paths.MANAGER_PREVIOUS, f"versions/{old}")
        marker = {"from": old, "to": new, "release": plan.release, "from_release": from_release}
        self.sys.write(paths.SELF_UPDATE_PENDING, json.dumps(marker), 0o600)
        switch(self.sys, "box-manager", new)
        prune(self.sys, "box-manager", keep={new, *([old] if old else [])})
        log.info("box-manager %s → %s: restarting into the new version", old, new)
        return True

    def pending_self_update(self) -> dict | None:
        raw = self.sys.read(paths.SELF_UPDATE_PENDING)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return data if isinstance(data, dict) else None

    def clear_self_update(self) -> None:
        self.sys.remove(paths.SELF_UPDATE_PENDING)


def _wal(db: PurePosixPath) -> PurePosixPath:
    return PurePosixPath(f"{db}-wal")


def _backup_name(f: PurePosixPath) -> str:
    return f.name if f.parent == paths.DATA else f"{f.parent.name}__{f.name}"


def _gib(n: int) -> str:
    return f"{n / GiB:.1f} GiB"
