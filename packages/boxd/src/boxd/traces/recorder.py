"""Trace recorder (ARCHITECTURE §3.3): the gateway hands finished calls to ``record()``,
which never waits; one background writer task assigns sessions and writes them to
traces.db in batches. A second task applies each app's retention every hour.

Limits: a request or response whose JSON is over ``MAX_STORED_BODY`` is stored as a
truncation marker (``truncated_body``), and recording pauses while the disk holding
traces.db is nearly full (``Recorder.record`` drops calls and counts them).
"""

import asyncio
import json
import logging
import shutil
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import zstandard
from sqlalchemy import case, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.auth.api_keys import OPEN_WEBUI_PRESET
from boxd.db import Database
from boxd.db.tables import App
from boxd.traces import capture
from boxd.traces.tables import Call, TraceSession

log = logging.getLogger("boxd.traces")

QUEUE_SIZE = 10_000
BATCH = 100
# A call continues a recent call's conversation only within this window (prefix matching).
# Calls with a session header or an Open WebUI chat id are grouped no matter how long ago.
SESSION_WINDOW = 24 * 3600.0
RETENTION_INTERVAL = 3600.0
RETENTION_FIRST_RUN = 60.0

SESSION_HEADERS = ("x-session-id", "x-trace-id", "x-openwebui-chat-id")

# Request/response JSON larger than this is stored as a marker with a preview instead.
MAX_STORED_BODY = 8 * 1024 * 1024
TRUNCATED_PREVIEW = 64 * 1024
TRUNCATED_KEY = "_box_truncated"
# Recording pauses while free space on the traces.db filesystem is below the smaller of
# these (checked at most every DISK_CHECK_INTERVAL seconds).
DISK_FLOOR_BYTES = 2 * 1024**3
DISK_FLOOR_FRACTION = 0.05
DISK_CHECK_INTERVAL = 30.0


@dataclass
class CallRecord:
    id: str
    app_id: int
    app_preset: str
    kind: str  # chat | completion | embedding
    alias: str
    model: str
    started_at: float
    latency_ms: int
    status: str  # ok | error | aborted
    request: dict[str, Any]
    response: dict[str, Any] | None
    error: str | None = None
    external_id: str | None = None
    agent: str | None = None
    tags: list[str] = field(default_factory=list)
    end_user: str | None = None


def headers_context(headers: Any) -> dict[str, Any]:
    """The optional grouping/labeling headers (SPEC §9.3) of a gateway request."""
    external = next((headers[h].strip() for h in SESSION_HEADERS if headers.get(h)), None)
    return {
        "external_id": external[:200] if external else None,
        "agent": (headers.get("x-box-agent") or "").strip()[:100] or None,
        "tags": capture.clean_tags(headers.get("x-box-tags", "").split(",")),
        "end_user": (headers.get("x-openwebui-user-email") or "").strip()[:254] or None,
    }


# zstd contexts aren't thread-safe; the writer packs in a worker thread.
_zstd = threading.local()


def _compressor() -> zstandard.ZstdCompressor:
    if not hasattr(_zstd, "c"):
        _zstd.c = zstandard.ZstdCompressor(level=3)
    return _zstd.c


def _decompressor() -> zstandard.ZstdDecompressor:
    if not hasattr(_zstd, "d"):
        _zstd.d = zstandard.ZstdDecompressor()
    return _zstd.d


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def truncated_body(text: bytes) -> dict[str, Any]:
    """What's stored instead of a request/response whose JSON is over MAX_STORED_BODY."""
    preview = text[:TRUNCATED_PREVIEW].decode("utf-8", "ignore")
    return {TRUNCATED_KEY: True, "bytes": len(text), "preview": preview}


def is_truncated(body: Any) -> bool:
    return isinstance(body, dict) and body.get(TRUNCATED_KEY) is True


def pack(obj: Any) -> bytes:
    """zstd-compressed JSON; a truncation marker if the JSON is over MAX_STORED_BODY."""
    text = _dumps(obj)
    if len(text) > MAX_STORED_BODY:
        text = _dumps(truncated_body(text))
    return _compressor().compress(text)


def unpack(blob: bytes | None) -> Any:
    if blob is None:
        return None
    return json.loads(_decompressor().decompress(blob))


@dataclass
class Prepared:
    """The CPU-heavy part of writing a call (hashing, JSON, compression), done off the
    event loop by the writer."""

    kind: str
    background: bool
    preview: str
    h_full: str | None
    candidates: list[str]  # longest first
    request_zst: bytes
    response_zst: bytes | None


