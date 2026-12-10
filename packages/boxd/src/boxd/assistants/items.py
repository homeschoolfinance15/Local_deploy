"""What assistants and forms share: ids, base models and the groups that may use them."""

import math
import re
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.tables import Alias, Group
from boxd.engines.base import Engine, EngineError, normalize_model_name
from remote_deploy_shared import CATEGORY_CAPABILITY, Category

MAX_NAME = 100
MAX_INSTRUCTIONS = 20_000
MAX_ANSWER_TOKENS = 32_768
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


class ModelSettings(BaseModel):
    """An assistant's or form's model settings (SPEC §13.2). None = the model's default.
    They replace whatever a request sends for the same setting."""

    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None


def clean_settings(settings: ModelSettings) -> dict[str, Any]:
    """The settings that are set, checked. Raises ValueError."""

    def number(value: float | None, low: float, high: float, what: str) -> float | None:
        if value is None:
            return None
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{what} must be between {low:g} and {high:g}.")
        return value

    out: dict[str, Any] = {
        "temperature": number(settings.temperature, 0, 2, "Temperature"),
        "top_p": number(settings.top_p, 0.01, 1, "Top P"),
    }
    if settings.max_tokens is not None and not 1 <= settings.max_tokens <= MAX_ANSWER_TOKENS:
        raise ValueError(f"The answer length must be between 1 and {MAX_ANSWER_TOKENS:,} tokens.")
    out["max_tokens"] = settings.max_tokens
    return {k: v for k, v in out.items() if v is not None}


def apply_settings(body: dict[str, Any], settings: dict[str, Any] | None) -> dict[str, Any]:
    """A chat request with the item's settings in place of the request's own."""
    if not settings:
        return body
    out = {**body, **settings}
    if "max_tokens" in settings:
        out.pop("max_completion_tokens", None)  # the newer name for the same limit
    return out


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
