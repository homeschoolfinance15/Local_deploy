"""Forms: fill-in workflows on our own pages (SPEC §13.2). An admin defines fields and a
prompt template with ``{{key}}`` placeholders; ``run()`` fills it in, asks the base model
and records the call under the built-in app "Forms"."""

import re
import time
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants import items
from boxd.assistants.usage import UsageCounter
from boxd.auth.api_keys import FORMS_PRESET, create_app
from boxd.db.tables import App, Form, FormGroup, User, utcnow
from boxd.engines.base import Engine, EngineError
from boxd.gateway.stats import GatewayStats
from boxd.traces.recorder import CallRecord, Recorder

APP_NAME = "Forms"
AGENT_PREFIX = "form:"
MAX_FIELDS = 20
MAX_OPTIONS = 50
MAX_DESCRIPTION = 500
MAX_LABEL = 100
MAX_HELP = 300
MAX_TEMPLATE = 20_000
MAX_VALUE = {"text": 1000, "long_text": 20_000, "dropdown": 200}
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
PLACEHOLDER = re.compile(r"\{\{\s*([^{}\s]*)\s*\}\}")


class FieldIn(BaseModel):
    key: str
    label: str
    type: Literal["text", "long_text", "dropdown"] = "text"
    required: bool = True
    help: str = ""
    options: list[str] = Field(default_factory=list)


class FormIn(BaseModel):
    """What the admin page sends. ``slug`` is ignored when updating (it's fixed)."""

    name: str
    slug: str = ""
    description: str = ""
    base_model: str = "assistant"
    instructions: str = ""
    fields: list[FieldIn] = Field(default_factory=list)
    template: str
    group_ids: list[int] = Field(default_factory=list)
    enabled: bool = True
    model_settings: items.ModelSettings = Field(default_factory=items.ModelSettings)


def _clean_fields(fields: list[FieldIn]) -> list[dict[str, Any]]:
    if not fields:
        raise ValueError("Add at least one field.")
    if len(fields) > MAX_FIELDS:
        raise ValueError(f"A form can have at most {MAX_FIELDS} fields.")
    out, seen = [], set()
    for f in fields:
        label = " ".join(f.label.split())
        if not label or len(label) > MAX_LABEL:
            raise ValueError(f"Every field needs a label of at most {MAX_LABEL} characters.")
        if not _KEY.match(f.key):
            raise ValueError(
                f"Field key '{f.key}': use lowercase letters, digits and _ (start with a letter)."
            )
        if f.key in seen:
            raise ValueError(f"Two fields use the key '{f.key}'.")
        seen.add(f.key)
        options = (
            [" ".join(o.split()) for o in f.options if o.strip()] if f.type == "dropdown" else []
        )
        if f.type == "dropdown" and not options:
            raise ValueError(f"The dropdown '{label}' needs at least one option.")
        if len(options) > MAX_OPTIONS or any(len(o) > MAX_VALUE["dropdown"] for o in options):
            raise ValueError(f"The dropdown '{label}' has too many or too long options.")
        if len(f.help) > MAX_HELP:
            raise ValueError(f"Help texts can be at most {MAX_HELP} characters.")
        out.append({
            "key": f.key, "label": label, "type": f.type, "required": f.required,
            "help": f.help.strip(), "options": options,
        })  # fmt: skip
    return out


def check_template(template: str, keys: set[str]) -> str:
    template = template.strip()
    if not template:
        raise ValueError("Write the prompt template.")
    if len(template) > MAX_TEMPLATE:
        raise ValueError(f"The template can be at most {MAX_TEMPLATE:,} characters.")
    unknown = sorted({m for m in PLACEHOLDER.findall(template) if m not in keys})
    if unknown:
        names = ", ".join("{{" + k + "}}" for k in unknown)
        raise ValueError(f"The template uses {names}, which is not a field key.")
    return template


