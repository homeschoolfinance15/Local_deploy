"""Models page API: catalog + fit, install jobs, defaults, remove, memory bar."""

import asyncio

import pytest

from boxd.models.jobs import JobManager
from boxd.ui import models_routes


async def wait_job(client, job_id: str) -> dict:
    for _ in range(500):
        job = (await client.get(f"/api/ui/jobs/{job_id}")).json()
        if job["status"] != "running":
            return job
        await asyncio.sleep(0.005)
    raise AssertionError("job did not finish")


async def test_overview(box, admin):
    r = await admin.get("/api/ui/models")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["engine"]["ok"] is True
    assert data["policy"] == "default_only"
    installed = {m["name"]: m for m in data["installed"]}
    assert installed["qwen2.5:0.5b"]["default_for"] == ["assistant"]
    assert installed["qwen2.5:0.5b"]["verified"] is True
    assert installed["nomic-embed-text:latest"]["category"] == "embed"
    assert installed["llama3.1:8b"]["category"] == "chat"

    catalog = {e["ref"]: e for e in data["catalog"]}
    assert catalog["qwen2.5:7b"]["fit"] == "fits"
    assert catalog["qwen2.5:14b"]["fit"] == "tight"
    assert catalog["llama3.3:70b"]["fit"] == "wont_fit"
    assert catalog["nomic-embed-text"]["installed"] is True
    assert catalog["qwen2.5:7b"]["installed"] is False

    defaults = {d["category"]: d for d in data["defaults"]}
    assert defaults["chat"]["model"] == "qwen2.5:0.5b"
    assert defaults["embed"] == {
        "category": "embed",
        "alias": "embed",
        "model": None,
        "suggested": "nomic-embed-text",
    }
    assert data["memory"]["kind"] == "system"
    assert data["memory"]["total_bytes"] == 16 * 1024**3


async def test_memory_bar_lists_loaded_models(box, admin):
    await box.engine.load("qwen2.5:0.5b", pin=True)
    mem = (await admin.get("/api/ui/models")).json()["memory"]
    assert mem["models"] == [
        {"name": "qwen2.5:0.5b", "bytes": 1_000_000, "default_for": ["assistant"]}
    ]


async def test_overview_when_engine_down(box, admin):
    box.engine.down = True
    data = (await admin.get("/api/ui/models")).json()
    assert data["engine"]["ok"] is False
    assert data["installed"] == []
    assert len(data["catalog"]) > 5


async def test_install_from_catalog_sets_first_embed_default(box, admin, monkeypatch):
    synced = []  # regression: Chat lists aliases, so a new one is synced to it right away
    assert box.app.state.jobs.on_new_alias == box.app.state.owui_sync.request
    monkeypatch.setattr(box.app.state.owui_sync, "request", lambda: synced.append(1))
    box.app.state.jobs.on_new_alias = box.app.state.owui_sync.request
    r = await admin.post("/api/ui/models/install", json={"ref": "all-minilm"})
    assert r.status_code == 202, r.text
    job = await wait_job(admin, r.json()["id"])
    assert job["status"] == "done", job
    assert job["progress"] == 1.0
    assert job["category"] == "embed"
    assert job["became_default"] == "embed"
    defaults = {
        d["category"]: d["model"] for d in (await admin.get("/api/ui/models")).json()["defaults"]
    }
    assert defaults["embed"] == "all-minilm"
    assert box.engine.loaded.get("all-minilm") is True, "new default is pinned"
    assert synced == [1]

    # A second chat model does not replace the existing chat default.
    r = await admin.post("/api/ui/models/install", json={"ref": "qwen2.5:7b"})
    job = await wait_job(admin, r.json()["id"])
    assert job["status"] == "done" and job["became_default"] is None
    assert synced == [1], "no new alias, no extra sync"


async def test_install_library_and_hf_refs(box, admin):
    for ref in ("smollm2:135m", "hf.co/bartowski/SmolLM2-135M-Instruct-GGUF:Q4_K_M"):
        r = await admin.post("/api/ui/models/install", json={"ref": ref})
        job = await wait_job(admin, r.json()["id"])
        assert job["status"] == "done", job
        assert job["category"] == "chat"
    r = await admin.post("/api/ui/models/install", json={"ref": "https://hf.co/someone/Some-GGUF"})
    assert r.json()["ref"] == "hf.co/someone/Some-GGUF"
    await wait_job(admin, r.json()["id"])
    names = {m["name"] for m in (await admin.get("/api/ui/models")).json()["installed"]}
    assert "hf.co/someone/Some-GGUF:latest" in names


@pytest.mark.parametrize("ref", ["", "a b", "http://evil/x", "../etc", "hf.co/a/b/c", "x;rm"])
async def test_install_rejects_bad_refs(admin, ref):
    r = await admin.post("/api/ui/models/install", json={"ref": ref})
    assert r.status_code == 400


