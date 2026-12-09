"""Streaming export of filtered sessions (ARCHITECTURE §3.5). No temp files, no redaction.

- **fine-tune:** OpenAI chat fine-tuning JSONL, one line per conversation:
  ``{"messages": [...], "tools": [...]?}``. A session can hold several conversations (an
  agent's sub-tasks, a regenerated answer): each call that no later call continues is one.
  Corrected answers replace the originals, also where an earlier answer appears inside a
  later call's history. Failed and cancelled calls are left out. ``/v1/completions`` calls
  become ``{"prompt", "completion"}`` lines.
- **raw:** one line per session with every call's full request, response and feedback.

Calls whose request or response was too large to store (``recorder.is_truncated``) are left
out of both. Bodies are read one call at a time: the session's call list is loaded without
them, so a very long session doesn't have to fit in memory.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from boxd.db import Database
from boxd.traces import capture
from boxd.traces.queries import TraceFilter, apply_filter, call_json, corrections, session_json
from boxd.traces.recorder import is_truncated, unpack
from boxd.traces.tables import Call, Feedback, TraceSession

PAGE = 200
MESSAGE_KEYS = ("role", "content", "name", "tool_calls", "tool_call_id")


def _clean(message: dict[str, Any]) -> dict[str, Any]:
    """Only the fields fine-tuning accepts (drops e.g. ``reasoning``)."""
    out = {k: message[k] for k in MESSAGE_KEYS if k in message and message[k] is not None}
    if out.get("role") == "assistant" and "content" not in out:
        out["content"] = ""
    return out


async def _sessions(
    db: Database, f: TraceFilter
) -> AsyncIterator[tuple[Any, list[Call], AsyncSession]]:
    """(session, its calls *without bodies*, db session) for every matching session, oldest
    first. Load bodies with ``_bodies``."""
    after: tuple[float, str] | None = None
    while True:
        async with db.session() as s:
            stmt = apply_filter(select(TraceSession), f)
            if after is not None:
                stmt = stmt.where(
                    (TraceSession.started_at > after[0])
                    | ((TraceSession.started_at == after[0]) & (TraceSession.id > after[1]))
                )
            page = list(
                await s.scalars(stmt.order_by(TraceSession.started_at, TraceSession.id).limit(PAGE))
            )
            for t in page:
                calls = list(
                    await s.scalars(
                        select(Call)
                        .options(defer(Call.request_zst), defer(Call.response_zst))
                        .where(Call.session_id == t.id)
                        .order_by(Call.started_at, Call.id)
                    )
                )
                yield t, calls, s
                s.expunge_all()  # don't keep the session's calls in the identity map
        if len(page) < PAGE:
            return
        after = (page[-1].started_at, page[-1].id)


async def _bodies(s: AsyncSession, call_id: str) -> tuple[Any, Any]:
    """(request, response) of one call."""
    row = (
        await s.execute(select(Call.request_zst, Call.response_zst).where(Call.id == call_id))
    ).one()
    return unpack(row.request_zst), unpack(row.response_zst)


def _leaves(calls: list[Call], include_background: bool) -> tuple[list[Call], dict[str, Call]]:
    """Successful calls that no later call continues, and every usable call by id."""
    kinds = {"chat", "completion", *(("background",) if include_background else ())}
    usable = [c for c in calls if c.kind in kinds and c.status == "ok"]
    continued = {c.parent_id for c in usable if c.parent_id}
    return [c for c in usable if c.id not in continued], {c.id: c for c in usable}


def finetune_example(
    leaf: Call,
    request: Any,
    response: Any,
    by_id: dict[str, Call],
    fixes: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """The training line for one leaf call, or None if it can't make one."""
    if not isinstance(request, dict) or is_truncated(request) or is_truncated(response):
        return None
    response = response if isinstance(response, dict) else {}
    choices = response.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else {}
    choice = choice if isinstance(choice, dict) else {}
    if leaf.kind == "completion":
        fix = fixes.get(leaf.id)
        completion = fix["content"] if fix else choice.get("text", "")
        return {"prompt": request.get("prompt", ""), "completion": completion}
    raw = request.get("messages")
    messages = [dict(m) for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
    # Earlier answers corrected in the review appear in this call's history: swap them.
    # An ancestor's h_full is the chain hash of its messages + its reply, so its reply sits
    # at the position of this conversation whose chain hash equals it (system messages
    # aren't hashed, so positions can't be counted).
    at = {h: i for i, h in capture.chain_hashes(messages)}
    node = by_id.get(leaf.parent_id) if leaf.parent_id else None
    seen: set[str] = set()
    while node is not None and node.id not in seen:
        seen.add(node.id)
        i = at.get(node.h_full) if node.h_full else None
        if node.id in fixes and i is not None and messages[i].get("role") == "assistant":
            messages[i] = fixes[node.id]
        node = by_id.get(node.parent_id) if node.parent_id else None
    reply = fixes.get(leaf.id) or choice.get("message")
    if not isinstance(reply, dict):
        return None
    line: dict[str, Any] = {"messages": [_clean(m) for m in [*messages, reply]]}
    if request.get("tools"):
        line["tools"] = request["tools"]
    return line


async def finetune_lines(db: Database, f: TraceFilter) -> AsyncIterator[bytes]:
    include_background = f.background != "exclude"
    async for t, calls, s in _sessions(db, f):
        leaves, by_id = _leaves(calls, include_background)
        if not leaves:
            continue
        fixes = await corrections(s, t.id)
        for leaf in leaves:
            request, response = await _bodies(s, leaf.id)
            example = finetune_example(leaf, request, response, by_id, fixes)
            if example is not None:
                yield _line(example)


async def raw_lines(db: Database, f: TraceFilter) -> AsyncIterator[bytes]:
    """One line per session, written call by call (only one call's bodies in memory)."""
    async for t, calls, s in _sessions(db, f):
        yield b'{"session":' + _json(session_json(t)) + b',"calls":['
        first = True
        for c in calls:
            request, response = await _bodies(s, c.id)
            if is_truncated(request) or is_truncated(response):
                continue
            item = {**call_json(c), "request": request, "response": response}
            yield (b"" if first else b",") + _json(item)
            first = False
        by_session = select(Feedback).where(Feedback.session_id == t.id)
        feedback = (await s.scalars(by_session.order_by(Feedback.id))).all()
        rows = [
            {
                "call_id": fb.call_id,
                "rating": fb.rating,
                "correction": fb.correction_json,
                "source": fb.source,
                "created_at": fb.created_at,
            }
            for fb in feedback
        ]
        yield b'],"feedback":' + _json(rows) + b"}\n"


def _json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def _line(obj: Any) -> bytes:
    return _json(obj) + b"\n"
