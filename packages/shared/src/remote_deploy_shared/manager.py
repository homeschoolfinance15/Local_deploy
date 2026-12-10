"""boxd ↔ box-manager admin socket (ARCHITECTURE §4.1).

box-manager (root) listens on a unix socket owned by the ``box`` user (mode 0600). boxd
(unprivileged, network-facing) asks it for the few root-only things the control panel needs.
The method list is a fixed allow-list: there is no "run command".

Wire format: one JSON object per line, JSON-RPC 2.0 style:
    → {"jsonrpc": "2.0", "id": 1, "method": "support_access", "params": {"action": "grant"}}
    ← {"jsonrpc": "2.0", "id": 1, "result": {...}}  |  {"jsonrpc": "2.0", "id": 1,
                                                       "error": {"code": -32000, "message": "…"}}
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from remote_deploy_shared.device import InstallResult, SupportAccess, TunnelStatus, UpdateReport

DEFAULT_SOCKET = "/run/box-manager.sock"

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
ACTION_FAILED = -32000  # the action ran and failed; message is shown to the client

Service = Literal["boxd", "open-webui", "ollama"]  # restartable from the control panel


class ComponentState(StrEnum):
    """Optional install components, as the client's Settings shows them (SPEC §6.3)."""

    ok = "ok"
    not_set_up = "not_set_up"
    failed = "failed"
    off = "off"  # set up, turned off by the client (tunnel)


class ComponentStatus(BaseModel):
    state: ComponentState
    detail: str = ""


class ManagerStatus(BaseModel):
    """``status``: what the control panel's Settings → Access and the heartbeat show."""

    version: str
    install_result: InstallResult | None = None
    tunnel: TunnelStatus = TunnelStatus.not_set_up
    tailscale_ip: str | None = None
    tailscale_name: str | None = None
    support_access: SupportAccess = SupportAccess.revoked
    support_key_available: bool = False  # the CC sent an operator key that can be granted
    components: dict[str, ComponentStatus] = Field(default_factory=dict)  # tailscale, wifi, …
    services: dict[str, str] = Field(default_factory=dict)  # unit → active / failed / …
    ssh_command: str = ""  # "ssh admin@acme-dental.local"
    # Updates (SPEC §11): the installed release, its notes (the control panel's What's new)
    # and the latest update attempt.
    release: str | None = None
    release_notes: str = ""
    updated_at: datetime | None = None  # when the current release was installed by an update
    update: UpdateReport | None = None


class SetSshPassword(BaseModel):
    password: str = Field(min_length=10, max_length=128)


class SetWifi(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str = Field(default="", max_length=63)


class TunnelAction(BaseModel):
    action: Literal["connect", "disconnect"]


class SupportAccessAction(BaseModel):
    action: Literal["grant", "revoke"]


class Restart(BaseModel):
    service: Service


class SupportSession(BaseModel):
    """One SSH login by the operator (support / support-ro), for the client's log."""

    user: str
    from_ip: str = ""
    started_at: datetime
    ended_at: datetime | None = None  # None = still connected
    commands: list[str] = Field(default_factory=list)  # sudo commands (support only)

    @property
    def duration_s(self) -> int | None:
        if self.ended_at is None:
            return None
        return int((self.ended_at - self.started_at).total_seconds())


class SupportSessions(BaseModel):
    sessions: list[SupportSession] = Field(default_factory=list)


class Ok(BaseModel):
    ok: bool = True
    message: str = ""


# ── add-ons (SPEC §19) ──────────────────────────────────────────────────────
AddonIdStr = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,39}$")]
ServiceName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,29}$")]
MAX_ADDON_LOG_LINES = 500


class AddonRuntime(BaseModel):
    """One installed add-on as box-manager runs it."""

    id: AddonIdStr
    version: str = Field(max_length=48)
    status: str = Field(max_length=16)  # installing | updating | running | failed | stopped
    message: str = Field(default="", max_length=500)
    source: Literal["cc", "local"] = "local"
    services: dict[ServiceName, str] = Field(default_factory=dict)  # service → unit state


class AddonsStatus(BaseModel):
    addons: list[AddonRuntime] = Field(default_factory=list)


class AddonRef(BaseModel):
    id: AddonIdStr


class AddonLogsRequest(BaseModel):
    id: AddonIdStr
    service: ServiceName | None = None  # None: every service
    lines: int = Field(default=200, ge=1, le=MAX_ADDON_LOG_LINES)


class AddonLogs(BaseModel):
    services: dict[ServiceName, str] = Field(default_factory=dict)  # service → last lines


class AddonSetEnabled(BaseModel):
    id: AddonIdStr
    on: bool


# method → (params model or None, result model)
METHODS: dict[str, tuple[type[BaseModel] | None, type[BaseModel]]] = {
    "status": (None, ManagerStatus),
    "set_ssh_password": (SetSshPassword, Ok),
    "set_wifi": (SetWifi, Ok),
    "tunnel": (TunnelAction, Ok),
    "support_access": (SupportAccessAction, Ok),
    "support_sessions": (None, SupportSessions),
    "restart": (Restart, Ok),
    # Check in now and apply the release the CC wants, outside the update window. Applies
    # only a signed release the CC already chose: boxctl update --now (SPEC §7.4).
    "update_now": (None, Ok),
    # Add-ons (SPEC §19.2): what runs, logs, restart, turn off/on. Installing and removing
    # are boxctl's and the Command Center's, not the control panel's.
    "addons_status": (None, AddonsStatus),
    "addon_logs": (AddonLogsRequest, AddonLogs),
    "addon_restart": (AddonRef, Ok),
    "addon_set_enabled": (AddonSetEnabled, Ok),
}
