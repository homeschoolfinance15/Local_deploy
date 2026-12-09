"""Settings → Access (SPEC §7.2): the client's controls over operator access. Admin only.

Everything here is a box-manager action over the admin socket; boxd itself can't change
SSH, keys or the tunnel.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from boxd.manager_client import ManagerError, ManagerUnavailable
from boxd.ui.deps import require_admin

router = APIRouter(prefix="/access", dependencies=[Depends(require_admin)])


async def _call(request: Request, method: str, params: dict | None = None) -> dict:
    try:
        return await request.app.state.manager.call(method, params)
    except ManagerUnavailable as e:
        raise HTTPException(503, f"The box's system service isn't available: {e}") from e
    except ManagerError as e:
        raise HTTPException(400, str(e)) from e


@router.get("")
async def access_status(request: Request) -> dict:
    """Tunnel, support access, optional components, ``ssh admin@…`` line. ``available``
    is false when box-manager isn't running (e.g. a dev box without the stub)."""
    try:
        status = await request.app.state.manager.call("status")
    except (ManagerUnavailable, ManagerError) as e:
        return {"available": False, "error": str(e)}
    return {"available": True, **status}


class SupportBody(BaseModel):
    action: Literal["grant", "revoke"]


@router.post("/support")
async def support_access(body: SupportBody, request: Request) -> dict:
    return await _call(request, "support_access", body.model_dump())


class TunnelBody(BaseModel):
    action: Literal["connect", "disconnect"]


@router.post("/tunnel")
async def tunnel(body: TunnelBody, request: Request) -> dict:
    return await _call(request, "tunnel", body.model_dump())


class SshPasswordBody(BaseModel):
    password: str = Field(min_length=10, max_length=128)


@router.post("/ssh-password")
async def ssh_password(body: SshPasswordBody, request: Request) -> dict:
    return await _call(request, "set_ssh_password", body.model_dump())


@router.get("/sessions")
async def sessions(request: Request) -> dict:
    return await _call(request, "support_sessions")
