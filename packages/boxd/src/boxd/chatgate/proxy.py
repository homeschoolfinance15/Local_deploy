"""The chat gate: boxd's second listener (``chat_port``, default 3000), a login-checking
reverse proxy in front of Open WebUI (SPEC §13.1, ARCHITECTURE §3.7).

Per request: ``box_session`` cookie → user (cookies are shared across ports on one host).
None → back to the control panel login; temp password → the control panel. Otherwise
client-sent ``X-Box-User-*`` and ``X-Forwarded-*`` headers and the ``box_session`` cookie
are dropped, the gate's own identity headers (email, name, role, groups) are added, and
the request is streamed to Open WebUI (HTTP and WebSocket) over its unix socket
(``Settings.open_webui_socket_path``). A few Open WebUI admin-panel changes are refused
here (``LOCKED``): control-panel admins are Open WebUI admins, but the box stays in charge.
"""

import asyncio
import logging
import re
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.client import unix_connect as ws_unix_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from boxd.assistants.groups import ADMINS, EVERYONE, user_groups
from boxd.auth.users import end_session, session_user
from boxd.chatgate.openwebui import EMAIL_HEADER, GROUPS_HEADER, NAME_HEADER, ROLE_HEADER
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
IDENTITY_PREFIX = "x-box-user-"
# Client-sent forwarding headers are dropped: Open WebUI trusts the gate's own (its
# uvicorn runs with --forwarded-allow-ips='*' on the socket only boxd can reach).
FORWARDING = ("x-forwarded-", "forwarded", "x-real-ip")
# Open WebUI is reached over its unix socket; this host name only fills in the URL.
SOCKET_BASE_URL = "http://open-webui"
# Hop-by-hop headers (RFC 9110 §7.6.1) are never forwarded; host is set explicitly.
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# Headers the websockets client sets itself during the handshake.
WS_HANDSHAKE = {
    "host",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
    "sec-websocket-accept",
}
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
# Chat replies stream for minutes: no read timeout.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=60.0, pool=None)
# How often an open WebSocket re-checks its login, so logout, a password reset or a
# deleted user also ends Chat's live connection.
SESSION_RECHECK = 60.0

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


def control_panel_url(conn: HTTPConnection, port: int, path: str = "/") -> str:
    """The control panel on the same host name the browser used for Chat."""
    host = conn.url.hostname or "localhost"
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    scheme = conn.url.scheme.replace("ws", "http")
    default = 443 if scheme == "https" else 80
    netloc = host if port == default else f"{host}:{port}"
    return f"{scheme}://{netloc}{path}"


def _display_name(user: User) -> str:
    return user.email.split("@", 1)[0]


def groups_header(user: User, group_names: list[str]) -> str:
    """``Everyone`` first: Open WebUI ignores an empty header and would keep old
    memberships; a name that isn't a group there just clears them (SPEC §13.2)."""
    names = [EVERYONE, *group_names]
    if user.role == "admin":
        names.append(ADMINS)
    return ",".join(names)


def identity_headers(user: User, group_names: list[str]) -> dict[str, str]:
    """Control-panel admins are Open WebUI admins; everyone else is a user (SPEC §13.1).
    Open WebUI applies the role at each sign-in (the sync also reaches open sessions)."""
    return {
        EMAIL_HEADER: user.email,
        NAME_HEADER: _display_name(user),
        ROLE_HEADER: "admin" if user.role == "admin" else "user",
        GROUPS_HEADER: groups_header(user, group_names),
    }


def _cookie_name(pair: str) -> str:
    return pair.split("=", 1)[0].strip()


def _strip_box_cookie(cookie_header: str) -> str:
    """Open WebUI has no use for the boxd session token; don't hand it over.

    Plain splitting on ``;``, not a cookie parser: an odd value in another cookie (JSON,
    spaces, backslashes) must never make this keep the token.
    """
    return "; ".join(
        part
        for part in (p.strip() for p in cookie_header.split(";"))
        if part and _cookie_name(part) != SESSION_COOKIE
    )


def _sets_box_cookie(set_cookie: str) -> bool:
    """An upstream ``Set-Cookie`` that would overwrite the control panel login."""
    return _cookie_name(set_cookie.split(";", 1)[0]) == SESSION_COOKIE


def upstream_headers(
    conn: HTTPConnection, user: User, group_names: list[str], skip: set[str]
) -> list[tuple[str, str]]:
    headers = []
    for name, value in conn.headers.items():  # every copy of repeated headers
        lname = name.lower()
        if lname in skip or lname.startswith(IDENTITY_PREFIX) or lname.startswith(FORWARDING):
            continue
        if lname == "cookie":
            value = _strip_box_cookie(value)
            if not value:
                continue
        headers.append((name, value))
    client = conn.client.host if conn.client else ""
    headers += [
        ("X-Forwarded-For", client),
        ("X-Forwarded-Proto", conn.url.scheme.replace("ws", "http")),
        ("X-Forwarded-Host", conn.headers.get("host", "")),
        *identity_headers(user, group_names).items(),
    ]
    return headers


