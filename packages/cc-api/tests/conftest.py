import os
from dataclasses import dataclass

import httpx
import pytest
from cc_testing import OP_EMAIL, OP_PASSWORD, wizard_body

from cc_api.auth import create_operator
from cc_api.main import create_app
from cc_api.settings import Settings
from cc_api.tailscale import NotConfigured
from remote_deploy_shared.client import DeviceClient


@dataclass
class CC:
    app: object
    client: httpx.AsyncClient  # logged-in operator browser

    @property
    def db(self):
        return self.app.state.db

    def transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.app)

    def browser(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport(), base_url="http://cc", headers={"X-CC-UI": "1"}
        )

    def device(self, token: str | None = None) -> DeviceClient:
        return DeviceClient("http://cc", token, transport=self.transport())

    async def create_box(self, **overrides) -> dict:
        r = await self.client.post("/api/boxes", json=wizard_body(**overrides))
        assert r.status_code == 201, r.text
        return r.json()


def database_url(tmp_path) -> str:
    # CC_TEST_DATABASE_URL runs the suite against Postgres (e.g. the dev compose one).
    return os.environ.get("CC_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/cc.db"


@pytest.fixture
def cc_settings(tmp_path) -> Settings:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><div id=root></div>")
    return Settings(
        database_url=database_url(tmp_path),
        static_dir=static,
        public_url="http://cc.test",
        get_url="https://get.example.test",
    )


async def _reset_postgres(url: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


def reset_rate_limiters() -> None:
    """Fresh rate limiters per test (module-level state)."""
    from cc_api.routes import auth, device

    for limiter in (
        auth.login_failures,
        auth.login_ip_attempts,
        auth.login_email_attempts,
        device.enroll_failures,
        device.usb_enrollments,
        device.remote_access_mints,
    ):
        limiter.reset()


@pytest.fixture
def cc_release_transport() -> httpx.AsyncBaseTransport | None:
    """Where the CC fetches releases from (GitHub, manifest URLs); tests override it."""
    return None


@pytest.fixture
async def cc(cc_settings, cc_release_transport) -> CC:
    if cc_settings.database_url.startswith("postgresql"):
        await _reset_postgres(cc_settings.database_url)
    reset_rate_limiters()
    app = create_app(
        cc_settings, remote_access=NotConfigured(), release_transport=cc_release_transport
    )
    async with app.router.lifespan_context(app):
        async with app.state.db.session() as s:
            await create_operator(s, OP_EMAIL, OP_PASSWORD, "Op", must_change=False)
            await s.commit()
        cc = CC(app=app, client=None)  # type: ignore[arg-type]
        async with cc.browser() as client:
            r = await client.post("/api/login", json={"email": OP_EMAIL, "password": OP_PASSWORD})
            assert r.status_code == 200, r.text
            cc.client = client
            yield cc
