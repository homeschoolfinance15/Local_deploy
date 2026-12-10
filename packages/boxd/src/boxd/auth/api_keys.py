"""App API keys. A key identifies which app is calling (SPEC §8.2, §9.3).

Keys are random 256-bit tokens, so a plain SHA-256 is enough to store them (no salt/KDF
needed, unlike passwords) and lets us look a key up by its hash in one indexed query.
"""

import hashlib
import secrets

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.kv import get_setting
from boxd.db.tables import App

KEY_PREFIX = "sk-box-"
DISPLAY_PREFIX_LEN = len(KEY_PREFIX) + 6

# Presets a person can pick in "Connect an app" (and the CLI).
PRESETS = {"hermes", "openclaw", "other"}
# The built-in app Open WebUI uses. boxd creates it and manages its key (chatgate).
OPEN_WEBUI_PRESET = "open-webui"
# Forms (milestone 8, removed 2026-12-09) recorded their runs under this built-in app. Boxes
# that had it keep it, so those traces stay labelled; its key is never accepted.
FORMS_PRESET = "forms"
# Each add-on's key (SPEC §19.2): created and deleted with the add-on (boxd.addons).
ADDON_PRESET = "addon"
BUILTIN_PRESETS = {OPEN_WEBUI_PRESET, FORMS_PRESET, ADDON_PRESET}


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _set_new_key(app: App) -> str:
    key = generate_key()
    app.key_prefix = key[:DISPLAY_PREFIX_LEN]
    app.key_hash = hash_key(key)
    return key


async def create_app(
    session: AsyncSession, name: str, preset: str = "other", builtin: bool = False
) -> tuple[App, str]:
    """Create an app and return it with its plaintext key (shown once, never stored).

    ``builtin`` allows the presets boxd itself manages (``open-webui``).
    """
    name = name.strip()
    if preset not in PRESETS and not (builtin and preset in BUILTIN_PRESETS):
        raise ValueError(f"unknown preset {preset!r}; expected one of {sorted(PRESETS)}")
    if not name:
        raise ValueError("app name is required")
    await check_name_free(session, name)
    app = App(
        name=name, preset=preset, recording=await get_setting(session, "trace_recording_default")
    )
    key = _set_new_key(app)
    session.add(app)
    await session.flush()
    return app, key


async def check_name_free(session: AsyncSession, name: str, except_id: int | None = None) -> None:
    query = select(App.id).where(App.name == name)
    if except_id is not None:
        query = query.where(App.id != except_id)
    if await session.scalar(query) is not None:
        raise ValueError(f"an app named '{name}' already exists")


def rotate_key(app: App) -> str:
    """Give an app a new key (the old one stops working once committed)."""
    return _set_new_key(app)


def is_builtin(app: App) -> bool:
    return app.preset in BUILTIN_PRESETS


async def authenticate(session: AsyncSession, key: str) -> App | None:
    """Return the enabled app owning ``key``, or None."""
    if not key.startswith(KEY_PREFIX):
        return None
    app = await session.scalar(select(App).where(App.key_hash == hash_key(key)))
    if app is None or app.disabled or app.preset == FORMS_PRESET:
        return None
    return app
