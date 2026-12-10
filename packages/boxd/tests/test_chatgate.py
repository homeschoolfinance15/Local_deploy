"""Open WebUI integration: the built-in app, the generated env file, and the chat gate."""

import asyncio
import contextlib
import json
import logging
import os
import socket
import stat
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from boxd.assistants.groups import create_group, set_user_groups
from boxd.auth.users import get_user_by_email
from boxd.chatgate import proxy
from boxd.chatgate.openwebui import ensure_open_webui, read_env, render_env
from boxd.chatgate.proxy import create_chat_gate
from boxd.settings import Settings

# ── env file + built-in app ──────────────────────────────────────────────────


async def test_env_file_written_at_startup(box, settings):
    env_path = settings.open_webui_env_path
    assert stat.S_IMODE(os.stat(env_path).st_mode) == 0o600
    env = read_env(env_path)
    for key, value in {
        "ENABLE_PERSISTENT_CONFIG": "false",
        "ENABLE_OLLAMA_API": "false",
        "ENABLE_DIRECT_CONNECTIONS": "false",
        "ENABLE_SIGNUP": "false",
        "ENABLE_API_KEYS": "false",
        # Admins are Open WebUI admins, but other people's chats stay private:
        "ENABLE_ADMIN_CHAT_ACCESS": "false",
        "ENABLE_ADMIN_EXPORT": "false",
        "BYPASS_ADMIN_ACCESS_CONTROL": "true",
        # Features on box-wide; who may use them is per group (Power users, SPEC §13.2):
        "OFFLINE_MODE": "false",
        "ENABLE_WEB_SEARCH": "true",
        "WEB_SEARCH_ENGINE": "duckduckgo",
        # Everyone's defaults are the strictest level (groups can only add):
        "USER_PERMISSIONS_WORKSPACE_MODELS_ACCESS": "false",
        "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS": "false",
        "USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS": "false",
        "USER_PERMISSIONS_WORKSPACE_SKILLS_ACCESS": "false",
        "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER": "false",
        "USER_PERMISSIONS_CHAT_SYSTEM_PROMPT": "false",
        "USER_PERMISSIONS_FEATURES_API_KEYS": "false",
        "BYPASS_MODEL_ACCESS_CONTROL": "false",
        "WEBUI_AUTH_TRUSTED_GROUPS_HEADER": "X-Box-User-Groups",
        "ENABLE_FORWARD_USER_INFO_HEADERS": "true",
        "WEBUI_AUTH_TRUSTED_EMAIL_HEADER": "X-Box-User-Email",
        "WEBUI_AUTH_TRUSTED_NAME_HEADER": "X-Box-User-Name",
        "WEBUI_AUTH_TRUSTED_ROLE_HEADER": "X-Box-User-Role",
        "DEFAULT_MODELS": "assistant",
        "FROM_INIT_PY": "true",
        "VECTOR_DB": "chroma",
        "RAG_EMBEDDING_ENGINE": "openai",
        "RAG_EMBEDDING_MODEL": "embed",
        "DATA_DIR": str(settings.data_dir / "open-webui"),
        "OPENAI_API_BASE_URL": "http://127.0.0.1:80/v1",
        "RAG_OPENAI_API_BASE_URL": "http://127.0.0.1:80/v1",
    }.items():
        assert env[key] == value, key
    assert env["OPENAI_API_KEY"] == env["RAG_OPENAI_API_KEY"]
    assert len(env["WEBUI_SECRET_KEY"]) >= 32
    # Open WebUI listens on a unix socket in its own 0700 directory, not on TCP.
    assert env["OPEN_WEBUI_SOCKET"] == str(settings.data_dir / "open-webui/open-webui.sock")
    assert "OPEN_WEBUI_HOST" not in env and "OPEN_WEBUI_PORT" not in env
    assert stat.S_IMODE(os.stat(env_path.parent).st_mode) == 0o700

    # The key works on the gateway, and Chat only sees chat aliases.
    async with box.db.session() as s:
        from boxd.models.aliases import set_alias

        await set_alias(s, "embed", "nomic-embed-text", "embed")
        await s.commit()
    auth = {"Authorization": f"Bearer {env['OPENAI_API_KEY']}"}
    r = await box.client.get("/v1/models", headers=auth)
    assert [m["id"] for m in r.json()["data"]] == ["assistant"]
    r = await box.client.post("/v1/embeddings", json={"model": "embed", "input": "x"}, headers=auth)
    assert r.status_code == 200, "document search uses the embed alias"
    r = await box.client.get("/v1/models", headers=box.auth)
    assert [m["id"] for m in r.json()["data"]] == ["assistant", "embed"], "other apps see all"


