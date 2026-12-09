"""Reading and reviewing traces: filters, the App → Model → Sessions tree, stats, session
detail, ratings, corrections and tags (SPEC §9.4). Used by the Training data page, the
feedback API and export."""

import json
import time
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import Select, delete, exists, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.traces.capture import clean_tags  # noqa: F401  (UI tag edits: same rules as X-Box-Tags)
from boxd.traces.recorder import unpack
from boxd.traces.tables import Call, Feedback, TraceSession

MAIN_KINDS = ("chat", "completion")
MAX_CORRECTION_BYTES = 1024 * 1024  # JSON size of a corrected answer
SESSION_CALLS_PAGE = 50


class TraceFilter(BaseModel):
    """Which sessions to show or export. Every field is optional."""

    app_id: int | None = None
    model: str | None = None
    agent: str | None = None  # X-Box-Agent label; "" = sessions without one
    since: float | None = None  # unix seconds
    until: float | None = None
    tag: str | None = None
    rating: Literal["good", "bad", "unrated", "reviewed"] | None = None
    # Open WebUI background-only sessions (titles, tags…): hidden unless asked for.
    background: Literal["exclude", "include", "only"] = "exclude"
    q: str | None = Field(None, max_length=200)  # text in the first message


def _reviewed():
    return or_(
        TraceSession.rating.is_not(None),
        exists().where(
            Feedback.session_id == TraceSession.id, Feedback.correction_json.is_not(None)
        ),
    )


def apply_filter(stmt: Select, f: TraceFilter) -> Select:
    if f.app_id is not None:
        stmt = stmt.where(TraceSession.app_id == f.app_id)
    if f.model:
        stmt = stmt.where(TraceSession.model == f.model)
    if f.agent is not None:
        label = TraceSession.agent_label
        stmt = stmt.where(label.is_(None) if f.agent == "" else label == f.agent)
    if f.since is not None:
        stmt = stmt.where(TraceSession.last_at >= f.since)
    if f.until is not None:
        stmt = stmt.where(TraceSession.started_at < f.until)
    if f.tag:
        stmt = stmt.where(
            exists().where(func.json_each(TraceSession.tags).table_valued("value").c.value == f.tag)
        )
    if f.rating == "good":
        stmt = stmt.where(TraceSession.rating == 1)
    elif f.rating == "bad":
        stmt = stmt.where(TraceSession.rating == -1)
    elif f.rating == "unrated":
        stmt = stmt.where(TraceSession.rating.is_(None))
    elif f.rating == "reviewed":
        stmt = stmt.where(_reviewed())
    if f.background == "exclude":
        stmt = stmt.where(TraceSession.background.is_(False))
    elif f.background == "only":
        stmt = stmt.where(TraceSession.background.is_(True))
    if f.q:
        escaped = f.q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(TraceSession.preview.ilike(f"%{escaped}%", escape="\\"))
    return stmt


async def tree(s: AsyncSession, f: TraceFilter) -> list[dict[str, Any]]:
    """Session counts per app → model → agent label (apps by id; names come from box.db).
    The tree ignores the app/model/agent parts of the filter so you can switch between them."""
    base = f.model_copy(update={"app_id": None, "model": None, "agent": None})
    stmt = apply_filter(
        select(
            TraceSession.app_id,
            TraceSession.model,
            TraceSession.agent_label,
            func.count(),
            func.max(TraceSession.last_at),
        ).group_by(TraceSession.app_id, TraceSession.model, TraceSession.agent_label),
        base,
    )
    apps: dict[int, dict[str, Any]] = {}
    for app_id, model, agent, count, last in (await s.execute(stmt)).all():
        app = apps.setdefault(app_id, {"app_id": app_id, "sessions": 0, "models": {}})
        m = app["models"].setdefault(
            model, {"model": model, "sessions": 0, "last_at": 0.0, "agents": []}
        )
        app["sessions"] += count
        m["sessions"] += count
        m["last_at"] = max(m["last_at"], last or 0.0)
        if agent:
            m["agents"].append({"agent": agent, "sessions": count})
    embeds = select(Call.app_id, Call.model, func.count()).where(Call.kind == "embedding")
    if f.since is not None:
        embeds = embeds.where(Call.started_at >= f.since)
    if f.until is not None:
        embeds = embeds.where(Call.started_at < f.until)
    for app_id, model, count in (await s.execute(embeds.group_by(Call.app_id, Call.model))).all():
        app = apps.setdefault(app_id, {"app_id": app_id, "sessions": 0, "models": {}})
        m = app["models"].setdefault(
            model, {"model": model, "sessions": 0, "last_at": 0.0, "agents": []}
        )
        m["embedding_calls"] = count
    out = []
    for app in apps.values():
        models = sorted(app["models"].values(), key=lambda m: -m["last_at"])
        for m in models:
            m["agents"].sort(key=lambda a: a["agent"])
            m.setdefault("embedding_calls", 0)
        out.append({**app, "models": models})
    return out


