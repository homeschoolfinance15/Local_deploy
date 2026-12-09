"""TOTP (RFC 6238: SHA-1, 6 digits, 30 s) for operator 2FA. Standard authenticator apps
read the ``otpauth://`` URI from a QR code."""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP = 30
DIGITS = 6
WINDOW = 1  # accept the previous and next code too (clock drift)


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def code_at(secret: str, when: float | None = None) -> str:
    return _code(secret, int((time.time() if when is None else when) // STEP))


def verify(secret: str, code: str, last_step: int = 0, when: float | None = None) -> int | None:
    """The matching time step (store it as ``last_step``), or None. A step at or before
    ``last_step`` is refused, so a code can't be used twice."""
    code = code.strip().replace(" ", "")
    # isascii: "١٢٣٤٥٦".isdigit() is True, and compare_digest refuses non-ASCII str.
    if not (code.isascii() and code.isdigit() and len(code) == DIGITS):
        return None
    now = int((time.time() if when is None else when) // STEP)
    for step in range(now - WINDOW, now + WINDOW + 1):
        if step > last_step and hmac.compare_digest(_code(secret, step), code):
            return step
    return None


def provisioning_uri(secret: str, account: str, issuer: str = "Remote Deploy CC") -> str:
    label = quote(f"{issuer}:{account}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits={DIGITS}"
