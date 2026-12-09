"""Training data page API (SPEC §9.4), admin only: tree, sessions, stats, review, export."""

import base64
import json
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.tables import App
from boxd.traces import queries
from boxd.traces.export import finetune_lines, raw_lines
from boxd.traces.queries import TraceFilter
from boxd.traces.tables import Call, TraceSession
from boxd.ui.deps import db_session, require_admin

router = APIRouter(prefix="/traces", dependencies=[Depends(require_admin)])

Filter = Annotated[TraceFilter, Query()]


async def traces_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.traces.session() as session:
        yield session


Traces = Annotated[AsyncSession, Depends(traces_session)]


async def _app_names(session: AsyncSession) -> dict[int, dict[str, Any]]:
    rows = await session.execute(select(App.id, App.name, App.preset))
    return {i: {"name": n, "preset": p} for i, n, p in rows.all()}


@router.get("/tree")
async def get_tree(
    f: Filter, traces: Traces, box: AsyncSession = Depends(db_session)
) -> list[dict[str, Any]]:
    names = await _app_names(box)
    tree = await queries.tree(traces, f)
    for app in tree:
        info = names.get(app["app_id"], {"name": f"Deleted app #{app['app_id']}", "preset": None})
        app.update(app_name=info["name"], preset=info["preset"])
    return sorted(tree, key=lambda a: a["app_name"].lower())


@router.get("/stats")
async def get_stats(f: Filter, traces: Traces) -> dict[str, int]:
    return await queries.stats(traces, f)


@router.get("/tags")
async def get_tags(traces: Traces) -> list[str]:
    return await queries.all_tags(traces)


def _encode_cursor(cursor: tuple[float, str] | None) -> str | None:
    if cursor is None:
        return None
    return base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode()


def _decode_cursor(value: str | None) -> tuple[float, str] | None:
    if not value:
        return None
    try:
        last_at, sid = json.loads(base64.urlsafe_b64decode(value.encode()))
        return float(last_at), str(sid)
    except (ValueError, TypeError):
        raise HTTPException(400, "Bad cursor.") from None


@router.get("/sessions")
async def get_sessions(
    f: Filter,
    traces: Traces,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    rows, nxt = await queries.list_sessions(traces, f, limit, _decode_cursor(cursor))
    return {"sessions": rows, "next_cursor": _encode_cursor(nxt)}


async def _session(traces: AsyncSession, session_id: str) -> TraceSession:
    t = await traces.get(TraceSession, session_id)
    if t is None:
        raise HTTPException(404, "No such session (it may have been deleted).")
    return t


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    traces: Traces,
    box: AsyncSession = Depends(db_session),
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = queries.SESSION_CALLS_PAGE,
) -> dict[str, Any]:
    """The session with one page of its calls: ``calls`` = calls[offset:offset+limit] by
    start time, plus ``calls_total`` and ``calls_offset``."""
    detail = await queries.session_detail(traces, session_id, offset, limit)
    if detail is None:
        raise HTTPException(404, "No such session (it may have been deleted).")
    info = (await _app_names(box)).get(detail["app_id"])
    detail["app_name"] = info["name"] if info else f"Deleted app #{detail['app_id']}"
    return detail


class SessionUpdate(BaseModel):
    rating: Literal[1, -1] | None = None
    tags: list[Annotated[str, Field(max_length=50)]] | None = Field(None, max_length=20)


@router.patch("/sessions/{session_id}")
async def update_session(session_id: str, body: SessionUpdate, traces: Traces) -> dict[str, Any]:
    t = await _session(traces, session_id)
    if "rating" in body.model_fields_set:
        await queries.rate(traces, t, body.rating, None, "ui")
    if body.tags is not None:
        t.tags = queries.clean_tags(body.tags)
    await traces.commit()
    return queries.session_json(t)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(session_id: str, traces: Traces) -> None:
    await traces.delete(await _session(traces, session_id))
    await traces.commit()


class CorrectionIn(BaseModel):
    content: str = ""
    tool_calls: list[dict[str, Any]] | None = None


async def _call(traces: AsyncSession, call_id: str) -> tuple[TraceSession, Call]:
    call = await traces.get(Call, call_id)
    if call is None or call.session_id is None:
        raise HTTPException(404, "No such call.")
    return await _session(traces, call.session_id), call


@router.put("/calls/{call_id}/correction")
async def put_correction(call_id: str, body: CorrectionIn, traces: Traces) -> dict[str, Any]:
    t, call = await _call(traces, call_id)
    try:
        message = queries.parse_correction(body.model_dump(exclude_none=True))
        await queries.correct(traces, t, call, message, "ui")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await traces.commit()
    return {"ok": True, "correction": message}


@router.delete("/calls/{call_id}/correction", status_code=204)
async def delete_correction(call_id: str, traces: Traces) -> None:
    t, call = await _call(traces, call_id)
    try:
        await queries.correct(traces, t, call, None, "ui")
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await traces.commit()


@router.get("/export")
async def export(
    request: Request, f: Filter, format: Literal["finetune", "raw"] = "finetune"
) -> StreamingResponse:
    db = request.app.state.traces
    lines = finetune_lines(db, f) if format == "finetune" else raw_lines(db, f)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"training-data-{'finetune' if format == 'finetune' else 'raw'}-{stamp}.jsonl"
    return StreamingResponse(
        lines,
        media_type="application/x-ndjson",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
