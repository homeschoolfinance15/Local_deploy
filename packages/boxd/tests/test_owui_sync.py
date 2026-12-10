"""The Open WebUI sync (SPEC §13.2, ARCHITECTURE §3.9) against an in-memory fake of the
Open WebUI 0.14 admin endpoints it uses."""

import itertools
import json

import httpx
import pytest

from boxd.assistants import groups
from boxd.chatgate.openwebui import POWER_USER_PERMISSIONS
from boxd.chatgate.owui_sync import (
    KNOWLEDGE_GRANTS,
    SERVICE_EMAIL,
    OpenWebUISync,
    desired_state,
    reconcile,
)
from boxd.db.kv import get_setting
from boxd.db.tables import User

FRONT_DESK = {"name": "Front desk", "slug": "front-desk", "welcome": "Hi!",
              "instructions": "Be the front desk.", "starters": ["Open hours?"]}  # fmt: skip


class FakeOpenWebUI:
    """Groups, members, base-model entries, knowledge collections and access grants, like
    Open WebUI keeps them."""

    PAGE = 2  # knowledge list page size (Open WebUI's is 30)

    def __init__(self):
        self.ids = (f"id{i}" for i in itertools.count(1))
        self.users: dict[str, dict] = {}  # id -> {id, email, role}
        self.groups: dict[str, dict] = {}
        self.members: dict[str, set[str]] = {}
        self.models: dict[str, dict] = {}
        self.knowledge: dict[str, dict] = {}
        self.protected: set[str] = set()
        self.signins: list[dict] = []
        self.token = "service-token"
        self.calls: list[str] = []

    def add_user(self, email: str) -> str:
        uid = next(self.ids)
        self.users[uid] = {"id": uid, "email": email, "role": "user"}
        return uid

    def add_collection(self, name: str, owner: str = "Pat", grants: list | None = None) -> str:
        kid = f"kb-{next(self.ids)}"
        self.knowledge[kid] = {
            "id": kid, "user_id": "owner", "name": name, "description": f"About {name}",
            "user": {"id": "owner", "name": owner, "email": "pat@box.test"}, "file_count": 3,
            "access_grants": [{"id": "x", "resource_type": "knowledge", "resource_id": kid,
                               "created_at": 0, **g} for g in grants or []],
        }  # fmt: skip
        return kid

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
            case "POST", ["users", uid, "update"]:
                if uid in self.protected:  # Open WebUI's first account
                    return httpx.Response(403, json={"detail": "Action prohibited"})
                self.users[uid].update(body)
                return httpx.Response(200, json=self.users[uid])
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
                m.update(name=body["name"], meta=body["meta"], params=body["params"],
                         is_active=body["is_active"])  # fmt: skip
                m["access_grants"] = [{"id": "g", **g} for g in body["access_grants"]]
                return httpx.Response(200, json=m)
            case "GET", ["knowledge"]:
                page = int(request.url.params.get("page", 1))
                items = list(self.knowledge.values())
                chunk = items[(page - 1) * self.PAGE : page * self.PAGE]
                return httpx.Response(200, json={"items": chunk, "total": len(items)})
            case "POST", ["knowledge", kid, "access", "update"]:
                k = self.knowledge[kid]
                stored = {"id": "y", "resource_type": "knowledge", "resource_id": kid}
                k["access_grants"] = [{**stored, "created_at": 1, **g}
                                      for g in body["access_grants"]]  # fmt: skip
                return httpx.Response(200, json={**k, "files": []})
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

    def collection_grants(self, kid: str) -> set[tuple[str, str, str]]:
        """(type, group name or principal id, permission) of a collection's sharing."""
        names = {g["id"]: g["name"] for g in self.groups.values()}
        return {(g["principal_type"], names.get(g["principal_id"], g["principal_id"]),
                 g["permission"]) for g in self.knowledge[kid]["access_grants"]}  # fmt: skip


@pytest.fixture
def owui():
    return FakeOpenWebUI()


async def sync(box, owui) -> list[str]:
    """One sync run, as the background loop does it (with the remembered sharing)."""
    return await OpenWebUISync(box.app.state.settings, box.db, owui.transport()).run_once()


async def test_reconcile_alone(box, owui):
    async with box.db.session() as s:
        desired = await desired_state(s)
    async with httpx.AsyncClient(transport=owui.transport(), base_url="http://owui") as http:
        assert await reconcile(http, desired)
    assert set(owui.models) == {"assistant"}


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


