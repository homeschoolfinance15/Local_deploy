import re
from datetime import timedelta

import httpx
import pytest
from cc_testing import MAC_HW, SPARK_HW, wizard_body

from cc_api.db import utcnow
from cc_api.db.tables import Box, ClaimCode
from cc_api.provisioning import CODE_ALPHABET
from cc_api.settings import Settings
from cc_api.tailscale import NotConfigured, RemoteAccessError, TailscaleAPI
from remote_deploy_shared.client import DeviceAPIError, DeviceRevoked
from remote_deploy_shared.device import (
    CheckinRequest,
    ComponentVersions,
    EnrollRequest,
    InstallProgress,
)


def enroll_req(code: str, hw=SPARK_HW) -> EnrollRequest:
    return EnrollRequest(
        claim_code=code,
        hardware=hw,
        hostname="spark-bench",
        versions=ComponentVersions(boxd="0.1.0"),
    )


async def test_wizard_plan_filters_by_fit(cc):
    r = await cc.client.post(
        "/api/wizard/plan", json={"machine_type": "mac", "planned": {"memory_gb": 16}}
    )
    plan = r.json()
    fits = {e["ref"]: e["fit"] for e in plan["entries"]}
    assert fits["llama3.3:70b"] == "wont_fit" and fits["qwen2.5:7b"] == "fits"
    assert plan["suggested"]["embed"] == "nomic-embed-text"
    r = await cc.client.post(
        "/api/wizard/plan",
        json={"machine_type": "dgx_spark", "models": {"preload": ["qwen2.5:7b"]}},
    )
    check = r.json()["check"]
    assert any("default chat" in e for e in check["errors"])
    opts = (await cc.client.get("/api/wizard/options")).json()
    assert {m["id"] for m in opts["machine_types"]} == {"custom_pc", "dgx_spark", "mac"}


async def test_create_box(cc):
    out = await cc.create_box()
    code = out["claim_code"]
    assert re.fullmatch(r"ACME-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}", code)
    box = out["box"]
    assert box["status"] == "pending" and box["connection"] == "never"
    assert box["client"]["name"] == "Acme Dental"
    assert (
        box["claim_code"]["install_command"]
        == f"curl -fsSL https://get.example.test | sudo sh -s -- {code}"
    )
    assert box["config"]["spec"]["admin_email"] == "owner@acme.test"
    assert "hunter22" not in str(box)  # secrets never in the box detail
    card = (await cc.client.get(f"/api/boxes/{box['id']}/card")).json()
    assert card["url"] == "http://acme-dental.local" and card["admin_temp_password"]
    assert "<svg" in card["qr_svg"]
    events = (await cc.client.get(f"/api/boxes/{box['id']}/events")).json()
    assert events[0]["kind"] == "created" and events[0]["operator"] == "op@cc.test"


@pytest.mark.parametrize(
    ("overrides", "status", "fragment"),
    [
        ({"name": "Bad Name"}, 400, "lowercase"),
        ({"machine_type": "mac", "planned": {"memory_gb": 16}}, 400, "memory"),
        ({"models": {"preload": ["qwen2.5:7b"], "defaults": {"chat": "qwen2.5:7b"}}}, 400,
         "default embed"),
        ({"new_client_name": None}, 400, "client"),
        ({"admin_email": "nope"}, 422, ""),
    ],
)  # fmt: skip
async def test_create_box_validation(cc, overrides, status, fragment):
    r = await cc.client.post("/api/boxes", json=wizard_body(**overrides))
    assert r.status_code == status, r.text
    assert fragment in str(r.json()["detail"])


async def test_box_names_are_unique(cc):
    await cc.create_box()
    r = await cc.client.post("/api/boxes", json=wizard_body(new_client_name="Other Co"))
    assert r.status_code == 409


