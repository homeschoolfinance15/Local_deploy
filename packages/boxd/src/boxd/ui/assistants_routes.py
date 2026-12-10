"""Assistants admin page, usage and My assistants (SPEC §13.2)."""

import logging
from datetime import datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import access, usage
from boxd.assistants.assistants import (
    AssistantIn,
    assistant_group_ids,
    collections_by_assistant,
    groups_by_assistant,
    list_assistants,
    save_assistant,
)
from boxd.chatgate.owui_sync import OpenWebUIError
from boxd.db.tables import Assistant, User
from boxd.engines.base import EngineError
from boxd.models.aliases import list_aliases
from boxd.ui.addons_routes import my_addons
from boxd.ui.deps import current_user, db_session, require_admin, resync_chat
from remote_deploy_shared import CATEGORY_CAPABILITY, Category

log = logging.getLogger("boxd.assistants")
admin = APIRouter(dependencies=[Depends(require_admin)])
users = APIRouter(dependencies=[Depends(current_user)])


# ── admin: assistants ─────────────────────────────────────────────────────────
class AssistantOut(AssistantIn):
    id: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, a: Assistant, group_ids: set[int], collections: list[str]) -> "AssistantOut":
        return cls(
            id=a.id, slug=a.slug, name=a.name, base_model=a.base_model,
            instructions=a.instructions, welcome=a.welcome, starters=a.starters,
            group_ids=sorted(group_ids), collections=collections, enabled=a.enabled,
            model_settings=a.model_settings, created_at=a.created_at, updated_at=a.updated_at,
        )  # fmt: skip


async def _out(session: AsyncSession, a: Assistant) -> AssistantOut:
    collections = (await collections_by_assistant(session)).get(a.id, [])
    return AssistantOut.of(a, await assistant_group_ids(session, a.id), collections)


@admin.get("/assistants")
async def get_assistants(session: AsyncSession = Depends(db_session)) -> list[AssistantOut]:
    by_id = await groups_by_assistant(session)
    collections = await collections_by_assistant(session)
    return [AssistantOut.of(a, by_id.get(a.id, set()), collections.get(a.id, []))
            for a in await list_assistants(session)]  # fmt: skip


@admin.post("/assistants", status_code=201)
async def add_assistant(
    body: AssistantIn, request: Request, session: AsyncSession = Depends(db_session)
) -> AssistantOut:
    try:
        a = await save_assistant(session, request.app.state.engine, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return await _out(session, a)


async def _assistant(session: AsyncSession, assistant_id: int) -> Assistant:
    a = await session.get(Assistant, assistant_id)
    if a is None:
        raise HTTPException(404, "No such assistant.")
    return a


@admin.put("/assistants/{assistant_id}")
async def update_assistant(
    assistant_id: int,
    body: AssistantIn,
    request: Request,
    session: AsyncSession = Depends(db_session),
) -> AssistantOut:
    a = await _assistant(session, assistant_id)
    try:
        await save_assistant(session, request.app.state.engine, body, a)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    resync_chat(request)
    return await _out(session, a)


@admin.delete("/assistants/{assistant_id}")
async def delete_assistant(
    assistant_id: int, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    a = await _assistant(session, assistant_id)
    await session.delete(a)
    await _forget_usage(request, session, "assistant", a.id)
    await session.commit()
    resync_chat(request)
    return {"deleted": a.slug}


@admin.get("/assistants/base-models")
async def base_models(request: Request, session: AsyncSession = Depends(db_session)) -> dict:
    """Choices for an assistant's base model: chat aliases, then installed chat
    models (empty with an error if the engine is down)."""
    aliases = [
        {"name": a.name, "label": f"{a.name} (default chat model: {a.model})"}
        for a in await list_aliases(session)
        if a.category == Category.chat
    ]
    engine = request.app.state.engine
    installed: list[dict[str, str]] = []
    error = None
    try:
        for m in await engine.list_installed():
            caps = await engine.capabilities(m.name)
            if CATEGORY_CAPABILITY[Category.embed] not in caps:
                installed.append({"name": m.name, "label": m.name})
    except EngineError as e:
        error = e.message
    return {"models": aliases + installed, "error": error}


@admin.get("/assistants/collections")
async def collections(request: Request) -> dict:
    """Chat's document collections for the Documents picker (read through the hidden
    service admin). Empty with an error when Chat can't be reached."""
    sync = getattr(request.app.state, "owui_sync", None)
    if sync is None:
        return {"collections": [], "error": "Chat isn't set up on this box."}
    try:
        return {"collections": await sync.collections(), "error": None}
    except httpx.TransportError:
        error = "Chat isn't running right now, so its documents can't be listed. Try again soon."
    except (OpenWebUIError, httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("Listing Chat's document collections failed: %s", e)
        error = "Chat's documents can't be listed right now. Try again soon."
    return {"collections": [], "error": error}


# ── admin: usage ──────────────────────────────────────────────────────────────
async def _forget_usage(
    request: Request, session: AsyncSession, kind: usage.Kind, item_id: int
) -> None:
    """A deleted item's counts go with it (written first, so none arrive later; SQLite may
    give a new item the same id)."""
    await request.app.state.usage.flush()
    await usage.forget(session, kind, item_id)


@admin.get("/usage/{kind}")
async def get_usage(
    kind: usage.Kind, request: Request, session: AsyncSession = Depends(db_session)
) -> dict[int, dict]:
    """Totals per assistant over the last 30 days (SPEC §13.2): calls, errors,
    people, last used and calls per day. No names."""
    await request.app.state.usage.flush()
    return await usage.summary(session, kind)


# ── everyone: My assistants ──────────────────────────────────────────────────
@users.get("/my")
async def my_assistants(
    user: User = Depends(current_user), session: AsyncSession = Depends(db_session)
) -> dict:
    """What this person may use. Admins see everything; ``preview`` marks items they get
    only because they're an admin."""
    v = await access.viewer(session, user)

    def visible(group_ids: set[int]) -> tuple[bool, bool]:
        member = bool(v.group_ids & group_ids)
        return member or v.is_admin, not member

    out_assistants = []
    by_assistant = await groups_by_assistant(session)
    for a in await list_assistants(session):
        shown, preview = visible(by_assistant.get(a.id, set()))
        if a.enabled and shown:
            out_assistants.append(
                {"slug": a.slug, "name": a.name, "welcome": a.welcome, "preview": preview}
            )
    return {
        "assistants": out_assistants,
        "plain_chat": v.may_use_plain_chat(),
        "addons": await my_addons(session, user),
    }
