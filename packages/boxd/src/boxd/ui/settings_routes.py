"""Settings basics (SPEC §13): users, model policy, box info. Admin only."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd import __version__
from boxd.assistants import groups
from boxd.auth.users import ROLES, create_user, reset_password, temp_password
from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import User
from boxd.engines.base import EngineError
from boxd.models.aliases import ModelPolicy, get_policy, set_policy
from boxd.sync.state import mark_client_set
from boxd.ui.deps import db_session, require_admin, resync_chat

router = APIRouter(dependencies=[Depends(require_admin)])


class UserOut(BaseModel):
    id: int
    email: str
    role: str
    must_change_password: bool
    created_at: datetime
    group_ids: list[int]

    @classmethod
    def of(cls, u: User, group_ids: set[int] | list[int] = ()) -> "UserOut":
        return cls(
            id=u.id,
            email=u.email,
            role=u.role,
            must_change_password=u.must_change_password,
            created_at=u.created_at,
            group_ids=sorted(group_ids),
        )


async def _user_out(session: AsyncSession, u: User) -> UserOut:
    return UserOut.of(u, await groups.user_group_ids(session, u.id))


class NewUser(BaseModel):
    email: str
    role: str = "user"
    group_ids: list[int] | None = None  # None: admins join Power users, users no group


class UserUpdate(BaseModel):
    role: str | None = None
    group_ids: list[int] | None = None


class WithTempPassword(BaseModel):
    user: UserOut
    temp_password: str  # shown once, to hand to the person; must be changed at first login


@router.get("/users")
async def list_users(session: AsyncSession = Depends(db_session)) -> list[UserOut]:
    by_user: dict[int, set[int]] = {}
    for gid, members in (await groups.all_memberships(session)).items():
        for uid in members:
            by_user.setdefault(uid, set()).add(gid)
    users = await session.scalars(select(User).order_by(User.email))
    return [UserOut.of(u, by_user.get(u.id, set())) for u in users]


@router.post("/users", status_code=201)
async def add_user(
    body: NewUser, request: Request, session: AsyncSession = Depends(db_session)
) -> WithTempPassword:
    password = temp_password()
    try:
        user = await create_user(session, body.email, password, body.role)
        if body.group_ids is not None:
            await groups.set_user_groups(session, user, body.group_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return WithTempPassword(user=await _user_out(session, user), temp_password=password)


async def _get_other_user(session: AsyncSession, user_id: int, me: User, action: str) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(404, "No such user.")
    if user.id == me.id:
        raise HTTPException(400, f"You can't {action} your own account here.")
    return user


@router.patch("/users/{user_id}")
async def update_user(
    user_id: int,
    body: UserUpdate,
    request: Request,
    me: User = Depends(require_admin),
    session: AsyncSession = Depends(db_session),
) -> UserOut:
    if body.role is not None:
        if body.role not in ROLES:
            raise HTTPException(400, f"Role must be one of {', '.join(ROLES)}.")
        user = await _get_other_user(session, user_id, me, "change the role of")
        if body.role == "admin" and user.role != "admin":
            await groups.add_to_power_users(session, user)  # promoted: full Chat by default
        user.role = body.role
    else:
        user = await session.get(User, user_id)  # admins may change their own groups
        if user is None:
            raise HTTPException(404, "No such user.")
    if body.group_ids is not None:
        try:
            await groups.set_user_groups(session, user, body.group_ids)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return await _user_out(session, user)


@router.post("/users/{user_id}/reset-password")
async def reset_user_password(
    user_id: int, me: User = Depends(require_admin), session: AsyncSession = Depends(db_session)
) -> WithTempPassword:
    user = await _get_other_user(session, user_id, me, "reset the password of")
    password = await reset_password(session, user)
    await session.commit()
    return WithTempPassword(user=await _user_out(session, user), temp_password=password)


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: int,
    request: Request,
    me: User = Depends(require_admin),
    session: AsyncSession = Depends(db_session),
) -> dict:
    # Admins can't delete or demote themselves, so at least one admin always remains.
    user = await _get_other_user(session, user_id, me, "delete")
    await session.delete(user)
    await session.commit()
    resync_chat(request)
    return {"deleted": user.email}


class SettingsBody(BaseModel):
    model_policy: ModelPolicy | None = None
    metrics_enabled: bool | None = None  # "Share health info" (SPEC §12.2)


@router.get("/settings")
async def get_settings(session: AsyncSession = Depends(db_session)) -> dict:
    return {
        "model_policy": await get_policy(session),
        "metrics_enabled": await get_setting(session, "metrics_enabled"),
    }


@router.patch("/settings")
async def update_settings(
    body: SettingsBody, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    # A setting the client changes here is theirs: Command Center defaults stop applying.
    if body.model_policy is not None:
        await set_policy(session, body.model_policy)
        await mark_client_set(session, "model_policy")
    if body.metrics_enabled is not None:
        await set_setting(session, "metrics_enabled", body.metrics_enabled)
        await mark_client_set(session, "metrics_enabled")
    await session.commit()
    if body.metrics_enabled is not None:
        request.app.state.sync.sync_now()  # tell the CC right away ("Reporting off")
    return await get_settings(session)


@router.get("/box")
async def box_info(request: Request) -> dict:
    """Settings → Box info: name, versions, hardware."""
    state = request.app.state
    try:
        engine = {"name": state.engine.name, "version": await state.engine.version()}
    except EngineError as e:
        engine = {"name": state.engine.name, "version": None, "error": e.message}
    return {
        "box_name": state.settings.box_name,
        "version": __version__,
        "engine": engine,
        "hardware": state.hardware.model_dump(mode="json"),
        "catalog_version": state.catalog.version,
        "command_center": await state.sync.status(),
    }
