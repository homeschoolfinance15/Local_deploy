"""Fleet: connection state, alerts, heartbeat ingest, metric series, retention (SPEC §14.1).

Two separate ideas per box:
- ``status`` (lifecycle, stored): pending → installing → ready | failed; unassigned; revoked.
- ``connection`` (computed): online (recent heartbeat, or recent config pull), reporting_off
  (config pulls arrive but the client turned health sharing off), offline, never.
Alerts are computed when read (no notifications yet).
"""

import asyncio
import logging
from datetime import datetime, timedelta
from statistics import mean
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.db import Database, utcnow
from cc_api.db.tables import Box, HeartbeatRow
from remote_deploy_shared.device import Heartbeat

log = logging.getLogger("cc_api.fleet")

HEARTBEAT_FRESH = timedelta(minutes=3)  # 3 missed 60 s heartbeats
SEEN_FRESH = timedelta(minutes=15)  # config pulls every 5 min
OFFLINE_ALERT_AFTER = timedelta(hours=1)
DISK_ALERT_PERCENT = 90
# Heartbeats closer together than this are refused (boxd sends one a minute).
MIN_HEARTBEAT_INTERVAL = timedelta(seconds=10)


def connection(box: Box, now: datetime) -> str:
    if box.last_seen_at is None:
        return "never"
    if box.last_heartbeat_at and now - box.last_heartbeat_at < HEARTBEAT_FRESH:
        return "online"
    if now - box.last_seen_at < SEEN_FRESH:
        return "reporting_off" if box.metrics_enabled is False else "online"
    return "offline"


def alerts(box: Box, now: datetime) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []

    def add(level: str, code: str, message: str) -> None:
        out.append({"level": level, "code": code, "message": message})

    if box.status == "revoked":
        return out
    if box.status == "failed":
        add("error", "install_failed", "Install failed.")
    rep = box.update_report or {}
    on_release = (box.versions or {}).get("release")
    failed = rep.get("state") in ("failed", "rolled_back") and not rep.get("superseded")
    if failed and on_release != rep.get("release"):  # = releases.failed_update
        what = "rolled back" if rep["state"] == "rolled_back" else "failed"
        add(
            "error",
            "update_failed",
            f"Update to {rep.get('release')} {what}: {rep.get('message', '')}"[:300],
        )
    if box.last_seen_at and now - box.last_seen_at > OFFLINE_ALERT_AFTER:
        add("error", "offline", f"Offline since {box.last_seen_at:%Y-%m-%d %H:%M} UTC.")
    hb = box.latest_heartbeat
    if hb and box.last_heartbeat_at and now - box.last_heartbeat_at < SEEN_FRESH:
        total, used = hb.get("disk_total_bytes") or 0, hb.get("disk_used_bytes") or 0
        if total and used * 100 / total > DISK_ALERT_PERCENT:
            add("warning", "disk", f"Disk {used * 100 / total:.0f}% full.")
        for gpu in hb.get("gpus") or []:
            if gpu.get("error"):
                add("error", "gpu", f"GPU {gpu.get('name', '')}: {gpu['error']}")
        if hb.get("engine_ok") is False:
            add("error", "engine", f"Ollama not responding: {hb.get('engine_error') or ''}")
    return out


def summary(hb: dict[str, Any] | None) -> dict[str, Any] | None:
    """The Fleet table's numbers from the latest heartbeat."""
    if not hb:
        return None

    def pct(used: int | None, total: int | None) -> float | None:
        return round(used * 100 / total, 1) if used is not None and total else None

    gpus = hb.get("gpus") or []
    return {
        "cpu_percent": hb.get("cpu_percent"),
        "ram_percent": pct(hb.get("ram_used_bytes"), hb.get("ram_total_bytes")),
        "disk_percent": pct(hb.get("disk_used_bytes"), hb.get("disk_total_bytes")),
        "gpu_percent": max((g.get("util_percent") or 0 for g in gpus), default=None),
        "vram_percent": max(
            (pct(g.get("memory_used_bytes"), g.get("memory_total_bytes")) or 0 for g in gpus),
            default=None,
        ),
        "default_models": hb.get("default_models") or {},
        "loaded_models": [m.get("name") for m in hb.get("loaded_models") or []],
        "requests": hb.get("requests") or {},
        "tunnel": hb.get("tunnel", "unknown"),
        "support_access": hb.get("support_access", "unknown"),
        "lan_ip": hb.get("lan_ip"),
        "uptime_s": hb.get("uptime_s"),
        "trace_storage_bytes": hb.get("trace_storage_bytes"),
    }


