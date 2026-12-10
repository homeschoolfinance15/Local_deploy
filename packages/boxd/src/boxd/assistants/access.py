"""Who may use what (SPEC §13.2). One rule, used by the gateway, My assistants and forms:
control-panel admins may use everything; others need a group the item is shared with.
The plain chat models (aliases, installed models) need Power users."""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import groups
from boxd.assistants.assistants import Target, assistant_group_ids
from boxd.auth.users import get_user_by_email
from boxd.db.tables import User


@dataclass
class Viewer:
    user: User
    group_ids: set[int]
    power_users_id: int

    @property
    def is_admin(self) -> bool:
        return self.user.role == "admin"

    @property
    def is_power_user(self) -> bool:
        return self.power_users_id in self.group_ids

    def may_use(self, item_group_ids: set[int]) -> bool:
        return self.is_admin or bool(self.group_ids & item_group_ids)

    def may_use_plain_chat(self) -> bool:
        return self.is_admin or self.is_power_user


async def viewer(session: AsyncSession, user: User) -> Viewer:
    return Viewer(
        user=user,
        group_ids=await groups.user_group_ids(session, user.id),
        power_users_id=(await groups.power_users(session)).id,
    )


class AccessDenied(Exception):
    pass


async def check_chat_access(
    session: AsyncSession, email: str | None, target: Target
) -> User | None:
    """For Chat (the built-in Open WebUI app), whose requests name the person in
    ``X-OpenWebUI-User-Email``. Embedding aliases are exempt: document search sends no
    person. Returns the person (None when exempt). Raises AccessDenied."""
    if target.kind == "alias" and target.category != "chat":
        return None
    if not email:
        raise AccessDenied("Chat requests must name the person (X-OpenWebUI-User-Email).")
    user = await get_user_by_email(session, email)
    if user is None:
        raise AccessDenied("Unknown user.")
    v = await viewer(session, user)
    if target.assistant is not None:
        allowed = v.may_use(await assistant_group_ids(session, target.assistant.id))
    else:
        allowed = v.may_use_plain_chat()
    if not allowed:
        raise AccessDenied("You don't have access to this model. Ask your admin.")
    return user
