import asyncio
from contextlib import suppress

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine

from boxd import main
from boxd.auth.api_keys import create_app as create_api_app
from boxd.cli import main as cli
from boxd.db import TRACES_MIGRATIONS_DIR, migrate
from boxd.db.tables import Base
from boxd.engines import FakeEngine
from boxd.models.aliases import DefaultNotLoaded, load_missing_defaults, set_default
from boxd.settings import Settings
from boxd.traces.tables import TracesBase


def test_migrations_match_tables(tmp_path):
    db = tmp_path / "box.db"
    migrate(db)
    with create_engine(f"sqlite:///{db}").connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"tables.py and migrations differ; add a migration: {diff}"

    traces = tmp_path / "traces.db"
    migrate(traces, TRACES_MIGRATIONS_DIR)
    with create_engine(f"sqlite:///{traces}").connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), TracesBase.metadata)
    assert diff == [], f"traces/tables.py and traces migrations differ: {diff}"


async def test_healthz_and_info(box):
    r = await box.client.get("/healthz")
    assert r.json()["engine"] == {"ok": True, "version": "fake"}
    r = await box.client.get("/api/ui/info")
    assert r.json()["box_name"] == "test-box"


async def test_spa_serving(box):
    r = await box.client.get("/")
    assert "root" in r.text
    r = await box.client.get("/app.js")
    assert r.text == "console.log(1)"
    r = await box.client.get("/models/some/client/route")
    assert "root" in r.text, "unknown paths fall back to index.html"
    r = await box.client.get("/../../etc/passwd")
    assert "root" in r.text
    r = await box.client.get("/api/ui/nope")
    assert r.status_code == 404


async def test_load_missing_defaults_and_set_default(box):
    async with box.db.session() as s:
        assert await load_missing_defaults(s, box.engine) == {"qwen2.5:0.5b": None}
        assert await load_missing_defaults(s, box.engine) == {}, "already loaded: no-op"
    assert box.engine.loaded == {"qwen2.5:0.5b": True}
    async with box.db.session() as s:
        await set_default(s, box.engine, "assistant", "llama3.1:8b")
    assert box.engine.loaded == {"llama3.1:8b": True}


async def test_set_default_saved_but_not_loaded(box):
    box.engine.installed.add("big:70b")
    real_load = box.engine.load

    async def failing_load(model, pin):
        if model == "big:70b":
            raise main.EngineError(500, "out of memory")
        await real_load(model, pin)

    box.engine.load = failing_load
    async with box.db.session() as s:
        with pytest.raises(DefaultNotLoaded):
            await set_default(s, box.engine, "assistant", "big:70b")
    async with box.db.session() as s:
        assert await load_missing_defaults(s, box.engine) == {"big:70b": "out of memory"}


async def test_keep_defaults_loaded_waits_for_engine(box, monkeypatch, caplog):
    """Ollama starts after boxd (boot), then restarts later: defaults get pinned both times."""
    monkeypatch.setattr(main, "KEEP_LOADED_DELAYS", (0, 0, 0))
    monkeypatch.setattr(main, "KEEP_LOADED_INTERVAL", 0)
    box.engine.down = True
    task = asyncio.create_task(main.keep_defaults_loaded(box.db, box.engine))
    try:
        for _ in range(20):
            await asyncio.sleep(0)
        assert box.engine.loaded == {}
        box.engine.down = False
        await _until(lambda: box.engine.loaded == {"qwen2.5:0.5b": True})
        box.engine.loaded.clear()  # Ollama restarted: everything unloaded
        await _until(lambda: box.engine.loaded == {"qwen2.5:0.5b": True})
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task  # must finish before the fixture disposes the DB
    unreachable = [r for r in caplog.records if "engine unreachable" in r.getMessage()]
    assert len(unreachable) == 1, "a repeated error is logged once"


async def _until(predicate, tries: int = 200) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def test_duplicate_or_empty_app_name(box):
    async with box.db.session() as s:
        with pytest.raises(ValueError, match="already exists"):
            await create_api_app(s, "Hermes")
        with pytest.raises(ValueError, match="required"):
            await create_api_app(s, "  ")


def test_settings_resolve_relative_paths(tmp_path):
    cfg = tmp_path / "box9.toml"
    cfg.write_text('box_name = "box9"\nport = 8089\ndata_dir = "box9"\n')
    s = Settings.load(cfg)
    assert s.port == 8089
    assert s.data_dir == tmp_path / "box9"


def test_cli_apps_and_policy(tmp_path, capsys):
    cfg = tmp_path / "b.toml"
    cfg.write_text('data_dir = "data"\nengine = "fake"\n')
    assert cli(["apps", "create", "My Harness", "--config", str(cfg)]) == 0
    assert "sk-box-" in capsys.readouterr().out
    assert cli(["apps", "list", "--config", str(cfg)]) == 0
    assert "My Harness" in capsys.readouterr().out
    assert cli(["policy", "any_installed", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.strip() == "any_installed"
    # FakeEngine in a fresh process only has qwen2.5:0.5b installed.
    assert cli(["aliases", "set", "assistant", "missing:1b", "--config", str(cfg)]) == 1
    assert cli(["aliases", "set", "assistant", "qwen2.5:0.5b", "--config", str(cfg)]) == 0


async def test_fake_engine_unknown_model():
    e = FakeEngine()
    assert [m.name for m in await e.list_installed()] == ["qwen2.5:0.5b"]


def test_detect_hardware_on_this_machine(tmp_path):
    from boxd.system.hardware import detect_hardware

    hw = detect_hardware(tmp_path / "not-created-yet")
    assert hw.ram_bytes > 0 and hw.cpu_cores > 0
    assert hw.disk_total_bytes > 0


def test_seed_catalog_is_valid():
    from boxd.models.catalog import seed_catalog
    from remote_deploy_shared import Category

    catalog = seed_catalog()
    for category, refs in catalog.defaults.items():
        for ref in refs:
            assert catalog.entry(ref).category == category, ref
    assert catalog.defaults[Category.embed], "every box needs an embedding default"
