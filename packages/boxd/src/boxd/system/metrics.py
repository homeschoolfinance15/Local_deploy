"""Live health numbers for heartbeats: CPU, memory, disk, GPU, LAN address."""

import shutil
import time
from pathlib import Path

import psutil

# Shared with box-manager (boxctl, console screen).
from remote_deploy_shared.detect import lan_ip, nvidia_usage


def disk_usage(path: Path) -> tuple[int, int]:
    while not path.exists() and path != path.parent:
        path = path.parent
    usage = shutil.disk_usage(path)
    return usage.total, usage.used


def uptime_s() -> int:
    return int(time.time() - psutil.boot_time())


__all__ = ["disk_usage", "lan_ip", "nvidia_usage", "uptime_s"]
