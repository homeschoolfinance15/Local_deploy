"""Assistants and Forms admin pages, My assistants, and running a form (SPEC §13.2)."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import access, forms, usage
from boxd.assistants.assistants import (
    AssistantIn,
    assistant_group_ids,
    groups_by_assistant,
    list_assistants,
    save_assistant,
)
from boxd.assistants.forms import FormIn
from boxd.db.tables import Assistant, Form, User
from boxd.engines.base import EngineError
from boxd.models.aliases import list_aliases
from boxd.ui.deps import current_user, db_session, require_admin, resync_chat
from remote_deploy_shared import CATEGORY_CAPABILITY, Category

admin = APIRouter(dependencies=[Depends(require_admin)])
users = APIRouter(dependencies=[Depends(current_user)])


# ── admin: assistants ─────────────────────────────────────────────────────────
class AssistantOut(AssistantIn):
    id: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, a: Assistant, group_ids: set[int]) -> "AssistantOut":
        return cls(
            id=a.id, slug=a.slug, name=a.name, base_model=a.base_model,
            instructions=a.instructions, welcome=a.welcome, starters=a.starters,
            group_ids=sorted(group_ids), enabled=a.enabled, model_settings=a.model_settings,
            created_at=a.created_at, updated_at=a.updated_at,
        )  # fmt: skip


@admin.get("/assistants")
async def get_assistants(session: AsyncSession = Depends(db_session)) -> list[AssistantOut]:
    by_id = await groups_by_assistant(session)
    return [AssistantOut.of(a, by_id.get(a.id, set())) for a in await list_assistants(session)]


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
    return AssistantOut.of(a, set(body.group_ids))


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
    return AssistantOut.of(a, await assistant_group_ids(session, a.id))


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
    """Choices for an assistant's or form's base model: chat aliases, then installed chat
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


# ── admin: forms ──────────────────────────────────────────────────────────────
class FormOut(FormIn):
    id: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, f: Form, group_ids: set[int]) -> "FormOut":
        return cls(
            id=f.id, slug=f.slug, name=f.name, description=f.description,
            base_model=f.base_model, instructions=f.instructions, fields=f.fields,
            template=f.template, group_ids=sorted(group_ids), enabled=f.enabled,
            model_settings=f.model_settings,
            created_at=f.created_at, updated_at=f.updated_at,
        )  # fmt: skip


@admin.get("/forms")
async def get_forms(session: AsyncSession = Depends(db_session)) -> list[FormOut]:
    by_id = await forms.groups_by_form(session)
    return [FormOut.of(f, by_id.get(f.id, set())) for f in await forms.list_forms(session)]


@admin.post("/forms", status_code=201)
async def add_form(
    body: FormIn, request: Request, session: AsyncSession = Depends(db_session)
) -> FormOut:
    try:
        f = await forms.save_form(session, request.app.state.engine, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return FormOut.of(f, set(body.group_ids))


async def _form_by_id(session: AsyncSession, form_id: int) -> Form:
    f = await session.get(Form, form_id)
    if f is None:
        raise HTTPException(404, "No such form.")
    return f


@admin.put("/forms/{form_id}")
async def update_form(
    form_id: int, body: FormIn, request: Request, session: AsyncSession = Depends(db_session)
) -> FormOut:
    f = await _form_by_id(session, form_id)
    try:
        await forms.save_form(session, request.app.state.engine, body, f)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return FormOut.of(f, await forms.form_group_ids(session, f.id))


@admin.delete("/forms/{form_id}")
async def delete_form(
    form_id: int, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    f = await _form_by_id(session, form_id)
    await session.delete(f)
    await _forget_usage(request, session, "form", f.id)
    await session.commit()
    return {"deleted": f.slug}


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
    """Totals per assistant or form over the last 30 days (SPEC §13.2): calls, errors,
    people, last used and calls per day. No names."""
    await request.app.state.usage.flush()
    return await usage.summary(session, kind)


# ── everyone: My assistants, running a form ──────────────────────────────────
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
    out_forms = []
    by_form = await forms.groups_by_form(session)
    for f in await forms.list_forms(session):
        shown, preview = visible(by_form.get(f.id, set()))
        if f.enabled and shown:
            out_forms.append(
                {"slug": f.slug, "name": f.name, "description": f.description, "preview": preview}
            )
    return {
        "assistants": out_assistants,
        "forms": out_forms,
        "plain_chat": v.may_use_plain_chat(),
    }


async def _usable_form(session: AsyncSession, user: User, slug: str) -> Form:
    """The enabled form if this person may use it; 404 either way otherwise, so ids of
    forms someone can't use don't leak."""
    f = await session.scalar(select(Form).where(Form.slug == slug, Form.enabled.is_(True)))
    if f is None:
        raise HTTPException(404, "No such form.")
    v = await access.viewer(session, user)
    if not v.may_use(await forms.form_group_ids(session, f.id)):
        raise HTTPException(404, "No such form.")
    return f


@users.get("/forms/run/{slug}")
async def form_page(
    slug: str, user: User = Depends(current_user), session: AsyncSession = Depends(db_session)
) -> dict:
    """What the form page shows (no instructions or template)."""
    f = await _usable_form(session, user, slug)
    return {"slug": f.slug, "name": f.name, "description": f.description, "fields": f.fields}


class RunBody(BaseModel):
    values: dict[str, Any]


@users.post("/forms/run/{slug}")
async def run_form(
    slug: str,
    body: RunBody,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(db_session),
) -> dict:
    f = await _usable_form(session, user, slug)
    state = request.app.state
    try:
        call_id, answer = await forms.run(
            session, state.engine, f, user, body.values, state.recorder, state.gateway_stats,
            state.usage,
        )  # fmt: skip
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except EngineError as e:
        raise HTTPException(503, f"The model couldn't answer: {e.message}") from None
    return {"call_id": call_id, "answer": answer}
