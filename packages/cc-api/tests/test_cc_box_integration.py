"""The whole milestone 5 path in one process: wizard → enroll (playing box-manager) →
boxd pulls its config and sends heartbeats → Fleet shows the box; revoke stops it."""

import httpx
import pytest
from cc_testing import SPARK_HW

from boxd.engines import FakeEngine
from boxd.main import create_app as create_box_app
from boxd.models.aliases import set_alias
from boxd.settings import Settings as BoxSettings
from boxd.sync import service as sync_service
from boxd.sync.identity import DeviceIdentity, save_identity
from remote_deploy_shared.device import ComponentVersions, EnrollRequest, InstallProgress


@pytest.fixture
async def box_app(tmp_path, cc, monkeypatch):
    monkeypatch.setattr("boxd.main.KEEP_LOADED_DELAYS", ())
    monkeypatch.setattr("boxd.main.KEEP_LOADED_INTERVAL", 3600)
    monkeypatch.setattr(sync_service.SyncService, "start", lambda self: None)
    settings = BoxSettings(
        box_name="acme-dental",
        data_dir=tmp_path / "box",
        static_dir=tmp_path,
        engine="fake",
        cc_url="http://cc",
    )
    app = create_box_app(
        settings,
        engine=FakeEngine(installed=["qwen2.5:32b", "nomic-embed-text"]),
        hardware=SPARK_HW,
        cc_transport=cc.transport(),
    )
    async with app.router.lifespan_context(app):
        async with app.state.db.session() as s:
            await set_alias(s, "assistant", "qwen2.5:32b")
            await s.commit()
        yield app


async def test_wizard_to_fleet(cc, box_app, monkeypatch):
    from datetime import timedelta

    from cc_api import fleet

    monkeypatch.setattr(fleet, "MIN_HEARTBEAT_INTERVAL", timedelta(0))  # back-to-back here
    out = await cc.create_box()
    box_id = out["box"]["id"]

    # box-manager's part (milestone 6): enroll, write device.json, report progress.
    async with cc.device() as dev:
        resp = await dev.enroll(
            EnrollRequest(
                claim_code=out["claim_code"],
                hardware=SPARK_HW,
                hostname="spark",
                versions=ComponentVersions(boxd="0.1.0"),
            )
        )
    save_identity(
        box_app.state.settings.data_dir, DeviceIdentity(resp.device_id, resp.device_token)
    )
    async with cc.device(resp.device_token) as dev:
        await dev.progress(InstallProgress(step="report", status="ok", result="ready"))

    sync = box_app.state.sync
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    # The operator's defaults reached the box (wizard: any_installed, training data off).
    async with box_app.state.db.session() as s:
        from boxd.db.kv import get_setting

        assert await get_setting(s, "model_policy") == "any_installed"
    assert await sync.send_heartbeat() is True

    rows = {b["id"]: b for b in (await cc.client.get("/api/boxes")).json()}
    box = rows[box_id]
    assert box["status"] == "ready" and box["connection"] == "online"
    assert box["summary"]["default_models"] == {"assistant": "qwen2.5:32b"}
    assert box["versions"]["boxd"]

    # Config edit in the CC → the heartbeat ack's ETag differs → boxd pulls at once.
    body = (await cc.client.get(f"/api/boxes/{box_id}")).json()["config"]["spec"]
    body |= {"name": "acme-dental", "client_id": box["client"]["id"], "flags": {"chat": False}}
    assert (await cc.client.put(f"/api/boxes/{box_id}/config", json=body)).status_code == 200
    await sync.send_heartbeat()
    assert sync._config_now.is_set()
    await sync.sync_config()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=box_app), base_url="http://box"
    ) as http:
        flags = (await http.get("/api/ui/info")).json()["flags"]
    assert flags == {"chat": False, "training_data": True}

    # Client turns health sharing off → the CC shows "Reporting off".
    async with box_app.state.db.session() as s:
        from boxd.db.kv import set_setting

        await set_setting(s, "metrics_enabled", False)
        await s.commit()
    assert await sync.send_heartbeat() is False
    await sync.sync_config()
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["metrics_enabled"] is False
    # (still "online" until its last heartbeat ages out; then "reporting_off")

    # Revoke → boxd notices and stops.
    await cc.client.post(f"/api/boxes/{box_id}/revoke")
    assert await sync.sync_config() == sync_service.REVOKED_INTERVAL
    assert sync.revoked


async def test_catalog_reaches_the_box(cc, box_app):
    """Operator publishes a model → the box's next config check fetches the catalog, keeps
    it across restarts, and the CC sees the box is current."""
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(
            EnrollRequest(claim_code=out["claim_code"], hardware=SPARK_HW, hostname="spark")
        )
    save_identity(
        box_app.state.settings.data_dir, DeviceIdentity(resp.device_id, resp.device_token)
    )
    sync = box_app.state.sync
    seed_version = box_app.state.catalog.version
    await sync.sync_config()
    assert box_app.state.catalog.version == seed_version, "same version: nothing fetched"

    entry = {
        "ref": "acme-llm:8b",
        "name": "Acme LLM 8B",
        "category": "chat",
        "summary": "Made for this test.",
        "size_bytes": "5GB",
        "min_memory_bytes": "7GB",
    }
    r = await cc.client.post("/api/catalog", json={"entry": entry, "published": True})
    assert r.status_code == 201
    assert (await cc.client.get("/api/catalog")).json()["boxes"]["current"] == 0
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL
    assert box_app.state.catalog.version == "cc-1"
    assert box_app.state.catalog.entry("acme-llm:8b").name == "Acme LLM 8B"
    box = (await cc.client.get(f"/api/boxes/{out['box']['id']}")).json()
    assert box["versions"]["catalog"] == "cc-1"
    assert await sync.sync_config() == sync_service.CONFIG_INTERVAL  # nothing new

    # Kept in sync_state: a restarted boxd starts with the CC's catalog.
    restarted = create_box_app(
        box_app.state.settings, engine=FakeEngine(), hardware=SPARK_HW, cc_transport=None
    )
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.catalog.version == "cc-1"
