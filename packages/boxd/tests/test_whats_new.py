"""What's new after an update (SPEC §11.4): notes from box-manager, a banner once per admin."""

from datetime import UTC, datetime

from boxd.manager_client import DevManager, ManagerClient


async def test_whats_new_banner_once_per_admin_and_release(box, admin):
    mgr = DevManager("test-box")
    box.app.state.manager = mgr
    # a fresh install (no update yet): notes, but no banner
    mgr.release, mgr.release_notes = "0.1.0", "First release"
    r = await admin.get("/api/ui/whats-new")
    assert r.json() == {"release": "0.1.0", "notes": "First release", "updated_at": None,
                        "unseen": False}  # fmt: skip

    mgr.release, mgr.release_notes = "0.2.0", "- Faster chat\n- Fixes"
    mgr.updated_at = datetime(2026, 12, 9, 3, tzinfo=UTC)
    info = (await admin.get("/api/ui/whats-new")).json()
    assert info["unseen"] and info["notes"].startswith("- Faster chat")
    assert (await admin.post("/api/ui/whats-new/seen")).status_code == 200
    assert not (await admin.get("/api/ui/whats-new")).json()["unseen"]

    # another admin still sees it; the next release shows again
    other = await box.login_as("second@box.test", "admin")
    assert (await other.get("/api/ui/whats-new")).json()["unseen"]
    mgr.release = "0.3.0"
    assert (await admin.get("/api/ui/whats-new")).json()["unseen"]


async def test_whats_new_is_for_admins_and_survives_no_manager(box, admin, tmp_path):
    user = await box.login_as("staff@box.test", "user")
    assert (await user.get("/api/ui/whats-new")).status_code == 403
    box.app.state.manager = ManagerClient(tmp_path / "no.sock")
    r = await admin.get("/api/ui/whats-new")
    assert r.status_code == 200 and r.json()["release"] is None and not r.json()["unseen"]
