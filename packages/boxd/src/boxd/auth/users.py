"""Web UI users, passwords (argon2) and login sessions (cookie token, stored hashed)."""

import hashlib
import secrets
import time

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.assistants.groups import add_to_power_users
from boxd.db.tables import UISession, User

SESSION_DAYS = 30
MIN_PASSWORD_LEN = 8
MAX_EMAIL_LEN = 254
ROLES = ("admin", "user")

_hasher = PasswordHasher()
# Verified against when the email is unknown, so a login takes the same time either way.
_DUMMY_HASH = _hasher.hash("not-a-real-password")


def normalize_email(email: str) -> str:
    return email.strip().lower()


def temp_password() -> str:
    """Readable one-time password for setup cards, e.g. ``kq7m-2xfa-9tbe``."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


def check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")


async def create_user(
    session: AsyncSession, email: str, password: str, role: str = "user", must_change: bool = True
) -> User:
    email = normalize_email(email)
    if "@" not in email or len(email) > MAX_EMAIL_LEN:
        raise ValueError("Enter a valid email address.")
    if not email.isascii():  # Chat passes it on in an HTTP header, which is ASCII only
        raise ValueError("Use an email address with plain (ASCII) characters only.")
    if email.endswith(".invalid"):  # boxd's hidden Open WebUI admin lives there (SPEC §13.2)
        raise ValueError("Enter a valid email address.")
    if role not in ROLES:
        raise ValueError(f"Role must be one of {ROLES}.")
    if await session.scalar(select(User.id).where(User.email == email)) is not None:
        raise ValueError(f"A user with email {email} already exists.")
    user = User(
        email=email,
        password_hash=_hasher.hash(password),
        role=role,
        must_change_password=must_change,
    )
    session.add(user)
    await session.flush()
    if role == "admin":
        await add_to_power_users(session, user)
    return user


def verify_password(user: User | None, password: str) -> bool:
    try:
        return _hasher.verify(user.password_hash if user else _DUMMY_HASH, password) and bool(user)
    except (VerificationError, InvalidHashError):
        return False


async def authenticate_user(session: AsyncSession, email: str, password: str) -> User | None:
    user = await get_user_by_email(session, email)
    return user if verify_password(user, password) else None


async def set_password(session: AsyncSession, user: User, new_password: str) -> None:
    """Change a password (clears the must-change flag)."""
    check_password_rules(new_password)
    user.password_hash = _hasher.hash(new_password)
    user.must_change_password = False


async def reset_password(session: AsyncSession, user: User) -> str:
    """Give a user a new temp password (must change at next login) and log them out
    everywhere. Returns the temp password to hand over."""
    password = temp_password()
    user.password_hash = _hasher.hash(password)
    user.must_change_password = True
    await end_all_sessions(session, user)
    return password


async def end_all_sessions(session: AsyncSession, user: User) -> None:
    await session.execute(delete(UISession).where(UISession.user_id == user.id))


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == normalize_email(email)))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def start_session(session: AsyncSession, user: User) -> str:
    """Create a login session; returns the cookie token."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    await session.execute(delete(UISession).where(UISession.expires_at < now))
    session.add(
        UISession(id=_token_hash(token), user_id=user.id, expires_at=now + SESSION_DAYS * 86400)
    )
    return token


async def session_user(session: AsyncSession, token: str) -> User | None:
    row = await session.get(UISession, _token_hash(token))
    if row is None or row.expires_at < time.time():
        return None
    return await session.get(User, row.user_id)


async def end_session(session: AsyncSession, token: str) -> None:
    await session.execute(delete(UISession).where(UISession.id == _token_hash(token)))


async def end_other_sessions(session: AsyncSession, user: User, keep_token: str) -> None:
    await session.execute(
        delete(UISession).where(
            UISession.user_id == user.id, UISession.id != _token_hash(keep_token)
        )
    )