async def test_restart_keeps_key_lost_file_rotates(box, settings):
    env_path = settings.open_webui_env_path
    first = read_env(env_path)
    async with box.db.session() as s:
        await ensure_open_webui(settings, s)
    assert read_env(env_path) == first, "a normal restart changes nothing"

    env_path.unlink()
    async with box.db.session() as s:
        await ensure_open_webui(settings, s)
    second = read_env(env_path)
    assert second["OPENAI_API_KEY"] != first["OPENAI_API_KEY"]
    assert second["WEBUI_SECRET_KEY"] == first["WEBUI_SECRET_KEY"], "secret survives"
    old = {"Authorization": f"Bearer {first['OPENAI_API_KEY']}"}
    new = {"Authorization": f"Bearer {second['OPENAI_API_KEY']}"}
    assert (await box.client.get("/v1/models", headers=old)).status_code == 401
    assert (await box.client.get("/v1/models", headers=new)).status_code == 200

    r = await box.client.get("/api/ui/info")
    assert r.json()["chat_port"] == 3000


async def test_builtin_app_is_protected(box, admin):
    apps = {a["name"]: a for a in (await admin.get("/api/ui/apps")).json()}
    owui = apps["Open WebUI"]
    assert owui["builtin"] is True and owui["preset"] == "open-webui"
    for change in ({"name": "Chat"}, {"disabled": True}):
        r = await admin.patch(f"/api/ui/apps/{owui['id']}", json=change)
        assert r.status_code == 409


async def test_name_clash_with_user_app(tmp_path, settings):
    """Someone already made an app called "Open WebUI" before the built-in one existed."""
    from boxd.auth.api_keys import create_app
    from boxd.db import Database, migrate

    migrate(settings.box_db_path)
    db = Database(settings.box_db_path)
    try:
        async with db.session() as s:
            await create_app(s, "Open WebUI", "other")
            await s.commit()
            await ensure_open_webui(settings, s)
            from sqlalchemy import select

            from boxd.db.tables import App

            names = {a.name: a.preset for a in await s.scalars(select(App))}
    finally:
        await db.dispose()
    assert names == {"Open WebUI": "other", "Open WebUI (built-in)": "open-webui"}


def test_env_tcp_fallback(tmp_path):
    settings = Settings(data_dir=tmp_path, open_webui_socket=False, open_webui_port=3005)
    env = render_env(settings, "key", "secret")
    assert env["OPEN_WEBUI_HOST"] == "127.0.0.1" and env["OPEN_WEBUI_PORT"] == "3005"
    assert "OPEN_WEBUI_SOCKET" not in env


def test_env_quoting_round_trips(tmp_path):
    from boxd.chatgate.openwebui import write_env

    values = {"A": 'we"ird $HOME `x` \\ path', "DATA_DIR": "/Library/Application Support/x"}
    write_env(tmp_path / "e.env", values)
    assert read_env(tmp_path / "e.env") == values