# ── assistants with documents ─────────────────────────────────────────────────
def grant(principal_id: str, permission: str = "read", kind: str = "group") -> dict:
    return {"principal_type": kind, "principal_id": principal_id, "permission": permission}


async def granted(box) -> dict:
    async with box.db.session() as s:
        return await get_setting(s, KNOWLEDGE_GRANTS)


async def test_assistant_documents_are_attached_and_shared(box, admin, owui):
    group = (await admin.post("/api/ui/groups", json={"name": "Front office"})).json()
    await sync(box, owui)  # the groups exist in Chat now
    front_office = owui.group_by_name("Front office")["id"]
    # The owner shared "Policies" with one person and let Front office edit it.
    policies = owui.add_collection(
        "Policies", grants=[grant("u-kim", kind="user"), grant(front_office, "write")]
    )
    prices = owui.add_collection("Prices")
    untouched = owui.add_collection("Someone's notes")
    a = (await admin.post("/api/ui/assistants", json={
        **FRONT_DESK, "group_ids": [group["id"]], "collections": [prices, policies],
    })).json()  # fmt: skip
    assert a["collections"] == sorted([prices, policies])

    changes = await sync(box, owui)
    assert "share documents Policies" in changes and "share documents Prices" in changes
    model = owui.models["front-desk"]
    assert [k["name"] for k in model["meta"]["knowledge"]] == ["Policies", "Prices"]
    assert model["meta"]["knowledge"][0] == {
        "type": "collection", "id": policies, "name": "Policies",
        "description": "About Policies",
    }  # fmt: skip
    assert model["params"] == {"function_calling": "legacy"}, "search on every question"
    assert owui.collection_grants(policies) == {
        ("user", "u-kim", "read"), ("group", "Front office", "write"),
        ("group", "Front office", "read"), ("group", "Admins", "read"),
    }  # fmt: skip
    assert owui.collection_grants(prices) == {
        ("group", "Front office", "read"), ("group", "Admins", "read"),
    }  # fmt: skip
    assert owui.collection_grants(untouched) == set()
    assert set((await granted(box))[policies]) == {front_office, owui.group_by_name("Admins")["id"]}
    assert owui.models["assistant"]["params"] == {}, "plain models keep the default mode"

    assert await sync(box, owui) == [], "nothing changed: nothing to do"

    # Untick Policies: boxd takes back only its own sharing.
    await admin.put(f"/api/ui/assistants/{a['id']}", json={
        **FRONT_DESK, "group_ids": [group["id"]], "collections": [prices],
    })  # fmt: skip
    await sync(box, owui)
    assert [k["id"] for k in owui.models["front-desk"]["meta"]["knowledge"]] == [prices]
    assert owui.collection_grants(policies) == {
        ("user", "u-kim", "read"), ("group", "Front office", "write"),
    }  # fmt: skip
    assert policies not in await granted(box)

    # Turned off: no documents shared for it any more.
    await admin.put(f"/api/ui/assistants/{a['id']}", json={
        **FRONT_DESK, "group_ids": [group["id"]], "collections": [prices], "enabled": False,
    })  # fmt: skip
    await sync(box, owui)
    assert owui.collection_grants(prices) == set()
    assert await granted(box) == {}


async def test_owner_sharing_is_kept_when_documents_are_removed(box, admin, owui):
    group = (await admin.post("/api/ui/groups", json={"name": "Billing"})).json()
    await sync(box, owui)
    billing = owui.group_by_name("Billing")["id"]
    kid = owui.add_collection("Rates", grants=[grant(billing)])  # the owner shared it already
    a = (await admin.post("/api/ui/assistants", json={
        **FRONT_DESK, "group_ids": [group["id"]], "collections": [kid],
    })).json()  # fmt: skip
    await sync(box, owui)
    assert owui.collection_grants(kid) == {
        ("group", "Billing", "read"),
        ("group", "Admins", "read"),
    }
    assert await granted(box) == {kid: [owui.group_by_name("Admins")["id"]]}, "only what boxd added"
    await admin.delete(f"/api/ui/assistants/{a['id']}")
    await sync(box, owui)
    assert owui.collection_grants(kid) == {("group", "Billing", "read")}, "the owner's stays"


