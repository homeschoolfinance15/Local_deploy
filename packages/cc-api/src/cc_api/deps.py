"""Shared FastAPI dependencies: DB session, CSRF guard, logged-in operator, client IP."""

from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.auth import session_operator
from cc_api.db.tables import Operator
from remote_deploy_shared.ratelimit import ip_key

SESSION_COOKIE = "cc_session"
CSRF_HEADER = "x-cc-ui"


async def db_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.db.session() as session:
        yield session


def csrf_guard(request: Request) -> None:
    """Mutating /api requests must carry ``X-CC-UI: 1`` (browsers only send custom headers
    cross-site after a CORS preflight, which the CC never approves)."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(403, "Missing X-CC-UI header.")


async def any_operator(request: Request, session: AsyncSession = Depends(db_session)) -> Operator:
    """The logged-in operator, even if they still have to change their temp password."""
    token = request.cookies.get(SESSION_COOKIE)
    op = await session_operator(session, token) if token else None
    if op is None:
        raise HTTPException(401, "Not logged in.")
    return op


async def current_operator(op: Operator = Depends(any_operator)) -> Operator:
    if op.must_change_password:
        raise HTTPException(403, "Change your temporary password first.")
    return op


def client_ip(request: Request) -> str:
    """Rate-limit key for the caller: its IP (IPv6 by /64, see ``ip_key``). uvicorn rewrites
    request.client from X-Forwarded-For for trusted proxies only (forwarded_allow_ips)."""
    return ip_key(request.client.host if request.client else None)