# ── chat gate ────────────────────────────────────────────────────────────────


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def running(app, port: int | None = None, uds: str | None = None):
    where = {"uds": uds} if uds else {"host": "127.0.0.1", "port": port}
    server = uvicorn.Server(
        uvicorn.Config(
            app, **where, log_level="warning", ws="websockets-sansio", proxy_headers=False
        )
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    try:
        yield f"127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def fake_open_webui() -> Starlette:
    """Echoes what it received, like a very small Open WebUI."""

    async def echo(request: Request):
        return JSONResponse(
            {
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query,
                "headers": dict(request.headers),
                "cookies": request.headers.getlist("cookie"),
                "forwarded_for": request.headers.getlist("x-forwarded-for"),
                "body": (await request.body()).decode(),
            }
        )

    async def stream(request: Request):
        async def chunks():
            for i in range(3):
                yield f"data: {i}\n\n".encode()
                await asyncio.sleep(0.01)

        return StreamingResponse(chunks(), media_type="text/event-stream")

    async def cookies(request: Request):
        r = Response("ok")
        r.set_cookie("token", "owui-jwt")
        r.set_cookie("other", "1")
        r.set_cookie("box_session", "planted-by-open-webui")  # never reaches the browser
        return r

    async def own_csp(request: Request):
        return Response("ok", headers={"Content-Security-Policy": "default-src 'none'"})

    async def signout(request: Request):
        r = JSONResponse({"status": True})
        r.delete_cookie("token")
        return r

    async def session_user(request: Request):
        """Like Open WebUI 0.14 in trusted-header mode: a token ("owui:<email>" here) of
        another person than the trusted email header is a mismatch."""
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not token:
            return JSONResponse({"detail": "Not authenticated"}, 401)
        if token == "boom":
            return JSONResponse({"detail": "Internal Server Error"}, 500)
        if not token.startswith("owui:"):  # expired, or signed with an older secret
            return JSONResponse({"detail": "Invalid token"}, 401)
        if token.removeprefix("owui:") != request.headers.get("x-box-user-email"):
            return JSONResponse({"detail": "User mismatch. Please sign in again."}, 401)
        return JSONResponse({"email": token.removeprefix("owui:")})

    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text(json.dumps(dict(websocket.headers)))
        async for msg in websocket.iter_text():
            if msg == "bye":  # like Open WebUI ending a signed-out person's sockets
                await asyncio.sleep(0.05)
                with contextlib.suppress(WebSocketDisconnect):  # the gate may be gone too
                    await websocket.close()
                return
            await websocket.send_text(f"echo:{msg}")

    return Starlette(
        routes=[
            Route("/stream", stream),
            Route("/cookies", cookies),
            Route("/own-csp", own_csp),
            Route("/api/v1/auths/signout", signout, methods=["POST"]),
            Route("/api/v1/auths/", session_user),
            WebSocketRoute("/ws/socket.io/", ws),
            Route("/{path:path}", echo, methods=["GET", "POST", "PUT", "DELETE"]),
        ]
    )


@pytest.fixture(params=["socket", "tcp"])
async def gate(request, box, monkeypatch):
    """(gate address, where Open WebUI must listen: kwargs for ``running``). The gate
    shares the box's app state. Open WebUI is on its unix socket, or on TCP (fallback)."""
    settings = box.app.state.settings
    if request.param == "socket":
        # A short path: unix socket paths are limited to ~104 bytes.
        sock = Path(tempfile.mkdtemp(prefix="owui-")) / "open-webui.sock"
        monkeypatch.setattr(Settings, "open_webui_socket_path", property(lambda _: sock))
        upstream = {"uds": str(sock)}
    else:
        settings.open_webui_socket = False
        settings.open_webui_port = free_port()
        upstream = {"port": settings.open_webui_port}
    gate_app = create_chat_gate(box.app)
    async with gate_app.router.lifespan_context(gate_app):
        async with running(gate_app, free_port()) as gate_addr:
            yield gate_addr, upstream
    if request.param == "socket":
        sock.unlink(missing_ok=True)
        sock.parent.rmdir()


async def session_token(box, email: str, **kw) -> str:
    client = await box.login_as(email, **kw)
    token = client.cookies["box_session"]
    await client.aclose()
    return token


async def test_gate_redirects_to_login(box, gate):
    addr, upstream = gate
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/", headers={"Accept": "text/html"})
        assert r.status_code == 302
        assert r.headers["location"] == "http://127.0.0.1/login?next=chat"
        r = await c.get(f"http://{addr}/api/models", headers={"Accept": "application/json"})
        assert r.status_code == 401
        bogus = {"Cookie": "box_session=forged", "Accept": "text/html"}
        assert (await c.get(f"http://{addr}/", headers=bogus)).status_code == 302


async def test_gate_sends_temp_passwords_to_control_panel(box, gate):
    addr, upstream = gate
    token = await session_token(box, "new@acme.test", must_change=True)
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        headers = {"Cookie": f"box_session={token}", "Accept": "text/html"}
        r = await c.get(f"http://{addr}/c/123", headers=headers)
        assert r.status_code == 302 and r.headers["location"] == "http://127.0.0.1/?next=chat"


async def test_gate_forwards_with_identity_headers(box, gate):
    addr, upstream = gate
    token = await session_token(box, "Owner@Acme.test", role="admin")
    headers = {
        "Cookie": f"box_session={token}; token=owui-jwt",
        "X-Box-User-Email": "attacker@evil.test",
        "x-box-user-role": "admin",
        "X-Box-User-Groups": "Power users",
    }
    async with box.db.session() as s:
        billing = await create_group(s, "Billing")
        owner = await get_user_by_email(s, "owner@acme.test")
        await set_user_groups(s, owner, [billing.id])  # leaves Power users
        await s.commit()
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.post(f"http://{addr}/api/chat?x=1&y=%20z", headers=headers, content=b"hello")
        seen = r.json()
        assert seen["path"] == "/api/chat" and seen["query"] == "x=1&y=%20z"
        assert seen["body"] == "hello"
        h = seen["headers"]
        assert h["x-box-user-email"] == "owner@acme.test"
        assert h["x-box-user-name"] == "owner"
        assert h["x-box-user-role"] == "admin", "control-panel admins are Chat admins"
        # Always "Everyone" (an empty header would keep old memberships), plus "Admins".
        assert h["x-box-user-groups"] == "Everyone,Billing,Admins"
        assert h["cookie"] == "token=owui-jwt", "the boxd session cookie is not passed on"
        assert h["x-forwarded-host"] == addr

        # Streaming responses arrive chunk by chunk.
        async with c.stream("GET", f"http://{addr}/stream", headers=headers) as r:
            chunks = [chunk async for chunk in r.aiter_text()]
        assert "".join(chunks) == "data: 0\n\ndata: 1\n\ndata: 2\n\n"

        r = await c.get(f"http://{addr}/cookies", headers=headers)
        names = [v.split("=", 1)[0] for v in r.headers.get_list("set-cookie")]
        assert names == ["token", "other"], "Open WebUI can't overwrite the box login"

        # Headers the client didn't send aren't invented (httpx defaults).
        c.headers.clear()
        seen = (await c.get(f"http://{addr}/plain", headers=headers)).json()["headers"]
        assert "accept-encoding" not in seen and "user-agent" not in seen


@pytest.mark.parametrize(
    ("method", "path", "why"),
    [
        ("POST", "/openai/config/update", "around it"),
        ("POST", "/openai/verify", "around it"),
        ("POST", "/ollama/api/pull", "around it"),
        ("POST", "/api/v1/configs/connections", "around it"),
        ("POST", "/api/v1/configs/tool_servers", "around it"),
        ("POST", "/api/v1/configs/import", "around it"),
        ("POST", "/api/v1/audio/config/update", "around it"),
        ("POST", "/api/v1/images/config/update", "around it"),
        ("POST", "/api/v1/retrieval/config/update", "around it"),
        ("POST", "/api/v1/retrieval/reset/db", "around it"),
        ("POST", "/api/v1/pipelines/add", "around it"),
        ("POST", "/api/v1/machines/ssh", "around it"),
        ("POST", "/api/v1/auths/add", "control panel"),
        ("POST", "/api/v1/auths/admin/config", "control panel"),
        ("POST", "/api/v1/users/default/permissions", "control panel"),
        ("POST", "/api/v1/users/u-1/update", "control panel"),
        ("DELETE", "/api/v1/users/u-1", "control panel"),
        ("POST", "/api/v1/groups/create", "control panel"),
        ("POST", "/api/v1/groups/id/g-1/users/add", "control panel"),
        ("GET", "/api/v1/evaluations/feedbacks/all/export", "private"),
        ("GET", "/api/v1/evaluations/feedbacks/list", "private"),
        ("GET", "/api/v1/analytics/users", "private"),
    ],
)
async def test_gate_refuses_locked_admin_changes(box, gate, method, path, why):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test", role="admin")
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.request(
            method, f"http://{addr}{path}", headers={"Cookie": f"box_session={token}"}
        )
        assert r.status_code == 403, "refused by the gate, never forwarded"
        assert why in r.json()["detail"]


async def test_gate_forwards_what_admins_and_power_users_keep(box, gate):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test", role="admin")
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        for method, path in [
            ("POST", "/api/chat/completions"),
            ("GET", "/api/v1/configs/connections"),  # reading the settings page
            ("POST", "/api/v1/users/user/settings/update"),  # one's own settings
            ("POST", "/api/v1/groups/id/g-1/users"),  # listing a group's members
            ("POST", "/api/v1/functions/create"),  # admin Functions
            ("POST", "/api/v1/knowledge/create"),
            ("POST", "/api/v1/retrieval/process/file"),
            ("POST", "/api/v1/models/create"),
            ("GET", "/api/v1/evaluations/feedbacks/user"),  # one's own ratings
            ("GET", "/api/v1/analytics/summary"),  # totals
        ]:
            r = await c.request(method, f"http://{addr}{path}",
                                headers={"Cookie": f"box_session={token}"})  # fmt: skip
            assert r.status_code == 200 and r.json()["path"] == path, path


async def test_gate_signout_ends_box_session(box, gate):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    headers = {"Cookie": f"box_session={token}", "Authorization": "Bearer owui:owner@acme.test"}
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.post(f"http://{addr}/api/v1/auths/signout", headers=headers)
        assert r.status_code == 200
        cookies = r.headers.get_list("set-cookie")
        assert any(c.startswith("token=") for c in cookies), "Open WebUI's own cookie cleared"
        assert any(c.startswith('box_session=""') or "box_session=;" in c for c in cookies)
        r = await c.get(f"http://{addr}/x", headers=headers)
        assert r.status_code == 401
    browser = box.new_client()
    browser.cookies.set("box_session", token)
    assert (await browser.get("/api/ui/me")).status_code == 401
    await browser.aclose()


async def test_gate_signout_of_someone_elses_chat_keeps_box_session(box, gate):
    """Regression (SPEC §13.1 known issue): another person logs in to the control panel on
    the same browser. Open WebUI still holds the first person's Chat session, notices the
    mismatch and signs it out; that must not log the second person out of the box."""
    addr, upstream = gate
    token = await session_token(box, "second@acme.test")
    url = f"http://{addr}/api/v1/auths/signout"
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        stale = {"Cookie": f"box_session={token}", "Authorization": "Bearer owui:first@acme.test"}
        r = await c.post(url, headers=stale)
        assert r.status_code == 200, "the stale Chat session is still signed out"
        cookies = r.headers.get_list("set-cookie")
        assert any(c.startswith("token=") for c in cookies)
        assert not any(c.startswith("box_session") for c in cookies)
        assert (await c.get(f"http://{addr}/x", headers=stale)).status_code == 200

        # The person's own Chat session: signing out ends the box login too.
        own = {"Cookie": f"box_session={token}", "Authorization": "Bearer owui:second@acme.test"}
        r = await c.post(url, headers=own)
        assert any(c.startswith("box_session") for c in r.headers.get_list("set-cookie"))
        assert (await c.get(f"http://{addr}/x", headers=own)).status_code == 401


@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer expired-or-old-secret", "Bearer boom"],
    ids=["no-token", "stale-token", "check-fails"],
)
async def test_gate_signout_with_unconfirmed_chat_session_keeps_box_session(
    box, gate, authorization
):
    """Regression: Open WebUI signs a browser out by itself when its token has expired or
    no longer verifies (e.g. after a restart). Only a sign-out Open WebUI confirms as this
    same person's ends the box login; anything else must leave it alone."""
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    headers = {"Cookie": f"box_session={token}"}
    if authorization:
        headers["Authorization"] = authorization
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.post(f"http://{addr}/api/v1/auths/signout", headers=headers)
        assert r.status_code == 200, "the Chat sign-out itself still goes through"
        assert any(c.startswith("token=") for c in r.headers.get_list("set-cookie"))
        assert not any(c.startswith("box_session") for c in r.headers.get_list("set-cookie"))
        assert (await c.get(f"http://{addr}/x", headers=headers)).status_code == 200
    browser = box.new_client()
    browser.cookies.set("box_session", token)
    assert (await browser.get("/api/ui/me")).status_code == 200
    await browser.aclose()


