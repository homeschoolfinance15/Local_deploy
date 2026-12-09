import time

from cc_testing import OP_EMAIL, OP_PASSWORD

from cc_api import totp
from cc_api.auth import create_operator


async def test_login_required_and_csrf(cc):
    async with cc.browser() as anon:
        assert (await anon.get("/api/boxes")).status_code == 401
        assert (await anon.get("/api/me")).status_code == 401
    r = await cc.client.post("/api/clients", json={"name": "X"}, headers={"X-CC-UI": "0"})
    assert r.status_code == 403
    assert (await cc.client.get("/api/me")).json()["email"] == OP_EMAIL


async def test_wrong_password_and_rate_limit(cc):
    async with cc.browser() as b:
        for _ in range(5):
            r = await b.post("/api/login", json={"email": OP_EMAIL, "password": "nope"})
            assert r.status_code == 401
        r = await b.post("/api/login", json={"email": OP_EMAIL, "password": OP_PASSWORD})
        assert r.status_code == 429


async def test_temp_password_must_be_changed(cc):
    r = await cc.client.post("/api/operators", json={"email": "New@cc.test", "name": "New"})
    assert r.status_code == 201
    temp = r.json()["temp_password"]
    async with cc.browser() as b:
        r = await b.post("/api/login", json={"email": "new@cc.test", "password": temp})
        assert r.json()["must_change_password"] is True
        assert (await b.get("/api/boxes")).status_code == 403
        r = await b.post("/api/password", json={"current_password": temp, "new_password": "short"})
        assert r.status_code == 400
        r = await b.post(
            "/api/password", json={"current_password": temp, "new_password": "a-long-new-pass"}
        )
        assert r.status_code == 200
        assert (await b.get("/api/boxes")).status_code == 200


async def test_totp_two_factor(cc):
    r = await cc.client.post("/api/me/totp/setup")
    secret = r.json()["secret"]
    assert r.json()["uri"].startswith("otpauth://totp/") and "<svg" in r.json()["qr_svg"]
    assert (await cc.client.post("/api/me/totp/enable", json={"code": "000000"})).status_code == 400
    code = totp.code_at(secret)
    r = await cc.client.post("/api/me/totp/enable", json={"code": code})
    assert r.json()["totp_enabled"] is True

    async with cc.browser() as b:
        creds = {"email": OP_EMAIL, "password": OP_PASSWORD}
        r = await b.post("/api/login", json=creds)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "totp_required"
        # The code used to enable 2FA can't be replayed.
        r = await b.post("/api/login", json=creds | {"totp": code})
        assert r.status_code == 401
        next_code = totp.code_at(secret, time.time() + totp.STEP)
        r = await b.post("/api/login", json=creds | {"totp": next_code})
        assert r.status_code == 200, r.text


def test_totp_rfc6238_vector():
    # RFC 6238 appendix B, SHA-1, T=59 → 94287082 (8 digits); last 6 digits = 287082.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp.code_at(secret, 59) == "287082"
    assert totp.verify(secret, "287082", when=59) == 1
    assert totp.verify(secret, "287082", last_step=1, when=59) is None


async def test_disable_operator_ends_sessions(cc):
    async with cc.db.session() as s:
        other = await create_operator(s, "two@cc.test", "second-pass-1", must_change=False)
        await s.commit()
    async with cc.browser() as b:
        await b.post("/api/login", json={"email": "two@cc.test", "password": "second-pass-1"})
        assert (await b.get("/api/me")).status_code == 200
        r = await cc.client.put(f"/api/operators/{other.id}/disabled", json={"disabled": True})
        assert r.status_code == 200
        assert (await b.get("/api/me")).status_code == 401
    me = (await cc.client.get("/api/me")).json()
    r = await cc.client.put(f"/api/operators/{me['id']}/disabled", json={"disabled": True})
    assert r.status_code == 400
