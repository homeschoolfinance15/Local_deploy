"""Provisioning (SPEC §6): box specs from the New box wizard, claim codes, enrollment,
install progress, and the configs boxes receive.

Flow: wizard → ``create_box`` (pending box + config + claim code) → the machine runs
``get.sh CODE`` → box-manager ``POST /device/enroll`` → ``enroll`` burns the code, issues the
device token and returns the BoxConfig → box-manager reports ``progress`` → Ready (secrets
wiped). Generic-USB machines enroll with the USB enrollment key as *unassigned* and get
their config when the operator assigns them (``assign_box``).
"""

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from cc_api.auth import temp_password
from cc_api.db import utcnow
from cc_api.db.tables import Box, BoxConfigRow, BoxEvent, CCSetting, ClaimCode, Client, Operator
from cc_api.tailscale import RemoteAccessError, RemoteAccessProvider
from remote_deploy_shared.catalog import Catalog, Category, Fit, fit, model_memory_budget
from remote_deploy_shared.device import (
    MAX_FLAGS,
    MAX_SUPPORT_KEYS,
    BoxConfig,
    BoxSettings,
    DeviceConfig,
    EnrollRequest,
    EnrollResponse,
    Flags,
    InstallProgress,
    InstallResult,
    ModelPlan,
    UpdatePolicy,
    WifiConfig,
    is_ssh_public_key,
)
from remote_deploy_shared.hardware import Accelerator, HardwareProfile
from remote_deploy_shared.machines import (
    MachineType,
    guess_machine_type,
    hardware_mismatch,
    is_valid_box_name,
    reference_profile,
)

HEARTBEAT_INTERVAL_S = 60
# Generic-USB machines waiting to be assigned; more enrollments are refused (M18).
MAX_UNASSIGNED = 25
USB_KEY_SETTING = "usb_enrollment_key_hash"
CATALOG_VERSION_SETTING = "catalog_version"
SUPPORT_KEYS_SETTING = "support_ssh_keys"


class ProvisioningError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# ── specs ────────────────────────────────────────────────────────────────────


class PlannedHardware(BaseModel):
    """What the operator says the machine has, for model planning before it exists."""

    memory_gb: int = Field(default=0, ge=0, le=4096)
    vram_gb: int = Field(default=0, ge=0, le=4096)
    accelerator: Accelerator = Accelerator.cuda
    disk_gb: int = Field(default=1000, ge=16, le=100_000)