def prepare(rec: CallRecord) -> Prepared:
    messages = rec.request.get("messages") if rec.kind == "chat" else None
    messages = messages if isinstance(messages, list) else []
    background = rec.app_preset == OPEN_WEBUI_PRESET and capture.is_background(messages)
    reply = capture.reply_message(rec.response) if rec.kind == "chat" else None
    hashed = bool(messages) and not background
    return Prepared(
        kind="background" if background else rec.kind,
        background=background,
        preview=_preview(rec, messages),
        h_full=capture.full_hash(messages, reply) if hashed and rec.status == "ok" else None,
        candidates=capture.prefix_candidates(messages) if hashed else [],
        request_zst=pack(rec.request),
        response_zst=pack(rec.response) if rec.response is not None else None,
    )


class Recorder:
    def __init__(self, traces: Database, box: Database):
        self.traces = traces
        self.box = box
        self.queue: asyncio.Queue[CallRecord] = asyncio.Queue(QUEUE_SIZE)
        self._tasks: list[asyncio.Task] = []
        self._dropped = 0  # queue full
        self.dropped_low_disk = 0  # not recorded while the disk was nearly full
        self.paused_low_disk = False
        self._disk_checked_at = float("-inf")

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._writer()),
            asyncio.create_task(self._retention_loop()),
        ]

    def record(self, rec: CallRecord) -> None:
        """Queue a finished call for writing. Never blocks; drops it if the writer is far
        behind (the gateway must not slow down because of the disk) or the disk is nearly
        full."""
        if self._disk_low():
            self.dropped_low_disk += 1
            return
        try:
            self.queue.put_nowait(rec)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 1000 == 0:
                log.warning("trace queue full: %d calls not recorded", self._dropped)

    def stats(self) -> dict[str, Any]:
        return {
            "paused_low_disk": self.paused_low_disk,
            "dropped_low_disk": self.dropped_low_disk,
            "dropped_queue_full": self._dropped,
        }

    def _disk_low(self) -> bool:
        """Free space on traces.db's filesystem below the floor (cached for 30 s)."""
        now = time.monotonic()
        if now - self._disk_checked_at < DISK_CHECK_INTERVAL:
            return self.paused_low_disk
        self._disk_checked_at = now
        try:
            usage = shutil.disk_usage(self.traces.path.parent)
        except OSError:
            return self.paused_low_disk
        low = usage.free < min(DISK_FLOOR_BYTES, usage.total * DISK_FLOOR_FRACTION)
        if low and not self.paused_low_disk:
            log.warning(
                "trace recording paused: only %d MiB free on the traces disk", usage.free >> 20
            )
        elif not low and self.paused_low_disk:
            log.warning(
                "trace recording resumed (%d calls were not recorded while the disk was full)",
                self.dropped_low_disk,
            )
        self.paused_low_disk = low
        return low

    async def flush(self) -> None:
        """Wait (up to 5 s) until everything queued so far is written (feedback, tests)."""
        with suppress(TimeoutError):
            await asyncio.wait_for(self.queue.join(), 5)

    async def aclose(self) -> None:
        if self._tasks:
            await self.flush()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with suppress(asyncio.CancelledError):
                await t
        self._tasks = []

    # --- writer ---------------------------------------------------------------------

    async def _writer(self) -> None:
        while True:
            batch = [await self.queue.get()]
            while len(batch) < BATCH and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            try:
                await self._write(batch)
            except Exception:
                log.exception("writing %d traces failed; retrying one by one", len(batch))
                for rec in batch:
                    try:
                        await self._write([rec])
                    except Exception:
                        log.exception("could not record call %s", rec.id)
            finally:
                for _ in batch:
                    self.queue.task_done()

    async def _write(self, batch: list[CallRecord]) -> None:
        # Hashing, JSON encoding and compression of (possibly large) bodies: off the loop.
        prepared = await asyncio.to_thread(lambda: [prepare(rec) for rec in batch])
        async with self.traces.session() as s:
            for rec, p in zip(batch, prepared, strict=True):
                await write_call(s, rec, p)
                await s.flush()  # so the next call in the batch can match this one
            await s.commit()

    # --- retention ------------------------------------------------------------------

    async def _retention_loop(self) -> None:
        await asyncio.sleep(RETENTION_FIRST_RUN)
        while True:
            try:
                await self.apply_retention()
            except Exception:
                log.exception("trace retention failed")
            await asyncio.sleep(RETENTION_INTERVAL)

    async def apply_retention(self, now: float | None = None) -> int:
        """Delete sessions (and loose embedding calls) older than each app's retention.
        Returns how many sessions were deleted."""
        now = time.time() if now is None else now
        async with self.box.session() as s:
            rows = (await s.execute(select(App.id, App.retention_days))).all()
        deleted = 0
        async with self.traces.session() as s:
            for app_id, days in rows:
                if not days:
                    continue
                cutoff = now - days * 86400
                result = await s.execute(
                    delete(TraceSession).where(
                        TraceSession.app_id == app_id, TraceSession.last_at < cutoff
                    )
                )
                deleted += result.rowcount or 0
                await s.execute(
                    delete(Call).where(
                        Call.app_id == app_id, Call.session_id.is_(None), Call.started_at < cutoff
                    )
                )
            await s.commit()
        if deleted:
            log.info("retention: deleted %d old sessions", deleted)
        return deleted


