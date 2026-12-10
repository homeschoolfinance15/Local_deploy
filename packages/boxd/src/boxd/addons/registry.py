"""The add-on registry (SPEC §19.2): which add-ons the box has, their door (port), their
AI key and who may use them.

box-manager (root) runs the add-ons and keeps this up to date through ``boxd addons``
(register / set-status / unregister, run as the ``box`` user). The control panel reads it
and sets the groups; the add-on gate looks up each request's port here.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants.items import item_groups, set_item_groups
from boxd.auth.api_keys import ADDON_PRESET, create_app, rotate_key
from boxd.db.tables import Addon, AddonGroup, App, Group, utcnow
from remote_deploy_shared.addons import ID_RE, SERVICE_RE
from remote_deploy_shared.release import is_release_version

STATUSES = ("installing", "updating", "running", "failed", "stopped")
SOURCES = ("cc", "local")


class RegistryError(ValueError):
    pass


@dataclass
class Registration:
    port: int | None
    api_key: str | None  # only when new (first register, or rotated)
    unknown_groups: list[str] = field(default_factory=list)


@dataclass
class AddonInfo:
    """What register needs from the manifest (box-manager has read and checked it)."""

    id: str
    name: str
    version: str
    source: str
    summary: str = ""
    icon: bytes | None = None
    icon_type: str | None = None
    open_service: str | None = None
    upstream_port: int | None = None
    ai: bool = True

    def check(self) -> None:
        if not ID_RE.fullmatch(self.id):
            raise RegistryError(f"not an add-on id: {self.id!r}")
        if not 0 < len(self.name.strip()) <= 60 or len(self.summary) > 200:
            raise RegistryError("the name must be 1-60 characters, the summary at most 200")
        if not is_release_version(self.version):
            raise RegistryError(f"not a version: {self.version!r}")
        if self.source not in SOURCES:
            raise RegistryError(f"source must be one of {', '.join(SOURCES)}")
        if (self.open_service is None) != (self.upstream_port is None):
            raise RegistryError("give both the open service and its upstream port, or neither")
        if self.open_service is not None and not SERVICE_RE.fullmatch(self.open_service):
            raise RegistryError(f"not a service name: {self.open_service!r}")
        if self.upstream_port is not None and not 0 < self.upstream_port < 65536:
            raise RegistryError("the upstream port must be 1-65535")


async def _free_port(session: AsyncSession, ports: Iterable[int], addon_id: str) -> int:
    taken = set(await session.scalars(select(Addon.port).where(Addon.id != addon_id)))
    for port in ports:
        if port not in taken:
            return port
    raise RegistryError("every add-on port is taken: remove an add-on first")


async def _app_name(session: AsyncSession, name: str, addon_id: str, app_id: int | None) -> str:
    """The add-on's name labels its traces; another app may already have that name."""
    for candidate in (name, f"{name} (add-on)", f"{name} (add-on {addon_id})"):
        query = select(App.id).where(App.name == candidate)
        if app_id is not None:
            query = query.where(App.id != app_id)
        if await session.scalar(query) is None:
            return candidate
    raise RegistryError(f"no free app name for add-on {addon_id}")


async def _groups_by_name(session: AsyncSession, names: list[str]) -> tuple[set[int], list[str]]:
    wanted = [n.strip() for n in names if n.strip()]
    found = {
        g.name.lower(): g.id
        for g in await session.scalars(
            select(Group).where(func.lower(Group.name).in_([n.lower() for n in wanted]))
        )
    }
    return {found[n.lower()] for n in wanted if n.lower() in found}, [
        n for n in wanted if n.lower() not in found
    ]


async def register(
    session: AsyncSession,
    info: AddonInfo,
    ports: Iterable[int],
    groups: list[str] | None = None,
    rotate: bool = False,
) -> Registration:
    """Add or update an add-on. Keeps its port and key across updates. ``groups`` (names)
    apply only when it's new: afterwards the control panel owns them. Doesn't commit."""
    info.check()
    addon = await session.get(Addon, info.id)
    new = addon is None
    if addon is None:
        addon = Addon(id=info.id, source=info.source, status="installing")
        session.add(addon)
    addon.name = info.name.strip()
    addon.version = info.version
    addon.summary = info.summary.strip()
    addon.icon, addon.icon_type = info.icon, info.icon_type if info.icon else None
    addon.source = info.source
    addon.open_service = info.open_service
    addon.upstream_port = info.upstream_port
    addon.updated_at = utcnow()
    ports = list(ports)
    if info.open_service is None:
        addon.port = None
    elif addon.port is None or addon.port not in ports:
        addon.port = await _free_port(session, ports, info.id)

    key = None
    app = await session.get(App, addon.app_id) if addon.app_id is not None else None
    if not info.ai:
        if app is not None:
            await session.delete(app)
        addon.app_id = None
    elif app is None:
        app, key = await create_app(
            session, await _app_name(session, addon.name, info.id, None), ADDON_PRESET, True
        )
        addon.app_id = app.id
    else:
        app.name = await _app_name(session, addon.name, info.id, app.id)
        app.disabled = False
        if rotate:
            key = rotate_key(app)

    unknown: list[str] = []
    if new and groups:
        await session.flush()
        group_ids, unknown = await _groups_by_name(session, groups)
        await set_item_groups(session, AddonGroup, "addon_id", info.id, group_ids)
    await session.flush()
    return Registration(port=addon.port, api_key=key, unknown_groups=unknown)


async def get_addon(session: AsyncSession, addon_id: str) -> Addon:
    addon = await session.get(Addon, addon_id)
    if addon is None:
        raise RegistryError(f"no add-on {addon_id!r} on this box")
    return addon


async def set_status(session: AsyncSession, addon_id: str, status: str, message: str = "") -> Addon:
    if status not in STATUSES:
        raise RegistryError(f"status must be one of {', '.join(STATUSES)}")
    addon = await get_addon(session, addon_id)
    addon.status = status
    addon.status_message = message.strip()[:500]
    addon.updated_at = utcnow()
    return addon


async def unregister(session: AsyncSession, addon_id: str) -> None:
    """Forget an add-on: its row, its app (key) and its groups; its port is free again."""
    addon = await get_addon(session, addon_id)
    if addon.app_id is not None and (app := await session.get(App, addon.app_id)) is not None:
        await session.delete(app)
    await session.execute(delete(AddonGroup).where(AddonGroup.addon_id == addon_id))
    await session.delete(addon)


async def list_addons(session: AsyncSession) -> list[Addon]:
    return list(await session.scalars(select(Addon).order_by(func.lower(Addon.name), Addon.id)))


async def groups_by_addon(session: AsyncSession) -> dict[str, set[int]]:
    return await item_groups(session, AddonGroup, "addon_id")


async def addon_group_ids(session: AsyncSession, addon_id: str) -> set[int]:
    return set(await session.scalars(select(AddonGroup.group_id).where(
        AddonGroup.addon_id == addon_id)))  # fmt: skip


async def set_groups(session: AsyncSession, addon_id: str, group_ids: set[int]) -> None:
    await set_item_groups(session, AddonGroup, "addon_id", addon_id, group_ids)


def is_open(addon: Addon) -> bool:
    """Serving people right now: running, turned on and with a door."""
    return addon.enabled and addon.status == "running" and addon.port is not None