async def test_enroll_flow_to_ready(cc):
    out = await cc.create_box()
    box_id, code = out["box"]["id"], out["claim_code"]
    async with cc.device() as dev:
        resp = await dev.enroll(enroll_req(code.lower()))  # codes are case-insensitive
    assert resp.device_token.startswith("dt_")
    cfg = resp.config
    assert cfg.box_name == "acme-dental" and cfg.client_name == "Acme Dental"
    assert cfg.admin_temp_password and cfg.wifi.password == "hunter22"
    assert cfg.models.defaults["chat"] == "qwen2.5:32b"
    assert cfg.flags == {"training_data": False}
    assert resp.tailscale is None and "Tailscale" in resp.tailscale_error

    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["status"] == "installing" and box["claim_code"] is None
    assert box["hardware"]["platform"] == "linux-arm64-cuda"

    async with cc.device() as dev:  # the code is burned
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(enroll_req(code))
        assert e.value.status == 404

    async with cc.device(resp.device_token) as dev:
        await dev.progress(InstallProgress(step="models", status="running", message="2/3"))
        await dev.progress(InstallProgress(step="models", status="ok"))
        await dev.progress(InstallProgress(step="tailscale", status="skipped"))
        await dev.progress(
            InstallProgress(step="report", status="ok", result="ready_with_warnings")
        )
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["status"] == "ready" and box["install_result"] == "ready_with_warnings"
    assert [s["step"] for s in box["install_steps"]] == ["models", "tailscale", "report"]
    assert box["config"]["has_secrets"] is False  # wiped at Ready
    card = (await cc.client.get(f"/api/boxes/{box_id}/card")).json()
    assert card["admin_temp_password"] is None
    # Reinstall: a new claim code brings a fresh temp password for a wiped machine.
    code = (await cc.client.post(f"/api/boxes/{box_id}/claim-code")).json()["code"]
    card = (await cc.client.get(f"/api/boxes/{box_id}/card")).json()
    assert card["admin_temp_password"]
    async with cc.device() as dev:
        again = await dev.enroll(enroll_req(code))
    assert (
        again.config is not None and again.config.admin_temp_password == card["admin_temp_password"]
    )


async def test_enroll_hardware_mismatch_keeps_code(cc):
    out = await cc.create_box()
    async with cc.device() as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(enroll_req(out["claim_code"], hw=MAC_HW))
        assert e.value.status == 409 and e.value.code == "hardware_mismatch"
        resp = await dev.enroll(enroll_req(out["claim_code"]))  # still valid
    assert resp.config is not None


async def test_expired_code_and_rate_limit(cc):
    out = await cc.create_box()
    async with cc.db.session() as s:
        claim = await s.get(ClaimCode, out["claim_code"])
        claim.expires_at = utcnow() - timedelta(seconds=1)
        await s.commit()
    async with cc.device() as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(enroll_req(out["claim_code"]))
        assert e.value.code == "invalid_claim_code"
        for _ in range(9):
            with pytest.raises(DeviceAPIError):
                await dev.enroll(enroll_req("ACME-2222-2222"))
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(enroll_req("ACME-2222-2222"))
        assert e.value.status == 429


async def test_revoke_and_reenroll(cc):
    out = await cc.create_box()
    box_id = out["box"]["id"]
    async with cc.device() as dev:
        first = await dev.enroll(enroll_req(out["claim_code"]))
    r = await cc.client.post(f"/api/boxes/{box_id}/revoke")
    assert r.json()["status"] == "revoked"
    async with cc.device(first.device_token) as dev:
        with pytest.raises(DeviceRevoked):
            await dev.get_config()
    r = await cc.client.delete(f"/api/boxes/{box_id}")
    assert r.status_code == 200  # revoked boxes can be deleted…
    out = await cc.create_box(new_client_name="Acme Two")
    box_id = out["box"]["id"]
    async with cc.device() as dev:
        await dev.enroll(enroll_req(out["claim_code"]))
    assert (await cc.client.delete(f"/api/boxes/{box_id}")).status_code == 400  # …enrolled not
    await cc.client.post(f"/api/boxes/{box_id}/revoke")
    r = await cc.client.post(f"/api/boxes/{box_id}/claim-code")
    new_code = r.json()["code"]
    async with cc.device() as dev:
        again = await dev.enroll(enroll_req(new_code))
    async with cc.device(again.device_token) as dev:
        config, _ = await dev.get_config()
    assert config.box_name == "acme-dental"
    box = (await cc.client.get(f"/api/boxes/{box_id}")).json()
    assert box["status"] == "installing"


async def test_new_claim_code_replaces_old(cc):
    out = await cc.create_box()
    r = await cc.client.post(f"/api/boxes/{out['box']['id']}/claim-code")
    async with cc.device() as dev:
        with pytest.raises(DeviceAPIError):
            await dev.enroll(enroll_req(out["claim_code"]))
        await dev.enroll(enroll_req(r.json()["code"]))