async def test_gate_when_open_webui_is_down(box, gate):
    addr, _ = gate
    token = await session_token(box, "owner@acme.test")
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/", headers={"Cookie": f"box_session={token}"})
        assert r.status_code == 502
        assert "Chat is starting" in r.text


async def test_gate_websocket(box, gate):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    async with running(fake_open_webui(), **upstream):
        url = f"ws://{addr}/ws/socket.io/?EIO=4&transport=websocket"
        async with ws_connect(
            url,
            additional_headers={
                "Cookie": f"box_session={token}",
                "X-Box-User-Email": "attacker@evil.test",
            },
        ) as ws:
            seen = json.loads(await ws.recv())
            assert seen["x-box-user-email"] == "owner@acme.test"
            assert seen["x-box-user-role"] == "user"
            await ws.send("40")
            assert await ws.recv() == "echo:40"

        with pytest.raises(InvalidStatus):
            async with ws_connect(url):
                pass


async def test_gate_websocket_client_vanishing_is_not_an_error(box, gate, caplog):
    """Regression: a browser that leaves Chat drops its WebSocket without a close frame.
    The gate's cleanup must not turn that into an "Exception in ASGI application"."""
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    uvicorn_log = logging.getLogger("uvicorn")  # doesn't propagate to caplog's root handler
    async with running(fake_open_webui(), **upstream):
        uvicorn_log.addHandler(caplog.handler)  # after uvicorn set up its logging
        url = f"ws://{addr}/ws/socket.io/?EIO=4&transport=websocket"
        ws = await ws_connect(url, additional_headers={"Cookie": f"box_session={token}"})
        await ws.recv()
        await ws.send("bye")  # Open WebUI closes its side while the browser is gone
        await asyncio.sleep(0.01)
        ws.transport.abort()  # gone, no closing handshake
        await asyncio.sleep(0.5)
    uvicorn_log.removeHandler(caplog.handler)
    assert "Exception in ASGI application" not in caplog.text
    assert "WebSocketDisconnect" not in caplog.text