def _raw_target(conn: HTTPConnection) -> bytes:
    """Path + query exactly as the client sent them (no re-encoding)."""
    path = conn.scope.get("raw_path") or conn.scope["path"].encode()
    query = conn.scope.get("query_string", b"")
    return path + (b"?" + query if query else b"")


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
            headers=upstream_headers(request, user, group_names, skip),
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

    async def current_user(conn: HTTPConnection) -> User | None:
        token = conn.cookies.get(SESSION_COOKIE)
        db = getattr(main_app.state, "db", None)
        if not token or db is None:
            return None
        async with db.session() as session:
            return await session_user(session, token)

    async def group_names(user: User) -> list[str]:
        async with main_app.state.db.session() as session:
            return [g.name for g in await user_groups(session, user.id)]

    def refuse(request: Request, user: User | None):
        """Where a request without a usable login goes."""
        navigating = request.method == "GET" and "text/html" in request.headers.get("accept", "")
        if user is None:
            if navigating:
                query = urlencode({"next": "chat"})
                return RedirectResponse(
                    control_panel_url(request, settings.port, f"/login?{query}"), 302
                )
            return JSONResponse({"detail": "Not logged in to the box."}, 401)
        if navigating:  # change the temp password, then come back to Chat
            query = urlencode({"next": "chat"})
            return RedirectResponse(control_panel_url(request, settings.port, f"/?{query}"), 302)
        return JSONResponse({"detail": "Change your temporary password first."}, 403)

    async def http_proxy(request: Request):
        if getattr(main_app.state, "db", None) is None:  # boxd itself is still starting
            return HTMLResponse(STARTING_PAGE, 503)
        user = await current_user(request)
        if user is None or user.must_change_password:
            return refuse(request, user)
        if not user.email.isascii():  # can't go in an HTTP header (older accounts)
            return JSONResponse({"detail": ASCII_ONLY}, 403)
        if why := locked(request.method, request.url.path):
            return JSONResponse({"detail": why}, 403)

        client: httpx.AsyncClient = request.app.state.client
        groups = await group_names(user)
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

        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        upstream = client.build_request(
            request.method,
            client.base_url.copy_with(raw_path=_raw_target(request)),
            headers=upstream_headers(request, user, groups, HOP_BY_HOP),
            content=request.stream() if has_body else None,
        )
        try:
            resp = await client.send(upstream, stream=True)
        except httpx.TransportError as e:
            log.warning("Open WebUI unreachable: %s", e)
            return HTMLResponse(STARTING_PAGE, 502)

        response = StreamingResponse(
            resp.aiter_raw(), status_code=resp.status_code, background=BackgroundTask(resp.aclose)
        )
        response.raw_headers = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in resp.headers.multi_items()
            if k.lower() not in HOP_BY_HOP
            and not (k.lower() == "set-cookie" and _sets_box_cookie(v))
        ]
        if signout:
            response.delete_cookie(SESSION_COOKIE)
        return response

    async def ws_proxy(websocket: WebSocket):
        user = await current_user(websocket)
        if user is None or user.must_change_password or not user.email.isascii():
            await websocket.close(code=4401)
            return
        path = _raw_target(websocket).decode("latin-1")
        protocols = websocket.scope.get("subprotocols") or None
        try:
            # Upstream handshake response headers (Set-Cookie included) aren't passed on.
            upstream = await connect_ws(
                path,
                additional_headers=upstream_headers(
                    websocket, user, await group_names(user), HOP_BY_HOP | WS_HANDSHAKE
                ),
                subprotocols=protocols,
                open_timeout=10,
                max_size=None,
            )
        except (OSError, InvalidHandshake, InvalidStatus, TimeoutError) as e:
            log.warning("Open WebUI websocket refused: %s", e)
            await websocket.close(code=1011)
            return
        await websocket.accept(subprotocol=upstream.subprotocol)

        async def client_to_upstream():
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                if msg.get("text") is not None:
                    await upstream.send(msg["text"])
                elif msg.get("bytes") is not None:
                    await upstream.send(msg["bytes"])

        async def upstream_to_client():
            async for msg in upstream:
                if isinstance(msg, str):
                    await websocket.send_text(msg)
                else:
                    await websocket.send_bytes(msg)

        async def login_still_valid():
            while True:
                await asyncio.sleep(SESSION_RECHECK)
                try:
                    user = await current_user(websocket)
                except Exception:  # a DB hiccup must not drop the user's connection
                    log.exception("re-checking a Chat login failed")
                    continue
                if user is None or user.must_change_password:
                    return

        tasks = [
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client()),
            asyncio.create_task(login_still_valid()),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with suppress(asyncio.CancelledError, ConnectionClosed, WebSocketDisconnect):
                    await t
            await upstream.close()
            # Already closed by the client, or the browser vanished (left the page) before
            # its disconnect was read: nothing to close, and not an error.
            with suppress(RuntimeError, WebSocketDisconnect):
                await websocket.close()

    return Starlette(
        routes=[
            WebSocketRoute("/{path:path}", ws_proxy),
            Route("/{path:path}", http_proxy, methods=METHODS),
        ],
        lifespan=lifespan,
        middleware=[Middleware(SecurityHeaders, headers=CHAT_HEADERS)],
    )
