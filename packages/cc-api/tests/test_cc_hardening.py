"""Abuse controls: race-free rate limits, argon2 off the event loop, TOTP replay, size
limits, heartbeat rate, security headers, assign codes for generic-USB machines."""

import asyncio
import time
from datetime import timedelta

import httpx
import pytest
from cc_testing import OP_EMAIL, OP_PASSWORD, SPARK_HW, wizard_body

from cc_api import auth as cc_auth
from cc_api import fleet, provisioning, totp
from cc_api.db.tables import Box, HeartbeatRow
from cc_api.main import create_app
from cc_api.routes import auth as auth_routes
from cc_api.routes import device as device_routes
from cc_api.tailscale import RemoteAccessError
from remote_deploy_shared.client import DeviceAPIError
from remote_deploy_shared.device import (
    CheckinRequest,
    ComponentVersions,
    EnrollRequest,
    Heartbeat,
    TailscaleJoin,
)
from remote_deploy_shared.ratelimit import RateLimiter

BAD = {"email": OP_EMAIL, "password": "wrong-password"}
GOOD = {"email": OP_EMAIL, "password": OP_PASSWORD}


def browser_from(cc, ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cc.app, client=(ip, 40000)),
        base_url="http://cc",
        headers={"X-CC-UI": "1"},
    )


def device_from(cc, ip: str, token: str | None = None):
    from remote_deploy_shared.client import DeviceClient

    return DeviceClient(
        "http://cc", token, transport=httpx.ASGITransport(app=cc.app, client=(ip, 40000))
    )


async def statuses(coros) -> list[int]:
    return sorted(r.status_code for r in await asyncio.gather(*coros))


# ── login ────────────────────────────────────────────────────────────────────


async def test_concurrent_wrong_logins_cannot_exceed_the_limit(cc):
    async with browser_from(cc, "203.0.113.7") as b:
        got = await statuses(b.post("/api/login", json=BAD) for _ in range(20))
        assert got == [401] * 5 + [429] * 15
        # Blocked for this (email, IP), even with the right password…
        assert (await b.post("/api/login", json=GOOD)).status_code == 429
    # …but the operator is not locked out from elsewhere.
    async with browser_from(cc, "198.51.100.9") as b:
        assert (await b.post("/api/login", json=GOOD)).status_code == 200


async def test_login_limits_per_ip_and_per_email(cc, monkeypatch):
    monkeypatch.setattr(auth_routes, "login_ip_attempts", RateLimiter(4, 900))
    monkeypatch.setattr(auth_routes, "login_email_attempts", RateLimiter(6, 900))
    # One IP spraying many accounts.
    async with browser_from(cc, "203.0.113.8") as b:
        got = await statuses(
            b.post("/api/login", json={"email": f"u{i}@x.test", "password": "p"}) for i in range(8)
        )
        assert got == [401] * 4 + [429] * 4
    # One account guessed from many IPs (a botnet): the per-email cap.
    got = []
    for i in range(8):
        async with browser_from(cc, f"192.0.2.{i}") as b:
            got.append((await b.post("/api/login", json=BAD)).status_code)
    assert got == [401] * 6 + [429] * 2


async def test_successful_login_gives_its_slots_back(cc):
    async with browser_from(cc, "203.0.113.10") as b:
        for _ in range(4):
            assert (await b.post("/api/login", json=BAD)).status_code == 401
        assert (await b.post("/api/login", json=GOOD)).status_code == 200
        for _ in range(5):  # the failures were cleared
            assert (await b.post("/api/login", json=BAD)).status_code == 401


async def test_login_input_is_bounded(cc):
    async with cc.browser() as b:
        r = await b.post("/api/login", json={"email": "a" * 300 + "@x.test", "password": "p"})
        assert r.status_code == 422


async def test_argon2_runs_off_the_event_loop():
    """A login's ~100 ms of argon2 must not stall other requests (M2)."""
    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.002)
            ticks += 1

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    start = time.monotonic()
    await asyncio.gather(*(cc_auth.verify_password(None, "x") for _ in range(4)))
    elapsed = time.monotonic() - start
    stop.set()
    await task
    # Blocking argon2 would leave the ticker ~0 ticks for the whole duration.
    assert ticks >= elapsed / 0.002 / 4, (ticks, elapsed)


async def test_totp_code_cannot_be_used_by_two_concurrent_logins(cc):
    secret = (await cc.client.post("/api/me/totp/setup")).json()["secret"]
    enable = {"code": totp.code_at(secret)}
    assert (await cc.client.post("/api/me/totp/enable", json=enable)).status_code == 200
    code = totp.code_at(secret, time.time() + totp.STEP)
    async with cc.browser() as b:
        got = await statuses(b.post("/api/login", json=GOOD | {"totp": code}) for _ in range(4))
    assert got.count(200) == 1 and got.count(401) == 3