@pytest.mark.parametrize(
    ("cookie_headers", "forwarded"),
    [
        (['prefs={"theme":"dark"}; box_session=TOKEN'], ['prefs={"theme":"dark"}']),
        (["x=hello world; box_session=TOKEN"], ["x=hello world"]),
        (["box_session=TOKEN; a=b"], ["a=b"]),
        (['a="x\\y"; box_session=TOKEN;b=2'], ['a="x\\y"; b=2']),
        (["box_session=TOKEN; a=b", "c=d; box_session=TOKEN"], ["a=b", "c=d"]),
        (["box_session=TOKEN"], []),
    ],
)
async def test_gate_never_forwards_box_cookie(box, gate, cookie_headers, forwarded):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    headers = [("Cookie", h.replace("TOKEN", token)) for h in cookie_headers]
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/api/x", headers=headers)
        assert r.status_code == 200
        assert r.json()["cookies"] == forwarded
        assert token not in r.text


async def test_gate_forwarding_headers_are_its_own(box, gate):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    headers = {
        "Cookie": f"box_session={token}",
        "X-Forwarded-For": "6.6.6.6",
        "X-Forwarded-Proto": "https",
        "Forwarded": "for=6.6.6.6",
    }
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        seen = (await c.get(f"http://{addr}/x", headers=headers)).json()
    assert seen["forwarded_for"] == ["127.0.0.1"]
    assert seen["headers"]["x-forwarded-proto"] == "http"
    assert "forwarded" not in seen["headers"]


