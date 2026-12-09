"""Machine types the operator can provision (SPEC §3, §6.1) and box names.

The New box wizard plans with a *reference* hardware profile (what the operator says the
machine has); enrollment checks the detected profile against the chosen machine type.
"""

import re
from enum import StrEnum

from remote_deploy_shared.hardware import Accelerator, Arch, HardwareProfile, OSName

GB = 1024**3


class MachineType(StrEnum):
    custom_pc = "custom_pc"  # Ubuntu Server from the generic USB (or installed by hand)
    dgx_spark = "dgx_spark"  # NVIDIA DGX Spark, keeps DGX OS
    mac = "mac"  # Mac mini / Mac Studio, Apple Silicon


MACHINE_LABELS: dict[MachineType, str] = {
    MachineType.custom_pc: "Custom PC / server",
    MachineType.dgx_spark: "NVIDIA DGX Spark",
    MachineType.mac: "Mac mini / Mac Studio",
}

DGX_SPARK_MEMORY = 128 * GB


def hardware_mismatch(machine_type: MachineType, hw: HardwareProfile) -> str | None:
    """Why ``hw`` can't be a ``machine_type`` box, or None if it can. Checked at enroll
    (SPEC §6.3 step 2: the install aborts and the claim code stays valid)."""
    match machine_type:
        case MachineType.dgx_spark:
            if hw.os != OSName.linux or hw.arch != Arch.arm64 or hw.accelerator != Accelerator.cuda:
                return (
                    "Expected a DGX Spark (Linux, ARM64, NVIDIA GPU), found "
                    f"{hw.os} {hw.arch} {hw.accelerator}."
                )
        case MachineType.mac:
            if hw.os != OSName.darwin or hw.arch != Arch.arm64:
                return f"Expected an Apple Silicon Mac, found {hw.os} {hw.arch}."
        case MachineType.custom_pc:
            if hw.os != OSName.linux:
                return f"Expected a Linux PC, found {hw.os}."
    return None


def guess_machine_type(hw: HardwareProfile) -> MachineType:
    """Best guess for an unassigned machine (the operator can change it when assigning)."""
    if hw.os == OSName.darwin:
        return MachineType.mac
    if hw.arch == Arch.arm64 and hw.accelerator == Accelerator.cuda and hw.unified_memory:
        return MachineType.dgx_spark
    return MachineType.custom_pc


def reference_profile(
    machine_type: MachineType,
    *,
    memory_gb: int = 0,
    vram_gb: int = 0,
    accelerator: Accelerator = Accelerator.cuda,
    disk_gb: int = 1000,
) -> HardwareProfile:
    """The hardware the wizard plans models against, from what the operator entered.

    DGX Spark: fixed 128 GB unified memory. Mac: unified memory = ``memory_gb``.
    Custom PC: ``memory_gb`` RAM plus ``vram_gb`` of GPU memory (``accelerator`` cpu = none).
    """
    disk = disk_gb * GB
    common = {"disk_total_bytes": disk, "disk_free_bytes": int(disk * 0.9)}
    match machine_type:
        case MachineType.dgx_spark:
            return HardwareProfile(
                os=OSName.linux,
                arch=Arch.arm64,
                accelerator=Accelerator.cuda,
                ram_bytes=DGX_SPARK_MEMORY,
                unified_memory=True,
                gpu_names=["NVIDIA GB10"],
                **common,
            )
        case MachineType.mac:
            return HardwareProfile(
                os=OSName.darwin,
                arch=Arch.arm64,
                accelerator=Accelerator.metal,
                ram_bytes=(memory_gb or 16) * GB,
                unified_memory=True,
                gpu_names=["Apple GPU"],
                **common,
            )
        case _:
            gpu = accelerator != Accelerator.cpu and vram_gb > 0
            return HardwareProfile(
                os=OSName.linux,
                arch=Arch.amd64,
                accelerator=accelerator if gpu else Accelerator.cpu,
                ram_bytes=(memory_gb or 32) * GB,
                vram_bytes=vram_gb * GB if gpu else 0,
                **common,
            )


# Box names become the mDNS name (<name>.local) and the Tailscale hostname: a DNS label.
BOX_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def is_valid_box_name(name: str) -> bool:
    return bool(BOX_NAME_RE.match(name)) and "--" not in name


def slugify(text: str) -> str:
    """``Acme Dental, Inc.`` → ``acme-dental-inc`` (a starting point for box names)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:63].rstrip("-")
