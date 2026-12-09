"""Login, sessions, CSRF, roles, the users CLI and the apps API."""

import asyncio

from boxd.cli import main as cli
from boxd.ui import auth_routes

PASSWORD = "correct horse"  # conftest's Box.login_as default


async def test_login_me_logout(box):
    client = await box.login_as("Owner@Acme.test")
    r = await client.get("/api/ui/me")
    assert r.json()["email"] == "owner@acme.test"
    assert (await client.post("/api/ui/logout")).status_code == 200
    assert (await client.get("/api/ui/me")).status_code == 401
    await client.aclose()


async def test_wrong_password_and_rate_limit(box):
    await (await box.login_as("a@b.test")).aclose()
    client = box.new_client()
    for _ in range(auth_routes.MAX_FAILURES):
        r = await client.post("/api/ui/login", json={"email": "a@b.test", "password": "nope"})
        assert r.status_code == 401
    r = await client.post("/api/ui/login", json={"email": "A@B.test ", "password": PASSWORD})
    assert r.status_code == 429, "locked even with the right password (and other spelling)"
    await client.aclose()


async def test_parallel_guesses_cannot_pass_the_limit(box, monkeypatch):
    """A burst is counted before any guess is checked, so only MAX_FAILURES get through."""
    await (await box.login_as("a@b.test")).aclose()
    checked = 0
    real = auth_routes.authenticate_user

    async def counting(*args):
        nonlocal checked
        checked += 1
        return await real(*args)

    monkeypatch.setattr(auth_routes, "authenticate_user", counting)
    client = box.new_client("10.0.0.9")
    body = {"email": "a@b.test", "password": "nope"}
    responses = await asyncio.gather(*(client.post("/api/ui/login", json=body) for _ in range(40)))
    codes = [r.status_code for r in responses]
    assert codes.count(401) == auth_routes.MAX_FAILURES
    assert codes.count(429) == 40 - auth_routes.MAX_FAILURES
    assert checked == auth_routes.MAX_FAILURES
    await client.aclose()


async def test_lockout_from_one_address_does_not_lock_out_the_owner(box):
    await (await box.login_as("owner@b.test", "admin")).aclose()
    attacker = box.new_client("192.168.1.66")
    for _ in range(auth_routes.MAX_FAILURES + 3):
        await attacker.post("/api/ui/login", json={"email": "owner@b.test", "password": "x"})
    r = await attacker.post("/api/ui/login", json={"email": "owner@b.test", "password": PASSWORD})
    assert r.status_code == 429
    owner = box.new_client("192.168.1.10")
    r = await owner.post("/api/ui/login", json={"email": "owner@b.test", "password": PASSWORD})
    assert r.status_code == 200, "the owner's own machine still gets in"
    await attacker.aclose()
    await owner.aclose()


async def test_per_address_and_per_email_caps(box, monkeypatch):
    from remote_deploy_shared.ratelimit import RateLimiter

    monkeypatch.setattr(auth_routes, "ip_failures", RateLimiter(3, 900))
    monkeypatch.setattr(auth_routes, "email_failures", RateLimiter(4, 900))
    monkeypatch.setattr(
        auth_routes,
        "LIMITERS",
        (auth_routes.pair_failures, auth_routes.ip_failures, auth_routes.email_failures),
    )
    await (await box.login_as("a@b.test")).aclose()
    sprayer = box.new_client("10.0.0.1")
    for i in range(3):  # one guess each at many accounts, from one machine
        r = await sprayer.post("/api/ui/login", json={"email": f"u{i}@b.test", "password": "x"})
        assert r.status_code == 401
    r = await sprayer.post("/api/ui/login", json={"email": "a@b.test", "password": PASSWORD})
    assert r.status_code == 429, "per-address cap"

    for i in range(4):  # one account guessed from many machines
        c = box.new_client(f"10.0.1.{i}")
        await c.post("/api/ui/login", json={"email": "a@b.test", "password": "x"})
        await c.aclose()
    c = box.new_client("10.0.2.1")
    r = await c.post("/api/ui/login", json={"email": "a@b.test", "password": PASSWORD})
    assert r.status_code == 429, "per-email cap"
    await c.aclose()
    await sprayer.aclose()


async def test_success_gives_back_the_slot(box):
    await (await box.login_as("a@b.test")).aclose()
    client = box.new_client()
    for _ in range(3):
        for _ in range(auth_routes.MAX_FAILURES - 1):
            r = await client.post("/api/ui/login", json={"email": "a@b.test", "password": "x"})
            assert r.status_code == 401
        r = await client.post("/api/ui/login", json={"email": "a@b.test", "password": PASSWORD})
        assert r.status_code == 200, "a success resets this machine's count"
    await client.aclose()


async def test_login_body_limits(box):
    client = box.new_client()
    long_email = "a" * 300 + "@b.test"
    r = await client.post("/api/ui/login", json={"email": long_email, "password": "x"})
    assert r.status_code == 422
    r = await client.post("/api/ui/login", json={"email": "a@b.test", "password": "x" * 5000})
    assert r.status_code == 422
    assert len(auth_routes.email_failures) == 0, "rejected bodies aren't tracked"
    await client.aclose()


async def test_non_ascii_email_refused_at_creation(box, admin):
    r = await admin.post("/api/ui/users", json={"email": "josé@acme.test", "role": "user"})
    assert r.status_code == 400 and "ASCII" in r.json()["detail"]


async def test_panel_refuses_framing(box):
    for path in ("/", "/api/ui/info", "/healthz"):
        r = await box.client.get(path)
        assert r.headers["x-frame-options"] == "DENY", path
        assert r.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "same-origin"


