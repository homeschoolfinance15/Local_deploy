from dataclasses import dataclass

import httpx
import pytest

from boxd.auth.api_keys import create_app as create_api_app
from boxd.auth.users import create_user
from boxd.engines import FakeEngine
from boxd.main import create_app
from boxd.models.aliases import set_alias
from boxd.settings import Settings
from boxd.ui import auth_routes
from remote_deploy_shared import HardwareProfile

GiB = 1024**3
# A CPU-only box with 16 GiB RAM: small models fit, 14B is tight, 20B+ won't fit.
TEST_HARDWARE = HardwareProfile(
    os="linux",
    arch="arm64",
    accelerator="cpu",
    cpu_cores=8,
    ram_bytes=16 * GiB,
    disk_total_bytes=1000 * GiB,
    disk_free_bytes=500 * GiB,
)


@dataclass
class Box:
    client: httpx.AsyncClient
    engine: FakeEngine
    app: object
    key: str

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}

    @property
    def db(self):
        return self.app.state.db

    def new_client(self, ip: str = "127.0.0.1") -> httpx.AsyncClient:
        """A separate browser (at address ``ip``): its own cookie jar. Sends the CSRF
        header like box-ui."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(ip, 123)),
            base_url="http://box",
            headers={"X-Box-UI": "1"},
        )

    async def login_as(
        self, email: str, role: str = "user", password: str = "correct horse", must_change=False
    ) -> httpx.AsyncClient:
        async with self.db.session() as s:
            await create_user(s, email, password, role, must_change=must_change)
            await s.commit()
        client = self.new_client()
        r = await client.post("/api/ui/login", json={"email": email, "password": password})
        assert r.status_code == 200, r.text
        return client


@pytest.fixture(autouse=True)
def _fresh_login_limits():
    """Login rate limits are process-wide: every test starts from zero."""
    for limiter in auth_routes.LIMITERS:
        limiter.reset()
    yield
    for limiter in auth_routes.LIMITERS:
        limiter.reset()


@pytest.fixture
def settings(tmp_path) -> Settings:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><div id=root></div>")
    (static / "app.js").write_text("console.log(1)")
    return Settings(
        box_name="test-box", data_dir=tmp_path / "data", static_dir=static, engine="fake"
    )


@pytest.fixture
async def box(settings, monkeypatch) -> Box:
    # Keep the background "keep defaults loaded" task idle; tests drive it explicitly.
    monkeypatch.setattr("boxd.main.KEEP_LOADED_DELAYS", ())
    monkeypatch.setattr("boxd.main.KEEP_LOADED_INTERVAL", 3600)
    # Fit checks must not depend on the test machine's real free disk space.
    monkeypatch.setattr("boxd.ui.models_routes.refresh_disk", lambda hw, _path: hw)
    engine = FakeEngine(installed=["qwen2.5:0.5b", "llama3.1:8b", "nomic-embed-text"])
    app = create_app(settings, engine=engine, hardware=TEST_HARDWARE)
    async with app.router.lifespan_context(app):
        async with app.state.db.session() as s:
            _, key = await create_api_app(s, "Hermes", "hermes")
            await set_alias(s, "assistant", "qwen2.5:0.5b")
            await s.commit()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://box") as client:
            yield Box(client=client, engine=engine, app=app, key=key)


@pytest.fixture
async def admin(box) -> httpx.AsyncClient:
    """A logged-in admin's browser."""
    client = await box.login_as("admin@box.test", "admin")
    yield client
    await client.aclose()