async def stats(s: AsyncSession, f: TraceFilter) -> dict[str, int]:
    sessions = apply_filter(select(TraceSession.id), f).subquery()
    row = (
        await s.execute(
            select(
                func.count(),
                func.coalesce(func.sum(TraceSession.call_count), 0),
                func.count().filter(TraceSession.rating == 1),
                func.count().filter(TraceSession.rating == -1),
                func.count().filter(_reviewed()),
            ).where(TraceSession.id.in_(select(sessions.c.id)))
        )
    ).one()
    return {
        "sessions": row[0],
        "calls": int(row[1]),
        "good": row[2],
        "bad": row[3],
        "reviewed": row[4],
    }


def session_json(t: TraceSession) -> dict[str, Any]:
    return {
        "id": t.id,
        "app_id": t.app_id,
        "external_id": t.external_id,
        "agent": t.agent_label,
        "end_user": t.end_user,
        "model": t.model,
        "tags": t.tags or [],
        "preview": t.preview,
        "started_at": t.started_at,
        "last_at": t.last_at,
        "call_count": t.call_count,
        "background": t.background,
        "rating": t.rating,
    }


async def list_sessions(
    s: AsyncSession, f: TraceFilter, limit: int = 50, before: tuple[float, str] | None = None
) -> tuple[list[dict[str, Any]], tuple[float, str] | None]:
    """Newest first. ``before`` = (last_at, id) of the last row of the previous page."""
    stmt = apply_filter(select(TraceSession), f)
    if before is not None:
        last_at, sid = before
        stmt = stmt.where(
            or_(
                TraceSession.last_at < last_at,
                (TraceSession.last_at == last_at) & (TraceSession.id < sid),
            )
        )
    rows = list(
        await s.scalars(
            stmt.order_by(TraceSession.last_at.desc(), TraceSession.id.desc()).limit(limit + 1)
        )
    )
    more = len(rows) > limit
    rows = rows[:limit]
    cursor = (rows[-1].last_at, rows[-1].id) if more and rows else None
    return [session_json(r) for r in rows], cursor


