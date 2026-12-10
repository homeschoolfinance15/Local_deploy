"""Box ↔ Command Center device protocol (SPEC §12, ARCHITECTURE §5 device API).

Every device request carries ``X-Protocol-Version`` (PROTOCOL_VERSION) and, after
enrollment, ``Authorization: Bearer <device token>``. The box always initiates; the CC can
only state desired configuration, never run commands.
"""

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from remote_deploy_shared.catalog import Category, is_valid_model_ref
from remote_deploy_shared.hardware import MAX_GPUS, HardwareProfile, clipped
from remote_deploy_shared.machines import MachineType, is_valid_box_name

# Bump when a change is not backwards compatible (removed/renamed fields, changed meaning).
PROTOCOL_VERSION = 1
PROTOCOL_HEADER = "X-Protocol-Version"
# Sent with every config pull (the always-on channel): the box's version and whether the
# client shares health info. Lets the CC show "Reporting off" instead of "offline".
BOX_VERSION_HEADER = "X-Box-Version"
METRICS_HEADER = "X-Box-Metrics"

ModelPolicyName = Literal["default_only", "any_installed"]

# Size limits (both directions): a box never stores an unbounded config from the CC, and
# the CC never stores an unbounded report from a box. Free text a box reports is truncated
# (``clipped``) so an odd value never breaks the sender; everything else is rejected.
MAX_VERSION_LEN = 40  # also the X-Box-Version header
MAX_FLAGS = 64
MAX_SUPPORT_KEYS = 64
MAX_PRELOAD = 64
Version = clipped(MAX_VERSION_LEN)
ShortText = clipped(200)
Message = clipped(500)
FlagName = Annotated[str, StringConstraints(min_length=1, max_length=64)]
# Feature flags: ``{name: on}``, at most MAX_FLAGS.
Flags = Annotated[dict[FlagName, bool], Field(max_length=MAX_FLAGS)]
# One OpenSSH public key line: type, base64 key, optional comment. No options in front
# (``command=…``, ``from=…``) and no line breaks or control characters: a box writes these
# into sshd's key files for the support accounts, so a malformed or hostile line from the
# CC must never add options or extra keys there. Checked with ``fullmatch`` (``$`` would
# accept a trailing newline).
SSH_KEY_RE = re.compile(
    r"(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|"
    r"sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/=]{40,}( [^\x00-\x08\x0a-\x1f\x7f]{0,200})?"
)


def is_ssh_public_key(line: str) -> bool:
    return SSH_KEY_RE.fullmatch(line) is not None


def _check_ssh_key(value: str) -> str:
    if not is_ssh_public_key(value):
        raise ValueError("not a single SSH public key line (type, key, optional comment)")
    return value


SshKey = Annotated[str, StringConstraints(max_length=4096), AfterValidator(_check_ssh_key)]


class ComponentVersions(BaseModel):
    """Installed versions; ``None`` = not installed / unknown."""

    release: Version | None = None
    boxd: Version | None = None
    box_manager: Version | None = None
    open_webui: Version | None = None
    ollama: Version | None = None


# ── configuration ────────────────────────────────────────────────────────────


class ModelPlan(BaseModel):
    """Models downloaded at install (on the bench's fast internet) and the default per
    category (which becomes the alias target)."""

    preload: list[str] = Field(default_factory=list, max_length=MAX_PRELOAD)
    defaults: dict[Category, str] = Field(default_factory=dict)

    @field_validator("preload")
    @classmethod
    def _refs(cls, v: list[str]) -> list[str]:
        for ref in v:
            if not is_valid_model_ref(ref):
                raise ValueError(f"not a valid model reference: {ref!r}")
        return list(dict.fromkeys(v))

    @model_validator(mode="after")
    def _defaults_are_preloaded(self) -> "ModelPlan":
        for category, ref in self.defaults.items():
            if ref not in self.preload:
                raise ValueError(f"default {category} model {ref} is not in the preload list")
        return self


class BoxSettings(BaseModel):
    """Operator-chosen defaults for client-changeable settings (SPEC §6.1). The box applies
    a changed default only where the client hasn't changed the setting itself."""

    metrics_enabled: bool = True  # "Share health info"
    trace_recording: bool = True  # default for new apps
    model_policy: ModelPolicyName = "default_only"
    support_access: bool = False  # operator's SSH key installed at order time (milestone 6)


