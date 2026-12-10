"""Keep Open WebUI's roles, groups, members, permissions, default models, model sharing
and the assistants' documents equal to the control panel (SPEC §13.2, ARCHITECTURE §3.9).

boxd signs in as a hidden service admin (``box-service@box.invalid``) over Open WebUI's
private unix socket with the trusted headers and role ``admin``. People are Open WebUI
admins only if they're control-panel admins. ``desired_state()`` reads box.db;
``reconcile()`` compares it with what Open WebUI has and applies only the differences.
``OpenWebUISync`` runs it at start, after every relevant change (``request()``) and every
10 minutes, retrying with back-off.
"""

import asyncio
import copy
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import groups as box_groups
from boxd.assistants.assistants import (
    collections_by_assistant,
    groups_by_assistant,
    list_assistants,
)
from boxd.chatgate.openwebui import (
    EMAIL_HEADER,
    GROUPS_HEADER,
    NAME_HEADER,
    POWER_USER_PERMISSIONS,
    ROLE_HEADER,
)
from boxd.db import Database
from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import Alias, User
from boxd.settings import Settings
from remote_deploy_shared import Category

log = logging.getLogger("boxd.owui_sync")

SERVICE_EMAIL = "box-service@box.invalid"  # create_user refuses .invalid addresses
SERVICE_NAME = "Box service"
SOCKET_BASE_URL = "http://open-webui"
INTERVAL = 600.0
RETRY_FIRST = 5.0
RETRY_MAX = 300.0
TIMEOUT = httpx.Timeout(30.0)
# box.db setting: {collection id: [Open WebUI group ids boxd shared it with]}, so boxd takes
# back only its own sharing, never what the collection's owner set up.
KNOWLEDGE_GRANTS = "owui_knowledge_grants"
# Assistants with documents search them on every question (Open WebUI's "legacy" mode)
# instead of leaving it to the model to call a search tool, which small models often skip.
DOCUMENTS_PARAMS = {"function_calling": "legacy"}


@dataclass
class GroupSpec:
    name: str
    description: str
    members: set[str]  # emails
    permissions: dict[str, Any]
    default_models: list[str]


@dataclass
class ModelSpec:
    id: str
    name: str
    description: str
    starters: list[str]
    groups: set[str]  # group names it's shared with (read)
    knowledge: list[str] = field(default_factory=list)  # Open WebUI collection ids


@dataclass
class Desired:
    groups: dict[str, GroupSpec] = field(default_factory=dict)
    models: dict[str, ModelSpec] = field(default_factory=dict)
    # KNOWLEDGE_GRANTS as last saved; reconcile() updates it as it shares and unshares.
    granted: dict[str, list[str]] = field(default_factory=dict)


async def desired_state(session: AsyncSession) -> Desired:
    """What Open WebUI should look like, from box.db."""
    users = {u.id: u for u in await session.scalars(select(User))}
    members = await box_groups.all_memberships(session)
    assistants = [a for a in await list_assistants(session) if a.enabled]
    shared_with = await groups_by_assistant(session)
    collections = await collections_by_assistant(session)
    group_rows = await box_groups.list_groups(session)
    names = {g.id: g.name for g in group_rows}
    plain = [a.name for a in await session.scalars(select(Alias).order_by(Alias.name))
             if a.category == Category.chat]  # fmt: skip

    desired = Desired(granted=copy.deepcopy(await get_setting(session, KNOWLEDGE_GRANTS)))
    for g in group_rows:
        if g.builtin:  # Power users: the full Chat and the plain model
            permissions, defaults = POWER_USER_PERMISSIONS, plain[:1]
        else:  # nothing added; their first assistant opens by default
            permissions = {}
            defaults = [a.slug for a in assistants if g.id in shared_with.get(a.id, ())][:1]
        desired.groups[g.name] = GroupSpec(
            name=g.name,
            description=g.description,
            members={users[uid].email for uid in members.get(g.id, ()) if uid in users},
            permissions=permissions,
            default_models=defaults,
        )
    desired.groups[box_groups.ADMINS] = GroupSpec(
        name=box_groups.ADMINS,
        description="Control-panel admins: every assistant, to try what they build.",
        members={u.email for u in users.values() if u.role == "admin"},
        permissions={},
        default_models=[],
    )
    power = next((g.name for g in group_rows if g.builtin), box_groups.POWER_USERS)
    for alias in plain:
        desired.models[alias] = ModelSpec(
            id=alias, name=alias, description="", starters=[],
            groups={power, box_groups.ADMINS},
        )  # fmt: skip
    for a in assistants:
        desired.models[a.slug] = ModelSpec(
            id=a.slug,
            name=a.name,
            description=a.welcome,
            starters=list(a.starters),
            groups={names[gid] for gid in shared_with.get(a.id, ()) if gid in names}
            | {box_groups.ADMINS},
            knowledge=collections.get(a.id, []),
        )
    return desired


