"""Command Center client loops (ARCHITECTURE §3.8).

- config loop: ``GET /device/config`` every 5 min with an ETag; applies safe fields
  (``state.apply_config``). Also tells the CC the boxd version and whether health sharing
  is on, so it can show "Reporting off". When the config's ``catalog_version`` differs
  from the box's catalog, fetches ``GET /device/catalog`` and hands it to ``on_catalog``.
- heartbeat loop: ``POST /device/heartbeat`` every 60 s, only while health sharing is on.

Both run only when ``cc_url`` is set and ``data/device.json`` exists (the box is enrolled).
Failures are logged once per distinct error and retried with backoff; the box keeps working
offline. A 401 means the device token was revoked: the loops slow down until the box is
re-enrolled (a new device.json).
"""

import asyncio
import logging
import random
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

import httpx

from boxd import __version__
from boxd.addons.registry import list_addons
from boxd.db import Database
from boxd.db.kv import get_setting
from boxd.engines.base import Engine, EngineError
from boxd.gateway.stats import GatewayStats
from boxd.models.aliases import list_aliases
from boxd.settings import Settings
from boxd.sync import state
from boxd.sync.identity import DeviceIdentity, load_identity
from boxd.system.metrics import disk_usage, lan_ip, nvidia_usage, uptime_s
from remote_deploy_shared.catalog import Catalog
from remote_deploy_shared.client import DeviceAPIError, DeviceClient, DeviceRevoked
from remote_deploy_shared.device import (
    MAX_ADDONS,
    AddonHeartbeat,
    ComponentVersions,
    Heartbeat,
    LoadedModel,
    SupportAccess,
    TunnelStatus,
)
from remote_deploy_shared.hardware import Accelerator, HardwareProfile

log = logging.getLogger("boxd.sync")

CONFIG_INTERVAL = 300.0
NOT_ENROLLED_INTERVAL = 60.0  # check for device.json again
REVOKED_INTERVAL = 1800.0
MAX_BACKOFF = 300.0
BACKOFF_BASE = 15.0


def backoff(failures: int) -> float:
    """Delay after ``failures`` failed pulls in a row: doubling, capped at MAX_BACKOFF."""
    return min(MAX_BACKOFF, BACKOFF_BASE * 2 ** min(failures, 16)) * random.uniform(0.8, 1.2)


def _error_message(e: Exception) -> str:
    # DeviceAPIError covers HTTP errors and (from the shared client) invalid responses; a
    # ValueError (pydantic ValidationError, bad JSON) escaping it is an invalid response too.
    if isinstance(e, DeviceAPIError):
        return e.message
    return f"invalid response from the Command Center ({type(e).__name__})"


