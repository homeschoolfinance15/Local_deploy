"""boxd's side of the box-manager admin socket (``remote_deploy_shared.manager``).

boxd is unprivileged; anything that needs root (SSH password, Wi-Fi, tunnel, support key)
is one of box-manager's allow-listed actions. In dev mode, when there's no socket, a stub
keeps the state in memory and logs each action, so the control panel works on a laptop.
"""

import asyncio
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from remote_deploy_shared.device import SupportAccess, TunnelStatus
from remote_deploy_shared.manager import (
    METHODS,
    ComponentState,
    ComponentStatus,
    ManagerStatus,
    SupportSession,
)

log = logging.getLogger("boxd.manager")
TIMEOUT = 120.0  # joining Tailscale can take a while
MAX_REPLY = 16 * 1024 * 1024  # one JSON line (e.g. a long support-sessions log)


class ManagerUnavailable(Exception):
    """No box-manager to talk to (not installed, not running)."""


class ManagerError(Exception):
    """box-manager ran the action and it failed; the message is for the client."""


class ManagerClient:
    def __init__(self, socket_path: Path):
        self.socket_path = socket_path
        self._ids = itertools.count(1)

    @property
    def available(self) -> bool:
        return self.socket_path.exists()

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method not in METHODS:
            raise ValueError(f"not an admin socket method: {method}")
        req = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params is not None:
            req["params"] = params
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.socket_path), limit=MAX_REPLY), 5
            )
        except (OSError, TimeoutError) as e:
            raise ManagerUnavailable(f"box-manager isn't reachable ({e})") from e
        try:
            writer.write(json.dumps(req).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), TIMEOUT)
        except (OSError, TimeoutError) as e:
            raise ManagerUnavailable(f"box-manager didn't answer ({type(e).__name__})") from e
        except ValueError as e:  # reply line over MAX_REPLY
            raise ManagerUnavailable("box-manager's answer was too long") from e
        finally:
            writer.close()
        try:
            resp = json.loads(line)
        except ValueError as e:
            raise ManagerUnavailable("box-manager sent an unreadable answer") from e
        if "error" in resp:
            raise ManagerError(resp["error"].get("message", "box-manager action failed"))
        _, result_model = METHODS[method]
        return result_model.model_validate(resp["result"]).model_dump(mode="json")

    async def status(self) -> ManagerStatus:
        return ManagerStatus.model_validate(await self.call("status"))


class DevManager:
    """Dev-mode stand-in (``boxd --dev`` without box-manager): logs, never touches the host."""

    available = True

    def __init__(self, box_name: str):
        self.box_name = box_name
        self.support = SupportAccess.revoked
        self.tunnel = TunnelStatus.connected
        # Release info as box-manager reports it after an update (What's new); none in dev.
        self.release: str | None = None
        self.release_notes = ""
        self.updated_at: datetime | None = None
        self.sessions: list[SupportSession] = [
            SupportSession(
                user="support-ro",
                from_ip="100.64.0.2",
                started_at=datetime.now(UTC) - timedelta(days=2, minutes=12),
                ended_at=datetime.now(UTC) - timedelta(days=2),
            )
        ]

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        log.info("[dev box-manager] %s %s", method, {k: "…" for k in params} or "")
        match method:
            case "status":
                return (await self.status()).model_dump(mode="json")
            case "support_access":
                self.support = (
                    SupportAccess.granted if params["action"] == "grant" else SupportAccess.revoked
                )
                return {"ok": True, "message": f"(dev) support access {params['action']}ed"}
            case "tunnel":
                self.tunnel = (
                    TunnelStatus.connected if params["action"] == "connect" else TunnelStatus.off
                )
                return {"ok": True, "message": f"(dev) tunnel {params['action']}ed"}
            case "support_sessions":
                return {"sessions": [s.model_dump(mode="json") for s in self.sessions]}
            case "set_ssh_password":
                if len(params.get("password", "")) < 10:
                    raise ManagerError("The password must be at least 10 characters.")
                return {"ok": True, "message": "(dev) SSH password changed"}
            case "addons_status":
                # Dev boxes run add-ons by hand (a local server registered with `boxd
                # addons register --dev …`): no containers to report.
                return {"addons": []}
            case "addon_logs":
                return {"services": {"dev": "(dev) No box-manager here: add-on logs show "
                                            "on a real box.\n"}}  # fmt: skip
            case "addon_restart":
                return {"ok": True, "message": f"(dev) {params['id']} restarted"}
            case "addon_set_enabled":
                state = "on" if params["on"] else "off"
                return {"ok": True, "message": f"(dev) {params['id']} turned {state}"}
            case _:
                return {"ok": True, "message": f"(dev) {method} done"}

    async def status(self) -> ManagerStatus:
        ts = ComponentState.ok if self.tunnel == TunnelStatus.connected else ComponentState.off
        return ManagerStatus(
            version="dev",
            install_result="ready",
            tunnel=self.tunnel,
            tailscale_ip="100.64.0.10" if self.tunnel == TunnelStatus.connected else None,
            tailscale_name=self.box_name,
            support_access=self.support,
            support_key_available=True,
            components={
                "tailscale": ComponentStatus(state=ts),
                "wifi": ComponentStatus(state=ComponentState.not_set_up, detail="Ethernet only"),
                "ssh": ComponentStatus(state=ComponentState.ok),
                "firewall": ComponentStatus(state=ComponentState.ok),
            },
            services={"boxd": "active", "ollama": "active", "open-webui": "active"},
            ssh_command=f"ssh admin@{self.box_name}.local",
            release=self.release,
            release_notes=self.release_notes,
            updated_at=self.updated_at,
        )


def make_manager(settings) -> ManagerClient | DevManager:
    if settings.dev and not settings.manager_socket.exists():
        return DevManager(settings.box_name)
    return ManagerClient(settings.manager_socket)
