"""Thin per-OS layer (SPEC §3): Linux now, macOS in milestone 10."""

import platform as _platform

from box_manager.platform.linux import Linux
from box_manager.system import System


class UnsupportedPlatform(Exception):
    pass


def get_platform(system: System, os_name: str | None = None) -> Linux:
    os_name = os_name or _platform.system().lower()
    if os_name == "linux":
        return Linux(system)
    if os_name == "darwin":
        raise UnsupportedPlatform("macOS support comes with milestone 10 (darwin.py).")
    raise UnsupportedPlatform(f"Unsupported operating system: {os_name}")
