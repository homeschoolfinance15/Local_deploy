"""Shared dependencies for /api/ui routes: DB session, logged-in user, admin check, CSRF."""

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.auth.users import session_user
from boxd.db.tables import User

SESSION_COOKIE = "box_session"
CSRF_HEADER = "x-box-ui"


async def db_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.db.session() as session:
        yield session


def csrf_guard(request: Request) -> None:
    """Mutating requests must carry ``X-Box-UI: 1``. Browsers only send custom headers
    cross-site after a CORS preflight, which boxd never approves, so another website
    can't make a logged-in browser change anything here."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(403, "Missing X-Box-UI header.")


async def any_logged_in_user(request: Request, session: AsyncSession = Depends(db_session)) -> User:
    """The logged-in user, even if they still have to change their temp password."""
    token = request.cookies.get(SESSION_COOKIE)
    user = await session_user(session, token) if token else None
    if user is None:
        raise HTTPException(401, "Not logged in.")
    return user


async def current_user(user: User = Depends(any_logged_in_user)) -> User:
    if user.must_change_password:
        raise HTTPException(403, "Change your temporary password first.")
    return user


async def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Only an admin can do this.")
    return user


def resync_chat(request: Request) -> None:
    """Something Open WebUI mirrors changed (groups, members, roles, assistants): bring it
    in line now (SPEC §13.2). Call after the commit."""
    sync = getattr(request.app.state, "owui_sync", None)
    if sync is not None:
        sync.request()