class UpdateWindow(BaseModel):
    """Local time window in which box-manager may apply updates (milestone 7)."""

    start: str = Field(default="02:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(default="05:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(default="UTC", max_length=64)


class UpdatePolicy(BaseModel):
    channel: Literal["stable", "beta", "lab"] = "stable"
    window: UpdateWindow = Field(default_factory=UpdateWindow)


class WifiConfig(BaseModel):
    ssid: str = Field(min_length=1, max_length=32)
    password: str = Field(default="", max_length=63)


class BoxConfig(BaseModel):
    """Everything box-manager needs to set a box up. Sent once, in the enroll response.

    Secrets (``admin_temp_password``, ``wifi.password``) are wiped from the CC when the box
    reports Ready; a re-enroll after that gets them as ``None`` / empty.
    """

    config_version: int
    box_name: str
    client_name: str = Field(max_length=200)
    machine_type: MachineType
    admin_email: str = Field(max_length=254)
    admin_temp_password: str | None = Field(default=None, max_length=64)
    models: ModelPlan = Field(default_factory=ModelPlan)
    wifi: WifiConfig | None = None
    settings: BoxSettings = Field(default_factory=BoxSettings)
    updates: UpdatePolicy = Field(default_factory=UpdatePolicy)
    flags: Flags = Field(default_factory=dict)
    # The operator's SSH public keys (not secret). Installed for support / support-ro only
    # while the client grants support access (SPEC §7.2); refreshed by the update check-in.
    support_keys: list[SshKey] = Field(default_factory=list, max_length=MAX_SUPPORT_KEYS)

    @field_validator("box_name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not is_valid_box_name(v):
            raise ValueError("box name must be lowercase letters, digits and dashes")
        return v


# Feature flags the box knows (boxd drops unknown flags before storing the config). Default: on.
KNOWN_FLAGS: dict[str, str] = {
    "chat": "Open Chat link in the control panel",
    "training_data": "Training data page",
}


class DeviceConfig(BaseModel):
    """``GET /device/config``: the safe, schema-validated subset boxd applies at runtime.

    ``assigned`` is false for an unassigned machine (generic USB) until the operator
    assigns it to a client; all other fields are then defaults.
    """

    assigned: bool = True
    config_version: int = 0
    box_name: str | None = Field(default=None, max_length=63)
    client_name: str | None = Field(default=None, max_length=200)
    flags: Flags = Field(default_factory=dict)
    catalog_version: str | None = Field(default=None, max_length=64)
    settings: BoxSettings = Field(default_factory=BoxSettings)
    updates: UpdatePolicy = Field(default_factory=UpdatePolicy)
    heartbeat_interval_s: int = Field(default=60, ge=15, le=3600)


# ── enrollment & install ─────────────────────────────────────────────────────


class EnrollRequest(BaseModel):
    """Sent by box-manager at install. Exactly one of ``claim_code`` (a box configured in
    the wizard) or ``enrollment_key`` (generic USB: joins as an unassigned machine)."""

    claim_code: str | None = Field(default=None, max_length=64)
    enrollment_key: str | None = Field(default=None, max_length=256)
    hardware: HardwareProfile
    hostname: clipped(253) = ""
    versions: ComponentVersions = Field(default_factory=ComponentVersions)

    @model_validator(mode="after")
    def _one_credential(self) -> "EnrollRequest":
        if bool(self.claim_code) == bool(self.enrollment_key):
            raise ValueError("send exactly one of claim_code or enrollment_key")
        return self


class TailscaleJoin(BaseModel):
    """One-time, pre-authorized key to join the operator's tailnet (SPEC §6.3 step 6)."""

    auth_key: str = Field(max_length=512)
    hostname: str = Field(max_length=63)
    tags: list[Annotated[str, StringConstraints(max_length=64)]] = Field(
        default_factory=lambda: ["tag:box"], max_length=16
    )
    login_server: str | None = Field(default=None, max_length=512)  # None = Tailscale's


class RemoteAccessResponse(BaseModel):
    """``POST /device/remote-access``: box-manager asks for a fresh Tailscale key when
    remote access isn't set up yet (retried in the background, SPEC §6.3)."""

    tailscale: TailscaleJoin | None = None
    error: Message | None = None  # why not (no credentials in the CC, rate limited…)


class EnrollResponse(BaseModel):
    device_id: str = Field(max_length=64)
    device_token: str = Field(max_length=128)  # shown once; the CC keeps only its hash
    config: BoxConfig | None = None  # None while the machine is unassigned
    tailscale: TailscaleJoin | None = None
    # Why remote access isn't set up (an optional step: never aborts the install).
    tailscale_error: Message | None = None
    warnings: list[Message] = Field(default_factory=list, max_length=200)
    # Unassigned machines (USB enrollment key) only: a short code the box shows on its
    # console / status screen. The operator types it when assigning the machine, which
    # proves they're assigning the machine on their bench, not a look-alike enrolled by
    # someone else with a leaked USB key.
    assign_code: str | None = Field(default=None, max_length=16)


class StepStatus(StrEnum):
    running = "running"
    ok = "ok"
    warning = "warning"
    failed = "failed"
    skipped = "skipped"


class InstallResult(StrEnum):
    ready = "ready"
    ready_with_warnings = "ready_with_warnings"
    failed = "failed"


class InstallProgress(BaseModel):
    """``POST /device/progress``: one install step's status, or the final ``result``."""

    step: str = Field(min_length=1, max_length=64)
    status: StepStatus
    message: clipped(2000) = ""
    required: bool = False
    result: InstallResult | None = None


# ── heartbeat ────────────────────────────────────────────────────────────────


class GpuUsage(BaseModel):
    name: ShortText
    util_percent: float | None = None
    memory_used_bytes: int | None = None
    memory_total_bytes: int | None = None
    temperature_c: float | None = None
    error: Message | None = None  # e.g. nvidia-smi failing: raises a GPU alert in the CC


class LoadedModel(BaseModel):
    name: ShortText
    size_bytes: int = 0


class RequestStats(BaseModel):
    """Gateway traffic since the previous heartbeat (counts only, never content)."""

    window_s: int = 0
    count: int = 0
    errors: int = 0
    p50_ms: int | None = None
    p95_ms: int | None = None


class TunnelStatus(StrEnum):
    connected = "connected"
    off = "off"
    not_set_up = "not_set_up"
    unknown = "unknown"


class SupportAccess(StrEnum):
    granted = "granted"
    revoked = "revoked"
    unknown = "unknown"


class AddonHeartbeat(BaseModel):
    """One installed add-on in the heartbeat (SPEC §19.2)."""

    id: clipped(40)
    version: clipped(48)
    status: clipped(16)


MAX_ADDONS = 100


class Heartbeat(BaseModel):
    """``POST /device/heartbeat`` (SPEC §12.2), only while the client shares health info.

    Health numbers only: never prompts, responses, chats, traces or documents.
    """

    sent_at: datetime
    versions: ComponentVersions = Field(default_factory=ComponentVersions)
    uptime_s: int = 0
    cpu_percent: float = 0
    ram_total_bytes: int = 0
    ram_used_bytes: int = 0
    gpus: list[GpuUsage] = Field(default_factory=list, max_length=MAX_GPUS)
    disk_total_bytes: int = 0
    disk_used_bytes: int = 0
    engine_ok: bool = True
    engine_version: Version | None = None
    engine_error: Message | None = None
    loaded_models: list[LoadedModel] = Field(default_factory=list, max_length=64)
    # alias → model
    default_models: dict[clipped(64), ShortText] = Field(default_factory=dict, max_length=32)
    installed_models: int = 0
    requests: RequestStats = Field(default_factory=RequestStats)
    trace_storage_bytes: int = 0
    lan_ip: clipped(64) | None = None
    tunnel: TunnelStatus = TunnelStatus.unknown
    support_access: SupportAccess = SupportAccess.unknown
    addons: list[AddonHeartbeat] = Field(default_factory=list, max_length=MAX_ADDONS)

    @property
    def disk_percent(self) -> float:
        return 100 * self.disk_used_bytes / self.disk_total_bytes if self.disk_total_bytes else 0


class HeartbeatAck(BaseModel):
    # The current DeviceConfig ETag: when it differs from the box's, it pulls right away.
    config_etag: str
    heartbeat_interval_s: int = 60


# ── updates (milestone 7) ────────────────────────────────────────────────────


class UpdateState(StrEnum):
    downloading = "downloading"  # fetching + checking the release (nothing touched yet)
    applying = "applying"  # services stopped, versions switched, health checks running
    ok = "ok"
    failed = "failed"  # didn't get as far as changing anything (download, signature, disk)
    rolled_back = "rolled_back"  # changed, failed its health checks, put back as it was


class UpdateReport(BaseModel):
    """box-manager's latest update attempt, sent with every check-in."""

    release: Version
    state: UpdateState
    message: Message = ""
    at: datetime


class CheckinRequest(BaseModel):
    versions: ComponentVersions  # box ID (from the token) + versions only (SPEC §12.2)
    update: UpdateReport | None = None


class CheckinResponse(BaseModel):
    desired_release: str | None = Field(default=None, max_length=64)  # None = stay put
    manifest_url: str | None = Field(default=None, max_length=2048)
    signature_url: str | None = Field(default=None, max_length=2048)
    window: UpdateWindow | None = None  # None = any time
    update_now: bool = False  # the operator pressed "Update now": ignore the window once
    # Current operator SSH keys (none for unassigned machines).
    support_keys: list[SshKey] = Field(default_factory=list, max_length=MAX_SUPPORT_KEYS)
