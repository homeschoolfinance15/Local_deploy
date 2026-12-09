"""box-manager's own small state (root only): what the client chose in Settings → Access
and the operator keys from the CC. The system is the source of truth where it can be (the
key files, ``tailscale status``); this keeps what the system can't tell."""

from datetime import datetime

from pydantic import BaseModel, Field

from box_manager import paths
from box_manager.system import System
from remote_deploy_shared.device import UpdateReport


class TailscaleParams(BaseModel):
    """The non-default ``tailscale up`` flags the box joined with. ``tailscale up`` refuses
    to run again unless it repeats them, so "Reconnect tunnel" needs them. Never the key."""

    hostname: str
    tags: list[str] = Field(default_factory=list)
    login_server: str | None = None


class ManagerState(BaseModel):
    support_keys: list[str] = Field(default_factory=list)  # latest from the CC
    support_granted: bool = False  # the client's choice (SPEC §7.2)
    tunnel_disconnected: bool = False  # the client turned the tunnel off
    last_checkin_at: str | None = None
    last_checkin_error: str | None = None
    remote_access_error: str | None = None  # why the background retry has no key yet
    tailscale: TailscaleParams | None = None  # set at join
    # Updates (SPEC §11.3): the latest attempt (sent with every check-in), the retry
    # back-off for a failed release, a pending "update now", and the current release's
    # notes for the control panel's What's new.
    update: UpdateReport | None = None
    update_failures: int = 0  # consecutive failures of update.release
    update_retry_at: datetime | None = None
    update_now: bool = False
    release_notes: str = ""
    updated_at: datetime | None = None


class ManagerStateStore:
    def __init__(self, system: System):
        self.sys = system

    def load(self) -> ManagerState:
        raw = self.sys.read(paths.MANAGER_STATE)
        return ManagerState.model_validate_json(raw) if raw else ManagerState()

    def save(self, state: ManagerState) -> None:
        self.sys.mkdir(paths.STATE, 0o700)
        self.sys.write(paths.MANAGER_STATE, state.model_dump_json(indent=2), 0o600)
