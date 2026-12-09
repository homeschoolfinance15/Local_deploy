"""What's new (SPEC §11.4, §13): the installed release's notes after an update.

box-manager (root) installed the release and keeps its signed notes; boxd reads them from
its status. The control panel shows a one-time banner to each admin after an update.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import User
from boxd.manager_client import ManagerError, ManagerUnavailable
from boxd.ui.deps import db_session, require_admin

router = APIRouter(dependencies=[Depends(require_admin)])
SEEN = "whats_new_seen"  # {user id: release whose notes they dismissed}


async def _release(request: Request) -> dict:
    try:
        st = await request.app.state.manager.status()
    except (ManagerUnavailable, ManagerError):
        return {"release": None, "notes": "", "updated_at": None}
    return {
        "release": st.release,
        "notes": st.release_notes,
        "updated_at": st.updated_at.isoformat() if st.updated_at else None,
    }


@router.get("/whats-new")
async def whats_new(
    request: Request,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(db_session),
) -> dict:
    info = await _release(request)
    seen = (await get_setting(session, SEEN)).get(str(user.id))
    # A banner only after an update (not on a fresh install), once per admin and release.
    info["unseen"] = bool(info["release"] and info["updated_at"] and seen != info["release"])
    return info


@router.post("/whats-new/seen")
async def mark_seen(
    request: Request,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(db_session),
) -> dict:
    info = await _release(request)
    seen = dict(await get_setting(session, SEEN))
    if info["release"]:
        seen[str(user.id)] = info["release"]
        await set_setting(session, SEEN, seen)
        await session.commit()
    return {"ok": True}