async def test_gate_framing_policy(box, gate):
    addr, upstream = gate
    token = await session_token(box, "owner@acme.test")
    headers = {"Cookie": f"box_session={token}"}
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/", headers=headers)  # Open WebUI down: gate's page
        assert r.headers["content-security-policy"] == "frame-ancestors 'self'"
        async with running(fake_open_webui(), **upstream):
            r = await c.get(f"http://{addr}/x", headers=headers)
            assert r.headers.get_list("content-security-policy") == ["frame-ancestors 'self'"]
            r = await c.get(f"http://{addr}/own-csp", headers=headers)
            assert r.headers.get_list("content-security-policy") == ["default-src 'none'"]
        r = await c.get(f"http://{addr}/", headers={"Accept": "text/html"})  # login redirect
        assert r.headers["content-security-policy"] == "frame-ancestors 'self'"


async def test_gate_non_ascii_email_is_a_clear_error(box, gate):
    """Accounts made before ASCII-only emails were enforced get a 403, not a 500."""
    from boxd.auth.users import _hasher, start_session
    from boxd.db.tables import User

    addr, upstream = gate
    async with box.db.session() as s:
        user = User(
            email="jos\u00e9@acme.test",
            password_hash=_hasher.hash("x" * 8),
            role="user",
            must_change_password=False,
        )
        s.add(user)
        await s.flush()
        token = await start_session(s, user)
        await s.commit()
    async with running(fake_open_webui(), **upstream), httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/x", headers={"Cookie": f"box_session={token}"})
        assert r.status_code == 403 and "ASCII" in r.json()["detail"]


