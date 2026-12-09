from datetime import UTC, datetime, timedelta

import pytest
from cc_testing import SPARK_HW

from cc_api import fleet
from cc_api.db import utcnow
from cc_api.db.tables import Box, HeartbeatRow
from remote_deploy_shared.device import (
    ComponentVersions,
    EnrollRequest,
    GpuUsage,
    Heartbeat,
    RequestStats,
)

GiB = 1024**3


async def enrolled(cc, **overrides) -> tuple[int, str]:
    out = await cc.create_box(**overrides)
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(claim_code=out["claim_code"], hardware=SPARK_HW))
    return out["box"]["id"], resp.device_token


def heartbeat(**kw) -> Heartbeat:
    base = dict(
        sent_at=datetime.now(UTC),
        versions=ComponentVersions(boxd="0.1.0"),
        cpu_percent=12.5,
        ram_total_bytes=128 * GiB,
        ram_used_bytes=32 * GiB,
        disk_total_bytes=1000 * GiB,
        disk_used_bytes=400 * GiB,
        gpus=[GpuUsage(name="NVIDIA GB10", util_percent=40)],
        default_models={"assistant": "qwen2.5:32b", "embed": "nomic-embed-text"},
        requests=RequestStats(window_s=60, count=7, errors=1, p50_ms=300, p95_ms=900),
    )
    return Heartbeat(**(base | kw))


async def test_config_etag_and_reporting_flag(cc):
    box_id, token = await enrolled(cc)
    async with cc.device(token) as dev:
        config, etag = await dev.get_config(box_version="0.1.0", metrics_enabled=False)
        assert config.flags == {"training_data": False}
        assert config.settings.model_policy == "any_installed"
        assert await dev.get_config(etag, metrics_enabled=False) == (None, etag)
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["connection"] == "reporting_off" and box["versions"]["boxd"] == "0.1.0"

    # Client-level flags apply to the box (its own flags win), and change the ETag.
    cid = box["client"]["id"]
    await cc.client.put(
        f"/api/clients/{cid}",
        json={"name": "Acme Dental", "flags": {"chat": False, "training_data": True}},
    )
    async with cc.device(token) as dev:
        config, etag2 = await dev.get_config(etag)
    assert etag2 != etag and config.flags == {"chat": False, "training_data": False}


async def test_heartbeat_makes_box_online(cc):
    box_id, token = await enrolled(cc)
    async with cc.device(token) as dev:
        ack = await dev.heartbeat(heartbeat())
        _, etag = await dev.get_config()
    assert ack.config_etag == etag and ack.heartbeat_interval_s == 60
    rows = {b["id"]: b for b in (await cc.client.get("/api/boxes")).json()}
    box = rows[box_id]
    assert box["connection"] == "online" and box["metrics_enabled"] is True
    s = box["summary"]
    assert s["cpu_percent"] == 12.5 and s["ram_percent"] == 25.0 and s["disk_percent"] == 40.0
    assert s["gpu_percent"] == 40 and s["requests"]["count"] == 7
    assert s["default_models"]["assistant"] == "qwen2.5:32b"
    assert box["alerts"] == []


async def test_alerts(cc):
    box_id, token = await enrolled(cc)
    async with cc.device(token) as dev:
        await dev.heartbeat(
            heartbeat(
                disk_used_bytes=950 * GiB,
                gpus=[GpuUsage(name="GB10", error="nvidia-smi failed")],
                engine_ok=False,
                engine_error="connection refused",
            )
        )
    codes = {a["code"] for a in (await cc.client.get(f"/api/boxes/{box_id}")).json()["alerts"]}
    assert codes == {"disk", "gpu", "engine"}

    async with cc.db.session() as s:
        box = await s.get(Box, box_id)
        box.last_seen_at = box.last_heartbeat_at = utcnow() - timedelta(hours=2)
        await s.commit()
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["connection"] == "offline"
    assert [a["code"] for a in box["alerts"]] == ["offline"]  # stale heartbeat data ignored


def test_connection_states():
    now = utcnow()
    box = Box(last_seen_at=None, metrics_enabled=None)
    assert fleet.connection(box, now) == "never"
    box.last_seen_at = now - timedelta(minutes=4)
    assert fleet.connection(box, now) == "online"  # config pulls, metrics state unknown
    box.metrics_enabled = False
    assert fleet.connection(box, now) == "reporting_off"
    box.last_seen_at = now - timedelta(minutes=20)
    assert fleet.connection(box, now) == "offline"


async def test_metric_series_and_retention(cc):
    box_id, _ = await enrolled(cc)
    now = utcnow()
    async with cc.db.session() as s:
        for minutes_ago in range(0, 120, 1):
            hb = heartbeat(cpu_percent=float(minutes_ago % 10)).model_dump(mode="json")
            s.add(
                HeartbeatRow(
                    box_id=box_id, received_at=now - timedelta(minutes=minutes_ago), data=hb
                )
            )
        s.add(
            HeartbeatRow(
                box_id=box_id,
                received_at=now - timedelta(days=40),
                data=heartbeat().model_dump(mode="json"),
            )
        )
        await s.commit()
    series = (await cc.client.get(f"/api/boxes/{box_id}/metrics?hours=1")).json()
    assert series["bucket_s"] == 60 and 59 <= len(series["points"]) <= 61
    day = (await cc.client.get(f"/api/boxes/{box_id}/metrics?hours=24")).json()
    assert day["bucket_s"] == 300
    assert sum(p["requests"] for p in day["points"]) == 120 * 7
    assert all(p["p95_ms"] == 900 for p in day["points"])
    async with cc.db.session() as s:
        assert await fleet.prune_heartbeats(s, now - timedelta(days=30)) == 1
        await s.commit()


@pytest.mark.parametrize("hours", [0, 10_000])
async def test_metric_hours_are_clamped(cc, hours):
    box_id, _ = await enrolled(cc)
    r = await cc.client.get(f"/api/boxes/{box_id}/metrics?hours={hours}")
    assert r.status_code == 200
