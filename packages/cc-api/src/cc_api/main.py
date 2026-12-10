"""FastAPI app factory: ``/device/*`` for boxes, ``/api/*`` for cc-web, ``/healthz``, and
the built cc-web single-page app."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from cc_api import __version__, catalog, fleet, releases
from cc_api.db import Database, migrate
from cc_api.deps import csrf_guard
from cc_api.provisioning import ProvisioningError
from cc_api.routes import auth, boxes, clients, device
from cc_api.routes import catalog as catalog_routes
from cc_api.routes import releases as releases_routes
from cc_api.routes import settings as settings_routes
from cc_api.settings import Settings
from cc_api.tailscale import RemoteAccessProvider, make_provider
from remote_deploy_shared.catalog import seed_catalog

log = logging.getLogger("cc_api")


def create_app(
    settings: Settings,
    remote_access: RemoteAccessProvider | None = None,
    release_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await migrate(settings.database_url)
        app.state.db = Database(settings.database_url)
        async with app.state.db.session() as session:
            await catalog.seed_if_empty(session, seed_catalog())
        app.state.remote_access = remote_access or make_provider(settings)
        # Release manifests + GitHub's API (SPEC §11): small responses only, size-capped.
        app.state.release_http = httpx.AsyncClient(
            transport=release_transport,
            timeout=30,
            follow_redirects=True,
            headers={"User-Agent": f"remote-deploy-cc/{__version__}"},
        )
        tasks = [
            asyncio.create_task(
                fleet.retention_loop(app.state.db, settings.heartbeat_retention_days)
            ),
            asyncio.create_task(releases.poll_loop(app.state.db, app.state.release_http, settings)),
        ]
        try:
            yield
        finally:
            # Await the cancelled tasks before disposing the DB (aiosqlite deadlocks otherwise).
            for t in tasks:
                t.cancel()
            for t in tasks:
                with suppress(asyncio.CancelledError):
                    await t
            await app.state.release_http.aclose()
            await app.state.remote_access.aclose()
            await app.state.db.dispose()

    docs = settings.dev  # no public API docs in production
    app = FastAPI(
        title="Command Center",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.settings = settings
    app.add_middleware(SecurityMiddleware)

    @app.exception_handler(ProvisioningError)
    async def provisioning_error(_request, exc: ProvisioningError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            {"detail": {"code": exc.code, "message": exc.message}}, status_code=exc.status
        )

    api = APIRouter(prefix="/api", dependencies=[Depends(csrf_guard)])
    api.include_router(auth.router)
    api.include_router(clients.router)
    api.include_router(boxes.router)
    api.include_router(catalog_routes.router)
    api.include_router(settings_routes.router)
    api.include_router(releases_routes.router)

    @api.get("/info")
    async def info() -> dict:
        return {"version": __version__, "dev": settings.dev}

    app.include_router(api)
    app.include_router(device.router)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "version": __version__}

    install_static(app, settings.static_dir)
    return app


MAX_BODY_BYTES = 1024 * 1024  # also Caddy's request_body limit (deploy/Caddyfile)
SECURITY_HEADERS = [
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
]


TOO_LARGE = {"code": "too_large", "message": "Request body too large."}


class BodyTooLarge(HTTPException):
    """Raised while a route reads a chunked body past the limit (FastAPI turns it into
    the usual JSON error)."""

    def __init__(self) -> None:
        super().__init__(413, TOO_LARGE)


class SecurityMiddleware:
    """Anti-framing / sniffing headers on every response, and a request body limit (413)
    for when the CC runs without Caddy in front (dev)."""

    def __init__(self, app, max_body: int = MAX_BODY_BYTES):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = dict(scope["headers"]).get(b"content-length", b"0")
        if not length.isdigit() or int(length) > self.max_body:
            return await self._too_large(send)
        received = 0
        started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body:  # chunked upload past the limit
                    raise BodyTooLarge
            return message

        async def secure_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                names = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in SECURITY_HEADERS if k not in names]
                message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        try:
            await self.app(scope, limited_receive, secure_send)
        except BodyTooLarge:
            if not started:
                await self._too_large(send)

    @staticmethod
    async def _too_large(send) -> None:
        body = json.dumps({"detail": TOO_LARGE}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    *SECURITY_HEADERS,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


NOT_BUILT = """<!doctype html><title>cc-web not built</title>
<p>The Command Center API is running, but the web app has not been built.
Run <code>npm run build</code> in <code>web/cc-web</code>.</p>"""


def install_static(app: FastAPI, static_dir: Path) -> None:
    root = static_dir.resolve()

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith(("api/", "device/")):
            raise HTTPException(404)
        index = root / "index.html"
        if not index.is_file():
            return HTMLResponse(NOT_BUILT)
        candidate = (root / path).resolve()
        if path and candidate.is_file() and candidate.is_relative_to(root):
            return FileResponse(candidate)
        return FileResponse(index)
