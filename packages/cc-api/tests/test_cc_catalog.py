"""Catalog page and ``GET /device/catalog`` (SPEC §8.4, §14.1)."""

from cc_testing import SPARK_HW

from remote_deploy_shared.catalog import normalize_ref, seed_catalog
from remote_deploy_shared.device import ComponentVersions, EnrollRequest

SEED = seed_catalog()


def _entry(ref="acme-llm:8b", category="chat", **over) -> dict:
    return {
        "ref": ref,
        "name": "Acme LLM 8B",
        "category": category,
        "summary": "A test model.",
        "size_bytes": "5GB",
        "min_memory_bytes": "7GB",
    } | over


async def _catalog(cc) -> dict:
    r = await cc.client.get("/api/catalog")
    assert r.status_code == 200, r.text
    return r.json()


async def test_starts_as_the_seed(cc):
    cat = await _catalog(cc)
    assert cat["version"] == SEED.version
    assert [e["entry"]["ref"] for e in cat["entries"]] == [e.ref for e in SEED.entries]
    assert all(e["published"] for e in cat["entries"])
    assert cat["defaults"]["chat"][0].endswith(":" + SEED.defaults["chat"][0].split(":")[-1])
    assert cat["boxes"] == {"total": 0, "current": 0}
    opts = (await cc.client.get("/api/wizard/options")).json()
    assert opts["catalog_version"] == SEED.version


async def test_drafts_dont_change_the_version(cc):
    r = await cc.client.post("/api/catalog", json={"entry": _entry()})
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["published"] is False and row["entry"]["ref"] == "acme-llm:8b"
    assert (await _catalog(cc))["version"] == SEED.version
    plan = (await cc.client.post("/api/wizard/plan", json={"machine_type": "dgx_spark"})).json()
    assert "acme-llm:8b" not in [e["ref"] for e in plan["entries"]]

    # Publishing bumps the version and shows it in the wizard.
    body = {"entry": _entry(), "published": True}
    assert (await cc.client.put(f"/api/catalog/{row['id']}", json=body)).status_code == 200
    assert (await _catalog(cc))["version"] == "cc-1"
    plan = (await cc.client.post("/api/wizard/plan", json={"machine_type": "dgx_spark"})).json()
    assert "acme-llm:8b" in [e["ref"] for e in plan["entries"]]
    info = (await cc.client.get("/api/settings")).json()
    assert info["catalog_version"] == "cc-1"

    # Unpublishing bumps it again; deleting a draft doesn't.
    body["published"] = False
    await cc.client.put(f"/api/catalog/{row['id']}", json=body)
    assert (await _catalog(cc))["version"] == "cc-2"
    assert (await cc.client.delete(f"/api/catalog/{row['id']}")).status_code == 200
    assert (await _catalog(cc))["version"] == "cc-2"
    assert (await cc.client.delete(f"/api/catalog/{row['id']}")).status_code == 404


async def test_rejects_bad_entries(cc):
    r = await cc.client.post("/api/catalog", json={"entry": _entry(ref="http://x/y")})
    assert r.status_code == 422
    first = SEED.entries[0].ref
    r = await cc.client.post("/api/catalog", json={"entry": _entry(ref=first)})
    assert r.status_code == 400 and "already" in r.json()["detail"]
    # Bare names compare with their :latest tag.
    await cc.client.post("/api/catalog", json={"entry": _entry(ref="acme")})
    r = await cc.client.post("/api/catalog", json={"entry": _entry(ref="acme:latest")})
    assert r.status_code == 400


async def test_defaults(cc):
    cat = await _catalog(cc)
    rows = {normalize_ref(e["entry"]["ref"]): e for e in cat["entries"]}
    default = cat["defaults"]["chat"][0]
    row = rows[default]
    # A default can't be unpublished, deleted or recategorized…
    body = {"entry": row["entry"], "published": False}
    r = await cc.client.put(f"/api/catalog/{row['id']}", json=body)
    assert r.status_code == 400 and "default" in r.json()["detail"]
    assert (await cc.client.delete(f"/api/catalog/{row['id']}")).status_code == 400
    body = {"entry": row["entry"] | {"category": "embed"}, "published": True}
    assert (await cc.client.put(f"/api/catalog/{row['id']}", json=body)).status_code == 400
    # …but its details can change.
    body = {"entry": row["entry"] | {"summary": "Better words."}, "published": True}
    assert (await cc.client.put(f"/api/catalog/{row['id']}", json=body)).status_code == 200

    embed = cat["defaults"]["embed"]
    r = await cc.client.put("/api/catalog/defaults", json={"defaults": {"chat": embed}})
    assert r.status_code == 400 and "isn't a published chat model" in r.json()["detail"]
    await cc.client.post("/api/catalog", json={"entry": _entry()})
    r = await cc.client.put("/api/catalog/defaults", json={"defaults": {"chat": ["acme-llm:8b"]}})
    assert r.status_code == 400, "drafts can't be defaults"

    others = [ref for ref, e in rows.items() if e["entry"]["category"] == "chat"]
    others = [ref for ref in others if ref != default][:2]
    r = await cc.client.put("/api/catalog/defaults", json={"defaults": {"chat": others * 2}})
    assert r.status_code == 200
    cat = await _catalog(cc)
    assert cat["defaults"] == {"chat": others, "embed": embed}, "deduped; embed kept"
    opts = (await cc.client.get("/api/wizard/options")).json()
    assert opts["catalog_defaults"] == cat["defaults"]
    assert (await cc.client.delete(f"/api/catalog/{row['id']}")).status_code == 200


async def test_operators_only(cc):
    async with cc.browser() as anon:
        assert (await anon.get("/api/catalog")).status_code == 401
        assert (await anon.post("/api/catalog", json={"entry": _entry()})).status_code in (
            401,
            403,
        )


async def test_device_catalog(cc):
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(
            EnrollRequest(
                claim_code=out["claim_code"],
                hardware=SPARK_HW,
                hostname="spark",
                versions=ComponentVersions(boxd="0.1.0"),
            )
        )
    await cc.client.post("/api/catalog", json={"entry": _entry(), "published": True})
    async with cc.device(resp.device_token) as dev:
        cfg, _ = await dev.get_config(None)
        assert cfg.catalog_version == "cc-1"
        catalog = await dev.catalog()
    assert catalog.version == "cc-1" and catalog.entry("acme-llm:8b")
    assert {c: [normalize_ref(r) for r in refs] for c, refs in SEED.defaults.items()} == {
        c: refs for c, refs in catalog.defaults.items()
    }
    box = (await cc.client.get(f"/api/boxes/{out['box']['id']}")).json()
    assert box["versions"]["catalog"] == "cc-1"

    async with cc.browser() as anon:
        r = await anon.get("/device/catalog", headers={"Authorization": "Bearer nope"})
        assert r.status_code in (401, 426)