async def ingest_heartbeat(session: AsyncSession, box: Box, hb: Heartbeat) -> bool:
    """Store a heartbeat. False (nothing stored) if the box's previous one arrived less
    than MIN_HEARTBEAT_INTERVAL ago: a box can't flood the time series. One conditional
    UPDATE, so concurrent heartbeats can't both pass."""
    now = utcnow()
    claimed = await session.execute(
        update(Box)
        .where(
            Box.id == box.id,
            or_(
                Box.last_heartbeat_at.is_(None),
                Box.last_heartbeat_at <= now - MIN_HEARTBEAT_INTERVAL,
            ),
        )
        .values(last_heartbeat_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return False
    data = hb.model_dump(mode="json")
    session.add(HeartbeatRow(box_id=box.id, received_at=now, data=data))
    box.latest_heartbeat = data
    box.last_heartbeat_at = now
    box.last_seen_at = now
    box.metrics_enabled = True
    box.versions = {**box.versions, **hb.versions.model_dump(exclude_none=True)}
    return True


MAX_POINTS = 288


async def metric_series(
    session: AsyncSession, box_id: int, hours: int, now: datetime | None = None
) -> dict[str, Any]:
    """Heartbeats of the last ``hours``, averaged into at most MAX_POINTS buckets."""
    now = now or utcnow()
    start = now - timedelta(hours=hours)
    bucket_s = max(60, hours * 3600 // MAX_POINTS)
    rows = await session.execute(
        select(HeartbeatRow.received_at, HeartbeatRow.data)
        .where(HeartbeatRow.box_id == box_id, HeartbeatRow.received_at >= start)
        .order_by(HeartbeatRow.received_at)
    )
    buckets: dict[int, list[dict[str, Any]]] = {}
    for received_at, data in rows:
        idx = int((received_at - start).total_seconds() // bucket_s)
        buckets.setdefault(idx, []).append(data)
    points = []
    for idx in sorted(buckets):
        hbs = buckets[idx]
        s = [summary(h) or {} for h in hbs]

        def avg(key: str, s: list[dict[str, Any]] = s) -> float | None:
            vals = [v for x in s if (v := x.get(key)) is not None]
            return round(mean(vals), 1) if vals else None

        reqs = [h.get("requests") or {} for h in hbs]
        p95 = [r["p95_ms"] for r in reqs if r.get("p95_ms") is not None]
        points.append(
            {
                "t": (start + timedelta(seconds=idx * bucket_s)).isoformat(),
                "cpu": avg("cpu_percent"),
                "ram": avg("ram_percent"),
                "gpu": avg("gpu_percent"),
                "vram": avg("vram_percent"),
                "disk": avg("disk_percent"),
                "requests": sum(r.get("count", 0) for r in reqs),
                "errors": sum(r.get("errors", 0) for r in reqs),
                "p95_ms": max(p95) if p95 else None,
            }
        )
    return {
        "start": start.isoformat(),
        "end": now.isoformat(),
        "bucket_s": bucket_s,
        "points": points,
    }


async def prune_heartbeats(session: AsyncSession, older_than: datetime) -> int:
    result = await session.execute(
        delete(HeartbeatRow).where(HeartbeatRow.received_at < older_than)
    )
    return result.rowcount or 0


async def retention_loop(db: Database, days: int, interval: float = 3600) -> None:
    """Background task: delete heartbeats older than ``days`` (hourly). Never raises."""
    while True:
        await asyncio.sleep(interval)
        try:
            async with db.session() as session:
                n = await prune_heartbeats(session, utcnow() - timedelta(days=days))
                await session.commit()
            if n:
                log.info("deleted %d old heartbeats", n)
        except Exception:
            log.exception("heartbeat retention failed")
