"""Settings: users, model policy, box info."""


async def test_users_crud(box, admin):
    r = await admin.post("/api/ui/users", json={"email": "Staff@Acme.test"})
    assert r.status_code == 201, r.text
    created = r.json()
    staff, temp = created["user"], created["temp_password"]
    assert staff["role"] == "user" and staff["must_change_password"] is True

    # The new user can log in with the temp password and must change it.
    browser = box.new_client()
    r = await browser.post("/api/ui/login", json={"email": "staff@acme.test", "password": temp})
    assert r.json()["must_change_password"] is True

    assert (await admin.post("/api/ui/users", json={"email": "staff@acme.test"})).status_code == 400
    assert (
        await admin.post("/api/ui/users", json={"email": "x@y", "role": "root"})
    ).status_code == 400

    r = await admin.get("/api/ui/users")
    assert [u["email"] for u in r.json()] == ["admin@box.test", "staff@acme.test"]

    r = await admin.patch(f"/api/ui/users/{staff['id']}", json={"role": "admin"})
    assert r.json()["role"] == "admin"
    assert (
        await admin.patch(f"/api/ui/users/{staff['id']}", json={"role": "x"})
    ).status_code == 400

    # Reset: new temp password, the old session is logged out.
    r = await admin.post(f"/api/ui/users/{staff['id']}/reset-password")
    new_temp = r.json()["temp_password"]
    assert new_temp != temp
    assert (await browser.get("/api/ui/me")).status_code == 401
    r = await browser.post("/api/ui/login", json={"email": "staff@acme.test", "password": new_temp})
    assert r.status_code == 200

    r = await admin.delete(f"/api/ui/users/{staff['id']}")
    assert r.json() == {"deleted": "staff@acme.test"}
    assert (await browser.get("/api/ui/me")).status_code == 401, "sessions go with the user"
    assert (await admin.delete(f"/api/ui/users/{staff['id']}")).status_code == 404
    await browser.aclose()


async def test_admin_cannot_lock_themselves_out(admin):
    me = (await admin.get("/api/ui/me")).json()
    assert (await admin.delete(f"/api/ui/users/{me['id']}")).status_code == 400
    r = await admin.patch(f"/api/ui/users/{me['id']}", json={"role": "user"})
    assert r.status_code == 400
    assert (await admin.post(f"/api/ui/users/{me['id']}/reset-password")).status_code == 400


async def test_model_policy_setting(box, admin):
    settings = (await admin.get("/api/ui/settings")).json()
    assert settings == {"model_policy": "default_only", "metrics_enabled": True}
    r = await admin.patch("/api/ui/settings", json={"model_policy": "any_installed"})
    assert r.json()["model_policy"] == "any_installed"
    chat = {"model": "llama3.1:8b", "messages": [{"role": "user", "content": "x"}]}
    assert (await box.client.post("/v1/chat/completions", json=chat, headers=box.auth)).is_success
    assert (await admin.patch("/api/ui/settings", json={"model_policy": "nope"})).status_code == 422


async def test_box_info(admin):
    r = await admin.get("/api/ui/box")
    data = r.json()
    assert data["box_name"] == "test-box"
    assert data["engine"] == {"name": "fake", "version": "fake"}
    assert data["hardware"]["ram_bytes"] == 16 * 1024**3


async def test_settings_are_admin_only(box):
    user = await box.login_as("u@b.test")
    for path in ("/api/ui/users", "/api/ui/settings", "/api/ui/box"):
        assert (await user.get(path)).status_code == 403
    await user.aclose()
