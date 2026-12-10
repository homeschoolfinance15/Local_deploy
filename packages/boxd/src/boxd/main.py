"""FastAPI app factory. The lifespan migrates the databases, opens the engine, starts the
trace recorder, and pins the default models in memory."""

import asyncio
import itertools
import logging
from contextlib import asynccontextmanager, suppress
from functools import partial

import httpx
from fastapi import FastAPI

from boxd import __version__, gateway
from boxd.assistants.usage import UsageCounter
from boxd.chatgate.openwebui import SocketPathTooLong, ensure_open_webui
from boxd.chatgate.owui_sync import OpenWebUISync
from boxd.db import TRACES_MIGRATIONS_DIR, Database, migrate
from boxd.engines import Engine, EngineError, make_engine
from boxd.gateway.stats import GatewayStats
from boxd.manager_client import DevManager, ManagerClient, make_manager
from boxd.models.aliases import load_missing_defaults
from boxd.models.catalog import seed_catalog
from boxd.models.jobs import JobManager
from boxd.models.upload import clear_leftovers
from boxd.settings import Settings
from boxd.sync.service import SyncService
from boxd.sync.state import stored_catalog
from boxd.system.hardware import detect_hardware
from boxd.traces.recorder import Recorder
from boxd.ui.headers import PANEL_HEADERS, SecurityHeaders
from boxd.ui.routes import api as ui_api
from boxd.ui.routes import health, install_static
from remote_deploy_shared import HardwareProfile

log = logging.getLogger("boxd")


# Retry soon after boot (Ollama may start after boxd), then check periodically so the
# default models are re-pinned if Ollama restarts.
KEEP_LOADED_DELAYS = (0, 2, 5, 10, 20)
KEEP_LOADED_INTERVAL = 30.0


async def keep_defaults_loaded(db: Database, engine: Engine) -> None:
    """Background task: keep every alias target loaded and pinned. Never raises.

    Each distinct problem is logged once, not on every check.
    """
    errors: dict[str, str] = {}  # model (or "" for the engine itself) -> last logged error

    def failed(key: str, message: str, what: str) -> None:
        if errors.get(key) != message:
            errors[key] = message
            log.warning("%s: %s", what, message)

    for attempt in itertools.count():
        delay = KEEP_LOADED_DELAYS[attempt] if attempt < len(KEEP_LOADED_DELAYS) else None
        await asyncio.sleep(KEEP_LOADED_INTERVAL if delay is None else delay)
        try:
            async with db.session() as session:
                results = await load_missing_defaults(session, engine)
        except EngineError as e:
            failed("", e.message, "engine unreachable")
            continue
        except Exception:  # a bug here must not stop the task for good
            log.exception("checking default models failed")
            continue
        if errors.pop("", None) is not None:
            log.info("engine reachable again")
        for model, error in results.items():
            if error is None:
                errors.pop(model, None)
                log.info("pinned default model %s", model)
            else:
                failed(model, error, f"could not load default model {model}")


def create_app(
    settings: Settings,
    engine: Engine | None = None,
    hardware: HardwareProfile | None = None,
    cc_transport: httpx.AsyncBaseTransport | None = None,
    manager: "ManagerClient | DevManager | None" = None,
    owui_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """``engine`` / ``hardware`` override detection; ``cc_transport`` routes Command Center
    calls, ``owui_transport`` the Open WebUI sync's calls, and ``manager`` replaces the
    box-manager socket client (tests)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await asyncio.to_thread(migrate, settings.box_db_path)
        await asyncio.to_thread(migrate, settings.traces_db_path, TRACES_MIGRATIONS_DIR)
        app.state.db = Database(settings.box_db_path)
        app.state.traces = Database(settings.traces_db_path)
        app.state.recorder = Recorder(app.state.traces, app.state.db)
        app.state.recorder.start()
        app.state.usage = UsageCounter(app.state.db)
        app.state.usage.start()
        try:
            async with app.state.db.session() as session:
                await ensure_open_webui(settings, session)
        except SocketPathTooLong as e:
            log.error("%s", e)
        except Exception:  # the control panel and API still work without Chat
            log.exception("could not prepare Open WebUI's configuration")
        app.state.engine = engine or make_engine(settings)
        async with app.state.db.session() as session:
            app.state.catalog = await stored_catalog(session) or seed_catalog()
        app.state.hardware = hardware or await asyncio.to_thread(detect_hardware, settings.data_dir)
        await asyncio.to_thread(clear_leftovers, settings.data_dir)
        app.state.jobs = JobManager(app.state.db, app.state.engine)
        pinning = asyncio.create_task(keep_defaults_loaded(app.state.db, app.state.engine))
        app.state.sync = SyncService(
            settings,
            app.state.db,
            app.state.engine,
            app.state.hardware,
            app.state.gateway_stats,
            transport=cc_transport,
            manager=app.state.manager,
            catalog=app.state.catalog,
        )
        app.state.sync.on_catalog = partial(setattr, app.state, "catalog")
        app.state.sync.start()
        app.state.owui_sync = OpenWebUISync(settings, app.state.db, transport=owui_transport)
        app.state.owui_sync.start()
        app.state.jobs.on_new_alias = app.state.owui_sync.request
        try:
            yield
        finally:
            # Wait for cancelled tasks to unwind before disposing the DB: disposing
            # while one is mid-query can deadlock aiosqlite's worker thread.
            pinning.cancel()
            with suppress(asyncio.CancelledError):
                await pinning
            await app.state.sync.aclose()
            await app.state.owui_sync.aclose()
            await app.state.jobs.aclose()
            await app.state.usage.aclose()  # writes the last counts
            await app.state.recorder.aclose()  # writes what's queued, then stops its tasks
            await app.state.engine.aclose()
            await app.state.traces.dispose()
            await app.state.db.dispose()

    app = FastAPI(title="boxd", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.gateway_stats = GatewayStats()
    app.state.manager = manager or make_manager(settings)
    gateway.install(app)
    app.include_router(ui_api)
    app.include_router(health)
    install_static(app, settings.static_dir)
    app.add_middleware(SecurityHeaders, headers=PANEL_HEADERS)  # no framing
    return app
