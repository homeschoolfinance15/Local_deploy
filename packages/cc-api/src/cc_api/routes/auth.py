"""Operator login, logout, password, TOTP 2FA setup."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api import totp
from cc_api.auth import (
    MAX_EMAIL_LEN,
    MAX_PASSWORD_LEN,
    TotpRequired,
    authenticate,
    end_session,
    end_sessions,
    normalize_email,
    set_password,
    start_session,
    verify_password,
)
from cc_api.db.tables import Operator
from cc_api.deps import SESSION_COOKIE, any_operator, client_ip, current_operator, db_session
from cc_api.qr import qr_svg
from remote_deploy_shared.ratelimit import RateLimiter

router = APIRouter()
# Login guessing brakes (15 min windows). Per (email, IP): a guesser is stopped quickly,
# but nobody can lock a known operator out from elsewhere. Per IP: one source can't spray
# many accounts. Per email (looser): bounds guessing spread over many addresses.
LOGIN_WINDOW = 15 * 60
login_failures = RateLimiter(limit=5, window=LOGIN_WINDOW)  # key: "email|ip"
login_ip_attempts = RateLimiter(limit=30, window=LOGIN_WINDOW)  # key: ip
login_email_attempts = RateLimiter(limit=50, window=LOGIN_WINDOW)  # key: email


def operator_json(op: Operator) -> dict:
    return {
        "id": op.id,
        "email": op.email,
        "name": op.name,
        "must_change_password": op.must_change_password,
        "totp_enabled": op.totp_enabled,
    }


class LoginBody(BaseModel):
    email: str = Field(max_length=MAX_EMAIL_LEN)
    password: str = Field(max_length=MAX_PASSWORD_LEN)
    totp: str | None = Field(default=None, max_length=16)


@router.post("/login")
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(db_session),
) -> dict:
    email, ip = normalize_email(body.email), client_ip(request)
    # Reserved before any await (argon2 runs in a thread), so a burst can't all get through;
    # given back below when the attempt turns out fine.
    slots = [
        (login_failures, f"{email}|{ip}"),
        (login_ip_attempts, ip),
        (login_email_attempts, email),
    ]
    taken = []
    for limiter, key in slots:
        if not limiter.attempt(key):
            for lim, k in taken:
                lim.refund(k)
            raise HTTPException(429, "Too many failed attempts. Wait 15 minutes and try again.")
        taken.append((limiter, key))

    def refund() -> None:
        for limiter, key in slots:
            limiter.refund(key)

    try:
        op = await authenticate(session, email, body.password, body.totp)
    except TotpRequired:
        if not body.totp:  # right password, code not asked for yet: not a failure
            refund()
        await session.commit()
        raise HTTPException(
            401, {"code": "totp_required", "message": "Enter the code from your authenticator app."}
        ) from None
    if op is None:
        raise HTTPException(401, "Wrong email or password.")
    refund()
    login_failures.clear(f"{email}|{ip}")
    settings = request.app.state.settings
    token = await start_session(session, op, settings.session_days)
    await session.commit()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_days * 86400,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https" or settings.public_url.startswith("https://"),
    )
    return operator_json(op)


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
async def me(op: Operator = Depends(any_operator)) -> dict:
    return operator_json(op)


class PasswordBody(BaseModel):
    current_password: str = Field(max_length=MAX_PASSWORD_LEN)
    new_password: str = Field(max_length=MAX_PASSWORD_LEN)


@router.post("/password")
async def change_password(
    body: PasswordBody,
    request: Request,
    op: Operator = Depends(any_operator),
    session: AsyncSession = Depends(db_session),
) -> dict:
    op = await session.merge(op)
    if not await verify_password(op, body.current_password):
        raise HTTPException(400, "Current password is wrong.")
    if body.new_password == body.current_password:
        raise HTTPException(400, "Choose a new password, not the current one.")
    try:
        await set_password(op, body.new_password)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    await end_sessions(session, op, keep_token=request.cookies[SESSION_COOKIE])
    await session.commit()
    return operator_json(op)


@router.post("/me/totp/setup")
async def totp_setup(
    op: Operator = Depends(current_operator), session: AsyncSession = Depends(db_session)
) -> dict:
    """Start 2FA setup: a new secret (not active until confirmed with a code)."""
    op = await session.merge(op)
    if op.totp_enabled:
        raise HTTPException(400, "Two-factor login is already on.")
    op.totp_secret = totp.new_secret()
    await session.commit()
    uri = totp.provisioning_uri(op.totp_secret, op.email)
    return {"secret": op.totp_secret, "uri": uri, "qr_svg": qr_svg(uri)}


class CodeBody(BaseModel):
    code: str = Field(max_length=16)


@router.post("/me/totp/enable")
async def totp_enable(
    body: CodeBody,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict:
    op = await session.merge(op)
    if not op.totp_secret:
        raise HTTPException(400, "Start the setup first.")
    step = totp.verify(op.totp_secret, body.code, op.totp_last_step)
    if step is None:
        raise HTTPException(400, "That code is not right. Check the time on your phone.")
    op.totp_enabled = True
    op.totp_last_step = step
    await session.commit()
    return operator_json(op)


class DisableBody(BaseModel):
    password: str = Field(max_length=MAX_PASSWORD_LEN)


@router.post("/me/totp/disable")
async def totp_disable(
    body: DisableBody,
    op: Operator = Depends(current_operator),
    session: AsyncSession = Depends(db_session),
) -> dict:
    op = await session.merge(op)
    if not await verify_password(op, body.password):
        raise HTTPException(400, "Password is wrong.")
    op.totp_enabled = False
    op.totp_secret = None
    await session.commit()
    return operator_json(op)
