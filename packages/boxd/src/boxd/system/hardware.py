"""Hardware detection lives in ``remote_deploy_shared.detect`` (box-manager uses it too)."""

from remote_deploy_shared.detect import detect_hardware, refresh_disk, system_memory

__all__ = ["detect_hardware", "refresh_disk", "system_memory"]
