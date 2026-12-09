"""Settings → Groups (SPEC §13.2): groups and their members. Admin only."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import groups
from boxd.db.tables import Group
from boxd.ui.deps import db_session, require_admin, resync_chat

router = APIRouter(prefix="/groups", dependencies=[Depends(require_admin)])


class GroupOut(BaseModel):
    id: int
    name: str
    description: str
    builtin: bool
    member_ids: list[int]
    created_at: datetime


class GroupIn(BaseModel):
    name: str | None = None
    description: str | None = None
    member_ids: list[int] | None = None


async def _out(session: AsyncSession, group: Group) -> GroupOut:
    return GroupOut(
        id=group.id,
        name=group.name,
        description=group.description,
        builtin=group.builtin,
        member_ids=sorted(await groups.member_ids(session, group.id)),
        created_at=group.created_at,
    )


@router.get("")
async def list_groups(session: AsyncSession = Depends(db_session)) -> list[GroupOut]:
    members = await groups.all_memberships(session)
    return [
        GroupOut(
            id=g.id,
            name=g.name,
            description=g.description,
            builtin=g.builtin,
            member_ids=sorted(members.get(g.id, ())),
            created_at=g.created_at,
        )
        for g in await groups.list_groups(session)
    ]


@router.post("", status_code=201)
async def add_group(
    body: GroupIn, request: Request, session: AsyncSession = Depends(db_session)
) -> GroupOut:
    try:
        group = await groups.create_group(session, body.name or "", body.description or "")
        if body.member_ids:
            await groups.set_members(session, group, body.member_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return await _out(session, group)


async def _get(session: AsyncSession, group_id: int) -> Group:
    group = await session.get(Group, group_id)
    if group is None:
        raise HTTPException(404, "No such group.")
    return group


@router.patch("/{group_id}")
async def update_group(
    group_id: int, body: GroupIn, request: Request, session: AsyncSession = Depends(db_session)
) -> GroupOut:
    group = await _get(session, group_id)
    try:
        await groups.update_group(session, group, body.name, body.description)
        if body.member_ids is not None:
            await groups.set_members(session, group, body.member_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return await _out(session, group)


@router.delete("/{group_id}")
async def delete_group(
    group_id: int, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    group = await _get(session, group_id)
    try:
        await groups.delete_group(session, group)
    except ValueError as e:
        raise HTTPException(409, str(e)) from None
    await session.commit()
    resync_chat(request)
    return {"deleted": group.name}
