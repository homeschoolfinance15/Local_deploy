"""Box-wide settings stored in the ``settings`` table, with defaults."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.tables import Setting

DEFAULTS: dict[str, Any] = {
    "model_policy": "default_only",
    # "Share health info" (SPEC §12.2): heartbeats to the Command Center.
    "metrics_enabled": True,
    # Trace recording for newly created apps (operator default, SPEC §6.1).
    "trace_recording_default": True,
    # Open WebUI's session-signing key. Kept here so it survives a lost env file.
    "open_webui_secret_key": None,
    # What's new: {user id: the release whose notes that admin dismissed}.
    "whats_new_seen": {},
    # Open WebUI sync: which collections boxd shared with which groups (owui_sync).
    "owui_knowledge_grants": {},
}


async def get_setting(session: AsyncSession, key: str) -> Any:
    row = await session.get(Setting, key)
    if row is not None:
        return row.value_json
    if key not in DEFAULTS:
        raise KeyError(key)
    return DEFAULTS[key]


async def set_setting(session: AsyncSession, key: str, value: Any) -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    await session.merge(Setting(key=key, value_json=value))
