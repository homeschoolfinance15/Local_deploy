"""Groups of users (Settings → Groups). The built-in "Power users" group gets the full Chat
(SPEC §13.2); it's made by migration 0004 and can't be renamed or deleted."""

import re

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.tables import Group, GroupMember, User

POWER_USERS = "Power users"
# Chat's placeholder group (every X-Box-User-Groups header has it) and the Open WebUI group
# of control-panel admins. Neither may be a real group.
EVERYONE = "Everyone"
ADMINS = "Admins"
RESERVED = {EVERYONE.lower(), ADMINS.lower()}
MAX_NAME = 64
MAX_DESCRIPTION = 500
# Group names travel to Open WebUI in an HTTP header, comma-separated.
_NAME = re.compile(r"^[\x20-\x7e]+$")


def clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise ValueError("Enter a group name.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Group names can be at most {MAX_NAME} characters.")
    if not _NAME.match(name) or "," in name:
        raise ValueError("Use plain letters, digits and punctuation (no commas) in group names.")
    if name.lower() in RESERVED:
        raise ValueError(f"'{name}' is reserved. Choose another name.")
    return name


def clean_description(description: str) -> str:
    description = description.strip()
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"Descriptions can be at most {MAX_DESCRIPTION} characters.")
    return description


async def list_groups(session: AsyncSession) -> list[Group]:
    # Power users first, then by name.
    return list(await session.scalars(select(Group).order_by(Group.builtin.desc(), Group.name)))


async def power_users(session: AsyncSession) -> Group:
    group = await session.scalar(select(Group).where(Group.builtin.is_(True)))
    if group is None:  # only if someone deleted the row by hand
        group = Group(name=POWER_USERS, builtin=True)
        session.add(group)
        await session.flush()
    return group


async def _check_name_free(session: AsyncSession, name: str, except_id: int | None = None) -> None:
    query = select(Group.id).where(Group.name.collate("NOCASE") == name)
    if except_id is not None:
        query = query.where(Group.id != except_id)
    if await session.scalar(query) is not None:
        raise ValueError(f"A group named '{name}' already exists.")


async def create_group(session: AsyncSession, name: str, description: str = "") -> Group:
    name = clean_name(name)
    await _check_name_free(session, name)
    group = Group(name=name, description=clean_description(description))
    session.add(group)
    await session.flush()
    return group


async def update_group(
    session: AsyncSession, group: Group, name: str | None = None, description: str | None = None
) -> None:
    if name is not None and name.strip() != group.name:
        if group.builtin:
            raise ValueError(f"'{group.name}' is built in and can't be renamed.")
        name = clean_name(name)
        await _check_name_free(session, name, group.id)
        group.name = name
    if description is not None:
        group.description = clean_description(description)


async def delete_group(session: AsyncSession, group: Group) -> None:
    if group.builtin:
        raise ValueError(f"'{group.name}' is built in and can't be deleted.")
    await session.delete(group)


async def member_ids(session: AsyncSession, group_id: int) -> list[int]:
    return list(
        await session.scalars(select(GroupMember.user_id).where(GroupMember.group_id == group_id))
    )


async def all_memberships(session: AsyncSession) -> dict[int, set[int]]:
    """{group_id: {user_id, …}} for every group (members of no group are left out)."""
    out: dict[int, set[int]] = {}
    for gid, uid in await session.execute(select(GroupMember.group_id, GroupMember.user_id)):
        out.setdefault(gid, set()).add(uid)
    return out


async def set_members(session: AsyncSession, group: Group, user_ids: list[int]) -> None:
    wanted = set(user_ids)
    known = set(await session.scalars(select(User.id).where(User.id.in_(wanted))))
    if unknown := wanted - known:
        raise ValueError(f"No such user: {', '.join(map(str, sorted(unknown)))}.")
    current = set(await member_ids(session, group.id))
    if gone := current - wanted:
        await session.execute(
            delete(GroupMember).where(
                GroupMember.group_id == group.id, GroupMember.user_id.in_(gone)
            )
        )
    session.add_all(GroupMember(group_id=group.id, user_id=uid) for uid in wanted - current)


async def user_group_ids(session: AsyncSession, user_id: int) -> set[int]:
    return set(
        await session.scalars(select(GroupMember.group_id).where(GroupMember.user_id == user_id))
    )


async def user_groups(session: AsyncSession, user_id: int) -> list[Group]:
    return list(
        await session.scalars(
            select(Group)
            .join(GroupMember, GroupMember.group_id == Group.id)
            .where(GroupMember.user_id == user_id)
            .order_by(Group.builtin.desc(), Group.name)
        )
    )


async def set_user_groups(session: AsyncSession, user: User, group_ids: list[int]) -> None:
    wanted = set(group_ids)
    known = set(await session.scalars(select(Group.id).where(Group.id.in_(wanted))))
    if unknown := wanted - known:
        raise ValueError(f"No such group: {', '.join(map(str, sorted(unknown)))}.")
    current = await user_group_ids(session, user.id)
    if gone := current - wanted:
        await session.execute(
            delete(GroupMember).where(
                GroupMember.user_id == user.id, GroupMember.group_id.in_(gone)
            )
        )
    session.add_all(GroupMember(group_id=gid, user_id=user.id) for gid in wanted - current)


async def add_to_power_users(session: AsyncSession, user: User) -> None:
    """New and promoted admins get the full Chat by default (SPEC §13.2)."""
    group = await power_users(session)
    if await session.get(GroupMember, (group.id, user.id)) is None:
        session.add(GroupMember(group_id=group.id, user_id=user.id))
