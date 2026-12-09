"""The Open WebUI sync (SPEC §13.2, ARCHITECTURE §3.9) against an in-memory fake of the
Open WebUI 0.14 admin endpoints it uses."""

import itertools
import json

import httpx
import pytest

from boxd.assistants import groups
from boxd.chatgate.openwebui import POWER_USER_PERMISSIONS
from boxd.chatgate.owui_sync import SERVICE_EMAIL, desired_state, reconcile

FRONT_DESK = {"name": "Front desk", "slug": "front-desk", "welcome": "Hi!",
              "instructions": "Be the front desk.", "starters": ["Open hours?"]}  # fmt: skip


class FakeOpenWebUI:
    """Groups, members, base-model entries and access grants, like Open WebUI keeps them."""

    def __init__(self):
        self.ids = (f"id{i}" for i in itertools.count(1))
        self.users: dict[str, dict] = {}  # id -> {id, email, role}
        self.groups: dict[str, dict] = {}
        self.members: dict[str, set[str]] = {}
        self.models: dict[str, dict] = {}
        self.signins: list[dict] = []
        self.token = "service-token"
        self.calls: list[str] = []

    def add_user(self, email: str) -> str:
        uid = next(self.ids)
        self.users[uid] = {"id": uid, "email": email, "role": "user"}
        return uid

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        if path == "/api/v1/auths/signin":
            self.signins.append(dict(request.headers))
            return httpx.Response(200, json={"token": self.token})
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "Not authenticated"})
        self.calls.append(f"{method} {path}")
        parts = path.removeprefix("/api/v1/").strip("/").split("/")
        match method, parts:
            case "GET", ["users", "all"]:
                return httpx.Response(200, json={"users": list(self.users.values())})
            case "GET", ["groups"]:
                return httpx.Response(200, json=list(self.groups.values()))
            case "POST", ["groups", "create"]:
                gid = next(self.ids)
                self.groups[gid] = {"id": gid, **body}
                self.members[gid] = set()
                return httpx.Response(200, json=self.groups[gid])
            case "POST", ["groups", "id", gid, "update"]:
                g = self.groups[gid]
                config = {**((g.get("data") or {}).get("config") or {}),
                          **body["data"]["config"]}  # fmt: skip
                g.update({**body, "data": {"config": config}})
                return httpx.Response(200, json=g)
            case "POST", ["groups", "id", gid, "users"]:
                return httpx.Response(200, json=[self.users[u] for u in self.members[gid]])
            case "POST", ["groups", "id", gid, "users", "add"]:
                self.members[gid] |= set(body["user_ids"])
                return httpx.Response(200, json=self.groups[gid])
            case "POST", ["groups", "id", gid, "users", "remove"]:
                self.members[gid] -= set(body["user_ids"])
                return httpx.Response(200, json=self.groups[gid])
            case "DELETE", ["groups", "id", gid, "delete"]:
                del self.groups[gid], self.members[gid]
                return httpx.Response(200, json=True)
            case "GET", ["models", "base"]:
                base = [m for m in self.models.values() if not m.get("base_model_id")]
                return httpx.Response(200, json=base)
            case "POST", ["models", "model", "access", "update"]:
                m = self.models.setdefault(
                    body["id"], {"id": body["id"], "name": body["name"], "meta": {},
                                 "is_active": True, "base_model_id": None}
                )  # fmt: skip
                m["access_grants"] = [{"id": "g", **g} for g in body["access_grants"]]
                return httpx.Response(200, json=m)
            case "POST", ["models", "model", "update"]:
                m = self.models[body["id"]]
                m.update(name=body["name"], meta=body["meta"], is_active=body["is_active"])
                m["access_grants"] = [{"id": "g", **g} for g in body["access_grants"]]
                return httpx.Response(200, json=m)
            case "POST", ["models", "model", "delete"]:
                del self.models[body["id"]]
                return httpx.Response(200, json=True)
        return httpx.Response(404, json={"detail": f"fake has no {method} {path}"})

    # what people would see
    def group_by_name(self, name: str) -> dict:
        return next(g for g in self.groups.values() if g["name"] == name)

    def member_emails(self, name: str) -> set[str]:
        return {self.users[u]["email"] for u in self.members[self.group_by_name(name)["id"]]}

    def shared_with(self, model: str) -> set[str]:
        names = {g["id"]: g["name"] for g in self.groups.values()}
        return {names[g["principal_id"]] for g in self.models[model]["access_grants"]}


@pytest.fixture
def owui():
    return FakeOpenWebUI()


async def sync(box, owui) -> list[str]:
    async with box.db.session() as s:
        desired = await desired_state(s)
    async with httpx.AsyncClient(transport=owui.transport(), base_url="http://owui") as http:
        return await reconcile(http, desired)


