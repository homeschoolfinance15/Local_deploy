"""The chat gate: boxd's second listener (``chat_port``, default 3000), the app gate's Chat
profile in front of Open WebUI (SPEC §13.1, ARCHITECTURE §3.7).

What every gate does (login check, identity headers, HTTP + WebSocket proxying) lives in
``boxd.appgate.core``. Chat adds: Open WebUI over its unix socket
(``Settings.open_webui_socket_path``); a few Open WebUI admin-panel changes refused here
(``LOCKED``: control-panel admins are Open WebUI admins, but the box stays in charge); and
sign-out handling (a confirmed Chat sign-out ends the box login too).
"""

import logging
import re
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.client import unix_connect as ws_unix_connect

from boxd.appgate import core
from boxd.appgate.core import HOP_BY_HOP, METHODS, UPSTREAM_TIMEOUT, WS_HANDSHAKE
from boxd.auth.users import end_session
from boxd.db.tables import User
from boxd.ui.deps import SESSION_COOKIE
from boxd.ui.headers import CHAT_HEADERS, SecurityHeaders

log = logging.getLogger("boxd.chatgate")

SIGNOUT_PATH = "/api/v1/auths/signout"
# Open WebUI's "who is signed in" endpoint: with the browser's token and the gate's
# trusted email header it answers 200 only for that same person (open_webui/utils/auth.py
# answers 401 "User mismatch" for another person's token, 0.14).
SESSION_PATH = "/api/v1/auths/"
SESSION_CHECK_TIMEOUT = 5.0
# Open WebUI is reached over its unix socket; this host name only fills in the URL.
SOCKET_BASE_URL = "http://open-webui"
# How often an open Chat WebSocket re-checks its login (read at call time: tests shorten it).
SESSION_RECHECK = core.SESSION_RECHECK
# Where the control panel sends the browser back to after logging in.
NEXT = "chat"

ASCII_ONLY = (
    "Chat needs an email address with plain (ASCII) characters only. "
    "Ask an admin to create your login again with such an address."
)
# Open WebUI admin-panel changes the gate refuses (SPEC §13.1): (methods, path pattern,
# why). Control-panel admins are Open WebUI admins; these would send data around boxd,
# open the employee lockdown, fight the control panel (which manages users and groups),
# or show other people's chats. Paths as Open WebUI 0.14 has them; re-check when bumping.
_CHANGES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_AROUND_THE_BOX = (
    "The box manages this: AI connections and services that would send data around it "
    "can't be changed in Chat."
)
_CONTROL_PANEL = "Users and groups are managed in the box's control panel (Settings)."
_PRIVATE = "People's chats stay private on this box."
LOCKED: tuple[tuple[frozenset[str], re.Pattern[str], str], ...] = tuple(
    (methods, re.compile(pattern), why)
    for methods, pattern, why in (
        # Model connections, Ollama, connectors/tool servers, remote machines, code
        # execution, config import; cloud images, video, voice; document settings
        # (embedding engine, extraction services, reset); pipelines.
        (_CHANGES, r"/openai/(config/update|verify|models/)", _AROUND_THE_BOX),
        (_CHANGES, r"/ollama/", _AROUND_THE_BOX),
        (_CHANGES, r"/api/v1/configs/(connections|connectors|tool_servers|oauth/clients|"
                   r"machines|code_execution|import)", _AROUND_THE_BOX),
        (_CHANGES, r"/api/v1/(images|videos|audio)/(config/update|connections/verify)",
         _AROUND_THE_BOX),
        (_CHANGES, r"/api/v1/retrieval/(config/update|embedding/update|reset/)",
         _AROUND_THE_BOX),
        (_CHANGES, r"/api/v1/(pipelines|machines)/", _AROUND_THE_BOX),
        # Accounts, roles, sign-in settings, default permissions, groups and members.
        (_CHANGES, r"/api/v1/auths/(add|admin/)", _CONTROL_PANEL),
        (_CHANGES, r"/api/v1/users/(default/permissions|[^/]+/update|[^/]+)$", _CONTROL_PANEL),
        (_CHANGES, r"/api/v1/groups/(create|id/[^/]+/(update|delete|users/add|users/remove))$",
         _CONTROL_PANEL),
        # Ratings carry a copy of the chat; Open WebUI's admin chat switch doesn't cover
        # them. Per-person activity isn't shown either (usage is totals only, §13.2).
        (frozenset({"GET"}), r"/api/v1/evaluations/feedbacks/(all|list)", _PRIVATE),
        (frozenset({"GET"}), r"/api/v1/analytics/users", _PRIVATE),
    )
)  # fmt: skip


def locked(method: str, path: str) -> str | None:
    """Why the gate refuses this request, or None."""
    for methods, pattern, why in LOCKED:
        if method in methods and pattern.match(path):
            return why
    return None


STARTING_PAGE = """<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5>
<title>Chat is starting</title><body style="font-family:system-ui;margin:3rem">
<h1>Chat is starting…</h1><p>Open WebUI is not answering yet. This page retries every
few seconds. If it keeps showing, restart the box or contact support.</p>"""


