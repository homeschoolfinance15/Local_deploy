"""``POST /v1/box/feedback`` (SPEC §9.4): an app rates a call or session, or sends a
corrected answer. Errors: ``ValueError`` → 400, ``LookupError`` → 404."""

from typing import Any

from sqlalchemy import select

from boxd.db.tables import App
from boxd.traces.queries import correct, last_main_call, parse_correction, parse_rating, rate
from boxd.traces.tables import Call, TraceSession

NOT_FOUND = (
    "No recorded {what} with that id for this app. Calls are only recorded while the app's "
    "trace recording is on (Settings)."
)


async def api_feedback(state: Any, app: App, body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    call_id, session_id = body.get("call_id"), body.get("session_id")
    if not isinstance(call_id, str | None) or not isinstance(session_id, str | None):
        raise ValueError("'call_id' and 'session_id' must be strings.")
    if not call_id and not session_id:
        raise ValueError("Send 'call_id' (from the X-Box-Call-Id header) or 'session_id'.")
    rating = parse_rating(body.get("rating"))
    correction = parse_correction(body.get("correction"))
    if rating is None and correction is None:
        raise ValueError("Send a 'rating', a 'correction', or both.")

    if not call_id:
        # "The session's last answer" must include calls still queued for writing (the
        # app already has that answer), so write them first (bounded wait).
        await state.recorder.flush()
    for attempt in range(2):
        async with state.traces.session() as s:
            call: Call | None = None
            session: TraceSession | None = None
            if call_id:
                call = await s.get(Call, call_id)
                if call is not None and call.app_id == app.id and call.session_id:
                    session = await s.get(TraceSession, call.session_id)
            else:
                # Our session id, or the app's own X-Session-Id.
                session = await s.get(TraceSession, session_id)
                if session is None or session.app_id != app.id:
                    session = await s.scalar(
                        select(TraceSession)
                        .where(
                            TraceSession.app_id == app.id, TraceSession.external_id == session_id
                        )
                        .order_by(TraceSession.last_at.desc())
                        .limit(1)
                    )
            if session is None:
                if attempt == 0 and call_id:
                    await state.recorder.flush()  # the call may still be queued
                    continue
                raise LookupError(NOT_FOUND.format(what="call" if call_id else "session"))
            target = call
            if correction is not None:
                target = call or await last_main_call(s, session.id)
                if target is None:
                    raise ValueError("This session has no answer to correct.")
                await correct(s, session, target, correction, "api")
            if rating is not None:
                await rate(s, session, rating, call, "api")
            await s.commit()
            # call_id: the call rated/corrected (for a session correction, the answer that
            # was corrected), or None for a session-only rating.
            return {"ok": True, "session_id": session.id, "call_id": target.id if target else None}
    raise AssertionError("unreachable")