async def corrections(
    s: AsyncSession, session_id: str, call_ids: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """call id → corrected message, for one session (or only ``call_ids`` of it)."""
    stmt = select(Feedback.call_id, Feedback.correction_json).where(
        Feedback.session_id == session_id,
        Feedback.call_id.is_not(None),
        Feedback.correction_json.is_not(None),
    )
    if call_ids is not None:
        stmt = stmt.where(Feedback.call_id.in_(call_ids))
    rows = await s.execute(stmt.order_by(Feedback.id))
    return {call_id: c for call_id, c in rows.all()}


async def session_detail(
    s: AsyncSession, session_id: str, offset: int = 0, limit: int = SESSION_CALLS_PAGE
) -> dict[str, Any] | None:
    """The session plus one page of its calls (oldest first): ``calls_total`` calls in
    all, ``calls`` = calls[offset:offset + limit] with their bodies and feedback."""
    t = await s.get(TraceSession, session_id)
    if t is None:
        return None
    total = await s.scalar(select(func.count()).where(Call.session_id == session_id))
    calls = list(
        await s.scalars(
            select(Call)
            .where(Call.session_id == session_id)
            .order_by(Call.started_at, Call.id)
            .offset(offset)
            .limit(limit)
        )
    )
    ids = [c.id for c in calls]
    fixes = await corrections(s, session_id, ids)
    ratings: dict[str, int] = {}
    for call_id, rating in (
        await s.execute(
            select(Feedback.call_id, Feedback.rating)
            .where(Feedback.session_id == session_id, Feedback.call_id.in_(ids))
            .order_by(Feedback.id)
        )
    ).all():
        if rating is not None:
            ratings[call_id] = rating
    return {
        **session_json(t),
        "calls_total": total or 0,
        "calls_offset": offset,
        "calls": [
            {
                **call_json(c),
                "request": unpack(c.request_zst),
                "response": unpack(c.response_zst),
                "correction": fixes.get(c.id),
                "rating": ratings.get(c.id),
            }
            for c in calls
        ],
    }


def call_json(c: Call) -> dict[str, Any]:
    return {
        "id": c.id,
        "parent_id": c.parent_id,
        "kind": c.kind,
        "alias": c.alias,
        "model": c.model,
        "started_at": c.started_at,
        "latency_ms": c.latency_ms,
        "prompt_tokens": c.prompt_tokens,
        "completion_tokens": c.completion_tokens,
        "status": c.status,
        "error": c.error,
    }


# --- Review ---------------------------------------------------------------------------


def parse_rating(value: Any) -> int | None:
    """1 / -1, or "good"/"bad", "up"/"down", true/false. None = no rating given."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else -1
    if isinstance(value, int) and value in (1, -1):
        return value
    if isinstance(value, str) and value.lower() in ("good", "up", "+1", "1"):
        return 1
    if isinstance(value, str) and value.lower() in ("bad", "down", "-1"):
        return -1
    raise ValueError("'rating' must be 1 (good) or -1 (bad).")


def parse_correction(value: Any) -> dict[str, Any] | None:
    """A corrected answer: a string, or an assistant message ``{content, tool_calls?}``."""
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            raise ValueError("The correction is empty.")
        return _size_checked({"role": "assistant", "content": value})
    if isinstance(value, dict):
        content = value.get("content")
        tool_calls = value.get("tool_calls")
        if content is not None and not isinstance(content, str):
            raise ValueError("'correction.content' must be a string.")
        if tool_calls is not None and not isinstance(tool_calls, list):
            raise ValueError("'correction.tool_calls' must be a list.")
        if not (content or "").strip() and not tool_calls:
            raise ValueError("The correction is empty.")
        msg: dict[str, Any] = {"role": "assistant", "content": content or ""}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return _size_checked(msg)
    raise ValueError("'correction' must be a string or a message object.")


def _size_checked(msg: dict[str, Any]) -> dict[str, Any]:
    size = len(json.dumps(msg, ensure_ascii=False).encode())
    if size > MAX_CORRECTION_BYTES:
        raise ValueError(f"The correction is too long (at most {MAX_CORRECTION_BYTES >> 20} MiB).")
    return msg


async def last_main_call(s: AsyncSession, session_id: str) -> Call | None:
    return await s.scalar(
        select(Call)
        .where(Call.session_id == session_id, Call.kind.in_(MAIN_KINDS), Call.status == "ok")
        .order_by(Call.started_at.desc())
        .limit(1)
    )


async def rate(
    s: AsyncSession, session: TraceSession, rating: int | None, call: Call | None, source: str
) -> None:
    """Rate a session (or one of its calls). The session's rating is the latest one given;
    ``rating=None`` clears the session's rating."""
    session.rating = rating
    if rating is not None:
        s.add(
            Feedback(
                session_id=session.id,
                call_id=call.id if call else None,
                rating=rating,
                source=source,
                created_at=time.time(),
            )
        )


async def correct(
    s: AsyncSession, session: TraceSession, call: Call, message: dict[str, Any] | None, source: str
) -> None:
    """Replace (or with ``message=None`` remove) the corrected answer of a call."""
    if call.kind not in MAIN_KINDS:
        raise ValueError("Only chat and completion answers can be corrected.")
    await s.execute(
        delete(Feedback).where(Feedback.call_id == call.id, Feedback.correction_json.is_not(None))
    )
    if message is not None:
        s.add(
            Feedback(
                session_id=session.id,
                call_id=call.id,
                correction_json=message,
                source=source,
                created_at=time.time(),
            )
        )


async def all_tags(s: AsyncSession) -> list[str]:
    each = func.json_each(TraceSession.tags).table_valued("value")
    rows = await s.execute(
        select(each.c.value).select_from(TraceSession).join(each, true()).distinct()
    )
    return sorted(str(v) for (v,) in rows.all())
