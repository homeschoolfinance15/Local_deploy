"""CC Settings (SPEC §14.1): operator accounts, USB enrollment key, integration status."""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import catalog as cc_catalog
from cc_api import provisioning
from cc_api.auth import create_operator, end_sessions, reset_password, temp_password
from cc_api.db.tables import Operator
from cc_api.deps import current_operator, db_session

router = APIRouter(dependencies=[Depends(current_operator)])


def operator_row(op: Operator) -> dict:
    return {
        "id": op.id,
        "email": op.email,
        "name": op.name,
        "totp_enabled": op.totp_enabled,
        "disabled": op.disabled,
        "must_change_password": op.must_change_password,
        "last_login_at": op.last_login_at.isoformat() if op.last_login_at else None,
    }


@router.get("/operators")
async def list_operators(session: AsyncSession = Depends(db_session)) -> list[dict]:
    return [
        operator_row(o) for o in await session.scalars(select(Operator).order_by(Operator.email))
    ]


class NewOperator(BaseModel):
    email: str
    name: str = ""


@router.post("/operators", status_code=201)
async def add_operator(body: NewOperator, session: AsyncSession = Depends(db_session)) -> dict:
    password = temp_password()
    try:
        op = await create_operator(session, body.email, password, body.name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await session.commit()
    return {"operator": operator_row(op), "temp_password": password}


async def _other(session: AsyncSession, op_id: int, me: Operator, action: str) -> Operator:
    op = await session.get(Operator, op_id)
    if op is None:
        raise HTTPException(404, "No such operator.")
    if op.id == me.id:
        raise HTTPException(400, f"You can't {action} your own account here.")
    return op


@router.post("/operators/{op_id}/reset-password")
async def reset_operator_password(
    op_id: int,
    me: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict:
    op = await _other(session, op_id, me, "reset the password of")
    password = await reset_password(session, op)
    op.totp_enabled, op.totp_secret = False, None  # lost phone: they set 2FA up again
    await session.commit()
    return {"operator": operator_row(op), "temp_password": password}


class DisabledBody(BaseModel):
    disabled: bool


@router.put("/operators/{op_id}/disabled")
async def set_operator_disabled(
    op_id: int,
    body: DisabledBody,
    me: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict:
    op = await _other(session, op_id, me, "disable")
    op.disabled = body.disabled
    if body.disabled:
        await end_sessions(session, op)
    await session.commit()
    return operator_row(op)


@router.get("/settings")
async def cc_settings(request: Request, session: AsyncSession = Depends(db_session)) -> dict:
    state = request.app.state
    s = state.settings
    return {
        "public_url": s.public_url,
        "get_url": s.get_url,
        "placeholder_domain": "<domain>" in s.public_url or "<domain>" in s.get_url,
        "remote_access": {
            "provider": state.remote_access.name,
            "configured": state.remote_access.configured,
            "tailnet": s.tailscale_tailnet if state.remote_access.configured else None,
            "tags": s.tailscale_tags,
        },
        "usb_enrollment_key": await provisioning.usb_key_info(session),
        "support_keys": await provisioning.support_keys(session),
        "catalog_version": await cc_catalog.version(session),
        "claim_code_days": s.claim_code_days,
        "heartbeat_retention_days": s.heartbeat_retention_days,
    }


@router.post("/settings/usb-key")
async def new_usb_key(session: AsyncSession = Depends(db_session)) -> dict:
    """New enrollment key for the generic Ubuntu USB (shown once; the old one stops
    working, so rebuild the USB)."""
    key = await provisioning.rotate_usb_key(session)
    await session.commit()
    return {"key": key}


class SupportKeysBody(BaseModel):
    keys: str = Field(max_length=20000)  # one public key per line


@router.put("/settings/support-keys")
async def put_support_keys(
    body: SupportKeysBody, session: AsyncSession = Depends(db_session)
) -> dict:
    """The operator's SSH public keys. Boxes pick them up at enrollment and on every update
    check-in; a box installs them only while its client grants support access."""
    keys = provisioning.parse_support_keys(body.keys)
    await provisioning.set_support_keys(session, keys)
    await session.commit()
    return {"support_keys": keys}
