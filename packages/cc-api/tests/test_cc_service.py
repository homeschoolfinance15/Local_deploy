from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

from cc_api.cli import main as cli_main
from cc_api.db import migrate_blocking
from cc_api.db.tables import Base


def test_migrations_match_tables(tmp_path):
    db = tmp_path / "m.db"
    migrate_blocking(f"sqlite+aiosqlite:///{db}")
    engine = create_engine(f"sqlite:///{db}")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], diff


async def test_health_info_and_spa(cc):
    assert (await cc.client.get("/healthz")).json()["status"] == "ok"
    assert (await cc.client.get("/api/info")).json()["version"]
    r = await cc.client.get("/fleet/some/page")
    assert r.status_code == 200 and "root" in r.text
    assert (await cc.client.get("/api/nope")).status_code == 404
    assert (await cc.client.get("/device/nope")).status_code == 404


def test_cli_operators_and_usb_key(tmp_path, monkeypatch, capsys):
    url = f"sqlite+aiosqlite:///{tmp_path}/cli.db"
    monkeypatch.setenv("CC_DATABASE_URL", url)
    assert cli_main(["operators", "create", "Me@CC.test", "--name", "Me"]) == 0
    assert "Temporary password" in capsys.readouterr().out
    assert cli_main(["operators", "create", "me@cc.test"]) == 1
    assert cli_main(["operators", "list"]) == 0
    assert "me@cc.test" in capsys.readouterr().out
    assert cli_main(["operators", "reset-password", "me@cc.test"]) == 0
    assert cli_main(["usb-key"]) == 0
    assert "uek_" in capsys.readouterr().out


def test_settings_resolve_relative_sqlite_path(tmp_path):
    from cc_api.settings import Settings

    cfg = tmp_path / "cc.toml"
    cfg.write_text('database_url = "sqlite+aiosqlite:///cc/cc.db"\nstatic_dir = "web"\n')
    s = Settings.load(cfg)
    assert s.database_url == f"sqlite+aiosqlite:///{tmp_path.resolve()}/cc/cc.db"
    assert s.static_dir == tmp_path.resolve() / "web"


def test_settings_env_beats_toml(tmp_path, monkeypatch):
    from cc_api.settings import Settings

    cfg = tmp_path / "cc.toml"
    cfg.write_text('database_url = "sqlite+aiosqlite:///cc/cc.db"\nport = 9100\n')
    monkeypatch.setenv("CC_DATABASE_URL", "postgresql+asyncpg://cc:cc@db/cc")
    s = Settings.load(cfg)
    assert s.database_url == "postgresql+asyncpg://cc:cc@db/cc"
    assert s.port == 9100


async def test_settings_page(cc):
    s = (await cc.client.get("/api/settings")).json()
    assert s["remote_access"] == {
        "provider": "none", "configured": False, "tailnet": None, "tags": ["tag:box"]
    }  # fmt: skip
    assert s["usb_enrollment_key"] is None and s["catalog_version"] == "seed-1"