class OpenWebUIError(Exception):
    pass


class _Api:
    """Open WebUI's admin API as the service admin."""

    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.auth: dict[str, str] = {}
        self.changes: list[str] = []

    async def call(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
        headers = kw.pop("headers", None) or self.auth
        r = await self.http.request(method, path, json=body, headers=headers, **kw)
        if r.status_code >= 400:
            raise OpenWebUIError(f"{method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    async def sign_in(self) -> None:
        headers = {
            EMAIL_HEADER: SERVICE_EMAIL,
            NAME_HEADER: SERVICE_NAME,
            ROLE_HEADER: "admin",
            GROUPS_HEADER: box_groups.EVERYONE,  # the service admin is in no group
        }
        data = await self.call(
            "POST", "/api/v1/auths/signin", {"email": "", "password": ""}, headers=headers
        )
        self.auth = {"Authorization": f"Bearer {data['token']}"}

    async def change(self, what: str, method: str, path: str, body: Any = None) -> Any:
        self.changes.append(what)
        return await self.call(method, path, body)


def _group_body(spec: GroupSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "permissions": spec.permissions,
        "data": {"config": {"default_models": spec.default_models or None}},
    }


def _group_differs(current: dict[str, Any], spec: GroupSpec) -> bool:
    config = (current.get("data") or {}).get("config") or {}
    return (
        current.get("description", "") != spec.description
        or (current.get("permissions") or {}) != spec.permissions
        or (config.get("default_models") or []) != spec.default_models
    )


def _starter_prompts(starters: list[str]) -> list[dict[str, Any]] | None:
    return [{"title": [s, ""], "content": s} for s in starters] or None


def _knowledge(spec: ModelSpec, collections: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The model's ``meta.knowledge``: its collections that still exist in Chat."""
    found = sorted((collections[c] for c in spec.knowledge if c in collections),
                   key=lambda c: (c["name"].lower(), c["id"]))  # fmt: skip
    return [
        {"type": "collection", "id": c["id"], "name": c["name"],
         "description": c.get("description") or ""}
        for c in found
    ]  # fmt: skip


def _model_differs(
    current: dict[str, Any], spec: ModelSpec, knowledge: list[dict[str, Any]]
) -> bool:
    meta = current.get("meta") or {}
    keys = ("type", "id", "name", "description")
    have = [{k: (item.get(k) or "") for k in keys} for item in meta.get("knowledge") or []]
    params = DOCUMENTS_PARAMS if knowledge else {}
    return (
        current.get("name") != spec.name
        or (meta.get("description") or "") != spec.description
        or (meta.get("suggestion_prompts") or None) != _starter_prompts(spec.starters)
        or have != knowledge
        or (current.get("params") or {}) != params
        or current.get("is_active") is False
    )


def _grants(group_ids: list[str]) -> list[dict[str, str]]:
    return [
        {"principal_type": "group", "principal_id": gid, "permission": "read"}
        for gid in sorted(group_ids)
    ]


def _grant_set(grants: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {(g["principal_type"], g["principal_id"], g["permission"]) for g in grants or []}


async def _set_roles(api: "_Api", users: list[dict[str, Any]], admins: set[str]) -> None:
    """Control-panel admins are Open WebUI admins, everyone else a user (SPEC §13.1). The
    gate's role header does this at each sign-in; this reaches sessions already open."""
    for u in users:
        email = u["email"].lower()
        want = "admin" if email in admins else "user"
        if email == SERVICE_EMAIL or u.get("role") == want:
            continue
        try:
            await api.call("POST", f"/api/v1/users/{u['id']}/update", {"role": want})
        except OpenWebUIError as e:  # e.g. Open WebUI's protected first account
            log.warning("Can't set a Chat role (applies at their next sign-in): %s", e)
        else:
            api.changes.append(f"make a person {want}")


async def _list_collections(api: "_Api") -> list[dict[str, Any]]:
    """Every knowledge collection in Chat (the service admin sees them all), all pages."""
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        data = await api.call("GET", "/api/v1/knowledge/", params={"page": page})
        items = data.get("items") or []
        out += items
        if not items or len(out) >= data.get("total", 0):
            return out
        page += 1


async def _share_collections(
    api: "_Api", desired: Desired, collections: dict[str, dict], group_ids: dict[str, str]
) -> None:
    """Each assistant's collections readable by its groups: Open WebUI only searches a
    collection for people who may read it. boxd takes back only sharing it added itself
    (``desired.granted``) and never touches the owner's own."""
    want: dict[str, set[str]] = {}
    for spec in desired.models.values():
        for cid in spec.knowledge:
            want.setdefault(cid, set()).update(group_ids[n] for n in spec.groups if n in group_ids)
    granted = desired.granted
    for cid in set(granted) - set(collections):  # deleted in Chat
        del granted[cid]
    for cid, c in collections.items():
        ours, wanted = set(granted.get(cid, ())), want.get(cid, set())
        current = [_grant_body(g) for g in c.get("access_grants") or []]
        have = {g["principal_id"] for g in current
                if g["principal_type"] == "group" and g["permission"] == "read"}  # fmt: skip
        add, remove = wanted - have, (ours - wanted) & have
        if add or remove:
            granted[cid] = sorted(ours | add)  # remembered before Open WebUI has them
            kept = [g for g in current if not (g["principal_type"] == "group"
                    and g["permission"] == "read" and g["principal_id"] in remove)]  # fmt: skip
            await api.change(f"share documents {c['name']}", "POST",
                             f"/api/v1/knowledge/{cid}/access/update",
                             {"access_grants": kept + _grants(sorted(add))})  # fmt: skip
        if mine := (ours & wanted) | add:
            granted[cid] = sorted(mine)
        else:
            granted.pop(cid, None)


def _grant_body(grant: dict[str, Any]) -> dict[str, str]:
    return {k: grant[k] for k in ("principal_type", "principal_id", "permission")}


async def reconcile(http: httpx.AsyncClient, desired: Desired) -> list[str]:
    """Bring Open WebUI in line with ``desired``. Returns what was changed."""
    api = _Api(http)
    await api.sign_in()

    users = (await api.call("GET", "/api/v1/users/all"))["users"]
    user_ids = {u["email"].lower(): u["id"] for u in users}
    await _set_roles(api, users, desired.groups[box_groups.ADMINS].members)

    # Groups: create / update / delete, then members.
    current = {}
    for g in await api.call("GET", "/api/v1/groups/"):
        if g["name"] in desired.groups and g["name"] not in current:
            current[g["name"]] = g
        else:  # not ours any more (or a duplicate name)
            await api.change(f"delete group {g['name']}", "DELETE",
                             f"/api/v1/groups/id/{g['id']}/delete")  # fmt: skip
    group_ids: dict[str, str] = {}
    for name, spec in desired.groups.items():
        g = current.get(name)
        if g is None:
            g = await api.change(f"create group {name}", "POST", "/api/v1/groups/create",
                                 _group_body(spec))  # fmt: skip
        elif _group_differs(g, spec):
            await api.change(f"update group {name}", "POST", f"/api/v1/groups/id/{g['id']}/update",
                             _group_body(spec))  # fmt: skip
        gid = group_ids[name] = g["id"]
        have = {u["id"] for u in await api.call("POST", f"/api/v1/groups/id/{gid}/users")}
        # People who haven't opened Chat yet have no account there; the groups header
        # puts them in at their first visit.
        want = {user_ids[e] for e in spec.members if e in user_ids}
        if add := sorted(want - have):
            await api.change(f"add {len(add)} to {name}", "POST",
                             f"/api/v1/groups/id/{gid}/users/add", {"user_ids": add})  # fmt: skip
        if remove := sorted(have - want):
            await api.change(f"remove {len(remove)} from {name}", "POST",
                             f"/api/v1/groups/id/{gid}/users/remove",
                             {"user_ids": remove})  # fmt: skip

    collections = {c["id"]: c for c in await _list_collections(api)}
    await _share_collections(api, desired, collections, group_ids)

    # Models: an entry per chat alias and assistant, shared read-only with its groups.
    # Our entries have no base model; people's own Workspace models always have one.
    models = {m["id"]: m for m in await api.call("GET", "/api/v1/models/base")}
    for mid, m in models.items():
        if mid not in desired.models and not m.get("base_model_id"):
            await api.change(f"delete model {mid}", "POST", "/api/v1/models/model/delete",
                             {"id": mid})  # fmt: skip
    for mid, spec in desired.models.items():
        grants = _grants([group_ids[n] for n in spec.groups if n in group_ids])
        m = models.get(mid)
        if m is None or _grant_set(m.get("access_grants")) != _grant_set(grants):
            # Creates the entry if it's missing.
            await api.change(f"share model {mid}", "POST", "/api/v1/models/model/access/update",
                             {"id": mid, "name": spec.name, "access_grants": grants})  # fmt: skip
        knowledge = _knowledge(spec, collections)
        if m is None or _model_differs(m, spec, knowledge):
            body = {
                "id": mid,
                "name": spec.name,
                "meta": {
                    "description": spec.description,
                    "suggestion_prompts": _starter_prompts(spec.starters),
                    "knowledge": knowledge or None,
                },
                "params": DOCUMENTS_PARAMS if knowledge else {},
                "access_grants": grants,
                "is_active": True,
            }
            await api.change(f"update model {mid}", "POST", "/api/v1/models/model/update", body)
    return api.changes


def open_webui_client(settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
    """An HTTP client for Open WebUI: its unix socket, or TCP in the debugging fallback."""
    if transport is None and settings.open_webui_socket:
        transport = httpx.AsyncHTTPTransport(uds=str(settings.open_webui_socket_path))
    base = SOCKET_BASE_URL if settings.open_webui_socket else settings.open_webui_url
    return httpx.AsyncClient(base_url=base, transport=transport, timeout=TIMEOUT, trust_env=False)


class OpenWebUISync:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.db = db
        self.transport = transport
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.last_ok_at: float | None = None
        self.last_error: str | None = None

    def start(self) -> None:
        self._wake.set()  # first run right away
        self._task = asyncio.create_task(self._loop())

    def request(self) -> None:
        """Run soon (after a change in the control panel)."""
        self._wake.set()

    async def run_once(self) -> list[str]:
        async with self.db.session() as session:
            desired = await desired_state(session)
        before = copy.deepcopy(desired.granted)
        try:
            async with open_webui_client(self.settings, self.transport) as http:
                return await reconcile(http, desired)
        finally:  # also after a failure: what was shared so far must be remembered
            if desired.granted != before:
                async with self.db.session() as session:
                    await set_setting(session, KNOWLEDGE_GRANTS, desired.granted)
                    await session.commit()

    async def collections(self) -> list[dict[str, Any]]:
        """Chat's knowledge collections, for the assistant page's Documents picker."""
        async with open_webui_client(self.settings, self.transport) as http:
            api = _Api(http)
            await api.sign_in()
            found = await _list_collections(api)
        return [
            {
                "id": c["id"],
                "name": c["name"],
                "description": c.get("description") or "",
                "owner": (c.get("user") or {}).get("name") or (c.get("user") or {}).get("email"),
                "files": c.get("file_count"),
            }
            for c in sorted(found, key=lambda c: (c["name"].lower(), c["id"]))
        ]

    async def _loop(self) -> None:
        delay = INTERVAL
        unreachable_logged = False
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)
            self._wake.clear()
            try:
                changes = await self.run_once()
            except httpx.TransportError as e:
                # Chat not running (yet) is normal: log it once, keep retrying.
                self.last_error = f"Open WebUI unreachable: {e}"
                if not unreachable_logged:
                    log.info("Open WebUI not reachable yet; will retry (%s)", e)
                    unreachable_logged = True
            except Exception as e:  # never stop the loop
                self.last_error = str(e)
                log.warning("Open WebUI sync failed: %s", e, exc_info=not isinstance(
                    e, OpenWebUIError))  # fmt: skip
            else:
                self.last_ok_at = asyncio.get_running_loop().time()
                self.last_error = None
                unreachable_logged = False
                if changes:
                    log.info("Open WebUI sync: %s", "; ".join(changes))
                delay = INTERVAL
                continue
            delay = RETRY_FIRST if delay >= INTERVAL else min(delay * 2, RETRY_MAX)

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
