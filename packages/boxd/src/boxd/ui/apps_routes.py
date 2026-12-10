"""API → Connect an app: list, create (key shown once), rename, disable/enable, and trace
recording + retention per app (SPEC §9.3)."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.auth.api_keys import ADDON_PRESET, PRESETS, check_name_free, create_app, is_builtin
from boxd.db.tables import App
from boxd.ui.deps import db_session, require_admin

router = APIRouter(prefix="/apps", dependencies=[Depends(require_admin)])


class AppOut(BaseModel):
    id: int
    name: str
    preset: str
    key_prefix: str
    recording: bool
    retention_days: int | None
    disabled: bool
    builtin: bool
    created_at: datetime

    @classmethod
    def of(cls, app: App) -> "AppOut":
        return cls(
            id=app.id,
            name=app.name,
            preset=app.preset,
            key_prefix=app.key_prefix,
            recording=app.recording,
            retention_days=app.retention_days,
            disabled=app.disabled,
            builtin=is_builtin(app),
            created_at=app.created_at,
        )


class CreatedApp(BaseModel):
    app: AppOut
    key: str  # shown once; only its hash is stored


class AppCreate(BaseModel):
    name: str
    preset: str = "other"


RETENTION_CHOICES = (30, 365)  # days; None = forever (SPEC §9.3)


class AppUpdate(BaseModel):
    name: str | None = None
    disabled: bool | None = None
    recording: bool | None = None
    retention_days: int | None = None  # 30, 365, or null for forever


@router.get("")
async def list_apps(session: AsyncSession = Depends(db_session)) -> list[AppOut]:
    return [AppOut.of(a) for a in await session.scalars(select(App).order_by(App.name))]


@router.post("", status_code=201)
async def add_app(body: AppCreate, session: AsyncSession = Depends(db_session)) -> CreatedApp:
    if body.preset not in PRESETS:
        raise HTTPException(400, f"Unknown preset '{body.preset}'.")
    try:
        app, key = await create_app(session, body.name, body.preset)
    except ValueError as e:
        raise HTTPException(400, _sentence(e)) from None
    await session.commit()
    return CreatedApp(app=AppOut.of(app), key=key)


@router.patch("/{app_id}")
async def update_app(
    app_id: int, body: AppUpdate, session: AsyncSession = Depends(db_session)
) -> AppOut:
    app = await session.get(App, app_id)
    if app is None:
        raise HTTPException(404, "No such app.")
    if is_builtin(app) and (body.name is not None or body.disabled):
        if app.preset == ADDON_PRESET:
            raise HTTPException(409, f"'{app.name}' belongs to an add-on: it comes and goes "
                                     "with the add-on (Add-ons page).")  # fmt: skip
        raise HTTPException(409, f"'{app.name}' is built in: boxd manages it for Chat.")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "App name is required.")
        try:
            await check_name_free(session, name, except_id=app.id)
        except ValueError as e:
            raise HTTPException(400, _sentence(e)) from None
        app.name = name
    if body.disabled is not None:
        app.disabled = body.disabled
    if body.recording is not None:
        app.recording = body.recording
    if "retention_days" in body.model_fields_set:
        if body.retention_days is not None and body.retention_days not in RETENTION_CHOICES:
            raise HTTPException(400, "Keep traces for 30 days, 1 year (365), or forever (null).")
        app.retention_days = body.retention_days
    await session.commit()
    return AppOut.of(app)


def _sentence(e: Exception) -> str:
    text = str(e)
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")
