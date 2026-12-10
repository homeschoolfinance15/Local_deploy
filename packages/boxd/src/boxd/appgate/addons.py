"""The add-on gate (SPEC §19.2, ARCHITECTURE §3.7): one server on every add-on port
(``Settings.addon_ports``, default 3001-3099). The port a request came in on says which
add-on it is for (``addons.port``).

Per request: unknown port → "no app here" (404). Not logged in → the control panel's
login, which comes back here (``next=addon:<id>``). Logged in but not an admin and in no
group the add-on is shared with → "not available to you" (403). Stopped, failed or
turned off → "isn't running" (503). Otherwise the request goes to the add-on on
``127.0.0.1:<upstream_port>`` with the box's identity headers (``boxd.appgate.core``).
"""

import html
import logging
import socket
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect as ws_connect

from boxd.addons.registry import addon_group_ids, is_open
from boxd.appgate import core
from boxd.appgate.core import HOP_BY_HOP, METHODS, UPSTREAM_TIMEOUT, WS_HANDSHAKE
from boxd.assistants.access import viewer
from boxd.db.tables import Addon, User
from boxd.ui.headers import CHAT_HEADERS, SecurityHeaders

log = logging.getLogger("boxd.addongate")

NEXT_PREFIX = "addon:"
NOT_ASCII = (
    "Your login's email address has characters apps can't receive. Ask an admin for a new login."
)
NOT_YOURS = "{name} isn't available to you. Ask your admin if you need it."
NOT_RUNNING = "{name} isn't running right now. Try again later, or ask your admin."
NOT_ANSWERING = "{name} isn't answering. It may be starting: this page tries again soon."
SESSION_RECHECK = core.SESSION_RECHECK

_PAGE = """<!doctype html><meta charset=utf-8>{refresh}<title>{title}</title>
<body style="font-family:system-ui;margin:3rem;max-width:40rem"><h1>{title}</h1><p>{text}</p>
<p><a href="{home}">Back to the box</a></p>"""


def page(request: HTTPConnection, status: int, title: str, text: str, refresh: bool = False):
    settings_port = request.app.state.panel_port
    body = _PAGE.format(
        title=html.escape(title, quote=False),
        text=html.escape(text, quote=False),
        home=html.escape(core.control_panel_url(request, settings_port)),
        refresh="<meta http-equiv=refresh content=10>" if refresh else "",
    )
    return HTMLResponse(body, status)


def answer(request: Request, status: int, title: str, text: str, refresh: bool = False):
    """A page for people, JSON for an app's own scripts."""
    if core.navigating(request):
        return page(request, status, title, text, refresh)
    return JSONResponse({"detail": text}, status)


def local_port(conn: HTTPConnection) -> int | None:
    server = conn.scope.get("server")
    return server[1] if server else None


def bind_addon_ports(host: str, ports: range) -> list[socket.socket]:
    """A listening socket per add-on port. A port something else already uses is skipped
    (logged), so one busy port can't stop boxd from starting."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sockets, busy = [], []
    for port in ports:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            sock.close()
            busy.append(port)
            continue
        sock.set_inheritable(True)
        sockets.append(sock)
    if busy:
        log.warning("add-on ports already in use, skipped: %s", ", ".join(map(str, busy)))
    return sockets


def create_addon_gate(main_app: FastAPI) -> Starlette:
    """Shares the main app's settings and database (``main_app.state``)."""
    settings = main_app.state.settings

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT, trust_env=False) as client:
            client.headers.clear()  # forward only what the browser sent
            app.state.client = client
            yield

    async def addon_for(conn: HTTPConnection) -> Addon | None:
        port = local_port(conn)
        if port is None:
            return None
        async with main_app.state.db.session() as session:
            return await session.scalar(select(Addon).where(Addon.port == port))

    async def allowed(user: User, addon: Addon) -> bool:
        async with main_app.state.db.session() as session:
            v = await viewer(session, user)
            return v.may_use(await addon_group_ids(session, addon.id))

    async def http_proxy(request: Request) -> Response:
        if getattr(main_app.state, "db", None) is None:  # boxd itself is still starting
            return page(request, 503, "The box is starting", "Try again in a moment.", True)
        addon = await addon_for(request)
        if addon is None:
            return answer(request, 404, "No app here", "There's no app on this port.")
        user = await core.login_user(main_app, request)
        if user is None or user.must_change_password:
            return core.refuse_login(request, user, settings.port, NEXT_PREFIX + addon.id)
        if not user.email.isascii():  # can't go in an HTTP header (older accounts)
            return answer(request, 403, addon.name, NOT_ASCII)
        if not await allowed(user, addon):
            return answer(request, 403, addon.name, NOT_YOURS.format(name=addon.name))
        if not is_open(addon):
            text = NOT_RUNNING.format(name=addon.name)
            return answer(request, 503, addon.name, text, refresh=True)

        client: httpx.AsyncClient = request.app.state.client
        url = httpx.URL(f"http://127.0.0.1:{addon.upstream_port}").copy_with(
            raw_path=core.raw_target(request)
        )
        groups = await core.group_names(main_app, user)
        headers = core.upstream_headers(request, user, groups, HOP_BY_HOP)
        try:
            resp = await core.send_upstream(client, request, url, headers)
        except httpx.TransportError as e:
            log.warning("add-on %s unreachable: %s", addon.id, e)
            text = NOT_ANSWERING.format(name=addon.name)
            return answer(request, 502, addon.name, text, refresh=True)
        return core.proxied_response(resp)

    async def ws_proxy(websocket: WebSocket) -> None:
        addon = await addon_for(websocket)
        user = await core.login_user(main_app, websocket)
        if (addon is None or user is None or user.must_change_password
                or not user.email.isascii()):  # fmt: skip
            await websocket.close(code=4401)
            return
        if not await allowed(user, addon) or not is_open(addon):
            await websocket.close(code=4403)
            return
        path = core.raw_target(websocket).decode("latin-1")
        groups = await core.group_names(main_app, user)

        def connect():
            return ws_connect(
                f"ws://127.0.0.1:{addon.upstream_port}{path}",
                additional_headers=core.upstream_headers(
                    websocket, user, groups, HOP_BY_HOP | WS_HANDSHAKE
                ),
                subprotocols=websocket.scope.get("subprotocols") or None,
                open_timeout=10,
                max_size=None,
                proxy=None,
            )

        async def still_allowed() -> bool:
            now = await core.login_user(main_app, websocket)
            current = await addon_for(websocket)
            return (now is not None and not now.must_change_password and current is not None
                    and is_open(current) and await allowed(now, current))  # fmt: skip

        await core.proxy_websocket(websocket, connect, still_allowed, SESSION_RECHECK, addon.id)

    app = Starlette(
        routes=[
            WebSocketRoute("/{path:path}", ws_proxy),
            Route("/{path:path}", http_proxy, methods=METHODS),
        ],
        lifespan=lifespan,
        middleware=[Middleware(SecurityHeaders, headers=CHAT_HEADERS)],
    )
    app.state.panel_port = settings.port
    return app