async def test_unassigned_usb_flow(cc):
    async with cc.device() as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.enroll(EnrollRequest(enrollment_key="uek_nope", hardware=SPARK_HW))
        assert e.value.status == 401
    key = (await cc.client.post("/api/settings/usb-key")).json()["key"]
    settings = (await cc.client.get("/api/settings")).json()
    assert settings["usb_enrollment_key"]["created_at"]
    async with cc.device() as dev:
        resp = await dev.enroll(
            EnrollRequest(enrollment_key=key, hardware=SPARK_HW, hostname="ubuntu")
        )
    assert resp.config is None and resp.tailscale_error
    assert resp.assign_code and len(resp.assign_code) == 6
    assert set(resp.assign_code) <= set(CODE_ALPHABET)
    boxes = (await cc.client.get("/api/boxes")).json()
    machine = next(b for b in boxes if b["status"] == "unassigned")
    assert machine["machine_type"] == "dgx_spark" and machine["name"] is None
    assert machine["assign_code_required"] is True
    detail = (await cc.client.get(f"/api/boxes/{machine['id']}")).text
    assert resp.assign_code not in detail  # the CC never shows it
    async with cc.device(resp.device_token) as dev:
        config, _ = await dev.get_config()
    assert config.assigned is False

    # Planning uses the real hardware; the machine type must match it.
    r = await cc.client.post(
        "/api/wizard/plan", json={"machine_type": "dgx_spark", "box_id": machine["id"]}
    )
    assert r.json()["real_hardware"] is True
    code = resp.assign_code
    r = await cc.client.put(
        f"/api/boxes/{machine['id']}/config",
        json=wizard_body(machine_type="mac", assign_code=code),
    )
    assert r.status_code == 400 and r.json()["detail"]["code"] == "hardware_mismatch"
    # The assign code is required and must match (spaces, dashes and case don't matter).
    for wrong in (None, "", "ZZZZZZ", code[:5]):
        r = await cc.client.put(
            f"/api/boxes/{machine['id']}/config", json=wizard_body(assign_code=wrong)
        )
        assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_assign_code", wrong
    typed = f" {code[:3].lower()}-{code[3:]} "
    r = await cc.client.put(
        f"/api/boxes/{machine['id']}/config", json=wizard_body(assign_code=typed)
    )
    assert r.status_code == 200, r.text
    assert r.json()["box"]["status"] == "installing"
    assert r.json()["box"]["assign_code_required"] is False
    async with cc.db.session() as s:
        assert (await s.get(Box, machine["id"])).assign_code is None
    async with cc.device(resp.device_token) as dev:
        config, _ = await dev.get_config()
    assert config.assigned and config.box_name == "acme-dental"


async def test_edit_config_bumps_version_and_keeps_wifi_password(cc):
    out = await cc.create_box()
    box_id = out["box"]["id"]
    client_id = out["box"]["client"]["id"]
    body = wizard_body(new_client_name=None, client_id=client_id, wifi_password=None)
    body["settings"] = {"metrics_enabled": False}
    r = await cc.client.put(f"/api/boxes/{box_id}/config", json=body)
    assert r.status_code == 200, r.text
    cfg = r.json()["box"]["config"]
    assert cfg["version"] == 2 and cfg["has_wifi_password"]
    assert cfg["spec"]["settings"]["metrics_enabled"] is False


async def test_protocol_header_required(cc):
    async with httpx.AsyncClient(transport=cc.transport(), base_url="http://cc") as raw:
        r = await raw.get("/device/config")
        assert r.status_code == 426 and r.json()["detail"]["code"] == "protocol_unsupported"
        r = await raw.get("/device/config", headers={"X-Protocol-Version": "1"})
        assert r.status_code == 401


async def test_clients_crud(cc):
    r = await cc.client.post("/api/clients", json={"name": "Beta LLC", "notes": "VIP"})
    assert r.json()["slug"] == "beta-llc"
    cid = r.json()["id"]
    assert (await cc.client.post("/api/clients", json={"name": "beta llc"})).status_code == 409
    r = await cc.client.put(
        f"/api/clients/{cid}", json={"name": "Beta LLC", "flags": {"chat": False}}
    )
    assert r.json()["flags"] == {"chat": False}
    await cc.create_box(new_client_name=None, client_id=cid, name="beta-1")
    assert (await cc.client.delete(f"/api/clients/{cid}")).status_code == 400
    clients = (await cc.client.get("/api/clients")).json()
    assert clients[0]["box_count"] == 1


