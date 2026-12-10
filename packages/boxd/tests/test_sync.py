"""boxd ↔ Command Center sync against a fake CC (the real CC is exercised in
packages/cc-api/tests/test_cc_box_integration.py)."""

import json

import httpx
import pytest

from boxd.engines import FakeEngine
from boxd.main import create_app
from boxd.models.aliases import set_alias
from boxd.sync import service as sync_service
from boxd.sync import state as sync_state
from boxd.sync.identity import DeviceIdentity, load_identity, save_identity
from remote_deploy_shared.device import DeviceConfig
from remote_deploy_shared.hardware import HardwareProfile

TEST_HARDWARE = HardwareProfile(os="linux", arch="arm64", accelerator="cpu", ram_bytes=16 * 1024**3)


class FakeCC:
    def __init__(self) -> None:
        self.config = DeviceConfig(box_name="test-box", client_name="Acme", config_version=1)
        self.requests: list[httpx.Request] = []
        self.heartbeats: list[dict] = []
        self.status = 200
        self.raw_config: bytes | None = None
        self.catalog: bytes | None = None  # GET /device/catalog body

    @property
    def etag(self) -> str:
        return f'"{hash(self.config.model_dump_json()) & 0xFFFFFFFF:x}"'

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": {"code": "x", "message": "nope"}})
        if request.url.path == "/device/config":
            if self.raw_config is not None:  # an invalid answer
                return httpx.Response(200, content=self.raw_config, headers={"ETag": '"bad"'})
            if request.headers.get("if-none-match") == self.etag:
                return httpx.Response(304, headers={"ETag": self.etag})
            return httpx.Response(200, json=self.config.model_dump(), headers={"ETag": self.etag})
        if request.url.path == "/device/catalog" and self.catalog is not None:
            return httpx.Response(200, content=self.catalog)
        if request.url.path == "/device/heartbeat":
            self.heartbeats.append(json.loads(request.content))
            return httpx.Response(200, json={"config_etag": self.etag})
        return httpx.Response(404)


@pytest.fixture
async def synced(settings, monkeypatch):
    """A box with cc_url set, talking to a FakeCC. Loops are off; tests drive each round."""
    monkeypatch.setattr("boxd.main.KEEP_LOADED_DELAYS", ())
    monkeypatch.setattr("boxd.main.KEEP_LOADED_INTERVAL", 3600)
    monkeypatch.setattr(sync_service.SyncService, "start", lambda self: None)
    fake = FakeCC()
    settings = settings.model_copy(update={"cc_url": "http://cc"})
    engine = FakeEngine(installed=["qwen2.5:0.5b", "nomic-embed-text"])
    app = create_app(
        settings,
        engine=engine,
        hardware=TEST_HARDWARE,
        cc_transport=httpx.MockTransport(fake.handler),
    )
    async with app.router.lifespan_context(app):
        async with app.state.db.session() as s:
            await set_alias(s, "assistant", "qwen2.5:0.5b")
            await s.commit()
        yield app, fake


def enroll(app) -> None:
    save_identity(app.state.settings.data_dir, DeviceIdentity("dev-1", "dt_secret"))


def test_identity_file_is_private(tmp_path):
    path = save_identity(tmp_path, DeviceIdentity("d", "t"))
    assert path.stat().st_mode & 0o777 == 0o600
    assert load_identity(tmp_path) == DeviceIdentity("d", "t")
    path.write_text("{bad")
    assert load_identity(tmp_path) is None


async def test_not_enrolled_does_nothing(synced):
    app, fake = synced
    sync = app.state.sync
    assert await sync.sync_config() == sync_service.NOT_ENROLLED_INTERVAL
    assert await sync.send_heartbeat() is False
    assert fake.requests == []
    status = await sync.status()
    assert status["configured"] and not status["enrolled"]