async def own_chat_session(
    client: httpx.AsyncClient, request: Request, user: User, group_names: list[str]
) -> bool:
    """Whether the Open WebUI session a sign-out ends is this box login's own. Asks Open
    WebUI itself: its session check with this browser's token and the gate's identity
    headers answers 200 with the person's email exactly in that case. Anything else
    (another person's session, an expired or invalid token, no token, Open WebUI failing
    or unreachable) is not a confirmed sign-out, so the box login stays (SPEC §13.1)."""
    skip = HOP_BY_HOP | {"content-length", "content-type"}
    try:
        r = await client.get(
            SESSION_PATH,
            headers=core.upstream_headers(request, user, group_names, skip),
            timeout=SESSION_CHECK_TIMEOUT,
        )
        if r.status_code != 200:
            return False
        email = r.json().get("email")
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        log.warning("checking the Chat session before sign-out failed: %s", e)
        return False
    return isinstance(email, str) and email.lower() == user.email.lower()


def create_chat_gate(main_app: FastAPI) -> Starlette:
    """The gate shares the main app's settings and database (``main_app.state``)."""
    settings = main_app.state.settings
    # The unix socket (production and dev); TCP only as a debugging fallback.
    socket_path = str(settings.open_webui_socket_path) if settings.open_webui_socket else None
    upstream_http = SOCKET_BASE_URL if socket_path else settings.open_webui_url
    upstream_ws = upstream_http.replace("http://", "ws://", 1)

    def connect_ws(path: str, **kwargs):
        if socket_path:
            return ws_unix_connect(socket_path, upstream_ws + path, **kwargs)
        return ws_connect(upstream_ws + path, proxy=None, **kwargs)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        transport = httpx.AsyncHTTPTransport(uds=socket_path) if socket_path else None
        async with httpx.AsyncClient(
            base_url=upstream_http,
            transport=transport,
            timeout=UPSTREAM_TIMEOUT,
            trust_env=False,  # never through an HTTP(S)_PROXY from the environment
        ) as client:
            # Forward only what the browser sent: httpx's default Accept-Encoding would get
            # compressed bodies back for clients that never asked for them.
            client.headers.clear()
            app.state.client = client
            yield

    async def http_proxy(request: Request):
        if getattr(main_app.state, "db", None) is None:  # boxd itself is still starting
            return HTMLResponse(STARTING_PAGE, 503)
        user = await core.login_user(main_app, request)
        if user is None or user.must_change_password:
            return core.refuse_login(request, user, settings.port, NEXT)
        if not user.email.isascii():  # can't go in an HTTP header (older accounts)
            return JSONResponse({"detail": ASCII_ONLY}, 403)
        if why := locked(request.method, request.url.path):
            return JSONResponse({"detail": why}, 403)

        client: httpx.AsyncClient = request.app.state.client
        groups = await core.group_names(main_app, user)
        signout = request.method == "POST" and request.url.path == SIGNOUT_PATH
        # Signing out of Chat signs out of the box too, but only when Open WebUI confirms
        # the Chat session is this person's. It signs a browser out by itself when the
        # session is another person's (someone else logged in to the control panel on this
        # browser) or its token expired or no longer verifies (SPEC §13.1).
        if signout and await own_chat_session(client, request, user, groups):
            async with main_app.state.db.session() as session:
                await end_session(session, request.cookies[SESSION_COOKIE])
                await session.commit()
        else:
            signout = False

        url = client.base_url.copy_with(raw_path=core.raw_target(request))
        headers = core.upstream_headers(request, user, groups, HOP_BY_HOP)
        try:
            resp = await core.send_upstream(client, request, url, headers)
        except httpx.TransportError as e:
            log.warning("Open WebUI unreachable: %s", e)
            return HTMLResponse(STARTING_PAGE, 502)
        response = core.proxied_response(resp)
        if signout:
            response.delete_cookie(SESSION_COOKIE)
        return response

    async def ws_proxy(websocket: WebSocket):
        user = await core.login_user(main_app, websocket)
        if user is None or user.must_change_password or not user.email.isascii():
            await websocket.close(code=4401)
            return
        path = core.raw_target(websocket).decode("latin-1")
        groups = await core.group_names(main_app, user)

        def connect():
            # Upstream handshake response headers (Set-Cookie included) aren't passed on.
            return connect_ws(
                path,
                additional_headers=core.upstream_headers(
                    websocket, user, groups, HOP_BY_HOP | WS_HANDSHAKE
                ),
                subprotocols=websocket.scope.get("subprotocols") or None,
                open_timeout=10,
                max_size=None,
            )

        async def still_allowed() -> bool:
            now = await core.login_user(main_app, websocket)
            return now is not None and not now.must_change_password

        await core.proxy_websocket(websocket, connect, still_allowed, SESSION_RECHECK, "Chat")

    return Starlette(
        routes=[
            WebSocketRoute("/{path:path}", ws_proxy),
            Route("/{path:path}", http_proxy, methods=METHODS),
        ],
        lifespan=lifespan,
        middleware=[Middleware(SecurityHeaders, headers=CHAT_HEADERS)],
    )
