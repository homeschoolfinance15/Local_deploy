"""Boxes: Fleet list and detail, New box wizard backend, claim codes, revoke, setup card."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import catalog as cc_catalog
from cc_api import fleet, provisioning
from cc_api.db import utcnow
from cc_api.db.tables import Box, BoxConfigRow, BoxEvent, Client, Operator
from cc_api.deps import current_operator, db_session
from cc_api.provisioning import BoxSpecIn, PlannedHardware
from cc_api.qr import qr_svg
from remote_deploy_shared.catalog import Category, fit, model_memory_budget
from remote_deploy_shared.device import KNOWN_FLAGS, ModelPlan
from remote_deploy_shared.hardware import HardwareProfile
from remote_deploy_shared.machines import MACHINE_LABELS, MachineType

router = APIRouter(dependencies=[Depends(current_operator)])


def hardware_summary(hw: dict[str, Any] | None) -> dict[str, Any] | None:
    if not hw:
        return None
    p = HardwareProfile.model_validate(hw)
    return {
        "platform": p.engine_platform_key,
        "gpu_names": p.gpu_names,
        "memory_bytes": p.model_memory_bytes,
        "memory_kind": "unified"
        if p.unified_memory
        else ("vram" if p.dedicated_gpu_memory else "ram"),
        "ram_bytes": p.ram_bytes,
        "cpu_model": p.cpu_model,
    }


def box_json(box: Box, client: Client | None) -> dict[str, Any]:
    now = utcnow()
    return {
        "id": box.id,
        "device_id": box.device_id,
        "name": box.name,
        "client": {"id": client.id, "name": client.name} if client else None,
        "machine_type": box.machine_type,
        "status": box.status,
        # Assigning needs the code shown on the machine's screen (never sent here).
        "assign_code_required": box.status == "unassigned",
        "install_result": box.install_result,
        "connection": fleet.connection(box, now),
        "metrics_enabled": box.metrics_enabled,
        "last_seen_at": box.last_seen_at.isoformat() if box.last_seen_at else None,
        "last_heartbeat_at": box.last_heartbeat_at.isoformat() if box.last_heartbeat_at else None,
        "versions": box.versions,
        "hardware": hardware_summary(box.hardware),
        "summary": fleet.summary(box.latest_heartbeat),
        "alerts": fleet.alerts(box, now),
    }


async def _get_box(session: AsyncSession, box_id: int) -> Box:
    box = await session.get(Box, box_id)
    if box is None:
        raise HTTPException(404, "No such box.")
    return box


def install_command(request: Request, code: str) -> str:
    return f"curl -fsSL {request.app.state.settings.get_url} | sudo sh -s -- {code}"


@router.get("/boxes")
async def list_boxes(
    client_id: int | None = None, session: AsyncSession = Depends(db_session)
) -> list[dict[str, Any]]:
    stmt = select(Box, Client).outerjoin(Client, Box.client_id == Client.id)
    if client_id is not None:
        stmt = stmt.where(Box.client_id == client_id)
    rows = (await session.execute(stmt.order_by(Box.name.is_(None).desc(), Box.name))).all()
    return [box_json(box, client) for box, client in rows]


@router.get("/boxes/{box_id}")
async def get_box(
    box_id: int, request: Request, session: AsyncSession = Depends(db_session)
) -> dict[str, Any]:
    box = await _get_box(session, box_id)
    client = await session.get(Client, box.client_id) if box.client_id else None
    row = await session.get(BoxConfigRow, box.id)
    code = await provisioning.active_claim_code(session, box.id)
    return box_json(box, client) | {
        "hardware_profile": box.hardware,
        "hostname": box.hostname,
        "install_steps": box.install_steps,
        "notes": box.notes,
        "created_at": box.created_at.isoformat(),
        "enrolled_at": box.enrolled_at.isoformat() if box.enrolled_at else None,
        "revoked_at": box.revoked_at.isoformat() if box.revoked_at else None,
        "latest_heartbeat": box.latest_heartbeat,
        "config": None
        if row is None
        else {
            "version": row.version,
            "spec": row.spec,
            "has_secrets": bool(row.secrets),
            "has_wifi_password": bool((row.secrets or {}).get("wifi_password")),
            "updated_at": row.updated_at.isoformat(),
        },
        "claim_code": None
        if code is None
        else {
            "code": code.code,
            "expires_at": code.expires_at.isoformat(),
            "install_command": install_command(request, code.code),
        },
    }


@router.get("/boxes/{box_id}/metrics")
async def box_metrics(
    box_id: int, hours: int = 24, session: AsyncSession = Depends(db_session)
) -> dict[str, Any]:
    await _get_box(session, box_id)
    return await fleet.metric_series(session, box_id, max(1, min(hours, 24 * 30)))


@router.get("/boxes/{box_id}/events")
async def box_events(box_id: int, session: AsyncSession = Depends(db_session)) -> list[dict]:
    await _get_box(session, box_id)
    rows = await session.execute(
        select(BoxEvent, Operator.email)
        .outerjoin(Operator, BoxEvent.operator_id == Operator.id)
        .where(BoxEvent.box_id == box_id)
        .order_by(BoxEvent.at.desc(), BoxEvent.id.desc())
        .limit(100)
    )
    return [
        {"at": e.at.isoformat(), "kind": e.kind, "message": e.message, "operator": email}
        for e, email in rows
    ]


# ── wizard ───────────────────────────────────────────────────────────────────


@router.get("/wizard/options")
async def wizard_options(
    request: Request, session: AsyncSession = Depends(db_session)
) -> dict[str, Any]:
    catalog = await cc_catalog.published(session)
    return {
        "machine_types": [{"id": m.value, "label": MACHINE_LABELS[m]} for m in MachineType],
        "catalog_version": catalog.version,
        "catalog_defaults": catalog.defaults,
        "flags": KNOWN_FLAGS,
        "get_url": request.app.state.settings.get_url,
    }


class PlanBody(BaseModel):
    machine_type: MachineType
    planned: PlannedHardware = Field(default_factory=PlannedHardware)
    box_id: int | None = None  # use an enrolled machine's real hardware
    models: ModelPlan | None = None


@router.post("/wizard/plan")
async def wizard_plan(
    body: PlanBody, request: Request, session: AsyncSession = Depends(db_session)
) -> dict[str, Any]:
    """Catalog entries with fit for this machine, the memory/disk budget, suggestions,
    and (with ``models``) the same checks Create runs."""
    catalog = await cc_catalog.published(session)
    box = await session.get(Box, body.box_id) if body.box_id else None
    spec = provisioning.BoxSpec(
        machine_type=body.machine_type,
        planned=body.planned,
        admin_email="x@example.com",
        models=ModelPlan(),
    )
    hw = provisioning.planning_hardware(spec, box)
    entries = []
    for e in catalog.entries:
        result = fit(e, hw)
        entries.append(e.model_dump(mode="json") | {"fit": result.fit, "fit_reason": result.reason})
    suggested = {
        c.value: (s.ref if (s := catalog.suggested_default(c, hw)) else None) for c in Category
    }
    out: dict[str, Any] = {
        "hardware": hw.model_dump(mode="json"),
        "real_hardware": bool(box and box.hardware),
        "memory_budget_bytes": model_memory_budget(hw),
        "disk_free_bytes": hw.disk_free_bytes,
        "entries": entries,
        "suggested": suggested,
    }
    if body.models is not None:
        errors, warnings = provisioning.check_models(body.models, hw, catalog)
        out["check"] = {"errors": errors, "warnings": warnings}
    return out


@router.post("/boxes", status_code=201)
async def create_box(
    body: BoxSpecIn,
    request: Request,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict[str, Any]:
    box, code, warnings = await provisioning.create_box(
        session,
        body,
        await cc_catalog.published(session),
        op,
        request.app.state.settings.claim_code_days,
    )
    await session.commit()
    return {
        "box": await get_box(box.id, request, session),
        "claim_code": code.code,
        "warnings": warnings,
    }


@router.put("/boxes/{box_id}/config")
async def update_box_config(
    box_id: int,
    body: BoxSpecIn,
    request: Request,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict[str, Any]:
    box = await _get_box(session, box_id)
    catalog = await cc_catalog.published(session)
    if box.status == "unassigned":
        warnings = await provisioning.assign_box(session, box, body, catalog, op)
    else:
        warnings = await provisioning.update_config(session, box, body, catalog, op)
        provisioning.add_event(session, box, "config_changed", "Configuration changed", op)
    await session.commit()
    return {"box": await get_box(box.id, request, session), "warnings": warnings}


@router.post("/boxes/{box_id}/claim-code")
async def regenerate_claim_code(
    box_id: int,
    request: Request,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict[str, Any]:
    """New claim code (also how a revoked or reinstalled box re-enrolls)."""
    box = await _get_box(session, box_id)
    if box.client_id is None or await session.get(BoxConfigRow, box.id) is None:
        raise HTTPException(400, "Assign this machine to a client first.")
    client = await session.get(Client, box.client_id)
    code = await provisioning.new_claim_code(
        session, box, client, request.app.state.settings.claim_code_days
    )
    await provisioning.ensure_temp_password(session, box)
    provisioning.add_event(session, box, "claim_code", "New claim code", op)
    await session.commit()
    return {"code": code.code, "expires_at": code.expires_at.isoformat(),
            "install_command": install_command(request, code.code)}  # fmt: skip


@router.post("/boxes/{box_id}/revoke")
async def revoke_box(
    box_id: int,
    request: Request,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict[str, Any]:
    box = await _get_box(session, box_id)
    await provisioning.revoke(session, box, op)
    await session.commit()
    return await get_box(box.id, request, session)


@router.delete("/boxes/{box_id}")
async def delete_box(box_id: int, session: AsyncSession = Depends(db_session)) -> dict:
    box = await _get_box(session, box_id)
    if box.device_token_hash is not None:
        raise HTTPException(400, "Revoke the box's device token before deleting it.")
    await session.delete(box)
    await session.commit()
    return {"deleted": box.name or box.device_id}


class NotesBody(BaseModel):
    notes: str


@router.put("/boxes/{box_id}/notes")
async def set_notes(
    box_id: int, body: NotesBody, session: AsyncSession = Depends(db_session)
) -> dict:
    box = await _get_box(session, box_id)
    box.notes = body.notes
    await session.commit()
    return {"notes": box.notes}


@router.get("/boxes/{box_id}/card")
async def setup_card(box_id: int, session: AsyncSession = Depends(db_session)) -> dict[str, Any]:
    """Setup card + sticker (SPEC §6.1): name, URLs, QR, admin email, temp password
    (until the box reports Ready; the CC deletes it then)."""
    box = await _get_box(session, box_id)
    row = await session.get(BoxConfigRow, box.id)
    client = await session.get(Client, box.client_id) if box.client_id else None
    if row is None or client is None or not box.name:
        raise HTTPException(400, "This machine isn't configured yet.")
    spec = provisioning.BoxSpec.model_validate(row.spec)
    url = f"http://{box.name}.local"
    return {
        "box_name": box.name,
        "client_name": client.name,
        "url": url,
        "chat_url": f"{url}:3000",
        "qr_svg": qr_svg(url, scale=5),
        "admin_email": spec.admin_email,
        "admin_temp_password": (row.secrets or {}).get("admin_temp_password"),
        "wifi_ssid": spec.wifi_ssid,
    }