async def test_tailscale_api_mints_tagged_key():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/api/v2/oauth/token":
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer at-1"
        return httpx.Response(200, json={"key": "tskey-auth-123"})

    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        tailscale_oauth_client_id="cid",
        tailscale_oauth_client_secret="sec",
        tailscale_tailnet="example.com",
    )
    ts = TailscaleAPI(settings, transport=httpx.MockTransport(handler))
    join = await ts.mint_join("acme-dental")
    await ts.mint_join("acme-2")  # token cached
    await ts.aclose()
    assert join.auth_key == "tskey-auth-123" and join.tags == ["tag:box"]
    assert [c.url.path for c in calls].count("/api/v2/oauth/token") == 1
    import json

    body = json.loads(calls[1].content)
    create = body["capabilities"]["devices"]["create"]
    assert create == {"reusable": False, "ephemeral": False, "preauthorized": True,
                      "tags": ["tag:box"]}  # fmt: skip
    assert calls[1].url.path == "/api/v2/tailnet/example.com/keys"
    with pytest.raises(RemoteAccessError):
        await NotConfigured().mint_join("x")


async def test_enroll_returns_tailscale_key_when_configured(cc):
    class FakeTS:
        name, configured = "tailscale", True

        async def mint_join(self, hostname):
            from remote_deploy_shared.device import TailscaleJoin

            return TailscaleJoin(auth_key="tskey-auth-x", hostname=hostname)

        async def aclose(self):
            pass

    cc.app.state.remote_access = FakeTS()
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(enroll_req(out["claim_code"]))
    assert resp.tailscale.auth_key == "tskey-auth-x"
    assert resp.tailscale.hostname == "acme-dental" and resp.tailscale_error is None


ED_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq7Yh0bq2l5w0s1yJx0m6m1h3Q8Hc0Z2t0x9mK1aBcD"
    " operator@laptop"
)


async def test_support_keys_reach_boxes(cc):
    r = await cc.client.put("/api/settings/support-keys", json={"keys": "not a key"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_ssh_key"
    r = await cc.client.put(
        "/api/settings/support-keys", json={"keys": f"# laptop\n{ED_KEY}\n\n{ED_KEY}\n"}
    )
    assert r.json()["support_keys"] == [ED_KEY]
    assert (await cc.client.get("/api/settings")).json()["support_keys"] == [ED_KEY]
    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(enroll_req(out["claim_code"]))
    assert resp.config.support_keys == [ED_KEY]
    async with cc.device(resp.device_token) as dev:
        ck = await dev.checkin(CheckinRequest(versions=ComponentVersions(box_manager="0.1.0")))
        assert ck.support_keys == [ED_KEY] and ck.desired_release is None
        full = await dev.box_config()
        assert full.box_name == "acme-dental" and full.admin_temp_password


async def test_box_config_waits_for_assignment(cc):
    key = (await cc.client.post("/api/settings/usb-key")).json()["key"]
    async with cc.device() as dev:
        resp = await dev.enroll(EnrollRequest(enrollment_key=key, hardware=SPARK_HW))
    async with cc.device(resp.device_token) as dev:
        with pytest.raises(DeviceAPIError) as e:
            await dev.box_config()
        assert e.value.status == 409 and e.value.code == "not_assigned"
        ra = await dev.remote_access()
        assert ra.tailscale is None and "Assign" in ra.error
    box = next(b for b in (await cc.client.get("/api/boxes")).json() if b["status"] == "unassigned")
    body = wizard_body(machine_type="dgx_spark", assign_code=resp.assign_code)
    r = await cc.client.put(f"/api/boxes/{box['id']}/config", json=body)
    assert r.status_code == 200
    async with cc.device(resp.device_token) as dev:
        full = await dev.box_config()
    assert full.box_name == "acme-dental" and full.wifi.password == "hunter22"


async def test_remote_access_retry(cc):
    from remote_deploy_shared.device import TailscaleJoin

    out = await cc.create_box()
    async with cc.device() as dev:
        resp = await dev.enroll(enroll_req(out["claim_code"]))
    assert resp.tailscale is None and "credentials" in resp.tailscale_error
    async with cc.device(resp.device_token) as dev:
        ra = await dev.remote_access()
        assert ra.tailscale is None and ra.error  # still not configured

        class FakeTS:
            name, configured = "tailscale", True

            async def mint_join(self, hostname):
                return TailscaleJoin(auth_key="tskey-auth-later", hostname=hostname)

            async def aclose(self):
                pass

        cc.app.state.remote_access = FakeTS()
        ra = await dev.remote_access()
        assert ra.tailscale.auth_key == "tskey-auth-later"
        again = await dev.remote_access()  # single-use keys: at most one per 10 minutes
        assert again.tailscale is None and "recently" in again.error