async def test_renamed_and_deleted_collections(box, admin, owui):
    kids = [owui.add_collection(n) for n in ("A", "B", "C")]  # more than one page
    await admin.post("/api/ui/assistants", json={**FRONT_DESK, "collections": kids})
    await sync(box, owui)
    assert [k["name"] for k in owui.models["front-desk"]["meta"]["knowledge"]] == ["A", "B", "C"]

    owui.knowledge[kids[0]]["name"] = "Z"  # renamed in Chat
    del owui.knowledge[kids[1]]  # deleted in Chat
    assert "update model front-desk" in await sync(box, owui)
    assert [k["name"] for k in owui.models["front-desk"]["meta"]["knowledge"]] == ["C", "Z"]
    assert set(await granted(box)) == {kids[0], kids[2]}

    for kid in (kids[0], kids[2]):
        del owui.knowledge[kid]
    await sync(box, owui)
    model = owui.models["front-desk"]
    assert model["meta"]["knowledge"] is None and model["params"] == {}
    assert await granted(box) == {}
    stored = (await admin.get("/api/ui/assistants")).json()[0]["collections"]
    assert stored == sorted(kids), "the control panel shows them as deleted until unticked"


async def test_sharing_is_remembered_when_the_sync_fails(box, admin, owui):
    kid = owui.add_collection("Rates")
    await admin.post("/api/ui/assistants", json={**FRONT_DESK, "collections": [kid]})
    real = owui.handle

    def fail_on_models(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/models/model/update":
            return httpx.Response(500, json={"detail": "boom"})
        return real(request)

    owui.handle = fail_on_models
    with pytest.raises(Exception, match="500"):
        await sync(box, owui)
    assert set(await granted(box)) == {kid}, "shared before the failure: remembered"


async def test_collections_for_the_documents_picker(box, admin, owui, monkeypatch):
    # Chat not running (the test box has no Open WebUI): a plain message.
    r = await admin.get("/api/ui/assistants/collections")
    assert r.status_code == 200
    assert r.json()["collections"] == [] and "isn't running" in r.json()["error"]

    for name in ("prices", "Policies", "Old"):
        owui.add_collection(name)
    fake = OpenWebUISync(box.app.state.settings, box.db, owui.transport())
    monkeypatch.setattr(box.app.state, "owui_sync", fake)
    r = await admin.get("/api/ui/assistants/collections")
    body = r.json()
    assert body["error"] is None
    assert [c["name"] for c in body["collections"]] == ["Old", "Policies", "prices"]
    assert body["collections"][0] == {
        "id": body["collections"][0]["id"], "name": "Old", "description": "About Old",
        "owner": "Pat", "files": 3,
    }  # fmt: skip
    assert owui.signins[-1]["x-box-user-email"] == SERVICE_EMAIL

    staff = await box.login_as("staff@box.test")
    assert (await staff.get("/api/ui/assistants/collections")).status_code == 403
    await staff.aclose()


async def test_control_panel_admins_are_chat_admins(box, admin, owui, caplog):
    staff = await box.login_as("staff@box.test")
    boss = owui.add_user("admin@box.test")
    clerk = owui.add_user("staff@box.test")
    owui.users[clerk]["role"] = "admin"  # made admin inside Chat: undone
    owui.add_user(SERVICE_EMAIL)
    owui.users[next(u for u, x in owui.users.items() if x["email"] == SERVICE_EMAIL)]["role"] = (
        "admin"
    )

    changes = await sync(box, owui)
    assert changes.count("make a person admin") == 1 and "make a person user" in changes
    roles = {x["email"]: x["role"] for x in owui.users.values()}
    assert roles == {"admin@box.test": "admin", "staff@box.test": "user", SERVICE_EMAIL: "admin"}

    # Demoted in the control panel: demoted in Chat. A refused change doesn't stop the run.
    users = {u["email"]: u["id"] for u in (await admin.get("/api/ui/users")).json()}
    kid = owui.add_collection("Rates")
    await admin.post("/api/ui/assistants", json={**FRONT_DESK, "collections": [kid]})
    owui.protected.add(boss)
    async with box.db.session() as s:
        (await s.get(User, users["admin@box.test"])).role = "user"
        await s.commit()
    changes = await sync(box, owui)
    assert "make a person user" not in changes and "update model front-desk" in changes
    assert "Can't set a Chat role" in caplog.text
    await staff.aclose()
