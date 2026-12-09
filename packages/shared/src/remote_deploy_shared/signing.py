"""Release signatures (SPEC §11.1): ed25519 over the exact bytes of a file.

CI signs ``manifest.json`` (and the box-manager checksum files get.sh reads) with the
operator's release key, kept only in a CI secret. box-manager and the Command Center verify
with the public keys below; get.sh carries the same keys as PEM.

Formats (all base64, standard alphabet, one line):
- private key: the 32-byte ed25519 seed (``build/sign.py keygen``; never in the repo)
- public key: the raw 32-byte key
- signature file (``<file>.sig``): the raw 64-byte signature
"""

import base64
import binascii
import hashlib
from collections.abc import Iterable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

SIGNATURE_SUFFIX = ".sig"
MAX_SIGNATURE_FILE = 256  # 88 base64 characters + whitespace

# The operator's release public keys, built into box-manager (and, as PEM, into get.sh).
# More than one during a key rotation. Generate with `uv run build/sign.py keygen`: the
# private half goes into the CI secret RELEASE_SIGNING_KEY, the public half here and in
# installer/get.sh. Empty until the production key exists: then only a key given with
# `box-manager install --release-pubkey` (dev, test container) is trusted.
RELEASE_PUBLIC_KEYS: tuple[str, ...] = ()


class SignatureError(Exception):
    pass


def _b64(value: str | bytes, size: int, what: str) -> bytes:
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (binascii.Error, ValueError) as e:
        raise SignatureError(f"{what} is not valid base64") from e
    if len(raw) != size:
        raise SignatureError(f"{what} must be {size} bytes, got {len(raw)}")
    return raw


def generate() -> tuple[str, str]:
    """A new key pair as ``(private, public)``, both base64."""
    key = Ed25519PrivateKey.generate()
    seed = key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    return base64.b64encode(seed).decode(), public_key(base64.b64encode(seed).decode())


def public_key(private: str) -> str:
    key = Ed25519PrivateKey.from_private_bytes(_b64(private, 32, "private key"))
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def sign(data: bytes, private: str) -> str:
    """The signature-file content for ``data`` (base64 + newline)."""
    key = Ed25519PrivateKey.from_private_bytes(_b64(private, 32, "private key"))
    return base64.b64encode(key.sign(data)).decode() + "\n"


def key_id(public: str) -> str:
    """Short fingerprint for messages and logs."""
    return hashlib.sha256(_b64(public, 32, "public key")).hexdigest()[:16]


def check_public_key(public: str) -> str:
    _b64(public, 32, "public key")
    return public.strip()


def public_pem(public: str) -> str:
    """The same key as a PEM SubjectPublicKeyInfo (what ``openssl pkeyutl`` reads)."""
    key = Ed25519PublicKey.from_public_bytes(_b64(public, 32, "public key"))
    return key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()


def verify(data: bytes, signature: str | bytes, keys: Iterable[str]) -> str:
    """Check ``signature`` (a signature file's content) over ``data`` against each trusted
    key. Returns the matching key's id; raises :class:`SignatureError` otherwise."""
    if len(signature) > MAX_SIGNATURE_FILE:
        raise SignatureError("signature file is too large")
    sig = _b64(signature, 64, "signature")
    keys = list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))
    if not keys:
        raise SignatureError("no release public key is configured, so nothing can be trusted")
    for public in keys:
        key = Ed25519PublicKey.from_public_bytes(_b64(public, 32, "public key"))
        try:
            key.verify(sig, data)
        except InvalidSignature:
            continue
        return key_id(public)
    raise SignatureError("signature doesn't match any trusted release key")