async def test_install_fit_checks(box, admin, monkeypatch):
    r = await admin.post("/api/ui/models/install", json={"ref": "llama3.3:70b"})
    assert r.status_code == 400
    assert "memory" in r.json()["detail"]
    r = await admin.post("/api/ui/models/install", json={"ref": "llama3.3:70b", "force": True})
    assert r.status_code == 202
    await wait_job(admin, r.json()["id"])

    monkeypatch.setattr(
        models_routes,
        "refresh_disk",
        lambda hw, _path: hw.model_copy(update={"disk_free_bytes": 1_000_000}),
    )
    r = await admin.post("/api/ui/models/install", json={"ref": "qwen2.5:7b", "force": True})
    assert r.status_code == 400
    assert "disk" in r.json()["detail"]


async def test_install_failure_is_reported(admin):
    r = await admin.post("/api/ui/models/install", json={"ref": "missing-model:1b"})
    job = await wait_job(admin, r.json()["id"])
    assert job["status"] == "failed"
    assert "does not exist" in job["error"]


async def test_duplicate_install_and_cancel(box, admin):
    box.engine.pull_gate = asyncio.Event()
    first = (await admin.post("/api/ui/models/install", json={"ref": "qwen2.5:7b"})).json()
    second = (await admin.post("/api/ui/models/install", json={"ref": "qwen2.5:7b"})).json()
    assert first["id"] == second["id"]
    for _ in range(100):
        job = (await admin.get(f"/api/ui/jobs/{first['id']}")).json()
        if job["completed"]:
            break
        await asyncio.sleep(0.005)
    assert job["status"] == "running" and job["progress"] == 0.5
    jobs = (await admin.get("/api/ui/jobs")).json()
    assert [j["id"] for j in jobs] == [first["id"]]

    r = await admin.delete("/api/ui/models/qwen2.5:7b")
    assert r.status_code == 409, "can't remove while downloading"
    r = await admin.delete(f"/api/ui/jobs/{first['id']}")
    assert r.json()["status"] == "cancelled"
    assert "qwen2.5:7b" not in box.engine.installed
    assert (await admin.delete("/api/ui/jobs/nope")).status_code == 404


async def test_set_default(box, admin):
    r = await admin.post(
        "/api/ui/models/default", json={"category": "chat", "model": "llama3.1:8b"}
    )
    assert r.json() == {
        "alias": "assistant",
        "model": "llama3.1:8b",
        "loaded": True,
        "warning": None,
    }
    assert box.engine.loaded == {"llama3.1:8b": True}

    r = await admin.post(
        "/api/ui/models/default", json={"category": "embed", "model": "nomic-embed-text"}
    )
    assert r.json()["alias"] == "embed"
    r = await admin.post(
        "/api/ui/models/default", json={"category": "chat", "model": "nomic-embed-text"}
    )
    assert r.status_code == 400 and "not a chat model" in r.json()["detail"]
    r = await admin.post(
        "/api/ui/models/default", json={"category": "embed", "model": "llama3.1:8b"}
    )
    assert r.status_code == 400
    r = await admin.post("/api/ui/models/default", json={"category": "chat", "model": "nope:1b"})
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
    r = await admin.post("/api/ui/models/default", json={"category": "voice", "model": "x"})
    assert r.status_code == 422


async def test_remove(box, admin):
    r = await admin.delete("/api/ui/models/qwen2.5:0.5b")
    assert r.status_code == 409
    assert "assistant" in r.json()["detail"]
    r = await admin.delete("/api/ui/models/llama3.1:8b")
    assert r.status_code == 200
    assert "llama3.1:8b" not in box.engine.installed
    assert (await admin.delete("/api/ui/models/llama3.1:8b")).status_code == 404


async def test_models_api_is_admin_only(box):
    user = await box.login_as("u@b.test")
    for method, path in [
        ("GET", "/api/ui/models"),
        ("POST", "/api/ui/models/install"),
        ("GET", "/api/ui/jobs"),
        ("DELETE", "/api/ui/models/x"),
    ]:
        assert (await user.request(method, path, json={})).status_code == 403
    await user.aclose()


async def test_two_first_installs_of_a_category_dont_race(box, monkeypatch):
    """Both downloads finish together; exactly one becomes the category's default."""
    list_installed = box.engine.list_installed

    async def slow_list_installed():  # widen the check-then-insert window
        await asyncio.sleep(0.02)
        return await list_installed()

    monkeypatch.setattr(box.engine, "list_installed", slow_list_installed)
    jobs = JobManager(box.db, box.engine)
    box.engine.pull_gate = asyncio.Event()
    a = jobs.start_install("bge-m3")
    b = jobs.start_install("all-minilm")
    await asyncio.sleep(0.05)
    box.engine.pull_gate.set()
    await asyncio.gather(*list(jobs._tasks.values()))
    assert (a.status, b.status) == ("done", "done"), (a.error, b.error)
    assert sorted(filter(None, [a.became_default, b.became_default])) == ["embed"]


# ── GGUF upload ──────────────────────────────────────────────────────────────

