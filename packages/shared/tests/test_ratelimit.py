import asyncio

from remote_deploy_shared.ratelimit import RateLimiter, ip_key


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_attempt_reserves_until_limit_then_window_frees_it():
    clock = Clock()
    rl = RateLimiter(limit=2, window=10, clock=clock)
    assert rl.attempt("a") and rl.attempt("a")
    assert not rl.attempt("a")
    assert rl.blocked("a")
    assert rl.attempt("b")  # keys are independent
    clock.t += 10
    assert not rl.blocked("a")
    assert rl.attempt("a")


def test_refund_and_clear():
    rl = RateLimiter(limit=1, window=60)
    assert rl.attempt("a")
    rl.refund("a")
    assert rl.attempt("a")
    rl.clear("a")
    assert rl.attempt("a")
    assert len(rl) == 1


def test_concurrent_burst_cannot_pass_before_failures_are_counted():
    """The old check → await → fail() pattern let every request in a burst through."""
    rl = RateLimiter(limit=5, window=60)
    passed = 0

    async def login() -> None:
        nonlocal passed
        if not rl.attempt("user@example.com"):
            return
        await asyncio.sleep(0.01)  # the DB lookup / password check
        passed += 1  # (wrong password: the slot stays used)

    async def burst() -> None:
        await asyncio.gather(*(login() for _ in range(40)))

    asyncio.run(burst())
    assert passed == 5


def test_memory_is_bounded():
    clock = Clock()
    rl = RateLimiter(limit=3, window=60, max_keys=100, clock=clock)
    for i in range(1000):
        rl.attempt(f"k{i}")
    assert len(rl) <= 100
    assert rl.blocked("k999") is False  # still tracked, one hit
    assert rl.attempt("k999") and rl.attempt("k999")
    assert not rl.attempt("k999")


def test_stale_keys_are_swept_before_live_ones_are_dropped():
    clock = Clock()
    rl = RateLimiter(limit=1, window=60, max_keys=3, clock=clock)
    rl.attempt("old1")
    rl.attempt("old2")
    clock.t += 61
    rl.attempt("live")
    rl.attempt("new")
    assert rl.blocked("live") and rl.blocked("new")


def test_ip_key():
    assert ip_key("192.168.1.5") == "192.168.1.5"
    assert ip_key("2001:db8:1:2:aaaa::1") == ip_key("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert ip_key("::ffff:10.0.0.1") == "10.0.0.1"
    assert ip_key(None) == "unknown"
    assert ip_key("testclient") == "testclient"