async def test_config_pull_applies_defaults_and_uses_etag(synced, admin_of):
    app, fake = synced
    enroll(app)
    fake.config.settings.model_policy = "any_installed"
    fake.config.settings.trace_recording = False
    fake.config.flags = {"training_data": False}
    sync = app.state.sync
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    req = fake.requests[-1]
    assert req.headers["authorization"] == "Bearer dt_secret"
    assert req.headers["x-protocol-version"] == "1"
    assert req.headers["x-box-metrics"] == "on"

    admin = await admin_of(app)
    assert (await admin.get("/api/ui/settings")).json()["model_policy"] == "any_installed"
    info = (await admin.get("/api/ui/info")).json()
    assert info["flags"] == {"chat": True, "training_data": False}
    r = await admin.post("/api/ui/apps", json={"name": "New App", "preset": "other"})
    assert r.json()["app"]["recording"] is False  # operator default for new apps

    await sync.sync_config()
    assert fake.requests[-1].headers["if-none-match"]  # unchanged → 304
    status = (await admin.get("/api/ui/box")).json()["command_center"]
    assert status["enrolled"] and status["client_name"] == "Acme" and status["last_config_at"]


async def test_client_choice_beats_cc_default(synced, admin_of):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    admin = await admin_of(app)
    fake.config.settings.metrics_enabled = False  # operator ordered it off
    await sync.sync_config()
    assert (await admin.get("/api/ui/settings")).json()["metrics_enabled"] is False
    r = await admin.patch("/api/ui/settings", json={"metrics_enabled": True})  # client: on
    assert r.json()["metrics_enabled"] is True
    fake.config.settings.metrics_enabled = True
    await sync.sync_config()
    fake.config.settings.metrics_enabled = False  # CC flips it again: ignored
    await sync.sync_config()
    assert (await admin.get("/api/ui/settings")).json()["metrics_enabled"] is True

    await admin.patch("/api/ui/settings", json={"metrics_enabled": False})  # client: off
    fake.config.settings.metrics_enabled = True  # the CC can't turn sharing back on
    await sync.sync_config()
    assert (await admin.get("/api/ui/settings")).json()["metrics_enabled"] is False
    assert fake.requests[-1].headers["x-box-metrics"] == "off"


async def test_heartbeat_only_with_health_sharing(synced, admin_of):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://box"
    ) as http:
        from boxd.auth.api_keys import create_app as create_api_app

        async with app.state.db.session() as s:
            api_app, key = await create_api_app(s, "Agent", "other")
            api_app.recording = False  # counted in stats even when not recorded
            await s.commit()
        for content in ("secret prompt one", "secret prompt two"):
            r = await http.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": "assistant", "messages": [{"role": "user", "content": content}]},
            )
            assert r.status_code == 200
        r = await http.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "nope", "messages": []},
        )  # rejected before forwarding: not counted

    assert await sync.send_heartbeat() is True
    hb = fake.heartbeats[-1]
    assert hb["requests"]["count"] == 2 and hb["requests"]["errors"] == 0
    assert hb["default_models"] == {"assistant": "qwen2.5:0.5b"}
    assert hb["installed_models"] == 2 and hb["engine_ok"] is True
    assert hb["versions"]["boxd"] and hb["ram_total_bytes"] > 0
    assert hb["tunnel"] == "unknown"
    assert "secret prompt" not in json.dumps(hb)  # health numbers only
    assert await sync.send_heartbeat() is True
    assert fake.heartbeats[-1]["requests"]["count"] == 0  # a new window each time

    admin = await admin_of(app)
    await admin.patch("/api/ui/settings", json={"metrics_enabled": False})
    n = len(fake.heartbeats)
    assert await sync.send_heartbeat() is False
    assert len(fake.heartbeats) == n


async def test_heartbeat_ack_with_new_etag_triggers_config_pull(synced):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    await sync.sync_config()
    assert not sync._config_now.is_set()
    fake.config.flags = {"chat": False}  # changed in the CC
    await sync.send_heartbeat()
    assert sync._config_now.is_set()


async def test_revoked_and_unreachable(synced):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    fake.status = 401
    assert await sync.sync_config() == sync_service.REVOKED_INTERVAL
    assert sync.revoked and "re-enroll" in sync.last_error
    assert await sync.send_heartbeat() is False
    # Re-enrolled: a new device.json clears the revoked state.
    fake.status = 200
    save_identity(app.state.settings.data_dir, DeviceIdentity("dev-1", "dt_new"))
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    assert not sync.revoked and sync.last_error is None
    assert fake.requests[-1].headers["authorization"] == "Bearer dt_new"

    fake.status = 503
    first = await sync.sync_config()
    second = await sync.sync_config()
    assert first < second <= sync_service.MAX_BACKOFF * 1.2  # backoff grows
    assert sync.last_error == "nope"