async def test_gate_websocket_ends_after_logout(box, gate, monkeypatch):
    monkeypatch.setattr(proxy, "SESSION_RECHECK", 0.05)
    addr, upstream = gate
    browser = await box.login_as("owner@acme.test")
    token = browser.cookies["box_session"]
    async with running(fake_open_webui(), **upstream):
        url = f"ws://{addr}/ws/socket.io/?EIO=4&transport=websocket"
        async with ws_connect(url, additional_headers={"Cookie": f"box_session={token}"}) as ws:
            await ws.recv()
            await ws.send("40")
            assert await ws.recv() == "echo:40"
            assert (await browser.post("/api/ui/logout")).status_code == 200
            with pytest.raises(ConnectionClosed):
                async with asyncio.timeout(5):
                    while True:
                        await ws.recv()
    await browser.aclose()


# ── bundle inputs ────────────────────────────────────────────────────────────

REPO = __import__("pathlib").Path(__file__).resolve().parents[3]


def test_open_webui_version_matches_bundle_pin():
    from boxd.chatgate.openwebui import OPEN_WEBUI_VERSION

    pinned = (REPO / "build/open-webui/VERSION").read_text().strip()
    assert pinned == OPEN_WEBUI_VERSION
    assert f"open-webui=={pinned} " in (REPO / "build/open-webui/open-webui.txt").read_text()


def test_bundle_lock_filter_drops_torch(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("bundle", REPO / "build/bundle.py")
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    src = tmp_path / "in.lock"
    src.write_text(
        "aiofiles==25.1.0 \\\n    --hash=sha256:aa\n    # via -r requirements.txt\n"
        "torch==2.9.0 \\\n    --hash=sha256:bb\n    # via sentence-transformers\n"
        "nvidia-cublas-cu12==12.8 \\\n    --hash=sha256:cc\n"
        "zipp==3.23.0 \\\n    --hash=sha256:dd\n"
    )
    dropped = bundle.filtered_lock(src, tmp_path / "out.lock")
    assert dropped == ["torch", "nvidia-cublas-cu12"]
    out = (tmp_path / "out.lock").read_text()
    assert "torch" not in out and "sha256:bb" not in out and "sha256:cc" not in out
    assert "aiofiles==25.1.0" in out and "zipp==3.23.0" in out and "sha256:dd" in out


@pytest.mark.parametrize("socket_mode", [True, False])
def test_launcher_listens_where_the_env_file_says(tmp_path, socket_mode):
    """bin/open-webui: ``--uds`` when the env file names a socket, else host and port."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("bundle", REPO / "build/bundle.py")
    bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bundle)
    (tmp_path / "bin").mkdir()
    (tmp_path / "python/bin").mkdir(parents=True)
    launcher = tmp_path / "bin/open-webui"
    launcher.write_text(bundle.OPEN_WEBUI_LAUNCHER)
    fake_python = tmp_path / "python/bin/python3"
    fake_python.write_text('#!/bin/sh\necho "$@"\n')
    fake_python.chmod(0o755)
    settings = Settings(data_dir=tmp_path / "data", open_webui_socket=socket_mode)
    from boxd.chatgate.openwebui import write_env

    write_env(settings.open_webui_env_path, render_env(settings, "key", "secret"))
    out = subprocess.run(
        ["sh", str(launcher), str(settings.open_webui_env_path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    if socket_mode:
        assert out[-4:] == [
            "--uds",
            str(settings.open_webui_socket_path),
            "--forwarded-allow-ips",
            "*",
        ]
    else:
        assert out[-4:] == ["--host", "127.0.0.1", "--port", "3001"]
