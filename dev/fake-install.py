#!/usr/bin/env python3
"""Play box-manager's install for a dev box (milestone 6 does this for real).

    uv run dev/fake-install.py ACME-XXXX-XXXX --box box2 [--hardware spark|mac|pc|this]
    uv run dev/fake-install.py --usb-key uek_… --box box3     # generic USB: unassigned

Enrolls with the dev Command Center (the box's cc_url), writes dev/<box>/device.json so the
dev boxd can sync, and reports install progress until Ready. A --usb-key machine prints its
assign code and waits (like box-manager's assignment step) until the operator assigns it in
the Command Center with that code. Nothing on the host changes.
"""

import argparse
import asyncio
import sys
from pathlib import Path

from boxd.settings import Settings
from boxd.sync.identity import DeviceIdentity, save_identity
from boxd.system.hardware import detect_hardware
from remote_deploy_shared.client import DeviceAPIError, DeviceClient
from remote_deploy_shared.device import (
    ComponentVersions,
    EnrollRequest,
    InstallProgress,
)
from remote_deploy_shared.hardware import HardwareProfile

ROOT = Path(__file__).resolve().parent.parent

GiB = 1024**3
PRESETS = {
    "spark": HardwareProfile(
        os="linux", os_version="DGX OS 7", arch="arm64", accelerator="cuda", cpu_model="GB10",
        cpu_cores=20, ram_bytes=128 * GiB, unified_memory=True, gpu_names=["NVIDIA GB10"],
        disk_total_bytes=4000 * GiB, disk_free_bytes=3600 * GiB,
    ),
    "mac": HardwareProfile(
        os="darwin", os_version="15.2", arch="arm64", accelerator="metal", cpu_model="Apple M4 Pro",
        cpu_cores=14, ram_bytes=64 * GiB, unified_memory=True, gpu_names=["Apple GPU"],
        disk_total_bytes=1000 * GiB, disk_free_bytes=900 * GiB,
    ),
    "pc": HardwareProfile(
        os="linux", os_version="Ubuntu 24.04", arch="amd64", accelerator="cuda",
        cpu_model="AMD Ryzen 9 7950X", cpu_cores=16, ram_bytes=128 * GiB, vram_bytes=24 * GiB,
        gpu_names=["NVIDIA GeForce RTX 4090"], disk_total_bytes=2000 * GiB,
        disk_free_bytes=1800 * GiB,
    ),
}  # fmt: skip

STEPS = [
    ("detect", "Hardware detected"),
    ("layout", "Directories and service user"),
    ("release", "boxd, Ollama, Open WebUI installed"),
    ("prerequisites", "Nothing to install"),
    ("hostname", "mDNS name set"),
    ("tailscale", None),
    ("ssh", "admin, support, support-ro accounts"),
    ("always_on", "Services enabled, sleep off"),
    ("admin_user", "Client admin created"),
    ("models", "Preload models downloaded"),
    ("self_test", "Chat through the gateway OK"),
]


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("claim_code", nargs="?")
    p.add_argument("--usb-key", help="enroll as an unassigned machine (generic USB)")
    p.add_argument("--box", default="box2", help="dev box name (reads dev/<box>.toml)")
    p.add_argument("--hardware", default="spark", choices=[*PRESETS, "this"])
    p.add_argument("--delay", type=float, default=0.4, help="seconds between steps")
    p.add_argument("--poll", type=float, default=5.0, help="seconds between assignment checks")
    args = p.parse_args()
    if bool(args.claim_code) == bool(args.usb_key):
        p.error("give a claim code or --usb-key")

    settings = Settings.load(ROOT / "dev" / f"{args.box}.toml")
    if not settings.cc_url:
        p.error(f"dev/{args.box}.toml has no cc_url")
    hw = detect_hardware(settings.data_dir) if args.hardware == "this" else PRESETS[args.hardware]
    async with DeviceClient(settings.cc_url, user_agent="fake-box-manager") as cc:
        try:
            resp = await cc.enroll(
                EnrollRequest(
                    claim_code=args.claim_code,
                    enrollment_key=args.usb_key,
                    hardware=hw,
                    hostname=f"{args.box}-bench",
                    versions=ComponentVersions(boxd="0.1.0", box_manager="0.0.0-fake"),
                )
            )
        except DeviceAPIError as e:
            print(f"Enroll failed ({e.status} {e.code}): {e.message}", file=sys.stderr)
            return 1
    path = save_identity(settings.data_dir, DeviceIdentity(resp.device_id, resp.device_token))
    print(f"Enrolled as {resp.device_id}; wrote {path.relative_to(ROOT)}")
    if resp.config:
        c = resp.config
        print(f"  box {c.box_name} for {c.client_name}; admin {c.admin_email}")
        print(
            f"  models {', '.join(c.models.preload)}; defaults "
            + ", ".join(f"{k}={v}" for k, v in c.models.defaults.items())
        )
    for w in resp.warnings:
        print(f"  warning: {w}")

    async with DeviceClient(settings.cc_url, resp.device_token) as cc:
        if resp.config is None:  # generic USB: wait for the operator (step_assignment)
            print(f"  Unassigned machine. Assign code: {resp.assign_code or '(none)'}")
            msg = "Waiting for the operator to assign this machine to a client"
            await cc.progress(InstallProgress(step="assignment", status="running", message=msg))
            print(f"  {msg} (Ctrl-C to stop)…")
            while True:
                try:
                    c = await cc.box_config()
                    break
                except DeviceAPIError as e:
                    if e.code != "not_assigned":
                        print(f"    (Command Center: {e.message}; retrying)")
                await asyncio.sleep(args.poll)
            print(f"  assigned: box {c.box_name} for {c.client_name}; admin {c.admin_email}")
            await cc.progress(
                InstallProgress(step="assignment", status="ok", message=f"Assigned as {c.box_name}")
            )
            ra = await cc.remote_access()
            resp.tailscale, resp.tailscale_error = ra.tailscale, ra.error
        warnings = False
        for step, message in STEPS:
            await cc.progress(InstallProgress(step=step, status="running"))
            await asyncio.sleep(args.delay)
            if step == "tailscale" and resp.tailscale is None:
                warnings = True
                status, message = "skipped", resp.tailscale_error or "No Tailscale key"
            else:
                status = "ok"
            await cc.progress(InstallProgress(step=step, status=status, message=message or ""))
            print(f"  {step}: {status}")
        result = "ready_with_warnings" if warnings else "ready"
        await cc.progress(InstallProgress(step="report", status="ok", result=result))
    print(f"Install reported: {result}. Start the box: uv run boxd serve --dev={args.box}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