GGUF = b"GGUF" + b"\x03\0\0\0" + bytes(range(256)) * 40


async def upload(client, name: str, data: bytes = GGUF, **kw):
    return await client.put("/api/ui/models/upload", params={"name": name}, content=data, **kw)


def uploads_dir(box):
    return box.app.state.settings.data_dir / "uploads"


async def test_upload_installs_the_file(box, admin):
    import hashlib

    r = await upload(admin, "Acme-Assistant:v1")
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["kind"] == "upload" and job["ref"] == "acme-assistant:v1"
    job = await wait_job(admin, job["id"])
    assert job["status"] == "done", job
    assert job["category"] == "chat" and job["progress"] == 1.0
    assert box.engine.created == [
        ("acme-assistant:v1", "sha256:" + hashlib.sha256(GGUF).hexdigest())
    ]
    installed = {m["name"]: m for m in (await admin.get("/api/ui/models")).json()["installed"]}
    assert installed["acme-assistant:v1"]["verified"] is False  # "Added by you"
    assert list(uploads_dir(box).iterdir()) == [], "the uploaded copy is deleted"
    assert box.app.state.jobs.upload_busy is False

    # Same name again: refused before reading the file.
    r = await upload(admin, "acme-assistant:v1")
    assert r.status_code == 409 and "already installed" in r.json()["detail"]


async def test_first_uploaded_embedding_model_becomes_the_default(box, admin):
    r = await upload(admin, "my-embed")
    job = await wait_job(admin, r.json()["id"])
    assert job["category"] == "embed" and job["became_default"] == "embed"


@pytest.mark.parametrize(
    ("name", "status"),
    [("", 400), ("a b", 400), ("hf.co/a/b", 400), ("../x", 400), ("qwen2.5:7b", 400)],
)
async def test_upload_rejects_bad_names(admin, name, status):
    r = await upload(admin, name)
    assert r.status_code == status, r.text


async def test_upload_rejects_non_gguf_and_short_bodies(box, admin):
    r = await upload(admin, "mine", b"PK\x03\x04" + b"\0" * 100)
    assert r.status_code == 400 and "GGUF" in r.json()["detail"]
    r = await upload(admin, "mine", b"GG")
    assert r.status_code == 400
    assert list(uploads_dir(box).iterdir()) == []
    assert box.app.state.jobs.upload_busy is False


async def test_upload_body_must_match_its_length(box, admin):
    async def body():
        yield GGUF

    # A body shorter than its Content-Length (the browser went away mid-file).
    r = await admin.put(
        "/api/ui/models/upload",
        params={"name": "mine"},
        content=body(),
        headers={"Content-Length": str(len(GGUF) + 10)},
    )
    assert r.status_code == 400
    assert list(uploads_dir(box).iterdir()) == []
    assert box.app.state.jobs.upload_busy is False


async def test_upload_checks_disk_and_one_at_a_time(box, admin, monkeypatch):
    monkeypatch.setattr(
        models_routes,
        "refresh_disk",
        lambda hw, _path: hw.model_copy(update={"disk_free_bytes": 1_000_000}),
    )
    r = await upload(admin, "mine")
    assert r.status_code == 507 and "disk" in r.json()["detail"]
    monkeypatch.setattr(
        models_routes,
        "refresh_disk",
        lambda hw, _path: hw.model_copy(update={"disk_free_bytes": 500 * 1024**3}),
    )

    box.engine.pull_gate = asyncio.Event()  # hold the import midway
    first = (await upload(admin, "mine")).json()
    r = await upload(admin, "other")
    assert r.status_code == 409 and "Another model file" in r.json()["detail"]
    r = await upload(admin, "mine")
    assert r.status_code == 409, "same name is being installed"
    # Cancelling the import frees the slot and deletes the file.
    assert (await admin.delete(f"/api/ui/jobs/{first['id']}")).json()["status"] == "cancelled"
    assert box.app.state.jobs.upload_busy is False
    assert list(uploads_dir(box).iterdir()) == []
    box.engine.pull_gate = None
    job = await wait_job(admin, (await upload(admin, "other")).json()["id"])
    assert job["status"] == "done"


async def test_upload_when_engine_down(box, admin):
    box.engine.down = True
    r = await upload(admin, "mine")
    assert r.status_code == 503
    assert box.app.state.jobs.upload_busy is False


async def test_upload_is_admin_only_and_needs_the_ui_header(box, admin):
    r = await upload(admin, "mine", headers={"X-Box-UI": ""})
    assert r.status_code == 403
    r = await upload(box.client, "mine")
    assert r.status_code in (401, 403)


async def test_leftover_uploads_are_removed_at_startup(settings, tmp_path):
    from boxd.engines import FakeEngine
    from boxd.main import create_app

    folder = settings.data_dir / "uploads"
    folder.mkdir(parents=True)
    (folder / "old.gguf").write_bytes(b"GGUF")
    app = create_app(settings, engine=FakeEngine())
    async with app.router.lifespan_context(app):
        assert list(folder.iterdir()) == []
