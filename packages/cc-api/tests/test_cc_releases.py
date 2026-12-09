"""Releases and rollouts (SPEC §11.4): import from GitHub, stages, pins, check-in answers,
update reports and alerts."""

import json
from datetime import UTC, datetime

import httpx
import pytest
from cc_testing import SPARK_HW

from remote_deploy_shared import signing
from remote_deploy_shared.device import (
    CheckinRequest,
    ComponentVersions,
    EnrollRequest,
    UpdateReport,
    UpdateState,
)

KEY, PUB = signing.generate()
OTHER_KEY, _ = signing.generate()
GH = "https://gh.test"


def manifest(version: str, notes: str = "") -> bytes:
    art = {"version": version, "url": f"boxd-{version}.tar.gz", "sha256": "0" * 64}
    return json.dumps(
        {
            "release": version,
            "components": {"boxd": {"linux-arm64": art}},
            "catalog": "seed-1",
            "notes": notes or f"New in {version}",
        }
    ).encode()


class FakeGitHub:
    """GitHub's releases API + asset downloads, and plain manifest URLs."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.listing: list[dict] = []

    def publish(self, tag: str, *, key: str = KEY, body: bytes | None = None, **extra) -> None:
        body = body or manifest(tag.removeprefix("v"))
        base = f"{GH}/dl/{tag}"
        self.files[f"{base}/manifest.json"] = body
        self.files[f"{base}/manifest.json.sig"] = signing.sign(body, key).encode()
        assets = [
            {"name": "manifest.json", "browser_download_url": f"{base}/manifest.json"},
            {"name": "manifest.json.sig", "browser_download_url": f"{base}/manifest.json.sig"},
        ]
        self.listing.insert(
            0,
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-09T10:00:00Z",
                "assets": assets,
                **extra,
            },
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/repos/acme/boxes/releases":
            return httpx.Response(200, json=self.listing)
        if url in self.files:
            return httpx.Response(200, content=self.files[url])
        return httpx.Response(404)


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def cc_release_transport(github):
    return httpx.MockTransport(github.handler)


@pytest.fixture
def cc_settings(cc_settings):
    return cc_settings.model_copy(
        update={"release_repo": "acme/boxes", "release_public_keys": [PUB], "github_api_url": GH}
    )


async def enrolled(cc, **overrides) -> tuple[int, str]:
    out = await cc.create_box(**overrides)
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(claim_code=out["claim_code"], hardware=SPARK_HW))
    return out["box"]["id"], resp.device_token


async def checkin(cc, token: str, release: str = "0.1.0", update: UpdateReport | None = None):
    async with cc.device(token) as dev:
        return await dev.checkin(
            CheckinRequest(versions=ComponentVersions(release=release), update=update)
        )


async def stage(cc, version: str, stage: str, **extra) -> dict:
    r = await cc.client.put(f"/api/releases/{version}", json={"stage": stage, **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def test_import_from_github_keeps_only_signed_releases(cc, github):
    github.publish("v0.2.0")
    github.publish("v0.3.0", key=OTHER_KEY)  # not signed with a trusted key
    github.publish("v0.4.0", body=manifest("0.5.0"))  # tag and manifest disagree
    github.publish("nightly")
    github.listing.insert(0, {"tag_name": "v0.6.0", "assets": []})
    github.listing.insert(0, {"tag_name": "v0.7.0", "draft": True, "assets": []})
    r = await cc.client.post("/api/releases/check")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["imported"] == ["0.2.0"]
    reasons = {s["tag"]: s["reason"] for s in out["skipped"]}
    assert "doesn't match any trusted release key" in reasons["v0.3.0"]
    assert reasons["v0.4.0"] == "Tag 0.4.0 holds release 0.5.0"
    assert "isn't a release version" in reasons["nightly"]
    assert "no manifest.json" in reasons["v0.6.0"]
    assert "v0.7.0" not in reasons  # drafts are ignored

    listing = (await cc.client.get("/api/releases")).json()
    [rel] = listing["releases"]
    assert rel["version"] == "0.2.0" and rel["stage"] == "none" and rel["notes"] == "New in 0.2.0"
    assert rel["key_id"] == signing.key_id(PUB) and rel["components"] == {"boxd": ["0.2.0"]}
    assert listing["channels"] == {"lab": None, "beta": None, "stable": None}
    # nothing new the second time
    assert (await cc.client.post("/api/releases/check")).json()["imported"] == []


async def test_import_by_url(cc, github):
    github.publish("v0.2.0")
    url = f"{GH}/dl/v0.2.0/manifest.json"
    r = await cc.client.post("/api/releases/import", json={"manifest_url": url})
    assert r.status_code == 201 and r.json()["source"] == "url"
    r = await cc.client.post("/api/releases/import", json={"manifest_url": "file:///etc/passwd"})
    assert r.status_code == 400 and "Not an http(s) URL" in r.json()["detail"]
    r = await cc.client.post("/api/releases/import", json={"manifest_url": f"{GH}/nope.json"})
    assert r.status_code == 400 and "HTTP 404" in r.json()["detail"]


async def test_rollout_stages_channels_and_pins(cc, github):
    github.publish("v0.2.0")
    await cc.client.post("/api/releases/check")
    stable_id, stable = await enrolled(cc)
    lab_id, lab = await enrolled(
        cc,
        name="lab-spark",
        new_client_name="Operator lab",
        updates={
            "channel": "lab",
            "window": {"start": "01:00", "end": "03:00", "timezone": "Europe/Berlin"},
        },
    )

    # not rolled out yet: nobody moves
    assert (await checkin(cc, stable)).desired_release is None
    assert (await checkin(cc, lab)).desired_release is None
    await stage(cc, "0.2.0", "lab")
    assert (await checkin(cc, stable)).desired_release is None
    ans = await checkin(cc, lab)
    assert ans.desired_release == "0.2.0"
    assert ans.manifest_url == f"{GH}/dl/v0.2.0/manifest.json"
    assert ans.signature_url == f"{GH}/dl/v0.2.0/manifest.json.sig"
    assert ans.window.timezone == "Europe/Berlin" and not ans.update_now
    await stage(cc, "0.2.0", "stable")
    assert (await checkin(cc, stable)).desired_release == "0.2.0"
    # a box already on it (or newer: no downgrades) gets nothing
    assert (await checkin(cc, stable, release="0.2.0")).desired_release is None
    assert (await checkin(cc, stable, release="0.9.0")).desired_release is None

    # a newer release in lab only; the stable box pinned to it gets it anyway
    github.publish("v0.3.0")
    await cc.client.post("/api/releases/check")
    await stage(cc, "0.3.0", "lab")
    assert (await checkin(cc, lab)).desired_release == "0.3.0"
    r = await cc.client.put(f"/api/boxes/{stable_id}/update", json={"pin": "0.3.0"})
    assert r.status_code == 200 and r.json()["target"] == "0.3.0"
    assert (await checkin(cc, stable)).desired_release == "0.3.0"
    r = await cc.client.put(f"/api/boxes/{stable_id}/update", json={"pin": "9.9.9"})
    assert r.status_code == 404

    # withdrawing stops it everywhere (a pin to it too)
    await stage(cc, "0.3.0", "none", withdrawn=True)
    assert (await checkin(cc, lab)).desired_release == "0.2.0"
    assert (await checkin(cc, stable)).desired_release is None
    r = await cc.client.put("/api/releases/0.3.0", json={"stage": "stable"})
    assert r.status_code == 400 and "Restore the release" in r.text
    r = await cc.client.put(f"/api/boxes/{stable_id}/update", json={"pin": "0.3.0"})
    assert r.status_code == 400
    listing = (await cc.client.get("/api/releases")).json()
    assert listing["channels"] == {"lab": "0.2.0", "beta": "0.2.0", "stable": "0.2.0"}
    assert lab_id != stable_id


async def test_update_now_reports_events_and_alerts(cc, github):
    github.publish("v0.2.0")
    await cc.client.post("/api/releases/check")
    await stage(cc, "0.2.0", "stable")
    box_id, token = await enrolled(cc)
    r = await cc.client.post(f"/api/boxes/{box_id}/update-now")
    assert r.status_code == 200 and r.json()["update_now"] is True
    assert (await checkin(cc, token)).update_now is True

    # the box reports a rolled-back attempt: alert + event, still asked to update
    at = datetime(2026, 12, 9, 12, tzinfo=UTC)
    bad = UpdateReport(
        release="0.2.0",
        state=UpdateState.rolled_back,
        message="Health check failed (boxd: HTTP 500)",
        at=at,
    )
    assert (await checkin(cc, token, update=bad)).desired_release == "0.2.0"
    await checkin(cc, token, update=bad)  # same report again: one event only
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    [alert] = [a for a in box["alerts"] if a["code"] == "update_failed"]
    assert alert["message"].startswith("Update to 0.2.0 rolled back: Health check failed")
    events = (await cc.client.get(f"/api/boxes/{box_id}/events")).json()
    assert [e["kind"] for e in events].count("update_rolled_back") == 1
    listing = (await cc.client.get("/api/releases")).json()
    assert listing["releases"][0]["boxes_failing"] == 1

    # then it succeeds: alert gone, update_now cleared once the box is on its target
    good = UpdateReport(
        release="0.2.0", state=UpdateState.ok, message="boxd 0.1.0 → 0.2.0", at=at.replace(hour=13)
    )
    ans = await checkin(cc, token, release="0.2.0", update=good)
    assert ans.desired_release is None and not ans.update_now
    info = (await cc.client.get(f"/api/boxes/{box_id}/update")).json()
    assert info == info | {
        "current": "0.2.0",
        "target": "0.2.0",
        "update_now": False,
        "failed": False,
        "channel": "stable",
    }
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert not [a for a in box["alerts"] if a["code"] == "update_failed"]
    listing = (await cc.client.get("/api/releases")).json()
    assert listing["releases"][0]["boxes_on"] == 1
    r = await cc.client.post(f"/api/boxes/{box_id}/update-now")
    assert r.status_code == 400 and "already on its target" in r.text


async def test_a_failure_stops_counting_once_the_release_is_no_longer_wanted(cc, github):
    """Withdrawn, pinned elsewhere or superseded by a newer release: no Fleet alert for an
    update the box will never be asked to make again."""
    for tag in ("v0.2.0", "v0.3.0"):
        github.publish(tag)
    await cc.client.post("/api/releases/check")
    await stage(cc, "0.2.0", "stable")
    box_id, token = await enrolled(cc)

    async def fail(release: str, hour: int) -> None:
        at = datetime(2026, 12, 9, hour, tzinfo=UTC)
        report = UpdateReport(release=release, state=UpdateState.failed, message="x", at=at)
        await checkin(cc, token, update=report)

    async def alerting() -> bool:
        box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
        return any(a["code"] == "update_failed" for a in box["alerts"])

    await fail("0.2.0", 1)
    assert await alerting()
    r = await cc.client.put("/api/releases/0.2.0", json={"withdrawn": True})
    assert r.status_code == 200  # takes effect at once, not at the next check-in
    assert not await alerting()
    assert (await cc.client.get(f"/api/boxes/{box_id}/update")).json()["failed"] is False
    listing = (await cc.client.get("/api/releases")).json()
    assert all(r["boxes_failing"] == 0 for r in listing["releases"])

    await stage(cc, "0.3.0", "stable")
    await fail("0.3.0", 2)
    assert await alerting()
    r = await cc.client.put(f"/api/boxes/{box_id}/update", json={"pin": "0.2.0"})
    assert r.status_code == 400  # withdrawn
    await cc.client.put("/api/releases/0.2.0", json={"withdrawn": False})  # stage "none"
    r = await cc.client.put(f"/api/boxes/{box_id}/update", json={"pin": "0.2.0"})
    assert r.json()["failed"] is False and not await alerting()

    # a newer release replaces the failed one: noticed at the check-in
    await cc.client.put(f"/api/boxes/{box_id}/update", json={"pin": None})
    await fail("0.3.0", 3)
    assert await alerting()
    github.publish("v0.3.1")
    await cc.client.post("/api/releases/check")
    await stage(cc, "0.3.1", "stable")
    assert not await alerting()  # the stage change re-checks too
    assert (await checkin(cc, token)).desired_release == "0.3.1"
    assert not await alerting()


async def test_without_a_repository_only_url_imports(cc, cc_settings):
    cc.app.state.settings.release_repo = ""
    r = await cc.client.post("/api/releases/check")
    assert r.status_code == 400 and "No release repository" in r.text
