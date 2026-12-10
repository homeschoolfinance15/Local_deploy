"""Assistants: ready-made chatbots, each served by boxd as its own model (SPEC §13.2).

The gateway resolves a request's ``model`` with ``resolve_target`` (alias → enabled
assistant → installed model under the policy) and, for an assistant, adds its
instructions to the messages with ``with_instructions``.
"""

import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import items
from boxd.db.tables import Alias, Assistant, AssistantGroup, AssistantKnowledge, utcnow
from boxd.engines.base import Engine, EngineError, normalize_model_name
from boxd.models.aliases import resolve_model

MAX_WELCOME = 1000
MAX_STARTERS = 4
MAX_STARTER = 200
AGENT_PREFIX = "assistant:"  # trace agent label: assistant:<slug>
MAX_COLLECTIONS = 20
_COLLECTION_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")  # Open WebUI knowledge ids (UUIDs)


class AssistantIn(BaseModel):
    """What the admin page sends. ``slug`` is ignored when updating (it's fixed)."""

    name: str
    slug: str = ""
    base_model: str = "assistant"
    instructions: str = ""
    welcome: str = ""
    starters: list[str] = Field(default_factory=list)
    group_ids: list[int] = Field(default_factory=list)
    # Open WebUI knowledge collections it answers from (ids; managed in Chat)
    collections: list[str] = Field(default_factory=list)
    enabled: bool = True
    model_settings: items.ModelSettings = Field(default_factory=items.ModelSettings)


def _clean_starters(starters: list[str]) -> list[str]:
    out = [" ".join(s.split()) for s in starters if s.strip()]
    if len(out) > MAX_STARTERS:
        raise ValueError(f"At most {MAX_STARTERS} starter questions.")
    if any(len(s) > MAX_STARTER for s in out):
        raise ValueError(f"Starter questions can be at most {MAX_STARTER} characters.")
    return out


def _clean_collections(collections: list[str]) -> list[str]:
    out = list(dict.fromkeys(c.strip() for c in collections if c.strip()))
    if len(out) > MAX_COLLECTIONS:
        raise ValueError(f"An assistant can use at most {MAX_COLLECTIONS} document collections.")
    if bad := [c for c in out if not _COLLECTION_ID.match(c)]:
        raise ValueError(f"Not a document collection id: {bad[0][:100]}")
    return out


async def _check_slug_free(session: AsyncSession, engine: Engine, slug: str) -> None:
    if await session.scalar(select(Assistant.id).where(Assistant.slug == slug)) is not None:
        raise ValueError(f"An assistant with the id '{slug}' already exists.")
    if await session.get(Alias, slug) is not None:
        raise ValueError(f"'{slug}' is a built-in model name. Choose another id.")
    try:
        installed = {normalize_model_name(m.name) for m in await engine.list_installed()}
    except EngineError as e:
        raise ValueError(f"Can't check the installed models right now: {e.message}") from None
    if normalize_model_name(slug) in installed:
        raise ValueError(f"'{slug}' is the name of an installed model. Choose another id.")


async def save_assistant(
    session: AsyncSession, engine: Engine, data: AssistantIn, assistant: Assistant | None = None
) -> Assistant:
    """Create (``assistant`` None) or update an assistant. Raises ValueError. Flushes."""
    name = items.clean_name(data.name)
    instructions = items.clean_instructions(data.instructions)
    welcome = data.welcome.strip()
    if len(welcome) > MAX_WELCOME:
        raise ValueError(f"The welcome text can be at most {MAX_WELCOME} characters.")
    starters = _clean_starters(data.starters)
    collections = _clean_collections(data.collections)
    model_settings = items.clean_settings(data.model_settings)
    group_ids = await items.check_groups(session, data.group_ids)
    if assistant is None or data.base_model != assistant.base_model:
        await items.check_base_model(session, engine, data.base_model)
    if assistant is None:
        slug = items.clean_slug(data.slug)
        await _check_slug_free(session, engine, slug)
        assistant = Assistant(slug=slug)
        session.add(assistant)
    assistant.name = name
    assistant.base_model = data.base_model
    assistant.instructions = instructions
    assistant.welcome = welcome
    assistant.starters = starters
    assistant.model_settings = model_settings
    assistant.enabled = data.enabled
    assistant.updated_at = utcnow()
    await session.flush()
    await items.set_item_groups(session, AssistantGroup, "assistant_id", assistant.id, group_ids)
    link = AssistantKnowledge
    await session.execute(delete(link).where(link.assistant_id == assistant.id))
    session.add_all(link(assistant_id=assistant.id, collection=c) for c in collections)
    return assistant


async def list_assistants(session: AsyncSession) -> list[Assistant]:
    return list(await session.scalars(select(Assistant).order_by(Assistant.name)))


async def groups_by_assistant(session: AsyncSession) -> dict[int, set[int]]:
    return await items.item_groups(session, AssistantGroup, "assistant_id")


async def collections_by_assistant(session: AsyncSession) -> dict[int, list[str]]:
    """{assistant_id: [Open WebUI collection ids, …]}."""
    out: dict[int, list[str]] = {}
    link = AssistantKnowledge
    query = select(link.assistant_id, link.collection).order_by(link.assistant_id, link.collection)
    for assistant_id, collection in await session.execute(query):
        out.setdefault(assistant_id, []).append(collection)
    return out


async def assistant_group_ids(session: AsyncSession, assistant_id: int) -> set[int]:
    query = select(AssistantGroup.group_id).where(AssistantGroup.assistant_id == assistant_id)
    return set(await session.scalars(query))


async def get_enabled(session: AsyncSession, slug: str) -> Assistant | None:
    return await session.scalar(
        select(Assistant).where(Assistant.slug == slug, Assistant.enabled.is_(True))
    )


async def models_in_use(session: AsyncSession) -> dict[str, list[str]]:
    """{normalized engine model: [names of the assistants built on it]}, for base
    models that name an installed model directly (aliases follow the default)."""
    out: dict[str, list[str]] = {}
    for name, base in await session.execute(select(Assistant.name, Assistant.base_model)):
        if await session.get(Alias, base) is None:
            out.setdefault(normalize_model_name(base), []).append(name)
    return out


@dataclass
class Target:
    """What a request's ``model`` names. ``kind``: alias | assistant | installed."""

    model: str  # the engine model that answers
    kind: str
    category: str = "chat"
    assistant: Assistant | None = None


async def resolve_target(session: AsyncSession, engine: Engine, requested: str) -> Target:
    """alias → enabled assistant → installed model under the policy. Raises
    ModelNotAllowed / EngineError like ``resolve_model``."""
    alias = await session.get(Alias, requested)
    if alias is not None:
        return Target(alias.model, "alias", alias.category)
    assistant = await get_enabled(session, requested)
    if assistant is not None:
        return Target(await items.engine_model(session, assistant.base_model), "assistant",
                      assistant=assistant)  # fmt: skip
    return Target(await resolve_model(session, engine, requested), "installed")


def with_instructions(messages: Any, instructions: str) -> Any:
    """Messages with the instructions as the first system message: merged in front of a
    system message the request already starts with, else inserted."""
    if not instructions or not isinstance(messages, list):
        return messages
    first = messages[0] if messages else None
    if isinstance(first, dict) and first.get("role") == "system":
        content = first.get("content")
        if isinstance(content, list):
            merged: Any = [{"type": "text", "text": instructions}, *content]
        elif isinstance(content, str) and content.strip():
            merged = f"{instructions}\n\n{content}"
        else:
            merged = instructions
        return [{**first, "content": merged}, *messages[1:]]
    return [{"role": "system", "content": instructions}, *messages]
