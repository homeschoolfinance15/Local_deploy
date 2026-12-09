"""Hardware profile and live memory numbers for this machine. Used by boxd and box-manager.

Detection is best effort: anything that can't be read is left at its default, never fatal.
Linux: /proc, nvidia-smi, rocm-smi. macOS: sysctl (Apple Silicon = Metal, unified memory).
"""

import json
import os
import platform
import shutil
import socket
import subprocess
from pathlib import Path

import psutil

from remote_deploy_shared.device import GpuUsage
from remote_deploy_shared.hardware import Accelerator, Arch, HardwareProfile, OSName

_ARCH = {"x86_64": Arch.amd64, "amd64": Arch.amd64, "aarch64": Arch.arm64, "arm64": Arch.arm64}


def _run(*cmd: str) -> str | None:
    if shutil.which(cmd[0]) is None:
        return None
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout


def _cpu_model(os_name: OSName) -> str:
    if os_name == OSName.darwin:
        return (_run("sysctl", "-n", "machdep.cpu.brand_string") or "").strip()
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    out = _run("lscpu") or ""  # ARM boards have no "model name" in /proc/cpuinfo
    for line in out.splitlines():
        if line.startswith("Model name:"):
            return line.split(":", 1)[1].strip()
    return platform.processor()


def _nvidia() -> tuple[list[str], int, bool] | None:
    """(names, total VRAM, unified). GB10 (DGX Spark) reports no dedicated memory."""
    out = _run("nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits")
    if not out or not out.strip():
        return None
    names, vram, unified = [], 0, False
    for line in out.strip().splitlines():
        name, _, mem = (p.strip() for p in line.partition(","))
        names.append(name)
        if mem.isdigit():
            vram += int(mem) * 1024 * 1024
        else:  # "[N/A]": memory shared with the CPU
            unified = True
    return names, vram, unified


def _rocm() -> tuple[list[str], int] | None:
    out = _run("rocm-smi", "--showproductname", "--showmeminfo", "vram", "--json")
    if not out:
        return None
    try:
        cards = json.loads(out)
    except json.JSONDecodeError:
        return None
    names, vram = [], 0
    for card in cards.values():
        if not isinstance(card, dict):
            continue
        names.append(card.get("Card Series") or card.get("Card series") or "AMD GPU")
        total = card.get("VRAM Total Memory (B)")
        if str(total).isdigit():
            vram += int(total)
    return (names, vram) if names else None


def detect_hardware(disk_path: Path) -> HardwareProfile:
    """Full profile (runs GPU tools; call once at startup, off the event loop)."""
    os_name = OSName.darwin if platform.system() == "Darwin" else OSName.linux
    arch = _ARCH.get(platform.machine().lower(), Arch.amd64)
    profile: dict = {
        "os": os_name,
        "os_version": platform.mac_ver()[0] if os_name == OSName.darwin else _linux_version(),
        "arch": arch,
        "accelerator": Accelerator.cpu,
        "cpu_model": _cpu_model(os_name),
        "cpu_cores": os.cpu_count() or 0,
        "ram_bytes": psutil.virtual_memory().total,
    }
    if os_name == OSName.darwin and arch == Arch.arm64:
        profile |= {
            "accelerator": Accelerator.metal,
            "unified_memory": True,
            "gpu_names": ["Apple GPU"],
        }
    elif nv := _nvidia():
        names, vram, unified = nv
        profile |= {
            "accelerator": Accelerator.cuda,
            "gpu_names": names,
            "vram_bytes": 0 if unified else vram,
            "unified_memory": unified,
        }
    elif amd := _rocm():
        profile |= {"accelerator": Accelerator.rocm, "gpu_names": amd[0], "vram_bytes": amd[1]}
    return refresh_disk(HardwareProfile(**profile), disk_path)


def refresh_disk(profile: HardwareProfile, disk_path: Path) -> HardwareProfile:
    path = disk_path
    while not path.exists() and path != path.parent:
        path = path.parent
    usage = shutil.disk_usage(path)
    return profile.model_copy(
        update={"disk_total_bytes": usage.total, "disk_free_bytes": usage.free}
    )


def _linux_version() -> str:
    try:
        info = platform.freedesktop_os_release()
    except OSError:
        return platform.release()
    return info.get("PRETTY_NAME", platform.release())


def system_memory() -> tuple[int, int]:
    """(total, available) system memory in bytes."""
    vm = psutil.virtual_memory()
    return vm.total, vm.available


def lan_ip() -> str | None:
    """The address of the default route's interface: what the office network sees. A UDP
    "connect" sends no packets and needs no DNS; it only asks the kernel for the route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: any routable address works
            ip = s.getsockname()[0]
    except OSError:
        return None
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


_MiB = 1024 * 1024


def _num(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:  # "[N/A]" (unified memory), "[Not Supported]"
        return None


def nvidia_usage() -> list[GpuUsage]:
    """Per-GPU utilization via nvidia-smi. A failing nvidia-smi is reported as a GPU error
    (the CC raises an alert), not swallowed."""
    if shutil.which("nvidia-smi") is None:
        return [GpuUsage(name="NVIDIA GPU", error="nvidia-smi not found")]
    try:
        out = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        return [GpuUsage(name="NVIDIA GPU", error=f"nvidia-smi failed: {e}"[:200])]
    gpus = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        used, total = _num(parts[2]), _num(parts[3])
        gpus.append(
            GpuUsage(
                name=parts[0],
                util_percent=_num(parts[1]),
                memory_used_bytes=int(used * _MiB) if used is not None else None,
                memory_total_bytes=int(total * _MiB) if total is not None else None,
                temperature_c=_num(parts[4]),
            )
        )
    return gpus
