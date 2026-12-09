"""Login, logout, current user, change password (first-run flow: SPEC §13)."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.auth.users import (
    MAX_EMAIL_LEN,
    SESSION_DAYS,
    authenticate_user,
    end_other_sessions,
    end_session,
    normalize_email,
    set_password,
    start_session,
    verify_password,
)
from boxd.db.tables import User
from boxd.ui.deps import SESSION_COOKIE, any_logged_in_user, db_session
from remote_deploy_shared.ratelimit import RateLimiter, ip_key

router = APIRouter()

# Brute-force brakes on failed logins (in memory, reset on restart). Slots are reserved
# before anything is awaited, so a burst of parallel guesses can't all be evaluated, and
# given back when the login succeeds. Mostly keyed per (email, client address), so
# someone guessing from one machine can't lock the real person out from theirs; the
# per-address and looser per-email caps stop spraying many emails or many machines.
FAILURE_WINDOW = 15 * 60
MAX_FAILURES = 5  # per email and client address
pair_failures = RateLimiter(MAX_FAILURES, FAILURE_WINDOW)
ip_failures = RateLimiter(30, FAILURE_WINDOW)
email_failures = RateLimiter(50, FAILURE_WINDOW)
LIMITERS = (pair_failures, ip_failures, email_failures)


def _limit_keys(email: str, request: Request) -> tuple[str, str, str]:
    """Keys for :data:`LIMITERS`, in the same order."""
    ip = ip_key(request.client.host if request.client else None)
    return f"{email}|{ip}", ip, email


def _reserve_attempt(keys: tuple[str, str, str]) -> bool:
    """Count one attempt on every limiter, or none if any is full. Synchronous."""
    if any(limiter.blocked(key) for limiter, key in zip(LIMITERS, keys, strict=True)):
        return False
    for limiter, key in zip(LIMITERS, keys, strict=True):
        limiter.attempt(key)
    return True


def user_json(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "must_change_password": user.must_change_password,
    }


class LoginBody(BaseModel):
    email: str = Field(max_length=MAX_EMAIL_LEN)
    password: str = Field(max_length=1024)


@router.post("/login")
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(db_session),
) -> dict:
    keys = _limit_keys(normalize_email(body.email), request)
    if not _reserve_attempt(keys):  # before any await: see LIMITERS
        raise HTTPException(429, "Too many failed attempts. Wait 15 minutes and try again.")
    user = await authenticate_user(session, body.email, body.password)
    if user is None:
        raise HTTPException(401, "Wrong email or password.")
    # Only failures count: give the slots back, and forget this machine's earlier misses.
    pair_failures.clear(keys[0])
    ip_failures.refund(keys[1])
    email_failures.refund(keys[2])
    token = await start_session(session, user)
    await session.commit()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return user_json(user)


@router.post("/logout")
async def logout(
    request: Request, response: Response, session: AsyncSession = Depends(db_session)
) -> dict:
    if token := request.cookies.get(SESSION_COOKIE):
        await end_session(session, token)
        await session.commit()
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/me")
async def me(user: User = Depends(any_logged_in_user)) -> dict:
    return user_json(user)


class PasswordBody(BaseModel):
    current_password: str
    new_password: str


@router.post("/password")
async def change_password(
    body: PasswordBody,
    request: Request,
    user: User = Depends(any_logged_in_user),
    session: AsyncSession = Depends(db_session),
) -> dict:
    user = await session.merge(user)
    if not verify_password(user, body.current_password):
        raise HTTPException(400, "Current password is wrong.")
    if body.new_password == body.current_password:
        raise HTTPException(400, "Choose a new password, not the current one.")
    try:
        await set_password(session, user, body.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await end_other_sessions(session, user, request.cookies[SESSION_COOKIE])
    await session.commit()
    return user_json(user)