class SyncService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        engine: Engine,
        hardware: HardwareProfile,
        stats: GatewayStats,
        transport: httpx.AsyncBaseTransport | None = None,
        manager: Any = None,  # ManagerClient | DevManager: tunnel + support access status
        catalog: Catalog | None = None,  # the box's current catalog (stored or seed)
    ):
        self.settings = settings
        self.manager = manager
        self.db = db
        self.engine = engine
        self.hardware = hardware
        self.stats = stats
        self.transport = transport
        self.catalog = catalog
        self.on_catalog: Callable[[Catalog], None] | None = None
        self._client: DeviceClient | None = None
        self._identity: DeviceIdentity | None = None
        self._tasks: list[asyncio.Task] = []
        self._config_now = asyncio.Event()
        self._failures = 0
        self._last_logged: str | None = None
        self.revoked = False
        self.last_config_at: float | None = None
        self.last_heartbeat_at: float | None = None
        self.last_error: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.cc_url)

    def start(self) -> None:
        if not self.configured:
            log.info("no cc_url set: Command Center sync off")
            return
        self._tasks = [
            asyncio.create_task(self._config_loop()),
            asyncio.create_task(self._heartbeat_loop()),
        ]

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        if self._client is not None:
            await self._client.aclose()

    def sync_now(self) -> None:
        """Pull config right away (health sharing toggled, config changed in the CC)."""
        self._config_now.set()

    # ── state for the control panel ──────────────────────────────────────────

    async def status(self) -> dict[str, Any]:
        identity = load_identity(self.settings.data_dir)
        async with self.db.session() as session:
            config = await state.current_config(session)
            metrics = await get_setting(session, "metrics_enabled")

        def iso(t: float | None) -> str | None:
            return datetime.fromtimestamp(t, UTC).isoformat() if t else None

        return {
            "configured": self.configured,
            "url": self.settings.cc_url,
            "enrolled": identity is not None,
            "device_id": identity.device_id if identity else None,
            "revoked": self.revoked,
            "assigned": config.assigned if config else None,
            "client_name": config.client_name if config else None,
            "config_version": config.config_version if config else None,
            "last_config_at": iso(self.last_config_at),
            "last_heartbeat_at": iso(self.last_heartbeat_at),
            "last_error": self.last_error,
            "health_sharing": metrics,
        }

    # ── one round each (the loops call these; tests call them directly) ─────

    async def _device_client(self) -> DeviceClient | None:
        identity = load_identity(self.settings.data_dir)
        if identity != self._identity:  # enrolled, re-enrolled or removed
            self.revoked = False
            self._identity = identity
            async with self.db.session() as session:  # pull a full config next time
                await state.set_state(session, state.ETAG, None)
                await session.commit()
            if self._client is not None:
                asyncio.get_running_loop().create_task(self._client.aclose())
            self._client = (
                DeviceClient(
                    self.settings.cc_url or "",
                    identity.token,
                    transport=self.transport,
                    user_agent=f"boxd/{__version__}",
                )
                if identity
                else None
            )
        return self._client

    def _failed(self, error: str) -> None:
        self.last_error = error
        if error != self._last_logged:
            self._last_logged = error
            log.warning("Command Center: %s", error)

    def _ok(self) -> None:
        if self._last_logged is not None:
            log.info("Command Center reachable again")
        self.last_error = self._last_logged = None

    async def sync_config(self) -> float:
        """Pull and apply the config. Returns the delay until the next pull."""
        client = await self._device_client()
        if client is None:
            return NOT_ENROLLED_INTERVAL
        async with self.db.session() as session:
            etag = await state.get_state(session, state.ETAG)
            metrics = await get_setting(session, "metrics_enabled")
        try:
            config, new_etag = await client.get_config(
                etag, box_version=__version__, metrics_enabled=metrics
            )
        except DeviceRevoked as e:
            self.revoked = True
            self._failed(f"device token rejected ({e.message}); re-enroll the box")
            return REVOKED_INTERVAL
        except (DeviceAPIError, ValueError) as e:
            self._failures += 1
            self._failed(_error_message(e))
            return backoff(self._failures)
        self._failures = 0
        self.revoked = False
        self._ok()
        self.last_config_at = time.time()
        if config is not None:
            async with self.db.session() as session:
                changed = await state.apply_config(session, config)
                await state.set_state(session, state.ETAG, new_etag)
                await session.commit()
            log.info("config v%s from the Command Center", config.config_version)
            if changed:
                log.info("applied Command Center defaults: %s", ", ".join(changed))
        return await self.sync_catalog(client)

    async def sync_catalog(self, client: DeviceClient) -> float:
        """Fetch the CC's catalog if the config names a version the box doesn't have."""
        async with self.db.session() as session:
            config = await state.current_config(session)
        wanted = config.catalog_version if config else None
        if not wanted or (self.catalog is not None and self.catalog.version == wanted):
            return CONFIG_INTERVAL
        try:
            catalog = await client.catalog()
        except (DeviceAPIError, ValueError) as e:
            self._failures += 1
            self._failed(f"catalog: {_error_message(e)}")
            return backoff(self._failures)
        async with self.db.session() as session:
            await state.set_state(session, state.CATALOG, catalog.model_dump(mode="json"))
            await session.commit()
        self.catalog = catalog
        if self.on_catalog is not None:
            self.on_catalog(catalog)
        log.info("model catalog %s from the Command Center", catalog.version)
        return CONFIG_INTERVAL

    async def send_heartbeat(self) -> bool:
        """One heartbeat if enrolled and health sharing is on. Returns whether one was sent."""
        client = await self._device_client()
        async with self.db.session() as session:
            metrics = await get_setting(session, "metrics_enabled")
            etag = await state.get_state(session, state.ETAG)
        if not metrics or client is None or self.revoked:
            self.stats.take()  # don't carry counts over to when sharing comes back on
            return False
        hb = await self.build_heartbeat()
        try:
            ack = await client.heartbeat(hb)
        except DeviceRevoked as e:
            self.revoked = True
            self._failed(f"device token rejected ({e.message}); re-enroll the box")
            return False
        except (DeviceAPIError, ValueError) as e:
            self._failed(_error_message(e))
            return False
        self._ok()
        self.last_heartbeat_at = time.time()
        if ack.config_etag != etag:
            self.sync_now()
        return True

    async def build_heartbeat(self) -> Heartbeat:
        """Health numbers only (SPEC §12.2): never prompts, answers, chats or traces."""
        import psutil

        s = self.settings
        engine_ok, engine_version, engine_error = True, None, None
        loaded: list[LoadedModel] = []
        installed = 0
        try:
            engine_version = await self.engine.version()
            loaded = [
                LoadedModel(name=m.name, size_bytes=m.size_bytes)
                for m in await self.engine.running()
            ]
            installed = len(await self.engine.list_installed())
        except EngineError as e:
            engine_ok, engine_error = False, e.message
        async with self.db.session() as session:
            defaults = {a.name: a.model for a in await list_aliases(session)}
            addons = [
                AddonHeartbeat(id=a.id, version=a.version, status=a.status)
                for a in await list_addons(session)
            ][:MAX_ADDONS]
        vm = psutil.virtual_memory()
        disk_total, disk_used = disk_usage(s.data_dir)
        gpus = (
            await asyncio.to_thread(nvidia_usage)
            if self.hardware.accelerator == Accelerator.cuda
            else []
        )
        traces = sum(
            p.stat().st_size for p in s.data_dir.glob(s.traces_db_path.name + "*") if p.is_file()
        )
        tunnel, support = TunnelStatus.unknown, SupportAccess.unknown
        if self.manager is not None:
            try:
                ms = await asyncio.wait_for(self.manager.status(), 10)
                tunnel, support = ms.tunnel, ms.support_access
            except Exception as e:  # box-manager down: health report still goes out
                log.debug("no box-manager status: %s", e)
        return Heartbeat(
            sent_at=datetime.now(UTC),
            versions=ComponentVersions(boxd=__version__, ollama=engine_version),
            uptime_s=uptime_s(),
            cpu_percent=psutil.cpu_percent(interval=None),
            ram_total_bytes=vm.total,
            ram_used_bytes=vm.total - vm.available,
            gpus=gpus,
            disk_total_bytes=disk_total,
            disk_used_bytes=disk_used,
            engine_ok=engine_ok,
            engine_version=engine_version,
            engine_error=engine_error,
            loaded_models=loaded,
            default_models=defaults,
            installed_models=installed,
            requests=self.stats.take(),
            trace_storage_bytes=traces,
            lan_ip=lan_ip(),
            tunnel=tunnel,
            support_access=support,
            addons=addons,
        )

    # ── loops ────────────────────────────────────────────────────────────────

    async def _config_loop(self) -> None:
        delay = 2.0
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._config_now.wait(), timeout=delay)
            self._config_now.clear()
            try:
                delay = await self.sync_config()
            except Exception:  # a bug must not stop syncing for good
                log.exception("config sync failed")
                delay = CONFIG_INTERVAL

    async def _heartbeat_loop(self) -> None:
        import psutil

        psutil.cpu_percent(interval=None)  # prime: the first reading is always 0
        await asyncio.sleep(5)
        while True:
            try:
                await self.send_heartbeat()
            except Exception:
                log.exception("heartbeat failed")
            async with self.db.session() as session:
                config = await state.current_config(session)
            await asyncio.sleep(config.heartbeat_interval_s if config else 60)