async def test_unassigned_config_applies_nothing(synced, admin_of):
    app, fake = synced
    enroll(app)
    fake.config = DeviceConfig(assigned=False)
    fake.config.settings.metrics_enabled = False
    await app.state.sync.sync_config()
    admin = await admin_of(app)
    assert (await admin.get("/api/ui/settings")).json()["metrics_enabled"] is True


@pytest.fixture
async def admin_of():
    clients = []

    async def make(app) -> httpx.AsyncClient:
        from boxd.auth.users import create_user

        async with app.state.db.session() as s:
            await create_user(s, "admin@box.test", "correct horse", "admin", must_change=False)
            await s.commit()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://box", headers={"X-Box-UI": "1"}
        )
        r = await client.post(
            "/api/ui/login", json={"email": "admin@box.test", "password": "correct horse"}
        )
        assert r.status_code == 200
        clients.append(client)
        return client

    yield make
    for c in clients:
        await c.aclose()


async def test_unknown_flags_are_ignored(synced, admin_of):
    app, fake = synced
    enroll(app)
    fake.config.flags = {"chat": False, "self_destruct": True}
    await app.state.sync.sync_config()
    admin = await admin_of(app)
    assert (await admin.get("/api/ui/info")).json()["flags"] == {
        "chat": False,
        "training_data": True,
    }
    async with app.state.db.session() as s:
        stored = await sync_state.get_state(s, sync_state.CONFIG)
    assert stored["flags"] == {"chat": False}
    config = DeviceConfig(box_name="b", flags={"chat": True, "other": False})
    assert sync_state.effective_flags(config) == {"chat": True, "training_data": True}


async def test_invalid_config_response_is_tracked_as_a_failure(synced):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    for bad in (b"{not json", b'{"assigned": "maybe"}'):
        fake.raw_config = bad
        failures = sync._failures
        delay = await sync.sync_config()
        assert delay < sync_service.CONFIG_INTERVAL
        assert sync._failures == failures + 1 and sync.last_error
    fake.raw_config = None
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    assert sync.last_error is None and sync._failures == 0


async def test_new_catalog_version_fetches_the_catalog(synced, admin_of):
    app, fake = synced
    enroll(app)
    sync = app.state.sync
    seed = app.state.catalog
    fake.config.catalog_version = seed.version
    await sync.sync_config()
    assert not any(r.url.path == "/device/catalog" for r in fake.requests)

    # A new version the CC can't serve yet: counted as a failure, retried with backoff.
    fake.config.catalog_version = "cc-7"
    assert await sync.sync_config() > sync_service.BACKOFF_BASE * 0.7
    assert "catalog" in sync.last_error and app.state.catalog is seed
    # A catalog that fails validation is rejected the same way.
    fake.catalog = b'{"version": "cc-7", "entries": [], "defaults": {"chat": ["x"]}}'
    assert await sync.sync_config() != sync_service.CONFIG_INTERVAL
    assert app.state.catalog is seed

    catalog = seed.model_copy(update={"version": "cc-7", "entries": seed.entries[:3]})
    catalog = catalog.model_copy(update={"defaults": {}})
    fake.catalog = catalog.model_dump_json().encode()
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    assert sync.last_error is None
    assert app.state.catalog.version == "cc-7" and len(app.state.catalog.entries) == 3
    admin = await admin_of(app)
    models = (await admin.get("/api/ui/models")).json()
    assert models["catalog_version"] == "cc-7" and len(models["catalog"]) == 3
    fetches = sum(r.url.path == "/device/catalog" for r in fake.requests)
    await sync.sync_config()
    assert sum(r.url.path == "/device/catalog" for r in fake.requests) == fetches


async def test_unreadable_stored_catalog_falls_back_to_the_seed(synced):
    app, _ = synced
    async with app.state.db.session() as s:
        await sync_state.set_state(s, sync_state.CATALOG, {"version": "cc-1", "entries": "?"})
        await s.commit()
        assert await sync_state.stored_catalog(s) is None
        await sync_state.set_state(s, sync_state.CATALOG, app.state.catalog.model_dump(mode="json"))
        await s.commit()
        assert (await sync_state.stored_catalog(s)).version == app.state.catalog.version


def test_backoff_never_overflows():
    assert sync_service.backoff(1) < sync_service.backoff(4)
    assert sync_service.backoff(5000) <= sync_service.MAX_BACKOFF * 1.2
