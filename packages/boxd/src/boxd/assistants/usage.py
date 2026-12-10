"""Usage per assistant (SPEC §13.2): how often each is used, by how many people.

Counted in memory as calls happen (whether or not the app records traces) and written to
box.db's ``usage_daily`` once a minute and at shutdown. A crash loses at most a minute of
counts. The admin pages show totals only; who used what stays out of these numbers.
"""

import asyncio
import logging
from collections import Counter
from contextlib import suppress
from datetime import date, timedelta
from typing import Any, Literal

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from boxd.db import Database
from boxd.db.tables import UsageDaily

log = logging.getLogger(__name__)

Kind = Literal["assistant"]  # the table keeps a kind column for other items later
APP = 0  # user_id for calls from apps (API keys): calls, but not people
FLUSH_EVERY_S = 60
KEEP_DAYS = 400
WINDOW_DAYS = 30


class UsageCounter:
    def __init__(self, db: Database):
        self.db = db
        self._pending: Counter[tuple[str, str, int, int, bool]] = Counter()
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def record(self, kind: Kind, item_id: int, user_id: int | None, ok: bool) -> None:
        """One call (local date). ``user_id`` None = an app, not a person."""
        day = date.today().isoformat()
        self._pending[(day, kind, item_id, user_id or APP, ok)] += 1

    async def flush(self) -> None:
        async with self._lock:
            pending, self._pending = self._pending, Counter()
            if not pending:
                return
            rows: dict[tuple[str, str, int, int], list[int]] = {}
            for (day, kind, item_id, user_id, ok), n in pending.items():
                counts = rows.setdefault((day, kind, item_id, user_id), [0, 0])
                counts[0] += n
                counts[1] += 0 if ok else n
            try:
                async with self.db.session() as session:
                    for (day, kind, item_id, user_id), (calls, errors) in rows.items():
                        stmt = insert(UsageDaily).values(
                            day=day, kind=kind, item_id=item_id, user_id=user_id,
                            calls=calls, errors=errors,
                        )  # fmt: skip
                        await session.execute(
                            stmt.on_conflict_do_update(
                                index_elements=["day", "kind", "item_id", "user_id"],
                                set_={
                                    "calls": UsageDaily.calls + calls,
                                    "errors": UsageDaily.errors + errors,
                                },
                            )
                        )
                    cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
                    await session.execute(delete(UsageDaily).where(UsageDaily.day < cutoff))
                    await session.commit()
            except Exception:
                # Keep the counts for the next try (the database may be busy).
                for key, n in pending.items():
                    self._pending[key] += n
                raise

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_EVERY_S)
            try:
                await self.flush()
            except Exception:
                log.exception("could not write usage counts")

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        try:
            await self.flush()
        except Exception:
            log.exception("could not write usage counts")


async def forget(db_session: Any, kind: Kind, item_id: int) -> None:
    """Remove a deleted item's counts (ids may be reused)."""
    await db_session.execute(
        delete(UsageDaily).where(UsageDaily.kind == kind, UsageDaily.item_id == item_id)
    )


async def summary(db_session: Any, kind: Kind, today: date | None = None) -> dict[int, dict]:
    """{item_id: {calls, errors, people, last_used, days}} over the last WINDOW_DAYS days
    (``days``: calls per day, oldest first, today last). Items never used are absent."""
    today = today or date.today()
    first = today - timedelta(days=WINDOW_DAYS - 1)
    rows = await db_session.execute(
        select(
            UsageDaily.item_id,
            UsageDaily.day,
            UsageDaily.user_id,
            UsageDaily.calls,
            UsageDaily.errors,
        ).where(UsageDaily.kind == kind)
    )
    out: dict[int, dict] = {}
    people: dict[int, set[int]] = {}
    for item_id, day, user_id, calls, errors in rows:
        s = out.setdefault(
            item_id,
            {"calls": 0, "errors": 0, "people": 0, "last_used": None, "days": [0] * WINDOW_DAYS},
        )
        if s["last_used"] is None or day > s["last_used"]:
            s["last_used"] = day
        d = date.fromisoformat(day)
        if d < first or d > today:
            continue
        s["calls"] += calls
        s["errors"] += errors
        s["days"][(d - first).days] += calls
        if user_id != APP:
            people.setdefault(item_id, set()).add(user_id)
    for item_id, s in out.items():
        s["people"] = len(people.get(item_id, ()))
    return out
