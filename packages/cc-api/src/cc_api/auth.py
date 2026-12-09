"""Operator accounts: argon2 passwords, cookie sessions (token stored hashed), TOTP 2FA."""

import asyncio
import hashlib
import secrets
import weakref
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from cc_api import totp
from cc_api.db import utcnow
from cc_api.db.tables import Operator, OperatorSession

MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 1024
MAX_EMAIL_LEN = 254
# argon2 takes ~100 ms of CPU: it runs in worker threads, at most this many at once, so a
# burst of logins can't stall the event loop (and with it the device API).
ARGON2_CONCURRENCY = 4

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("not-a-real-password")
_slots: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _argon2_slots() -> asyncio.Semaphore:
    # One semaphore per event loop (a Semaphore binds to the loop it first waits on).
    loop = asyncio.get_running_loop()
    if (sem := _slots.get(loop)) is None:
        sem = _slots[loop] = asyncio.Semaphore(ARGON2_CONCURRENCY)
    return sem


def normalize_email(email: str) -> str:
    return email.strip().lower()


def temp_password() -> str:
    """Readable one-time password, e.g. ``kq7m-2xfa-9tbe``."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


async def hash_password(password: str) -> str:
    async with _argon2_slots():
        return await asyncio.to_thread(_hasher.hash, password)


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    if len(password) > MAX_PASSWORD_LEN:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_LEN} characters.")


def _verify(hash_: str, password: str) -> bool:
    try:
        return _hasher.verify(hash_, password)
    except (VerificationError, InvalidHashError):
        return False


async def verify_password(op: Operator | None, password: str) -> bool:
    """Constant work whether or not the operator exists (a dummy hash is checked)."""
    async with _argon2_slots():
        ok = await asyncio.to_thread(_verify, op.password_hash if op else _DUMMY_HASH, password)
    return ok and op is not None


async def get_operator_by_email(session: AsyncSession, email: str) -> Operator | None:
    return await session.scalar(select(Operator).where(Operator.email == normalize_email(email)))


async def create_operator(
    session: AsyncSession, email: str, password: str, name: str = "", must_change: bool = True
) -> Operator:
    email = normalize_email(email)
    if "@" not in email:
        raise ValueError("Enter a valid email address.")
    if await get_operator_by_email(session, email) is not None:
        raise ValueError(f"An operator with email {email} already exists.")
    op = Operator(
        email=email,
        name=name.strip(),
        password_hash=await hash_password(password),
        must_change_password=must_change,
    )
    session.add(op)
    await session.flush()
    return op


class TotpRequired(Exception):
    """Password was right; the account has 2FA and no (valid) code was given."""


async def authenticate(
    session: AsyncSession, email: str, password: str, code: str | None = None
) -> Operator | None:
    """The operator if the credentials are right. Raises TotpRequired when the password
    is right but a TOTP code is missing or wrong."""
    op = await get_operator_by_email(session, email)
    if not await verify_password(op, password) or op is None or op.disabled:
        return None
    if op.totp_enabled and op.totp_secret:
        step = totp.verify(op.totp_secret, code or "", op.totp_last_step) if code else None
        if step is None or not await _use_totp_step(session, op, step):
            raise TotpRequired
    return op


async def _use_totp_step(session: AsyncSession, op: Operator, step: int) -> bool:
    """Record ``step`` as used, atomically: of two concurrent logins with the same code
    only one wins (the other's conditional UPDATE matches no row)."""
    result = await session.execute(
        update(Operator)
        .where(Operator.id == op.id, Operator.totp_last_step < step)
        .values(totp_last_step=step)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return False
    set_committed_value(op, "totp_last_step", step)
    return True


async def set_password(op: Operator, new_password: str) -> None:
    check_password_rules(new_password)
    op.password_hash = await hash_password(new_password)
    op.must_change_password = False


async def reset_password(session: AsyncSession, op: Operator) -> str:
    password = temp_password()
    op.password_hash = await hash_password(password)
    op.must_change_password = True
    await end_sessions(session, op)
    return password


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def start_session(session: AsyncSession, op: Operator, days: int) -> str:
    token = secrets.token_urlsafe(32)
    now = utcnow()
    await session.execute(delete(OperatorSession).where(OperatorSession.expires_at < now))
    session.add(
        OperatorSession(
            id=_token_hash(token), operator_id=op.id, expires_at=now + timedelta(days=days)
        )
    )
    op.last_login_at = now
    return token


async def session_operator(session: AsyncSession, token: str) -> Operator | None:
    row = await session.get(OperatorSession, _token_hash(token))
    if row is None or row.expires_at < utcnow():
        return None
    op = await session.get(Operator, row.operator_id)
    return None if op is None or op.disabled else op


async def end_session(session: AsyncSession, token: str) -> None:
    await session.execute(delete(OperatorSession).where(OperatorSession.id == _token_hash(token)))


async def end_sessions(session: AsyncSession, op: Operator, keep_token: str | None = None) -> None:
    stmt = delete(OperatorSession).where(OperatorSession.operator_id == op.id)
    if keep_token:
        stmt = stmt.where(OperatorSession.id != _token_hash(keep_token))
    await session.execute(stmt)
