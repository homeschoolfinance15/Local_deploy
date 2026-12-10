"""``sync_state`` table access and applying a DeviceConfig from the Command Center.

Settings defaults (SPEC §6.1: health sharing, model policy, trace recording for new apps)
follow one rule: the CC's value is applied when it changes, unless the client changed that
setting on the box. A client's choice is never overridden, so the CC can't turn health
sharing back on after the client turned it off.
"""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from boxd.db.kv import get_setting, set_setting
from boxd.db.tables import SyncState
from remote_deploy_shared.catalog import Catalog
from remote_deploy_shared.device import KNOWN_FLAGS, DeviceConfig

log = logging.getLogger("boxd.sync")

CONFIG = "config"  # last DeviceConfig received (JSON)
ETAG = "config_etag"
APPLIED = "applied_settings"  # settings values last applied from the CC
CLIENT_SET = "client_set_settings"  # settings the client changed on the box
CATALOG = "catalog"  # the CC's published model catalog, once fetched (JSON)

# DeviceConfig.settings field → box.db settings key
SETTING_KEYS = {
    "metrics_enabled": "metrics_enabled",
    "model_policy": "model_policy",
    "trace_recording": "trace_recording_default",
}


async def get_state(session: AsyncSession, key: str, default: Any = None) -> Any:
    row = await session.get(SyncState, key)
    return default if row is None else row.value_json


async def set_state(session: AsyncSession, key: str, value: Any) -> None:
    await session.merge(SyncState(key=key, value_json=value))


async def mark_client_set(session: AsyncSession, *fields: str) -> None:
    """The client changed these settings in the control panel: the CC no longer sets them."""
    owned = set(await get_state(session, CLIENT_SET, []))
    if not owned.issuperset(fields):
        await set_state(session, CLIENT_SET, sorted(owned | set(fields)))


def known_flags(flags: dict[str, bool]) -> dict[str, bool]:
    """The feature flags this box knows (ARCHITECTURE §3.8: unknown flags are ignored)."""
    return {k: v for k, v in flags.items() if k in KNOWN_FLAGS}


async def apply_config(session: AsyncSession, config: DeviceConfig) -> list[str]:
    """Store the config and apply changed settings defaults. Returns the settings changed."""
    config = config.model_copy(update={"flags": known_flags(config.flags)})
    await set_state(session, CONFIG, config.model_dump(mode="json"))
    if not config.assigned:  # unassigned machine: nothing chosen for it yet
        return []
    applied: dict[str, Any] = await get_state(session, APPLIED, {})
    owned = set(await get_state(session, CLIENT_SET, []))
    changed = []
    for field, key in SETTING_KEYS.items():
        desired = getattr(config.settings, field)
        if field in owned or (field in applied and applied[field] == desired):
            continue
        if await get_setting(session, key) != desired:
            await set_setting(session, key, desired)
            changed.append(field)
        applied[field] = desired
    await set_state(session, APPLIED, applied)
    return changed


async def current_config(session: AsyncSession) -> DeviceConfig | None:
    raw = await get_state(session, CONFIG)
    return DeviceConfig.model_validate(raw) if raw else None


async def stored_catalog(session: AsyncSession) -> Catalog | None:
    """The catalog last fetched from the CC (None: still on the seed catalog)."""
    raw = await get_state(session, CATALOG)
    if not raw:
        return None
    try:
        return Catalog.model_validate(raw)
    except ValueError:  # written by an older boxd: refetched on the next config check
        log.warning("stored catalog is unreadable; using the seed catalog")
        return None


def effective_flags(config: DeviceConfig | None) -> dict[str, bool]:
    """Known feature flags (default on) with the CC's values applied."""
    return {name: True for name in KNOWN_FLAGS} | (known_flags(config.flags) if config else {})