async def save_form(
    session: AsyncSession, engine: Engine, data: FormIn, form: Form | None = None
) -> Form:
    """Create (``form`` None) or update a form. Raises ValueError. Flushes."""
    name = items.clean_name(data.name)
    description = data.description.strip()
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"The description can be at most {MAX_DESCRIPTION} characters.")
    instructions = items.clean_instructions(data.instructions)
    fields = _clean_fields(data.fields)
    template = check_template(data.template, {f["key"] for f in fields})
    model_settings = items.clean_settings(data.model_settings)
    group_ids = await items.check_groups(session, data.group_ids)
    if form is None or data.base_model != form.base_model:
        await items.check_base_model(session, engine, data.base_model)
    if form is None:
        slug = items.clean_slug(data.slug)
        if await session.scalar(select(Form.id).where(Form.slug == slug)) is not None:
            raise ValueError(f"A form with the id '{slug}' already exists.")
        form = Form(slug=slug)
        session.add(form)
    form.name = name
    form.description = description
    form.base_model = data.base_model
    form.instructions = instructions
    form.fields = fields
    form.template = template
    form.model_settings = model_settings
    form.enabled = data.enabled
    form.updated_at = utcnow()
    await session.flush()
    await items.set_item_groups(session, FormGroup, "form_id", form.id, group_ids)
    return form


async def list_forms(session: AsyncSession) -> list[Form]:
    return list(await session.scalars(select(Form).order_by(Form.name)))


async def groups_by_form(session: AsyncSession) -> dict[int, set[int]]:
    return await items.item_groups(session, FormGroup, "form_id")


async def form_group_ids(session: AsyncSession, form_id: int) -> set[int]:
    return set(
        await session.scalars(select(FormGroup.group_id).where(FormGroup.form_id == form_id))
    )


def render(form: Form, values: dict[str, Any]) -> str:
    """The template with the person's answers filled in (as typed). Raises ValueError."""
    clean: dict[str, str] = {}
    for f in form.fields:
        raw = values.get(f["key"], "")
        value = raw.strip() if isinstance(raw, str) else ""
        if not value and f["required"]:
            raise ValueError(f"Fill in '{f['label']}'.")
        if len(value) > MAX_VALUE[f["type"]]:
            raise ValueError(f"'{f['label']}' is too long (at most {MAX_VALUE[f['type']]:,}).")
        if value and f["type"] == "dropdown" and value not in f["options"]:
            raise ValueError(f"Choose one of the options for '{f['label']}'.")
        clean[f["key"]] = value
    # One pass, so a value that itself contains {{…}} is never expanded.
    return PLACEHOLDER.sub(lambda m: clean.get(m[1], m[0]), form.template)


async def ensure_forms_app(session: AsyncSession) -> App:
    """The built-in app form runs are recorded under. Its key is discarded. Commits."""
    app = await session.scalar(select(App).where(App.preset == FORMS_PRESET))
    if app is None:
        name = APP_NAME
        if await session.scalar(select(App.id).where(App.name == name)) is not None:
            name = f"{APP_NAME} (built-in)"
        app, _key = await create_app(session, name, FORMS_PRESET, builtin=True)
        await session.commit()
    return app


async def run(
    session: AsyncSession,
    engine: Engine,
    form: Form,
    user: User,
    values: dict[str, Any],
    recorder: Recorder,
    stats: GatewayStats,
    usage: UsageCounter,
) -> tuple[str, str]:
    """Fill in, ask the model, record the call (if the Forms app records).
    Returns (call id, answer text). Raises ValueError (bad input) or EngineError."""
    prompt = render(form, values)
    messages = []
    if form.instructions:
        messages.append({"role": "system", "content": form.instructions})
    messages.append({"role": "user", "content": prompt})
    model = await items.engine_model(session, form.base_model)
    body = items.apply_settings(
        {"model": form.slug, "messages": messages, "stream": False}, form.model_settings
    )
    app = await ensure_forms_app(session)
    call_id, started, t0 = str(uuid.uuid4()), time.time(), time.monotonic()
    data: dict[str, Any] | None = None
    error: EngineError | None = None
    try:
        data = await engine.request("/v1/chat/completions", {**body, "model": model})
    except EngineError as e:
        error = e
    latency = int((time.monotonic() - t0) * 1000)
    stats.record(latency, ok=error is None)
    usage.record("form", form.id, user.id, ok=error is None)
    if app.recording:
        recorder.record(
            CallRecord(
                id=call_id, app_id=app.id, app_preset=FORMS_PRESET, kind="chat",
                alias=form.slug, model=model, started_at=started, latency_ms=latency,
                status="error" if error else "ok", request=body, response=data,
                error=error.message if error else None, agent=AGENT_PREFIX + form.slug,
                end_user=user.email,
            )
        )  # fmt: skip
    if error is not None:
        raise error
    choices = data.get("choices") if isinstance(data, dict) else None
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    answer = message.get("content") if isinstance(message, dict) else None
    return call_id, answer if isinstance(answer, str) else ""
