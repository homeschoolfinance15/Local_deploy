"""Install state: what's done, so an install resumes after a reboot or a failure.

Kept root-only (0600 in a 0700 directory) because it holds the device token and, until the
box reports Ready, the CC's secrets (admin temp password, Wi-Fi password, Tailscale key).
"""

import json
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from box_manager import paths
from box_manager.system import System
from remote_deploy_shared.device import (
    BoxConfig,
    ComponentVersions,
    InstallResult,
    StepStatus,
    TailscaleJoin,
)
from remote_deploy_shared.hardware import HardwareProfile

DONE = {StepStatus.ok, StepStatus.warning, StepStatus.skipped}


class StepRecord(BaseModel):
    status: StepStatus
    message: str = ""
    required: bool = False
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class InstallState(BaseModel):
    mode: Literal["claim", "unassigned", "local"]
    cc_url: str | None = None
    release: str = ""  # release source: directory or URL
    claim_code: str | None = None  # dropped once enrolled
    enrollment_key: str | None = None  # dropped once enrolled
    credential: str | None = None  # fingerprint of the code/key: re-running = resume
    hardware: HardwareProfile | None = None
    hostname_at_enroll: str = ""
    device_id: str | None = None
    device_token: str | None = None
    config: BoxConfig | None = None  # secrets wiped at Ready
    # Unassigned (USB) machines: the code the operator types in the CC to assign this one.
    # Shown on the box only (install output, console screen); dropped once assigned.
    assign_code: str | None = None
    tailscale: TailscaleJoin | None = None  # used once, then dropped
    tailscale_error: str | None = None
    release_version: str | None = None
    versions: ComponentVersions = Field(default_factory=ComponentVersions)
    signature_checked: bool = False
    steps: dict[str, StepRecord] = Field(default_factory=dict)
    result: InstallResult | None = None
    secrets_wiped: bool = False  # set at Ready: temp password + Wi-Fi password gone
    reboot_pending: bool = False

    def done(self, step: str) -> bool:
        rec = self.steps.get(step)
        return rec is not None and rec.status in DONE

    def warnings(self) -> list[str]:
        return [
            f"{name}: {rec.message}"
            for name, rec in self.steps.items()
            if rec.status in (StepStatus.warning, StepStatus.failed, StepStatus.skipped)
            and not rec.required
        ]


class StateStore:
    def __init__(self, system: System):
        self.sys = system

    def load(self) -> InstallState | None:
        raw = self.sys.read(paths.INSTALL_STATE)
        if raw is None:
            return None
        return InstallState.model_validate(json.loads(raw))

    def save(self, state: InstallState) -> None:
        self.sys.mkdir(paths.STATE, 0o700)
        self.sys.write(paths.INSTALL_STATE, state.model_dump_json(indent=2), 0o600)