def _longest_first(candidates: list[str]) -> Any:
    """ORDER BY key: a call matching a longer prefix of the conversation sorts first."""
    rank: dict[str, int] = {}
    for i, h in enumerate(candidates):
        rank.setdefault(h, i)
    return case(rank, value=Call.h_full, else_=len(candidates))


async def write_call(s: AsyncSession, rec: CallRecord, p: Prepared | None = None) -> Call:
    """Assign ``rec`` to a session (ARCHITECTURE §3.3) and add it."""
    p = p or prepare(rec)
    background = p.background

    session: TraceSession | None = None
    parent: str | None = None
    if rec.kind != "embedding":
        candidates = p.candidates
        if rec.external_id:
            session = await s.scalar(
                select(TraceSession)
                .where(
                    TraceSession.app_id == rec.app_id, TraceSession.external_id == rec.external_id
                )
                .order_by(TraceSession.last_at.desc())
                .limit(1)
            )
            if session is not None and candidates:
                parent = await s.scalar(
                    select(Call.id)
                    .where(Call.session_id == session.id, Call.h_full.in_(candidates))
                    .order_by(_longest_first(candidates), Call.started_at.desc())
                    .limit(1)
                )
        elif candidates:
            row = (
                await s.execute(
                    select(Call.id, Call.session_id)
                    .where(
                        Call.app_id == rec.app_id,
                        Call.h_full.in_(candidates),
                        Call.session_id.is_not(None),
                        Call.started_at >= rec.started_at - SESSION_WINDOW,
                    )
                    .order_by(_longest_first(candidates), Call.started_at.desc())
                    .limit(1)
                )
            ).first()
            if row is not None:
                parent = row.id
                session = await s.get(TraceSession, row.session_id)
        if session is None:
            session = _new_session(rec, p.preview, background)
            s.add(session)
            await s.flush()  # no relationship() on Call, so insert the session first
        _update_session(session, rec, p.preview, background)

    call = Call(
        id=rec.id,
        session_id=session.id if session else None,
        parent_id=parent,
        app_id=rec.app_id,
        kind=p.kind,
        alias=rec.alias[:200],
        model=rec.model[:200],
        started_at=rec.started_at,
        latency_ms=rec.latency_ms,
        prompt_tokens=_usage(rec.response, "prompt_tokens"),
        completion_tokens=_usage(rec.response, "completion_tokens"),
        status=rec.status,
        error=rec.error[:1000] if rec.error else None,
        h_full=p.h_full,
        request_zst=p.request_zst,
        response_zst=p.response_zst,
    )
    s.add(call)
    return call


def _preview(rec: CallRecord, messages: list[Any]) -> str:
    if messages:
        return capture.first_user_text(messages)
    prompt = rec.request.get("prompt")
    if isinstance(prompt, list):
        prompt = prompt[0] if prompt else ""
    return " ".join(str(prompt or "").split())[:300]


def _new_session(rec: CallRecord, preview: str, background: bool) -> TraceSession:
    return TraceSession(
        id=uuid.uuid4().hex,
        app_id=rec.app_id,
        external_id=rec.external_id,
        agent_label=rec.agent,
        end_user=rec.end_user,
        model=rec.model[:200],
        tags=[],
        preview=preview,
        started_at=rec.started_at,
        last_at=rec.started_at,
        call_count=0,
        background=background,
    )


def _update_session(session: TraceSession, rec: CallRecord, preview: str, background: bool) -> None:
    session.call_count = (session.call_count or 0) + 1
    session.last_at = max(session.last_at, rec.started_at + rec.latency_ms / 1000)
    session.started_at = min(session.started_at, rec.started_at)
    if rec.tags:
        session.tags = capture.clean_tags([*(session.tags or []), *rec.tags])
    session.agent_label = session.agent_label or rec.agent
    session.end_user = session.end_user or rec.end_user
    if session.background and not background:
        # The first real call names the session (Open WebUI may send a task call first).
        session.background = False
        session.model = rec.model[:200]
        session.preview = preview


def _usage(response: dict[str, Any] | None, key: str) -> int | None:
    usage = (response or {}).get("usage")
    value = usage.get(key) if isinstance(usage, dict) else None
    return value if isinstance(value, int) else None
