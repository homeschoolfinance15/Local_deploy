"""In-memory sliding-window rate limiter shared by boxd and the Command Center.

Race-free under asyncio: :meth:`RateLimiter.attempt` *reserves* a slot synchronously,
before the caller awaits anything (a DB lookup, argon2 in a thread, an HTTP call), so a
burst of concurrent requests can't all pass the check before any of them is counted.
Callers that only want to count failures give the slot back with :meth:`refund` (or
:meth:`clear`) when the attempt succeeded.

Memory is bounded: at most ``max_keys`` keys are tracked; past that, stale keys are swept
and then the least recently used keys are dropped.

State lives in one process and resets on restart (both services run as one process).
"""

import ipaddress
import time
from collections import OrderedDict, deque
from collections.abc import Callable


class RateLimiter:
    """At most ``limit`` attempts per key within ``window`` seconds."""

    def __init__(
        self,
        limit: int,
        window: float,
        *,
        max_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ):
        if limit < 1 or window <= 0:
            raise ValueError("limit must be >= 1 and window > 0")
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _recent(self, key: str, now: float) -> deque[float] | None:
        q = self._hits.get(key)
        if q is None:
            return None
        cutoff = now - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            del self._hits[key]
            return None
        return q

    def blocked(self, key: str) -> bool:
        """Peek: would the next :meth:`attempt` be refused? Doesn't count anything."""
        q = self._recent(key, self._clock())
        return q is not None and len(q) >= self.limit

    def attempt(self, key: str) -> bool:
        """Reserve one slot for ``key``. False (nothing recorded) if the limit is reached."""
        now = self._clock()
        q = self._recent(key, now)
        if q is not None and len(q) >= self.limit:
            return False
        if q is None:
            self._evict(now)
            q = self._hits[key] = deque()
        q.append(now)
        self._hits.move_to_end(key)
        return True

    def refund(self, key: str) -> None:
        """Give back the most recent slot of ``key`` (the attempt turned out fine)."""
        q = self._hits.get(key)
        if q:
            q.pop()
            if not q:
                del self._hits[key]

    def clear(self, key: str) -> None:
        self._hits.pop(key, None)

    def reset(self) -> None:
        self._hits.clear()

    def __len__(self) -> int:
        return len(self._hits)

    def _evict(self, now: float) -> None:
        if len(self._hits) < self.max_keys:
            return
        for key in list(self._hits):  # sweep stale keys first
            self._recent(key, now)
        while len(self._hits) >= self.max_keys:  # then the least recently used
            self._hits.popitem(last=False)


def ip_key(host: str | None) -> str:
    """Rate-limit key for a client address: IPv4 as is, IPv6 by its /64 (one host
    usually controls a whole /64, so per-address limits would be trivial to rotate)."""
    if not host:
        return "unknown"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)