@pytest.mark.parametrize(
    "code",
    [
        "\u0661\u0662\u0663\u0664\u0665\u0666",  # Arabic-Indic: str.isdigit() is True
        "\uff11\uff12\uff13\uff14\uff15\uff16",  # fullwidth
        "12345",
        "abcdef",
    ],
)
async def test_totp_rejects_non_ascii_digits(cc, code):
    assert totp.verify(totp.new_secret(), code) is None
    secret = (await cc.client.post("/api/me/totp/setup")).json()["secret"]
    r = await cc.client.post("/api/me/totp/enable", json={"code": code})
    assert r.status_code == 400 and secret


# ── device API rate limits ───────────────────────────────────────────────────


def bad_enroll() -> EnrollRequest:
    return EnrollRequest(claim_code="ACME-2222-2222", hardware=SPARK_HW)


async def test_concurrent_bad_enrolls_cannot_exceed_the_limit(cc):
    async with device_from(cc, "203.0.113.20") as dev:

        async def one() -> int:
            try:
                await dev.enroll(bad_enroll())
            except DeviceAPIError as e:
                return e.status
            return 200

        got = sorted(await asyncio.gather(*(one() for _ in range(40))))
    assert got == [404] * 10 + [429] * 30
    # Other networks are unaffected.
    async with device_from(cc, "198.51.100.20") as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(bad_enroll())
        assert e.value.status == 404


async def test_ipv6_enroll_limit_is_per_64(cc):
    for i in range(10):
        async with device_from(cc, f"2001:db8:1:2::{i + 1}") as dev:
            with pytest.raises(DeviceAPIError):
                await dev.enroll(bad_enroll())
    async with device_from(cc, "2001:db8:1:2:ffff::1") as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(bad_enroll())
        assert e.value.status == 429


class FakeTS:
    name, configured = "tailscale", True

    def __init__(self, fail: int = 0):
        self.fail = fail
        self.minted = 0

    async def mint_join(self, hostname: str) -> TailscaleJoin:
        await asyncio.sleep(0.01)
        if self.fail:
            self.fail -= 1
            raise RemoteAccessError("The Command Center couldn't create a Tailscale key.")
        self.minted += 1
        return TailscaleJoin(auth_key=f"tskey-{self.minted}", hostname=hostname)

    async def aclose(self) -> None:
        pass


async def test_concurrent_remote_access_mints_one_key(cc):
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(claim_code=out["claim_code"], hardware=SPARK_HW))
    ts = cc.app.state.remote_access = FakeTS(fail=1)
    async with cc.device(resp.device_token) as dev:
        first = await dev.remote_access()  # the provider fails: the slot is given back
        assert first.tailscale is None and "Tailscale key" in first.error
        results = await asyncio.gather(*(dev.remote_access() for _ in range(10)))
    assert ts.minted == 1
    assert sum(r.tailscale is not None for r in results) == 1


# ── USB enrollments (M18) ────────────────────────────────────────────────────


async def usb_key(cc) -> str:
    return (await cc.client.post("/api/settings/usb-key")).json()["key"]


async def test_unassigned_machines_are_capped(cc, monkeypatch):
    monkeypatch.setattr(provisioning, "MAX_UNASSIGNED", 2)
    key = await usb_key(cc)
    for i in range(2):
        async with device_from(cc, f"192.0.2.{i}") as dev:
            await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
    async with device_from(cc, "192.0.2.50") as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
    assert e.value.status == 409 and e.value.code == "too_many_unassigned"


async def test_usb_enrollments_per_ip(cc, monkeypatch):
    monkeypatch.setattr(device_routes, "usb_enrollments", RateLimiter(2, 3600))
    key = await usb_key(cc)
    async with device_from(cc, "203.0.113.30") as dev:
        with pytest.raises(DeviceAPIError):  # a failure doesn't use up a success slot
            await dev.enroll(EnrollRequest(enrollment_key="uek_wrong", hardware=SPARK_HW))

        async def one() -> int:
            try:
                await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
            except DeviceAPIError as e:
                return e.status
            return 200

        assert sorted(await asyncio.gather(*(one() for _ in range(5)))) == [200] * 2 + [429] * 3


async def test_unassigned_machines_get_no_support_keys(cc):
    from test_cc_provisioning import ED_KEY

    await cc.client.put("/api/settings/support-keys", json={"keys": ED_KEY})
    key = await usb_key(cc)
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
    async with cc.device(resp.device_token) as dev:
        ck = await dev.checkin(CheckinRequest(versions=ComponentVersions()))
        assert ck.support_keys == []
    box = next(b for b in (await cc.client.get("/api/boxes")).json() if b["status"] == "unassigned")
    body = wizard_body(assign_code=resp.assign_code)
    assert (await cc.client.put(f"/api/boxes/{box['id']}/config", json=body)).status_code == 200
    async with cc.device(resp.device_token) as dev:
        ck = await dev.checkin(CheckinRequest(versions=ComponentVersions()))
        assert ck.support_keys == [ED_KEY]


async def test_machine_without_assign_code_cannot_be_assigned(cc):
    key = await usb_key(cc)
    async with cc.device() as dev:
        await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
    async with cc.db.session() as s:  # enrolled before migration 0002
        box = (await s.execute(Box.__table__.select())).first()
        await s.execute(Box.__table__.update().values(assign_code=None))
        await s.commit()
    r = await cc.client.put(f"/api/boxes/{box.id}/config", json=wizard_body(assign_code="X"))
    assert r.status_code == 400 and r.json()["detail"]["code"] == "no_assign_code"