async def test_csrf_header_required_for_changes(box):
    client = await box.login_as("a@b.test", "admin")
    del client.headers["X-Box-UI"]
    assert (await client.get("/api/ui/me")).status_code == 200, "reads don't need it"
    r = await client.post("/api/ui/apps", json={"name": "X"})
    assert r.status_code == 403
    r = await client.post("/api/ui/login", json={"email": "a@b.test", "password": PASSWORD})
    assert r.status_code == 403
    await client.aclose()


async def test_temp_password_must_be_changed(box):
    client = await box.login_as("new@b.test", "admin", password="kq7m-2xfa-9tbe", must_change=True)
    assert (await client.get("/api/ui/me")).json()["must_change_password"] is True
    assert (await client.get("/api/ui/apps")).status_code == 403
    r = await client.post(
        "/api/ui/password", json={"current_password": "wrong", "new_password": "longenough1"}
    )
    assert r.status_code == 400
    r = await client.post(
        "/api/ui/password", json={"current_password": "kq7m-2xfa-9tbe", "new_password": "short"}
    )
    assert r.status_code == 400
    r = await client.post(
        "/api/ui/password",
        json={"current_password": "kq7m-2xfa-9tbe", "new_password": "longenough1"},
    )
    assert r.json()["must_change_password"] is False
    assert (await client.get("/api/ui/apps")).status_code == 200
    await client.aclose()


async def test_password_change_logs_out_other_sessions(box):
    first = await box.login_as("a@b.test")
    second = box.new_client()
    await second.post("/api/ui/login", json={"email": "a@b.test", "password": PASSWORD})
    r = await second.post(
        "/api/ui/password", json={"current_password": PASSWORD, "new_password": "another pass"}
    )
    assert r.status_code == 200
    assert (await second.get("/api/ui/me")).status_code == 200
    assert (await first.get("/api/ui/me")).status_code == 401
    await first.aclose()
    await second.aclose()


async def test_users_cannot_manage_apps(box):
    client = await box.login_as("user@b.test", "user")
    assert (await client.get("/api/ui/apps")).status_code == 403
    await client.aclose()
    assert (await box.new_client().get("/api/ui/apps")).status_code == 401


async def test_apps_api(box, admin):
    r = await admin.post("/api/ui/apps", json={"name": " My Harness ", "preset": "other"})
    assert r.status_code == 201, r.text
    created = r.json()
    key, app = created["key"], created["app"]
    assert key.startswith("sk-box-") and key.startswith(app["key_prefix"])
    assert app["name"] == "My Harness"
    assert "key_hash" not in app

    # The new key works on the gateway.
    chat = {"model": "assistant", "messages": [{"role": "user", "content": "hi"}]}
    auth = {"Authorization": f"Bearer {key}"}
    assert (await box.client.post("/v1/chat/completions", json=chat, headers=auth)).is_success

    r = await admin.get("/api/ui/apps")
    assert [a["name"] for a in r.json()] == ["Forms", "Hermes", "My Harness", "Open WebUI"]
    assert [a["builtin"] for a in r.json()] == [True, False, False, True]
    assert all("key" not in a for a in r.json())

    assert (await admin.post("/api/ui/apps", json={"name": "Hermes"})).status_code == 400
    for preset in ("open-webui", "forms"):
        r = await admin.post("/api/ui/apps", json={"name": "X", "preset": preset})
        assert r.status_code == 400

    r = await admin.patch(f"/api/ui/apps/{app['id']}", json={"name": "Hermes"})
    assert r.status_code == 400, "name taken"
    r = await admin.patch(f"/api/ui/apps/{app['id']}", json={"name": "Harness v2"})
    assert r.json()["name"] == "Harness v2"

    r = await admin.patch(f"/api/ui/apps/{app['id']}", json={"disabled": True})
    assert r.json()["disabled"] is True
    assert (
        await box.client.post("/v1/chat/completions", json=chat, headers=auth)
    ).status_code == 401
    await admin.patch(f"/api/ui/apps/{app['id']}", json={"disabled": False})
    assert (await box.client.post("/v1/chat/completions", json=chat, headers=auth)).is_success

    assert (await admin.patch("/api/ui/apps/999", json={"disabled": True})).status_code == 404


def test_cli_users(tmp_path, capsys):
    cfg = tmp_path / "b.toml"
    cfg.write_text('data_dir = "data"\nengine = "fake"\n')
    assert cli(["users", "create", "Boss@Acme.test", "--admin", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "admin boss@acme.test" in out
    temp = out.strip().splitlines()[-1]
    assert len(temp) == 14 and temp.count("-") == 2
    assert cli(["users", "create", "boss@acme.test", "--config", str(cfg)]) == 1
    assert cli(["users", "list", "--config", str(cfg)]) == 0
    assert "temp password" in capsys.readouterr().out
    assert cli(["users", "reset-password", "boss@acme.test", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] != temp
    assert cli(["users", "reset-password", "nobody@acme.test", "--config", str(cfg)]) == 1


def test_cli_users_for_box_manager(tmp_path, capsys, monkeypatch):
    """box-manager creates the client admin with the CC's temp password, once."""
    import io

    cfg = tmp_path / "b.toml"
    cfg.write_text('data_dir = "data"\nengine = "fake"\n')
    args = ["users", "create", "it@acme.test", "--admin", "--password-stdin", "--if-no-admin"]
    monkeypatch.setattr("sys.stdin", io.StringIO("abcd-efgh-jkmn\n"))
    assert cli([*args, "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.strip().endswith("abcd-efgh-jkmn")
    monkeypatch.setattr("sys.stdin", io.StringIO("other-pass-xx\n"))
    assert cli([*args, "--config", str(cfg)]) == 0  # reinstall: the existing admin stays
    assert "already exists" in capsys.readouterr().out