async def test_sync_mirrors_the_control_panel(box, admin, owui):
    staff = await box.login_as("staff@box.test")
    ivy = await box.login_as("ivy@box.test")
    users = {u["email"]: u["id"] for u in (await admin.get("/api/ui/users")).json()}
    group = (await admin.post("/api/ui/groups", json={
        "name": "Front office", "description": "Reception", "member_ids": [users["staff@box.test"]],
    })).json()  # fmt: skip
    r = await admin.post("/api/ui/assistants", json={**FRONT_DESK, "group_ids": [group["id"]]})
    assert r.status_code == 201, r.text
    # staff and the admin have opened Chat (they have accounts there); ivy hasn't.
    owui.add_user("staff@box.test")
    owui.add_user("admin@box.test")
    workspace_model = {"id": "my-helper", "name": "Mine", "base_model_id": "assistant",
                       "meta": {}, "access_grants": []}  # fmt: skip
    owui.models["my-helper"] = workspace_model
    owui.groups["stale"] = {"id": "stale", "name": "Old team", "description": ""}
    owui.members["stale"] = set()

    changes = await sync(box, owui)
    assert changes

    # Signed in as the hidden service admin, in no group.
    h = owui.signins[0]
    assert h["x-box-user-email"] == SERVICE_EMAIL and h["x-box-user-role"] == "admin"
    assert h["x-box-user-groups"] == "Everyone"

    assert {g["name"] for g in owui.groups.values()} == {"Power users", "Front office", "Admins"}
    assert owui.member_emails("Power users") == {"admin@box.test"}
    assert owui.member_emails("Front office") == {"staff@box.test"}
    assert owui.member_emails("Admins") == {"admin@box.test"}
    power = owui.group_by_name("Power users")
    assert power["permissions"] == POWER_USER_PERMISSIONS
    assert power["permissions"]["workspace"]["models"] is True
    assert power["permissions"]["features"]["api_keys"] is False
    assert power["data"]["config"]["default_models"] == ["assistant"]
    front = owui.group_by_name("Front office")
    assert front["permissions"] == {} and front["description"] == "Reception"
    assert front["data"]["config"]["default_models"] == ["front-desk"]

    assert owui.shared_with("assistant") == {"Power users", "Admins"}
    assert owui.shared_with("front-desk") == {"Front office", "Admins"}
    meta = owui.models["front-desk"]["meta"]
    assert owui.models["front-desk"]["name"] == "Front desk"
    assert meta["description"] == "Hi!"
    assert meta["suggestion_prompts"] == [{"title": ["Open hours?", ""], "content": "Open hours?"}]
    assert "instructions" not in json.dumps(owui.models["front-desk"]), "instructions stay in boxd"
    assert owui.models["my-helper"] is workspace_model, "people's own models are left alone"

    # Nothing changed: nothing to do.
    assert await sync(box, owui) == []

    # Changes in the control panel are mirrored: membership, sharing, deletion.
    owui.add_user("ivy@box.test")
    await admin.patch(f"/api/ui/groups/{group['id']}", json={"member_ids": [users["ivy@box.test"]]})
    await admin.post("/api/ui/assistants", json={
        **FRONT_DESK, "slug": "billing", "name": "Billing", "starters": [], "group_ids": [],
    })  # fmt: skip
    await sync(box, owui)
    assert owui.member_emails("Front office") == {"ivy@box.test"}
    assert owui.shared_with("billing") == {"Admins"}

    a = (await admin.get("/api/ui/assistants")).json()
    front_desk = next(x for x in a if x["slug"] == "front-desk")
    await admin.put(f"/api/ui/assistants/{front_desk['id']}",
                    json={**FRONT_DESK, "enabled": False, "group_ids": [group["id"]]})  # fmt: skip
    await admin.delete(f"/api/ui/groups/{group['id']}")
    changes = await sync(box, owui)
    assert "front-desk" not in owui.models, "off: gone from Chat"
    assert "Front office" not in {g["name"] for g in owui.groups.values()}
    assert "delete model front-desk" in changes

    await staff.aclose()
    await ivy.aclose()


async def test_group_default_model_cleared_when_assistant_unshared(box, admin, owui):
    group = (await admin.post("/api/ui/groups", json={"name": "Billing"})).json()
    a = (await admin.post("/api/ui/assistants",
                          json={**FRONT_DESK, "group_ids": [group["id"]]})).json()  # fmt: skip
    await sync(box, owui)
    assert owui.group_by_name("Billing")["data"]["config"]["default_models"] == ["front-desk"]
    await admin.put(f"/api/ui/assistants/{a['id']}", json={**FRONT_DESK, "group_ids": []})
    assert await sync(box, owui)
    assert owui.group_by_name("Billing")["data"]["config"]["default_models"] is None


async def test_sync_is_requested_after_changes(box, admin, monkeypatch):
    calls = []
    monkeypatch.setattr(box.app.state.owui_sync, "request", lambda: calls.append(1))
    await admin.post("/api/ui/groups", json={"name": "Billing"})
    await admin.post("/api/ui/users", json={"email": "x@box.test"})
    await admin.post("/api/ui/assistants", json=FRONT_DESK)
    assert len(calls) == 3


async def test_desired_state_without_power_users_members(box):
    async with box.db.session() as s:
        d = await desired_state(s)
    assert set(d.groups) == {groups.POWER_USERS, groups.ADMINS}
    assert set(d.models) == {"assistant"}