# ── heartbeats and size limits (M17) ─────────────────────────────────────────


async def enrolled_token(cc) -> tuple[int, str]:
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(claim_code=out["claim_code"], hardware=SPARK_HW))
    return out["box"]["id"], resp.device_token


def hb() -> Heartbeat:
    from datetime import UTC, datetime

    return Heartbeat(sent_at=datetime.now(UTC), versions=ComponentVersions(boxd="0.1.0"))


async def heartbeat_rows(cc, box_id: int) -> int:
    from sqlalchemy import func, select

    async with cc.db.session() as s:
        return await s.scalar(
            select(func.count()).select_from(HeartbeatRow).where(HeartbeatRow.box_id == box_id)
        )


async def test_heartbeat_minimum_interval(cc):
    box_id, token = await enrolled_token(cc)
    async with cc.device(token) as dev:

        async def one() -> int:
            try:
                await dev.heartbeat(hb())
            except DeviceAPIError as e:
                assert e.code == "too_frequent"
                return e.status
            return 200

        assert sorted(await asyncio.gather(*(one() for _ in range(5)))) == [200] + [429] * 4
        assert await heartbeat_rows(cc, box_id) == 1
        async with cc.db.session() as s:  # 11 s later
            box = await s.get(Box, box_id)
            box.last_heartbeat_at -= fleet.MIN_HEARTBEAT_INTERVAL + timedelta(seconds=1)
            await s.commit()
        await dev.heartbeat(hb())
    assert await heartbeat_rows(cc, box_id) == 2


async def test_oversized_device_data_is_refused(cc):
    _, token = await enrolled_token(cc)
    headers = {"Authorization": f"Bearer {token}", "X-Protocol-Version": "1"}
    data = hb().model_dump(mode="json")
    async with cc.browser() as http:
        too_many = data | {"gpus": [{"name": "g"}] * 65}
        r = await http.post("/device/heartbeat", json=too_many, headers=headers)
        assert r.status_code == 422
        huge = data | {"engine_error": "x" * (2 * 1024 * 1024)}
        r = await http.post("/device/heartbeat", json=huge, headers=headers)
        assert r.status_code == 413

        async def chunked():  # no Content-Length: counted while reading
            for _ in range(20):
                yield b" " * 100_000
            yield b"{}"

        r = await http.post("/device/heartbeat", content=chunked(), headers=headers)
        assert r.status_code == 413
        # Long free text is truncated, not refused; versions like the X-Box-Version header.
        r = await http.post(
            "/device/heartbeat",
            json=data | {"engine_error": "e" * 5000, "versions": {"boxd": "9" * 100}},
            headers=headers,
        )
        assert r.status_code == 200, r.text
    box = next(b for b in (await cc.client.get("/api/boxes")).json() if b["name"])
    assert box["versions"]["boxd"] == "9" * 40


# ── headers, docs, cookies (M16) ─────────────────────────────────────────────


async def test_security_headers_on_every_response(cc):
    async with cc.browser() as b:
        for path in ("/healthz", "/api/me", "/", "/device/config"):
            r = await b.get(path)
            assert r.headers["x-frame-options"] == "DENY", path
            assert r.headers["content-security-policy"] == "frame-ancestors 'none'"
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["referrer-policy"] == "same-origin"


async def test_api_docs_only_in_dev(cc, cc_settings):
    async with cc.browser() as b:
        r = await b.get("/openapi.json")
        assert "openapi" not in r.text  # the SPA fallback, not the schema
    dev_app = create_app(cc_settings.model_copy(update={"dev": True}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dev_app), base_url="http://cc"
    ) as b:
        assert (await b.get("/openapi.json")).json()["openapi"]


async def test_session_cookie_secure_when_public_url_is_https(cc, cc_settings):
    async with browser_from(cc, "203.0.113.40") as b:
        r = await b.post("/api/login", json=GOOD)
        assert "secure" not in r.headers["set-cookie"].lower()
    cc.app.state.settings = cc_settings.model_copy(update={"public_url": "https://cc.x.test"})
    async with browser_from(cc, "203.0.113.41") as b:
        r = await b.post("/api/login", json=GOOD)
        assert "secure" in r.headers["set-cookie"].lower()


def test_migration_0002_up_and_down(tmp_path):
    from alembic import command
    from sqlalchemy import create_engine, inspect

    from cc_api.db import alembic_config, migrate_blocking

    url = f"sqlite+aiosqlite:///{tmp_path}/m.db"
    migrate_blocking(url)

    def columns() -> set[str]:
        engine = create_engine(f"sqlite:///{tmp_path}/m.db")
        try:
            return {c["name"] for c in inspect(engine).get_columns("boxes")}
        finally:
            engine.dispose()

    assert "assign_code" in columns()
    command.downgrade(alembic_config(url), "0001")
    assert "assign_code" not in columns()
    command.upgrade(alembic_config(url), "head")
    assert "assign_code" in columns()
