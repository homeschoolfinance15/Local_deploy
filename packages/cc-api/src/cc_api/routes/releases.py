"""Releases page (SPEC §11.4): import from GitHub or by URL, roll out lab → beta → stable,
withdraw; per-box pin and "Update now" live under /boxes/{id}/update."""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import provisioning, releases
from cc_api.db.tables import Box, BoxConfigRow, Operator, Release
from cc_api.deps import current_operator, db_session
from cc_api.releases import ReleaseImportError
from remote_deploy_shared import signing
from remote_deploy_shared.release import release_key

router = APIRouter(dependencies=[Depends(current_operator)])


def _http(request: Request):
    return request.app.state.release_http


@router.get("/releases")
async def list_releases(request: Request, session: AsyncSession = Depends(db_session)) -> dict:
    rels = list(await session.scalars(select(Release)))
    boxes = list(await session.scalars(select(Box).where(Box.status != "revoked")))
    on: dict[str, int] = {}
    failing: dict[str, int] = {}
    for box in boxes:
        if v := (box.versions or {}).get("release"):
            on[v] = on.get(v, 0) + 1
        if rep := releases.failed_update(box):
            failing[rep["release"]] = failing.get(rep["release"], 0) + 1
    rels.sort(key=lambda r: release_key(r.version), reverse=True)
    channels: dict[str, str | None] = {}
    for channel, stages in releases.CHANNEL_STAGES.items():
        live = [r for r in rels if not r.withdrawn and r.stage in stages]
        channels[channel] = live[0].version if live else None
    settings = request.app.state.settings
    return {
        "releases": [
            releases.release_json(r, on.get(r.version, 0), failing.get(r.version, 0)) for r in rels
        ],
        "channels": channels,
        "repo": settings.release_repo or None,
        "keys": [signing.key_id(k) for k in releases.trusted_keys(settings)],
    }


@router.post("/releases/check")
async def check_github(request: Request, session: AsyncSession = Depends(db_session)) -> dict:
    try:
        return await releases.import_from_github(
            session, _http(request), request.app.state.settings
        )
    except ReleaseImportError as e:
        raise HTTPException(400, str(e)) from None


class ImportBody(BaseModel):
    manifest_url: str = Field(min_length=8, max_length=2048)


@router.post("/releases/import", status_code=201)
async def import_by_url(
    body: ImportBody, request: Request, session: AsyncSession = Depends(db_session)
) -> dict:
    """A release somewhere else than the GitHub repository (dev, a mirror): its manifest URL;
    the signature is expected next to it (``manifest.json.sig``)."""
    try:
        rel = await releases.import_release(
            session, _http(request), request.app.state.settings, body.manifest_url
        )
    except ReleaseImportError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return releases.release_json(rel)


class StageBody(BaseModel):
    stage: Literal["none", "lab", "beta", "stable"] | None = None
    withdrawn: bool | None = None


@router.put("/releases/{version}")
async def update_release(
    version: str, body: StageBody, session: AsyncSession = Depends(db_session)
) -> dict:
    rel = await releases.get_release(session, version)
    if body.withdrawn is not None:
        rel.withdrawn = body.withdrawn
        if rel.withdrawn:
            rel.stage = "none"
    if body.stage is not None:
        releases.set_stage(rel, body.stage)
    await session.flush()
    await releases.refresh_failures(session)
    await session.commit()
    return releases.release_json(rel)


class BoxUpdateBody(BaseModel):
    pin: str | None = Field(default=None, max_length=48)  # None / "" = follow the channel


async def _box(session: AsyncSession, box_id: int) -> Box:
    box = await session.get(Box, box_id)
    if box is None:
        raise HTTPException(404, "No such box.")
    return box


async def box_update_json(session: AsyncSession, box: Box) -> dict[str, Any]:
    row = await session.get(BoxConfigRow, box.id)
    target = await releases.target_release(session, box, row)
    return {
        "channel": releases.box_channel(row),
        "window": releases.box_window(row).model_dump(),
        "pin": box.update_pin,
        "update_now": box.update_now,
        "target": target.version if target else None,
        "current": (box.versions or {}).get("release"),
        "report": box.update_report,
        "failed": releases.failed_update(box) is not None,
    }


@router.get("/boxes/{box_id}/update")
async def get_box_update(box_id: int, session: AsyncSession = Depends(db_session)) -> dict:
    return await box_update_json(session, await _box(session, box_id))


@router.put("/boxes/{box_id}/update")
async def set_box_pin(
    box_id: int,
    body: BoxUpdateBody,
    session: AsyncSession = Depends(db_session),
    operator: Operator = Depends(current_operator),
) -> dict:
    box = await _box(session, box_id)
    pin = (body.pin or "").strip() or None
    if pin is not None:
        rel = await releases.get_release(session, pin)
        if rel.withdrawn:
            raise HTTPException(400, f"Release {pin} is withdrawn.")
    box.update_pin = pin
    await releases.refresh_failures(session, [box])
    provisioning.add_event(
        session, box, "update_pin", f"Pinned to {pin}" if pin else "Follows its channel", operator
    )
    await session.commit()
    return await box_update_json(session, box)


@router.post("/boxes/{box_id}/update-now")
async def update_now(
    box_id: int,
    session: AsyncSession = Depends(db_session),
    operator: Operator = Depends(current_operator),
) -> dict:
    """Ignore the box's update window until it reaches its target (it still backs off
    after a failed attempt). Takes effect at its next check-in (within 15 minutes)."""
    box = await _box(session, box_id)
    info = await box_update_json(session, box)
    if info["target"] is None or info["target"] == info["current"]:
        raise HTTPException(400, "This box is already on its target release.")
    box.update_now = True
    provisioning.add_event(
        session, box, "update_now", f"Update to {info['target']} requested", operator
    )
    await session.commit()
    return await box_update_json(session, box)
