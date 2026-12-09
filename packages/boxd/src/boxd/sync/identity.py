"""The box's Command Center identity: ``data/device.json`` (device id + device token).

box-manager writes it at enrollment (milestone 6; ``dev/fake-install.py`` in dev). It is
owned by the service user that runs boxd, mode 0600, because boxd sends config pulls and
heartbeats with the token. boxd re-reads it on every sync, so enrolling needs no restart.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEVICE_FILE = "device.json"


@dataclass(frozen=True)
class DeviceIdentity:
    device_id: str
    token: str


def identity_path(data_dir: Path) -> Path:
    return data_dir / DEVICE_FILE


def load_identity(data_dir: Path) -> DeviceIdentity | None:
    try:
        data = json.loads(identity_path(data_dir).read_text())
        return DeviceIdentity(device_id=str(data["device_id"]), token=str(data["device_token"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_identity(data_dir: Path, identity: DeviceIdentity) -> Path:
    path = identity_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"device_id": identity.device_id, "device_token": identity.token}, f)
    tmp.replace(path)
    return path
