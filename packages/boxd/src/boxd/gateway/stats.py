"""Gateway traffic counters for heartbeats (counts and latencies only, never content).

Counted for every forwarded call, whether or not the app records traces.
"""

import time

from remote_deploy_shared.device import RequestStats

MAX_SAMPLES = 10_000


class GatewayStats:
    def __init__(self) -> None:
        self._reset(time.monotonic())

    def _reset(self, now: float) -> None:
        self._since = now
        self._count = 0
        self._errors = 0
        self._latencies: list[int] = []

    def record(self, latency_ms: int, ok: bool) -> None:
        self._count += 1
        if not ok:
            self._errors += 1
        if len(self._latencies) < MAX_SAMPLES:
            self._latencies.append(latency_ms)

    def take(self) -> RequestStats:
        """Numbers since the previous ``take()``, then start a new window."""
        now = time.monotonic()
        lat = sorted(self._latencies)

        def pct(p: float) -> int | None:
            return lat[min(len(lat) - 1, int(p * len(lat)))] if lat else None

        stats = RequestStats(
            window_s=int(now - self._since),
            count=self._count,
            errors=self._errors,
            p50_ms=pct(0.5),
            p95_ms=pct(0.95),
        )
        self._reset(now)
        return stats
