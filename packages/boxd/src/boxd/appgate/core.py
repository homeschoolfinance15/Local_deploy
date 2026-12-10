"""What every app gate does (ARCHITECTURE §3.7): the box login in front of an app on its
own port, the box's identity headers, and HTTP + WebSocket proxying.

Per request: ``box_session`` cookie → user (cookies are shared across ports on one host).
Client-sent ``X-Box-User-*`` and ``X-Forwarded-*`` headers and the ``box_session`` cookie
are dropped, the gate's own identity headers (email, name, role, groups) are added, and
the request is streamed to the app. An upstream ``Set-Cookie`` for ``box_session`` never
reaches the browser. Open WebSockets re-check the login every minute.

Two profiles use this: Chat (``boxd.chatgate.proxy``, Open WebUI on port 3000) and
add-ons (``boxd.appgate.addons``, one port each from 3001-3099).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urlencode

import httpx
from starlette.background import BackgroundTask
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from boxd.assistants.groups import ADMINS, EVERYONE, user_groups
from boxd.auth.users import session_user
from boxd.db.tables import User
from boxd.ui.deps import SESSION_COOKIE

log = logging.getLogger("boxd.appgate")

# Identity headers the gates set (and strip from clients). Open WebUI trusts them
# (WEBUI_AUTH_TRUSTED_*_HEADER); add-ons read them to know who is using them.
EMAIL_HEADER = "X-Box-User-Email"
NAME_HEADER = "X-Box-User-Name"
ROLE_HEADER = "X-Box-User-Role"
GROUPS_HEADER = "X-Box-User-Groups"
IDENTITY_PREFIX = "x-box-user-"
# Client-sent forwarding headers are dropped: the apps trust the gate's own.
FORWARDING = ("x-forwarded-", "forwarded", "x-real-ip")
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
# Replies may stream for minutes (chat answers): no read timeout.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=None, write=60.0, pool=None)
# How often an open WebSocket re-checks its login, so logout, a password reset or a
# deleted user also ends an app's live connection.
SESSION_RECHECK = 60.0


def control_panel_url(conn: HTTPConnection, port: int, path: str = "/") -> str:
    """The control panel on the same host name the browser used for the app."""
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
    memberships; a name that isn't a group there just clears them (SPEC §13.2). Admins
    also get ``Admins``. Group names never contain commas (``assistants.groups``)."""
    names = [EVERYONE, *group_names]
    if user.role == "admin":
        names.append(ADMINS)
    return ",".join(names)


def identity_headers(user: User, group_names: list[str]) -> dict[str, str]:
    """Control-panel admins are ``admin``; everyone else is ``user`` (SPEC §13.1)."""
    return {
        EMAIL_HEADER: user.email,
        NAME_HEADER: _display_name(user),
        ROLE_HEADER: "admin" if user.role == "admin" else "user",
        GROUPS_HEADER: groups_header(user, group_names),
    }


def _cookie_name(pair: str) -> str:
    return pair.split("=", 1)[0].strip()


def strip_box_cookie(cookie_header: str) -> str:
    """Apps have no use for the boxd session token; don't hand it over.

    Plain splitting on ``;``, not a cookie parser: an odd value in another cookie (JSON,
    spaces, backslashes) must never make this keep the token.
    """
    return "; ".join(
        part
        for part in (p.strip() for p in cookie_header.split(";"))
        if part and _cookie_name(part) != SESSION_COOKIE
    )


def sets_box_cookie(set_cookie: str) -> bool:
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
            value = strip_box_cookie(value)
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


def raw_target(conn: HTTPConnection) -> bytes:
    """Path + query exactly as the client sent them (no re-encoding)."""
    path = conn.scope.get("raw_path") or conn.scope["path"].encode()
    query = conn.scope.get("query_string", b"")
    return path + (b"?" + query if query else b"")


async def login_user(main_app: Any, conn: HTTPConnection) -> User | None:
    """The box login on this browser (the cookie is shared across the box's ports)."""
    token = conn.cookies.get(SESSION_COOKIE)
    db = getattr(main_app.state, "db", None)
    if not token or db is None:
        return None
    async with db.session() as session:
        return await session_user(session, token)


async def group_names(main_app: Any, user: User) -> list[str]:
    async with main_app.state.db.session() as session:
        return [g.name for g in await user_groups(session, user.id)]


def navigating(request: Request) -> bool:
    return request.method == "GET" and "text/html" in request.headers.get("accept", "")


def refuse_login(request: Request, user: User | None, panel_port: int, next_to: str) -> Response:
    """Where a request without a usable login goes: the control panel's login (or its
    temp-password change), which sends the browser back afterwards (``next``)."""
    query = urlencode({"next": next_to})
    if user is None:
        if navigating(request):
            return RedirectResponse(control_panel_url(request, panel_port, f"/login?{query}"), 302)
        return JSONResponse({"detail": "Not logged in to the box."}, 401)
    if navigating(request):  # change the temp password, then come back
        return RedirectResponse(control_panel_url(request, panel_port, f"/?{query}"), 302)
    return JSONResponse({"detail": "Change your temporary password first."}, 403)


def proxied_response(resp: httpx.Response) -> StreamingResponse:
    """The app's answer, streamed; hop-by-hop headers and a ``box_session`` cookie dropped."""
    response = StreamingResponse(
        resp.aiter_raw(), status_code=resp.status_code, background=BackgroundTask(resp.aclose)
    )
    response.raw_headers = [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in resp.headers.multi_items()
        if k.lower() not in HOP_BY_HOP and not (k.lower() == "set-cookie" and sets_box_cookie(v))
    ]
    return response


async def send_upstream(
    client: httpx.AsyncClient, request: Request, url: httpx.URL, headers: list[tuple[str, str]]
) -> httpx.Response:
    """Stream the request to the app. Raises ``httpx.TransportError`` if it's unreachable."""
    has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
    upstream = client.build_request(
        request.method, url, headers=headers, content=request.stream() if has_body else None
    )
    return await client.send(upstream, stream=True)


async def proxy_websocket(
    websocket: WebSocket,
    connect: Callable[[], Awaitable[Any]],
    still_allowed: Callable[[], Awaitable[bool]],
    recheck: float,
    what: str,
) -> None:
    """Open the app's WebSocket (``connect``), then pass messages both ways until either
    side closes or ``still_allowed`` (asked every ``recheck`` seconds) says no."""
    try:
        upstream = await connect()
    except (OSError, InvalidHandshake, InvalidStatus, TimeoutError) as e:
        log.warning("%s websocket refused: %s", what, e)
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
            await asyncio.sleep(recheck)
            try:
                allowed = await still_allowed()
            except Exception:  # a DB hiccup must not drop the user's connection
                log.exception("re-checking a %s login failed", what)
                continue
            if not allowed:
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
