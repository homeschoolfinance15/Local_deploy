"""Add-ons on the box (SPEC §19.2): the registry, ``boxd addons``, the control panel API,
Home tiles, the heartbeat, and the add-on gate in front of a real local web server."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from boxd import cli
from boxd.addons import registry
from boxd.addons.registry import AddonInfo, RegistryError
from boxd.appgate import addons as addon_gate
from boxd.appgate.addons import bind_addon_ports, create_addon_gate
from boxd.assistants.groups import create_group, set_user_groups
from boxd.auth.api_keys import ADDON_PRESET, authenticate, create_app
from boxd.auth.users import get_user_by_email
from boxd.db.tables import Addon, App
from boxd.manager_client import DevManager
from boxd.settings import Settings

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
PORTS = range(3001, 3004)


def info(**kw) -> AddonInfo:
    base = dict(id="hello-box", name="Hello box", version="1.0.0", source="local",
                summary="Says hello.", open_service="web", upstream_port=18080)  # fmt: skip
    return AddonInfo(**{**base, **kw})


async def register(box, *, groups=None, rotate=False, ports=PORTS, **kw):
    async with box.db.session() as s:
        reg = await registry.register(s, info(**kw), ports, groups, rotate)
        await s.commit()
        return reg


async def row(box, addon_id="hello-box") -> Addon | None:
    async with box.db.session() as s:
        return await s.get(Addon, addon_id)


# ── registry ─────────────────────────────────────────────────────────────────


async def test_register_gives_a_port_and_a_key_and_keeps_them(box):
    reg = await register(box)
    assert reg.port == 3001 and reg.api_key and reg.api_key.startswith("sk-box-")
    async with box.db.session() as s:
        app = await authenticate(s, reg.api_key)
        assert app is not None and app.preset == ADDON_PRESET and app.name == "Hello box"
    a = await row(box)
    assert a.status == "installing" and a.source == "local" and a.enabled

    other = await register(box, id="notes", name="Notes")
    assert other.port == 3002

    again = await register(box, version="1.1.0", name="Hello box 2")
    assert again.port == 3001 and again.api_key is None, "updates keep the port and key"
    async with box.db.session() as s:
        app = await authenticate(s, reg.api_key)
        assert app.name == "Hello box 2", "the key's app follows the add-on's name"
    assert (await row(box)).version == "1.1.0"

    rotated = await register(box, rotate=True)
    assert rotated.api_key and rotated.api_key != reg.api_key
    async with box.db.session() as s:
        assert await authenticate(s, reg.api_key) is None
        assert await authenticate(s, rotated.api_key) is not None


async def test_register_ports_run_out_and_background_addons_get_none(box):
    for i, addon_id in enumerate(("aa", "bb", "cc")):
        assert (await register(box, id=addon_id)).port == PORTS[i]
    with pytest.raises(RegistryError, match="every add-on port is taken"):
        await register(box, id="dd")
    assert (await register(box, id="job", open_service=None, upstream_port=None)).port is None
    # Dropping the open service frees the port; a port outside the range is replaced.
    assert (await register(box, id="aa", open_service=None, upstream_port=None)).port is None
    assert (await register(box, id="dd")).port == 3001
    assert (await register(box, id="dd", ports=range(3050, 3052))).port == 3050


async def test_register_app_names_and_no_ai(box):
    async with box.db.session() as s:
        await create_app(s, "Hello box", "other")
        await s.commit()
    reg = await register(box)
    async with box.db.session() as s:
        assert (await authenticate(s, reg.api_key)).name == "Hello box (add-on)"
    no_ai = await register(box, ai=False)
    assert no_ai.api_key is None and (await row(box)).app_id is None
    async with box.db.session() as s:
        assert await authenticate(s, reg.api_key) is None, "the key went with ai = false"


async def test_register_groups_only_when_new(box):
    async with box.db.session() as s:
        front = await create_group(s, "Front desk")
        await create_group(s, "Billing")
        await s.commit()
    reg = await register(box, groups=["front desk", "Nope", " "])
    assert reg.unknown_groups == ["Nope"]
    async with box.db.session() as s:
        assert await registry.addon_group_ids(s, "hello-box") == {front.id}
    await register(box, groups=["Billing"])  # an update: the control panel owns groups
    async with box.db.session() as s:
        assert await registry.addon_group_ids(s, "hello-box") == {front.id}


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"id": "Bad"}, "not an add-on id"),
        ({"name": ""}, "1-60 characters"),
        ({"version": "1"}, "not a version"),
        ({"source": "web"}, "source must be"),
        ({"upstream_port": None}, "both the open service"),
        ({"open_service": "Web"}, "not a service name"),
        ({"upstream_port": 70000}, "1-65535"),
    ],
)
async def test_register_refusals(box, kw, message):
    with pytest.raises(RegistryError, match=message):
        await register(box, **kw)


async def test_set_status_and_unregister(box):
    async with box.db.session() as s:
        group = await create_group(s, "Front desk")
        await s.commit()
    reg = await register(box, groups=["Front desk"])
    async with box.db.session() as s:
        await registry.set_status(s, "hello-box", "failed", "  the web service exited  ")
        await s.commit()
        with pytest.raises(RegistryError, match="status must be"):
            await registry.set_status(s, "hello-box", "sleeping")
        with pytest.raises(RegistryError, match="no add-on"):
            await registry.set_status(s, "other", "running")
    a = await row(box)
    assert a.status == "failed" and a.status_message == "the web service exited"

    async with box.db.session() as s:
        await registry.unregister(s, "hello-box")
        await s.commit()
        assert await authenticate(s, reg.api_key) is None
        assert await s.get(App, a.app_id) is None
        assert await registry.addon_group_ids(s, "hello-box") == set()
        assert await s.get(type(group), group.id) is not None, "the group itself stays"
    assert await row(box) is None
    assert (await register(box, id="notes")).port == 3001, "the port is free again"


# ── settings ─────────────────────────────────────────────────────────────────


def test_addon_ports_setting(tmp_path):
    assert Settings(data_dir=tmp_path).addon_port_range == range(3001, 3100)
    assert Settings(data_dir=tmp_path, addon_ports="").addon_port_range == range(0)
    assert Settings(data_dir=tmp_path, addon_ports=" 4000-4001 ").addon_ports == "4000-4001"
    for bad in ("3001", "a-b", "3099-3001", "80-90", "3000-5000"):
        with pytest.raises(ValidationError):
            Settings(data_dir=tmp_path, addon_ports=bad)
    with pytest.raises(ValidationError, match="must not include"):
        Settings(data_dir=tmp_path, addon_ports="2990-3010")  # chat_port 3000


# ── boxd addons (the command line box-manager uses) ──────────────────────────


def test_cli_register_status_list_unregister(tmp_path, capsys):
    config = tmp_path / "box.toml"
    config.write_text(f'data_dir = "{tmp_path / "data"}"\naddon_ports = "3010-3011"\n')
    icon = tmp_path / "icon.png"
    icon.write_bytes(PNG)
    base = ["--config", str(config)]

    assert cli.main(["addons", "register", *base, "--id", "hello-box", "--name", "Hello box",
                     "--version", "1.0.0", "--source", "cc", "--icon", str(icon),
                     "--open-service", "web", "--upstream-port", "18080",
                     "--groups", "Front desk"]) == 0  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert out["port"] == 3010 and out["api_key"].startswith("sk-box-")
    assert out["unknown_groups"] == ["Front desk"]

    assert cli.main(["addons", "set-status", *base, "hello-box", "running"]) == 0
    assert cli.main(["addons", "list", *base]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows == [{"id": "hello-box", "name": "Hello box", "version": "1.0.0", "source": "cc",
                     "status": "running", "enabled": True, "port": 3010}]  # fmt: skip

    assert cli.main(["addons", "set-status", *base, "nope", "running"]) == 1
    assert "no add-on 'nope'" in capsys.readouterr().err
    icon.write_bytes(b"GIF89a")
    assert cli.main(["addons", "register", *base, "--id", "x1", "--name", "X", "--version",
                     "1.0.0", "--source", "local", "--icon", str(icon)]) == 1  # fmt: skip
    assert "isn't a PNG" in capsys.readouterr().err

    assert cli.main(["addons", "unregister", *base, "hello-box"]) == 0
    capsys.readouterr()
    assert cli.main(["addons", "list", *base]) == 0
    assert json.loads(capsys.readouterr().out) == []


# ── control panel API ────────────────────────────────────────────────────────


async def test_admin_api(box, admin):
    box.app.state.manager = DevManager("test-box")
    async with box.db.session() as s:
        group = await create_group(s, "Front desk")
        await s.commit()
    await register(box, icon=PNG, icon_type="image/png")
    [a] = (await admin.get("/api/ui/addons")).json()
    assert a["id"] == "hello-box" and a["port"] == 3001 and a["has_icon"]
    assert a["status"] == "installing" and a["source"] == "local" and a["group_ids"] == []

    r = await admin.put("/api/ui/addons/hello-box/groups", json={"group_ids": [group.id]})
    assert r.status_code == 200 and r.json()["group_ids"] == [group.id]
    r = await admin.put("/api/ui/addons/hello-box/groups", json={"group_ids": [999]})
    assert r.status_code == 400 and "No such group" in r.json()["detail"]

    logs = (await admin.get("/api/ui/addons/hello-box/logs?lines=50")).json()
    assert "dev" in logs["services"]
    assert (await admin.get("/api/ui/addons/hello-box/logs?lines=501")).status_code == 422
    assert (await admin.post("/api/ui/addons/hello-box/restart")).json()["ok"]
    r = await admin.put("/api/ui/addons/hello-box/enabled", json={"on": False})
    assert r.status_code == 200 and not (await row(box)).enabled
    await admin.put("/api/ui/addons/hello-box/enabled", json={"on": True})
    assert (await row(box)).enabled
    assert (await admin.post("/api/ui/addons/nope/restart")).status_code == 404

    # The add-on's app key can't be renamed or switched off on the API page.
    app_id = (await row(box)).app_id
    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"name": "Mine now"})
    assert r.status_code == 409 and "belongs to an add-on" in r.json()["detail"]
    r = await admin.patch(f"/api/ui/apps/{app_id}", json={"disabled": True})
    assert r.status_code == 409
    apps = {x["name"]: x for x in (await admin.get("/api/ui/apps")).json()}
    assert apps["Hello box"]["builtin"] is True


async def test_admin_api_without_box_manager(box, admin):
    await register(box)
    assert (await admin.get("/api/ui/addons")).json()[0]["services"] == {}
    assert (await admin.post("/api/ui/addons/hello-box/restart")).status_code == 503
    r = await admin.put("/api/ui/addons/hello-box/enabled", json={"on": False})
    assert r.status_code == 503 and (await row(box)).enabled, "unchanged when it can't act"


async def test_addons_page_is_admin_only(box):
    user = await box.login_as("staff@box.test")
    assert (await user.get("/api/ui/addons")).status_code == 403
    assert (await user.post("/api/ui/addons/x/restart")).status_code == 403
    await user.aclose()


async def test_home_tiles_and_icon(box, admin):
    async with box.db.session() as s:
        group = await create_group(s, "Front desk")
        await s.commit()
    await register(box, icon=PNG, icon_type="image/png", groups=["Front desk"])
    await register(box, id="job", name="Job", open_service=None, upstream_port=None)
    await register(box, id="other", name="Other")
    async with box.db.session() as s:
        await registry.set_status(s, "hello-box", "running")
        await s.commit()

    staff = await box.login_as("staff@box.test")
    async with box.db.session() as s:
        user = await get_user_by_email(s, "staff@box.test")
        await set_user_groups(s, user, [group.id])
        await s.commit()
    tiles = (await staff.get("/api/ui/my")).json()["addons"]
    assert tiles == [
        {"id": "hello-box", "name": "Hello box", "summary": "Says hello.", "port": 3001,
         "has_icon": True, "running": True, "preview": False}
    ]  # fmt: skip
    r = await staff.get("/api/ui/addons/hello-box/icon")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert "sandbox" in r.headers["content-security-policy"]
    assert (await staff.get("/api/ui/addons/other/icon")).status_code == 404

    # Admins see every add-on with a door (preview where they're not in a group).
    admin_tiles = {t["id"]: t for t in (await admin.get("/api/ui/my")).json()["addons"]}
    assert set(admin_tiles) == {"hello-box", "other"}, "background add-ons have no tile"
    assert admin_tiles["other"]["preview"] and not admin_tiles["other"]["running"]

    await admin.put("/api/ui/addons/hello-box/enabled", json={"on": False})  # 503: no manager
    async with box.db.session() as s:
        (await s.get(Addon, "hello-box")).enabled = False
        await s.commit()
    assert (await staff.get("/api/ui/my")).json()["addons"] == [], "turned off: no tile"
    await staff.aclose()


async def test_heartbeat_lists_addons(box):
    await register(box)
    hb = await box.app.state.sync.build_heartbeat()
    assert [a.model_dump() for a in hb.addons] == [
        {"id": "hello-box", "version": "1.0.0", "status": "installing"}
    ]


async def test_migration_creates_addon_tables(box):
    async with box.db.session() as s:
        await registry.list_addons(s)  # the tables exist (schema drift: test_service)


# ── the add-on gate ──────────────────────────────────────────────────────────


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@asynccontextmanager
async def serving(app, sockets=None, port=None):
    config = uvicorn.Config(app, log_level="warning", ws="websockets-sansio",
                            proxy_headers=False, host="127.0.0.1", port=port or 0)  # fmt: skip
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=sockets))
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        server.should_exit = True
        await task


def fake_addon() -> Starlette:
    """A tiny add-on: echoes what it got, sets cookies, speaks WebSocket."""

    async def echo(request: Request):
        r = JSONResponse({"path": request.url.path, "query": request.url.query,
                          "headers": dict(request.headers),
                          "body": (await request.body()).decode()})  # fmt: skip
        r.set_cookie("addon", "1")
        r.set_cookie("box_session", "planted")  # never reaches the browser
        return r

    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text(json.dumps(dict(websocket.headers)))
        async for msg in websocket.iter_text():
            await websocket.send_text(f"echo:{msg}")

    return Starlette(routes=[WebSocketRoute("/ws", ws),
                             Route("/{p:path}", echo, methods=["GET", "POST"])])  # fmt: skip


@pytest.fixture
async def gate(box):
    """(gate address, upstream port): the gate on one free port, registered to an add-on
    whose upstream port is free (the fake add-on is started by each test)."""
    port, upstream = free_port(), free_port()
    box.app.state.settings.addon_ports = f"{port}-{port}"
    gate_app = create_addon_gate(box.app)
    [sock] = bind_addon_ports("127.0.0.1", range(port, port + 1))
    async with gate_app.router.lifespan_context(gate_app), serving(gate_app, [sock]):
        yield f"127.0.0.1:{port}", upstream
    sock.close()


async def addon_on(box, upstream: int, status="running", groups=None) -> None:
    await register(box, upstream_port=upstream, groups=groups,
                   ports=box.app.state.settings.addon_port_range)  # fmt: skip
    async with box.db.session() as s:
        await registry.set_status(s, "hello-box", status)
        await s.commit()


async def cookie_for(box, email: str, role: str = "user", **kw) -> dict[str, str]:
    client = await box.login_as(email, role, **kw)
    token = client.cookies["box_session"]
    await client.aclose()
    return {"Cookie": f"box_session={token}; other=1"}


HTML = {"Accept": "text/html"}


async def test_gate_proxies_with_identity_and_strips_what_it_must(box, gate):
    addr, upstream = gate
    await addon_on(box, upstream)
    owner = await cookie_for(box, "owner@acme.test", "admin")
    spoofed = {**owner, "X-Box-User-Email": "ceo@acme.test", "X-Forwarded-For": "6.6.6.6"}
    async with serving(fake_addon(), port=upstream), httpx.AsyncClient() as c:
        r = await c.post(f"http://{addr}/notes/a%2Fb?x=1", headers=spoofed, content=b"hi")
        assert r.status_code == 200
        got = r.json()
        assert got["path"] == "/notes/a/b" and got["query"] == "x=1" and got["body"] == "hi"
        h = got["headers"]
        assert h["x-box-user-email"] == "owner@acme.test" and h["x-box-user-role"] == "admin"
        assert h["x-box-user-name"] == "owner"
        assert h["x-box-user-groups"].startswith("Everyone,")
        assert h["x-box-user-groups"].endswith(",Admins")
        assert h["x-forwarded-for"] == "127.0.0.1"
        assert h["cookie"] == "other=1", "the box login never reaches the add-on"
        cookies = r.headers.get_list("set-cookie")
        assert any(c.startswith("addon=") for c in cookies)
        assert not any(c.startswith("box_session") for c in cookies)
        assert r.headers["content-security-policy"] == "frame-ancestors 'self'"


async def test_gate_login_access_and_state_pages(box, gate):
    addr, upstream = gate
    port = addr.rsplit(":", 1)[1]
    async with box.db.session() as s:
        group = await create_group(s, "Front desk")
        await s.commit()
    await addon_on(box, upstream)
    staff = await cookie_for(box, "staff@acme.test")
    async with serving(fake_addon(), port=upstream), httpx.AsyncClient() as c:
        url = f"http://{addr}/"
        # Not logged in: to the control panel's login, which comes back here.
        r = await c.get(url, headers=HTML)
        assert r.status_code == 302
        assert r.headers["location"] == "http://127.0.0.1/login?next=addon%3Ahello-box"
        assert (await c.get(url)).status_code == 401
        temp = await cookie_for(box, "new@acme.test", must_change=True)
        r = await c.get(url, headers={**temp, **HTML})
        assert r.headers["location"] == "http://127.0.0.1/?next=addon%3Ahello-box"

        # Logged in, but not shared with any of their groups (default: admins only).
        r = await c.get(url, headers={**staff, **HTML})
        assert r.status_code == 403 and "isn't available to you" in r.text
        assert (await c.get(url, headers=staff)).json()["detail"].startswith("Hello box isn't")
        async with box.db.session() as s:
            await registry.set_groups(s, "hello-box", {group.id})
            user = await get_user_by_email(s, "staff@acme.test")
            await set_user_groups(s, user, [group.id])
            await s.commit()
        r = await c.get(url, headers=staff)
        assert r.status_code == 200
        assert r.json()["headers"]["x-box-user-groups"] == "Everyone,Front desk"

        # Stopped, failed or turned off: "isn't running".
        for change in ({"status": "stopped"}, {"status": "failed"}, {"enabled": False}):
            async with box.db.session() as s:
                a = await s.get(Addon, "hello-box")
                a.status, a.enabled = "running", True
                for k, v in change.items():
                    setattr(a, k, v)
                await s.commit()
            r = await c.get(url, headers={**staff, **HTML})
            assert r.status_code == 503 and "isn't running" in r.text, change

    # Running but not answering.
    async with box.db.session() as s:
        a = await s.get(Addon, "hello-box")
        a.status, a.enabled = "running", True
        await s.commit()
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://{addr}/", headers={**staff, **HTML})
        assert r.status_code == 502 and "isn't answering" in r.text

    # A port with no add-on registered.
    async with box.db.session() as s:
        await registry.unregister(s, "hello-box")
        await s.commit()
    async with httpx.AsyncClient() as c:
        r = await c.get(f"http://127.0.0.1:{port}/", headers={**staff, **HTML})
        assert r.status_code == 404 and "No app here" in r.text


async def test_gate_websocket(box, gate, monkeypatch):
    addr, upstream = gate
    await addon_on(box, upstream)
    owner = await cookie_for(box, "owner@acme.test", "admin")
    staff = await cookie_for(box, "staff@acme.test")
    async with serving(fake_addon(), port=upstream):
        async with ws_connect(f"ws://{addr}/ws", additional_headers=owner) as ws:
            headers = json.loads(await ws.recv())
            assert headers["x-box-user-email"] == "owner@acme.test"
            assert "box_session" not in headers.get("cookie", "")
            await ws.send("hi")
            assert await ws.recv() == "echo:hi"
        with pytest.raises(InvalidStatus):  # no access: refused before it opens
            async with ws_connect(f"ws://{addr}/ws", additional_headers=staff):
                pass

        # Turning the add-on off ends open connections at the next re-check.
        monkeypatch.setattr(addon_gate, "SESSION_RECHECK", 0.05)
        async with ws_connect(f"ws://{addr}/ws", additional_headers=owner) as ws:
            await ws.recv()
            async with box.db.session() as s:
                (await s.get(Addon, "hello-box")).enabled = False
                await s.commit()
            async with asyncio.timeout(5):
                with pytest.raises(ConnectionClosed):
                    while True:
                        await ws.recv()


def test_bind_addon_ports_skips_busy_ports(caplog):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()
    port = busy.getsockname()[1]
    try:
        socks = bind_addon_ports("127.0.0.1", range(port, port + 1))
        assert socks == [] and f"skipped: {port}" in caplog.text
    finally:
        busy.close()
