"""Backend for box-ui (``/api/ui``), health check, and serving the built React app."""

from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from boxd import __version__
from boxd.engines.base import EngineError
from boxd.sync.state import current_config, effective_flags
from boxd.ui import (
    access_routes,
    addons_routes,
    apps_routes,
    assistants_routes,
    auth_routes,
    groups_routes,
    models_routes,
    settings_routes,
    traces_routes,
    whats_new_routes,
)
from boxd.ui.deps import csrf_guard

# Every /api/ui route needs the CSRF header on mutating requests; routers add their own
# login / admin requirements.
api = APIRouter(prefix="/api/ui", dependencies=[Depends(csrf_guard)])


@api.get("/info")
async def info(request: Request) -> dict:
    settings = request.app.state.settings
    async with request.app.state.db.session() as session:
        config = await current_config(session)
    return {
        "box_name": settings.box_name,
        "version": __version__,
        "dev": settings.dev,
        "chat_port": settings.chat_port,
        # Feature flags from the Command Center (SPEC §13): hide what's switched off.
        "flags": effective_flags(config),
    }


api.include_router(auth_routes.router)
api.include_router(apps_routes.router)
api.include_router(models_routes.router)
api.include_router(settings_routes.router)
api.include_router(access_routes.router)
api.include_router(traces_routes.router)
api.include_router(groups_routes.router)
api.include_router(assistants_routes.admin)
api.include_router(assistants_routes.users)
api.include_router(whats_new_routes.router)
api.include_router(addons_routes.admin)
api.include_router(addons_routes.users)


health = APIRouter()


@health.get("/healthz")
async def healthz(request: Request) -> dict:
    """Used by box-manager after updates. boxd is healthy even if the engine is down;
    the engine status is reported so the caller can decide."""
    try:
        engine = {"ok": True, "version": await request.app.state.engine.version()}
    except EngineError as e:
        engine = {"ok": False, "error": e.message}
    return {"status": "ok", "version": __version__, "engine": engine}


NOT_BUILT = """<!doctype html><title>box-ui not built</title>
<p>boxd is running, but the client UI has not been built.
Run <code>npm run build</code> in <code>web/box-ui</code>.</p>"""


def install_static(app: FastAPI, static_dir: Path) -> None:
    """Serve box-ui as a single-page app: real files when they exist, else index.html.

    Registered last so /v1, /api and /healthz take precedence.
    """
    root = static_dir.resolve()

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith(("api/", "v1/")):
            raise HTTPException(404)
        index = root / "index.html"
        if not index.is_file():
            return HTMLResponse(NOT_BUILT)
        candidate = (root / path).resolve()
        if path and candidate.is_file() and candidate.is_relative_to(root):
            return FileResponse(candidate)
        return FileResponse(index)
