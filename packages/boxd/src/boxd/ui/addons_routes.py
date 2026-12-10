"""Add-ons page (admins) and add-on tiles (everyone), SPEC §19.2.

The registry (``boxd.addons.registry``) says what the box has; box-manager runs it, so
logs, restart and turn off/on are box-manager actions. Installing and removing happen
with ``boxctl addon`` over SSH or from the Command Center, not here.
"""

import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.addons import registry
from boxd.assistants import access
from boxd.assistants.items import check_groups
from boxd.db.tables import Addon, User
from boxd.manager_client import ManagerError, ManagerUnavailable
from boxd.ui.deps import current_user, db_session, require_admin
from remote_deploy_shared.manager import MAX_ADDON_LOG_LINES

log = logging.getLogger("boxd.addons")
admin = APIRouter(prefix="/addons", dependencies=[Depends(require_admin)])
users = APIRouter(dependencies=[Depends(current_user)])
STATUS_TIMEOUT = 5.0


class AddonOut(BaseModel):
    id: str
    name: str
    version: str
    summary: str
    has_icon: bool
    port: int | None
    source: str
    status: str
    status_message: str
    enabled: bool
    group_ids: list[int]
    services: dict[str, str]  # service → state, from box-manager (empty if unknown)
    installed_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, a: Addon, group_ids: set[int], services: dict[str, str]) -> "AddonOut":
        return cls(
            id=a.id, name=a.name, version=a.version, summary=a.summary,
            has_icon=a.icon is not None, port=a.port, source=a.source, status=a.status,
            status_message=a.status_message, enabled=a.enabled, group_ids=sorted(group_ids),
            services=services, installed_at=a.installed_at, updated_at=a.updated_at,
        )  # fmt: skip


async def _call(request: Request, method: str, params: dict | None = None) -> dict:
    try:
        return await request.app.state.manager.call(method, params)
    except ManagerUnavailable as e:
        raise HTTPException(503, f"The box's system service isn't available: {e}") from e
    except ManagerError as e:
        raise HTTPException(400, str(e)) from e


async def _services(request: Request) -> dict[str, dict[str, str]]:
    """Each add-on's containers as box-manager sees them; nothing if it can't say."""
    try:
        status = await asyncio.wait_for(
            request.app.state.manager.call("addons_status"), STATUS_TIMEOUT
        )
    except (ManagerUnavailable, ManagerError, TimeoutError) as e:
        log.debug("no add-on status from box-manager: %s", e)
        return {}
    return {a["id"]: a.get("services", {}) for a in status.get("addons", [])}


async def _addon(session: AsyncSession, addon_id: str) -> Addon:
    addon = await session.get(Addon, addon_id)
    if addon is None:
        raise HTTPException(404, "No such add-on.")
    return addon


@admin.get("")
async def list_addons(
    request: Request, session: AsyncSession = Depends(db_session)
) -> list[AddonOut]:
    groups = await registry.groups_by_addon(session)
    services = await _services(request)
    return [
        AddonOut.of(a, groups.get(a.id, set()), services.get(a.id, {}))
        for a in await registry.list_addons(session)
    ]


class GroupsIn(BaseModel):
    group_ids: list[int] = Field(max_length=500)


@admin.put("/{addon_id}/groups")
async def set_groups(
    addon_id: str, body: GroupsIn, request: Request, session: AsyncSession = Depends(db_session)
) -> AddonOut:
    addon = await _addon(session, addon_id)
    try:
        group_ids = await check_groups(session, body.group_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await registry.set_groups(session, addon.id, group_ids)
    await session.commit()
    return AddonOut.of(addon, group_ids, (await _services(request)).get(addon.id, {}))


@admin.get("/{addon_id}/logs")
async def logs(
    addon_id: str,
    request: Request,
    service: str | None = None,
    lines: int = Query(200, ge=1, le=MAX_ADDON_LOG_LINES),
    session: AsyncSession = Depends(db_session),
) -> dict:
    addon = await _addon(session, addon_id)
    return await _call(request, "addon_logs", {"id": addon.id, "service": service, "lines": lines})


@admin.post("/{addon_id}/restart")
async def restart(
    addon_id: str, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    addon = await _addon(session, addon_id)
    return await _call(request, "addon_restart", {"id": addon.id})


class EnabledIn(BaseModel):
    on: bool


@admin.put("/{addon_id}/enabled")
async def set_enabled(
    addon_id: str, body: EnabledIn, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    """Turn an add-on off (its containers stop, its tile goes) or on again."""
    addon = await _addon(session, addon_id)
    result = await _call(request, "addon_set_enabled", {"id": addon.id, "on": body.on})
    addon.enabled = body.on
    await session.commit()
    return result


# ── everyone: tiles ───────────────────────────────────────────────────────────
async def my_addons(session: AsyncSession, user: User) -> list[dict]:
    """The add-ons this person may open, for Home. ``preview``: only because they're an
    admin (not in a group it's shared with)."""
    v = await access.viewer(session, user)
    by_addon = await registry.groups_by_addon(session)
    out = []
    for a in await registry.list_addons(session):
        if a.port is None or not a.enabled:
            continue
        member = bool(v.group_ids & by_addon.get(a.id, set()))
        if member or v.is_admin:
            out.append({
                "id": a.id, "name": a.name, "summary": a.summary, "port": a.port,
                "has_icon": a.icon is not None, "running": registry.is_open(a),
                "preview": not member,
            })  # fmt: skip
    return out


@users.get("/addons/{addon_id}/icon")
async def icon(
    addon_id: str, user: User = Depends(current_user), session: AsyncSession = Depends(db_session)
) -> Response:
    addon = await session.get(Addon, addon_id)
    if addon is None or addon.icon is None:
        raise HTTPException(404, "No icon.")
    v = await access.viewer(session, user)
    if not v.may_use(await registry.addon_group_ids(session, addon.id)):
        raise HTTPException(404, "No icon.")
    # SVGs can carry scripts: only ever shown as an <img>, and never run as a page here.
    return Response(
        addon.icon,
        media_type=addon.icon_type or "application/octet-stream",
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
            "Cache-Control": "private, max-age=300",
        },
    )
