"""What assistants and forms share: ids, base models and the groups that may use them."""

import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.tables import Alias, Group
from boxd.engines.base import Engine, EngineError, normalize_model_name
from remote_deploy_shared import CATEGORY_CAPABILITY, Category

MAX_NAME = 100
MAX_INSTRUCTIONS = 20_000
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


def clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise ValueError("Enter a name.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Names can be at most {MAX_NAME} characters.")
    return name


def clean_slug(slug: str) -> str:
    slug = slug.strip()
    if not _SLUG.match(slug):
        raise ValueError(
            "The id may use lowercase letters, digits and dashes (e.g. front-desk), "
            "at most 64 characters, starting and ending with a letter or digit."
        )
    return slug


def clean_instructions(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_INSTRUCTIONS:
        raise ValueError(f"Instructions can be at most {MAX_INSTRUCTIONS:,} characters.")
    return text


async def check_base_model(session: AsyncSession, engine: Engine, base_model: str) -> None:
    """A chat alias (``assistant`` follows the default chat model) or an installed chat
    model. The model policy doesn't apply: the admin picks it, not an app."""
    alias = await session.get(Alias, base_model)
    if alias is not None:
        if alias.category != Category.chat:
            raise ValueError(f"'{base_model}' is not a chat model.")
        return
    try:
        installed = {normalize_model_name(m.name) for m in await engine.list_installed()}
        if normalize_model_name(base_model) not in installed:
            raise ValueError(f"Model '{base_model}' is not installed on this box.")
        caps = await engine.capabilities(base_model)
    except EngineError as e:
        raise ValueError(f"Can't check the model right now: {e.message}") from None
    if CATEGORY_CAPABILITY[Category.embed] in caps:
        raise ValueError(f"'{base_model}' is an embedding model, not a chat model.")


async def engine_model(session: AsyncSession, base_model: str) -> str:
    """The engine model behind a base model (aliases followed at call time)."""
    alias = await session.get(Alias, base_model)
    return alias.model if alias is not None else base_model


async def check_groups(session: AsyncSession, group_ids: list[int]) -> set[int]:
    wanted = set(group_ids)
    known = set(await session.scalars(select(Group.id).where(Group.id.in_(wanted))))
    if unknown := wanted - known:
        raise ValueError(f"No such group: {', '.join(map(str, sorted(unknown)))}.")
    return wanted


async def set_item_groups(
    session: AsyncSession, link: Any, item_column: str, item_id: int, group_ids: set[int]
) -> None:
    """Replace the rows of a link table (assistant_groups / form_groups) for one item."""
    col = getattr(link, item_column)
    await session.execute(delete(link).where(col == item_id))
    session.add_all(link(**{item_column: item_id, "group_id": gid}) for gid in group_ids)


async def item_groups(session: AsyncSession, link: Any, item_column: str) -> dict[int, set[int]]:
    """{item_id: {group_id, …}} for a link table."""
    out: dict[int, set[int]] = {}
    for item_id, gid in await session.execute(select(getattr(link, item_column), link.group_id)):
        out.setdefault(item_id, set()).add(gid)
    return out