class BoxSpec(BaseModel):
    """A box's configuration as stored in ``box_configs.spec`` (no secrets)."""

    machine_type: MachineType
    planned: PlannedHardware = Field(default_factory=PlannedHardware)
    admin_email: str = Field(max_length=254)
    models: ModelPlan
    wifi_ssid: str | None = Field(default=None, max_length=32)
    settings: BoxSettings = Field(default_factory=BoxSettings)
    updates: UpdatePolicy = Field(default_factory=UpdatePolicy)
    flags: Flags = Field(default_factory=dict)

    @field_validator("admin_email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
            raise ValueError("enter a valid email address")
        return v


class BoxSpecIn(BoxSpec):
    """New box wizard / edit / assign request."""

    client_id: int | None = None
    new_client_name: str | None = Field(default=None, max_length=200)  # create on the fly
    name: str = Field(max_length=63)
    # Only sent when set or changed; None keeps the stored Wi-Fi password.
    wifi_password: str | None = Field(default=None, max_length=63)
    # Assigning an unassigned machine: the code shown on that machine's screen (required).
    assign_code: str | None = Field(default=None, max_length=32)

    def spec(self) -> BoxSpec:
        return BoxSpec.model_validate(self.model_dump(include=set(BoxSpec.model_fields)))


def planning_hardware(spec: BoxSpec, box: Box | None) -> HardwareProfile:
    """The real profile once the machine has enrolled, else the operator's estimate."""
    if box is not None and box.hardware:
        return HardwareProfile.model_validate(box.hardware)
    p = spec.planned
    return reference_profile(
        spec.machine_type,
        memory_gb=p.memory_gb,
        vram_gb=p.vram_gb,
        accelerator=p.accelerator,
        disk_gb=p.disk_gb,
    )


def check_models(
    plan: ModelPlan, hw: HardwareProfile, catalog: Catalog
) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` for a model plan on this hardware (SPEC §6.1 live budget)."""
    errors: list[str] = []
    warnings: list[str] = []
    for category in (Category.chat, Category.embed):
        if category not in plan.defaults:
            errors.append(f"Choose a default {category} model.")
    total_disk = 0
    for ref in plan.preload:
        entry = catalog.entry(ref)
        if entry is None:
            warnings.append(f"{ref} is not in the catalog (best-effort support).")
            continue
        total_disk += entry.size_bytes
        result = fit(entry, hw)
        if result.fit == Fit.wont_fit:
            errors.append(f"{entry.name}: {result.reason}")
        elif result.fit == Fit.tight:
            warnings.append(f"{entry.name}: {result.reason}")
    # Defaults stay loaded together (pinned), so they must fit at the same time.
    pinned = [e for ref in plan.defaults.values() if (e := catalog.entry(ref))]
    if pinned and sum(e.min_memory_bytes for e in pinned) > model_memory_budget(hw):
        errors.append("The default models don't fit in memory together.")
    if hw.disk_free_bytes and total_disk > hw.disk_free_bytes:
        errors.append("The preloaded models need more disk space than the machine has.")
    return errors, warnings


async def _validate(
    session: AsyncSession, body: BoxSpecIn, catalog: Catalog, box: Box | None
) -> tuple[Client, list[str]]:
    if not is_valid_box_name(body.name):
        raise ProvisioningError(
            400, "invalid_name", "Box name: lowercase letters, digits and single dashes."
        )
    taken = await session.scalar(select(Box.id).where(Box.name == body.name))
    if taken is not None and (box is None or taken != box.id):
        raise ProvisioningError(409, "name_taken", f"A box named {body.name} already exists.")
    if box is not None and box.name and box.name != body.name and box.enrolled_at is not None:
        raise ProvisioningError(
            400, "rename_enrolled", "An enrolled box can't be renamed (it's its network name)."
        )
    if box is not None and box.hardware:
        hw = HardwareProfile.model_validate(box.hardware)
        if why := hardware_mismatch(body.machine_type, hw):
            raise ProvisioningError(400, "hardware_mismatch", why)
    errors, warnings = check_models(body.models, planning_hardware(body, box), catalog)
    if errors:
        raise ProvisioningError(400, "models", " ".join(errors))
    client = await _client_for(session, body)
    return client, warnings


async def _client_for(session: AsyncSession, body: BoxSpecIn) -> Client:
    if body.client_id is not None:
        client = await session.get(Client, body.client_id)
        if client is None:
            raise ProvisioningError(404, "no_client", "No such client.")
        return client
    if body.new_client_name and body.new_client_name.strip():
        from cc_api.routes.clients import create_client  # avoid an import cycle

        return await create_client(session, body.new_client_name)
    raise ProvisioningError(400, "no_client", "Choose a client.")


def _secrets_for(body: BoxSpecIn, old: dict[str, Any] | None) -> dict[str, Any]:
    secrets_ = dict(old or {})
    if body.wifi_ssid is None:
        secrets_.pop("wifi_password", None)
    elif body.wifi_password is not None:
        secrets_["wifi_password"] = body.wifi_password
    return secrets_


async def create_box(
    session: AsyncSession,
    body: BoxSpecIn,
    catalog: Catalog,
    operator: Operator | None,
    claim_days: int,
) -> tuple[Box, ClaimCode, list[str]]:
    client, warnings = await _validate(session, body, catalog, None)
    box = Box(
        device_id=str(uuid.uuid4()),
        client_id=client.id,
        name=body.name,
        machine_type=body.machine_type,
        status="pending",
    )
    session.add(box)
    await session.flush()
    secrets_ = _secrets_for(body, None) | {"admin_temp_password": temp_password()}
    session.add(
        BoxConfigRow(box_id=box.id, spec=body.spec().model_dump(mode="json"), secrets=secrets_)
    )
    code = await new_claim_code(session, box, client, claim_days)
    add_event(session, box, "created", f"Created for {client.name}", operator)
    return box, code, warnings


async def update_config(
    session: AsyncSession, box: Box, body: BoxSpecIn, catalog: Catalog, operator: Operator | None
) -> list[str]:
    """Edit a box's config (wizard again). Bumps the config version; boxd picks up the
    runtime part (flags, settings defaults, updates) on its next config pull."""
    if box.status == "revoked":
        raise ProvisioningError(400, "revoked", "This box is revoked. Re-enroll it first.")
    client, warnings = await _validate(session, body, catalog, box)
    row = await session.get(BoxConfigRow, box.id)
    box.client_id = client.id
    box.name = body.name
    box.machine_type = body.machine_type
    spec = body.spec().model_dump(mode="json")
    if row is None:  # assigning an unassigned machine
        secrets_ = _secrets_for(body, None) | {"admin_temp_password": temp_password()}
        session.add(BoxConfigRow(box_id=box.id, spec=spec, secrets=secrets_))
    else:
        row.version += 1
        row.spec = spec
        row.secrets = _secrets_for(body, row.secrets) if row.secrets is not None else None
        row.updated_at = utcnow()
    return warnings


async def assign_box(
    session: AsyncSession, box: Box, body: BoxSpecIn, catalog: Catalog, operator: Operator | None
) -> list[str]:
    if box.status != "unassigned":
        raise ProvisioningError(400, "not_unassigned", "Only unassigned machines can be assigned.")
    if not box.assign_code:
        raise ProvisioningError(
            400,
            "no_assign_code",
            "This machine enrolled before assign codes existed. Revoke it and run the USB "
            "install on it again.",
        )
    given = normalize_assign_code(body.assign_code or "")
    if not hmac.compare_digest(given.encode(), box.assign_code.encode()):
        raise ProvisioningError(
            400, "bad_assign_code", "The assign code doesn't match the one on the machine's screen."
        )
    warnings = await update_config(session, box, body, catalog, operator)
    box.status = "installing"  # box-manager finishes setup once it sees its config
    box.assign_code = None
    add_event(session, box, "assigned", f"Assigned as {box.name}", operator)
    return warnings


# ── claim codes ──────────────────────────────────────────────────────────────

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O, 1/I/L


def make_claim_code(client: Client | None) -> str:
    prefix = re.sub(r"[^A-Z0-9]", "", (client.slug if client else "box").upper())[:4] or "BOX"
    groups = ("".join(secrets.choice(CODE_ALPHABET) for _ in range(4)) for _ in range(2))
    return "-".join([prefix, *groups])


def normalize_claim_code(code: str) -> str:
    return re.sub(r"\s+", "", code).upper()


ASSIGN_CODE_LEN = 6


def make_assign_code() -> str:
    """Shown on an unassigned machine's screen; the operator types it to assign it (proof
    they're assigning the machine in front of them)."""
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(ASSIGN_CODE_LEN))


def normalize_assign_code(code: str) -> str:
    return re.sub(r"[\s-]+", "", code).upper()


async def new_claim_code(
    session: AsyncSession, box: Box, client: Client | None, days: int
) -> ClaimCode:
    """A fresh code for ``box``; its other unused codes stop working."""
    await session.execute(
        delete(ClaimCode).where(ClaimCode.box_id == box.id, ClaimCode.used_at.is_(None))
    )
    now = utcnow()
    code = ClaimCode(
        code=make_claim_code(client),
        box_id=box.id,
        created_at=now,
        expires_at=now + timedelta(days=days),
    )
    session.add(code)
    await session.flush()
    return code


async def ensure_temp_password(session: AsyncSession, box: Box) -> None:
    """A reinstall (new claim code after Ready) needs an admin temp password again: the
    old one was wiped at Ready. box-manager only uses it if the box has no admin yet."""
    row = await session.get(BoxConfigRow, box.id)
    if row is not None and not (row.secrets or {}).get("admin_temp_password"):
        row.secrets = (row.secrets or {}) | {"admin_temp_password": temp_password()}


async def active_claim_code(session: AsyncSession, box_id: int) -> ClaimCode | None:
    return await session.scalar(
        select(ClaimCode)
        .where(
            ClaimCode.box_id == box_id,
            ClaimCode.used_at.is_(None),
            ClaimCode.expires_at > utcnow(),
        )
        .order_by(ClaimCode.created_at.desc())
    )


# ── USB enrollment key (generic USB → unassigned machines) ──────────────────


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


async def rotate_usb_key(session: AsyncSession) -> str:
    key = "uek_" + secrets.token_urlsafe(24)
    await session.merge(
        CCSetting(
            key=USB_KEY_SETTING,
            value={"hash": _sha256(key), "created_at": utcnow().isoformat()},
        )
    )
    return key


async def support_keys(session: AsyncSession) -> list[str]:
    """The operator's SSH public keys, sent to every box (installed only while the client
    grants support access)."""
    row = await session.get(CCSetting, SUPPORT_KEYS_SETTING)
    return list(row.value.get("keys", [])) if row else []


def parse_support_keys(text: str) -> list[str]:
    """One public key per line; blank lines and ``#`` comments are ignored."""
    keys = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not is_ssh_public_key(line):
            raise ProvisioningError(
                400, "bad_ssh_key", f"Line {n} is not an SSH public key (ssh-ed25519 AAAA… name)."
            )
        keys.append(line)
    keys = list(dict.fromkeys(keys))
    if len(keys) > MAX_SUPPORT_KEYS:
        raise ProvisioningError(400, "bad_ssh_key", f"At most {MAX_SUPPORT_KEYS} keys.")
    return keys


async def set_support_keys(session: AsyncSession, keys: list[str]) -> None:
    await session.merge(CCSetting(key=SUPPORT_KEYS_SETTING, value={"keys": keys}))


async def usb_key_info(session: AsyncSession) -> dict[str, Any] | None:
    row = await session.get(CCSetting, USB_KEY_SETTING)
    return {"created_at": row.value["created_at"]} if row else None


async def _usb_key_ok(session: AsyncSession, key: str) -> bool:
    row = await session.get(CCSetting, USB_KEY_SETTING)
    return row is not None and hmac.compare_digest(row.value["hash"], _sha256(key))


# ── device tokens & enrollment ───────────────────────────────────────────────


def token_hash(token: str) -> str:
    return _sha256(token)


async def box_for_token(session: AsyncSession, token: str) -> Box | None:
    box = await session.scalar(select(Box).where(Box.device_token_hash == token_hash(token)))
    return None if box is None or box.status == "revoked" else box


def _issue_token(box: Box) -> str:
    token = "dt_" + secrets.token_urlsafe(32)
    box.device_token_hash = token_hash(token)
    return token


def _record_contact(box: Box, req: EnrollRequest, now: datetime) -> None:
    box.hardware = req.hardware.model_dump(mode="json")
    box.hostname = req.hostname[:253]
    box.versions = req.versions.model_dump(mode="json")
    box.enrolled_at = now
    box.last_seen_at = now
    box.revoked_at = None
    box.install_steps = []
    box.install_result = None


async def enroll(
    session: AsyncSession,
    req: EnrollRequest,
    catalog: Catalog,
    remote_access: RemoteAccessProvider,
) -> EnrollResponse:
    """Raises ProvisioningError: 404 bad/used/expired code, 401 bad USB key, 409 hardware
    doesn't match the machine type (the code stays valid)."""
    now = utcnow()
    if req.enrollment_key:
        if not await _usb_key_ok(session, req.enrollment_key):
            raise ProvisioningError(401, "bad_enrollment_key", "Unknown USB enrollment key.")
        waiting = await session.scalar(
            select(func.count()).select_from(Box).where(Box.status == "unassigned")
        )
        if (waiting or 0) >= MAX_UNASSIGNED:
            raise ProvisioningError(
                409,
                "too_many_unassigned",
                f"{MAX_UNASSIGNED} machines are already waiting to be assigned. Assign, revoke "
                "or delete some in the Command Center first.",
            )
        box = Box(
            device_id=str(uuid.uuid4()),
            machine_type=guess_machine_type(req.hardware),
            status="unassigned",
            assign_code=make_assign_code(),
        )
        session.add(box)
        _record_contact(box, req, now)
        token = _issue_token(box)
        await session.flush()
        add_event(session, box, "enrolled", "New machine from the generic USB (unassigned)")
        return EnrollResponse(
            device_id=box.device_id,
            device_token=token,
            tailscale_error="Assign the machine to a client to set up remote access.",
            assign_code=box.assign_code,
        )

    code = normalize_claim_code(req.claim_code or "")
    claim = await session.get(ClaimCode, code)
    if claim is None or claim.used_at is not None or claim.expires_at < now:
        raise ProvisioningError(404, "invalid_claim_code", "Claim code is invalid or expired.")
    box = await session.get(Box, claim.box_id)
    assert box is not None
    if why := hardware_mismatch(MachineType(box.machine_type), req.hardware):
        raise ProvisioningError(409, "hardware_mismatch", why)
    burned = await session.execute(
        update(ClaimCode)
        .where(ClaimCode.code == code, ClaimCode.used_at.is_(None))
        .values(used_at=now)
    )
    if burned.rowcount != 1:  # a concurrent enroll won the race
        raise ProvisioningError(404, "invalid_claim_code", "Claim code is invalid or expired.")
    _record_contact(box, req, now)
    box.status = "installing"
    token = _issue_token(box)
    row = await session.get(BoxConfigRow, box.id)
    client = await session.get(Client, box.client_id) if box.client_id else None
    assert row is not None and client is not None and box.name
    config = build_box_config(box, row, client, await support_keys(session))
    _, warnings = check_models(config.models, req.hardware, catalog)
    tailscale, ts_error = None, None
    try:
        tailscale = await remote_access.mint_join(box.name)
    except RemoteAccessError as e:
        ts_error = str(e)
    add_event(session, box, "enrolled", f"Enrolled from {req.hostname or 'unknown host'}")
    return EnrollResponse(
        device_id=box.device_id,
        device_token=token,
        config=config,
        tailscale=tailscale,
        tailscale_error=ts_error,
        warnings=warnings,
    )


async def record_progress(session: AsyncSession, box: Box, p: InstallProgress) -> None:
    steps = [s for s in box.install_steps if s.get("step") != p.step]
    steps.append(p.model_dump(mode="json", exclude={"result"}) | {"at": utcnow().isoformat()})
    box.install_steps = steps[-50:]
    if p.result is None:
        return
    box.install_result = p.result
    if p.result == InstallResult.failed:
        if box.status != "unassigned":
            box.status = "failed"
        add_event(session, box, "install_failed", p.message or p.step)
        return
    if box.status != "unassigned":
        box.status = "ready"
        # SPEC §6.3 step 13: secrets don't outlive the install.
        row = await session.get(BoxConfigRow, box.id)
        if row is not None:
            row.secrets = None
    label = "Ready" if p.result == InstallResult.ready else "Ready with warnings"
    add_event(session, box, "ready", label)


async def revoke(session: AsyncSession, box: Box, operator: Operator | None) -> None:
    box.device_token_hash = None
    box.status = "revoked"
    box.revoked_at = utcnow()
    await session.execute(
        delete(ClaimCode).where(ClaimCode.box_id == box.id, ClaimCode.used_at.is_(None))
    )
    add_event(session, box, "revoked", "Device token revoked", operator)


# ── configs sent to boxes ────────────────────────────────────────────────────


def merged_flags(client: Client, spec: BoxSpec) -> dict[str, bool]:
    """The client's flags overridden by the box's own, within the protocol's MAX_FLAGS."""
    own = dict(spec.flags)
    inherited = [(k, v) for k, v in client.flags.items() if k not in own]
    return dict(inherited[: max(0, MAX_FLAGS - len(own))]) | own


def build_box_config(
    box: Box, row: BoxConfigRow, client: Client, keys: list[str] | None = None
) -> BoxConfig:
    spec = BoxSpec.model_validate(row.spec)
    s = row.secrets or {}
    wifi = (
        WifiConfig(ssid=spec.wifi_ssid, password=s.get("wifi_password", ""))
        if spec.wifi_ssid
        else None
    )
    return BoxConfig(
        config_version=row.version,
        box_name=box.name or "",
        client_name=client.name,
        machine_type=spec.machine_type,
        admin_email=spec.admin_email,
        admin_temp_password=s.get("admin_temp_password"),
        models=spec.models,
        wifi=wifi,
        settings=spec.settings,
        updates=spec.updates,
        flags=merged_flags(client, spec),
        support_keys=keys or [],
    )


def device_config(
    box: Box, row: BoxConfigRow | None, client: Client | None, catalog_version: str
) -> DeviceConfig:
    if row is None or client is None:
        return DeviceConfig(
            assigned=False,
            catalog_version=catalog_version,
            heartbeat_interval_s=HEARTBEAT_INTERVAL_S,
        )
    spec = BoxSpec.model_validate(row.spec)
    return DeviceConfig(
        assigned=True,
        config_version=row.version,
        box_name=box.name,
        client_name=client.name,
        flags=merged_flags(client, spec),
        catalog_version=catalog_version,
        settings=spec.settings,
        updates=spec.updates,
        heartbeat_interval_s=HEARTBEAT_INTERVAL_S,
    )


def config_etag(config: DeviceConfig) -> str:
    raw = json.dumps(config.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return '"' + hashlib.sha256(raw.encode()).hexdigest()[:32] + '"'


async def catalog_version(session: AsyncSession, catalog: Catalog) -> str:
    row = await session.get(CCSetting, CATALOG_VERSION_SETTING)
    return row.value if row else catalog.version


def add_event(
    session: AsyncSession, box: Box, kind: str, message: str = "", operator: Operator | None = None
) -> None:
    session.add(
        BoxEvent(
            box_id=box.id,
            kind=kind,
            message=message,
            operator_id=operator.id if operator else None,
        )
    )
