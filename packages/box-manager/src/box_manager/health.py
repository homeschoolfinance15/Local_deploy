"""Service health checks (SPEC §11.3 step 4), shared by the install self-test, ``boxctl
health`` and box-manager's background checks."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from box_manager import paths

BOXD_URL = "http://127.0.0.1:80"
OLLAMA_URL = "http://127.0.0.1:11434"
# Open WebUI has no TCP port: it listens on paths.OPEN_WEBUI_SOCKET only (the host part of
# this URL is only for the Host header).
OPEN_WEBUI_URL = "http://open-webui"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


def _get(client: httpx.Client, name: str, url: str) -> Check:
    try:
        r = client.get(url)
    except httpx.HTTPError as e:
        return Check(name, False, f"not reachable ({type(e).__name__})")
    if r.status_code != 200:
        return Check(name, False, f"HTTP {r.status_code}")
    return Check(name, True, r.text[:200].strip())


def open_webui_transport(socket: str | Path) -> httpx.HTTPTransport:
    return httpx.HTTPTransport(uds=str(socket))


def socket_reachable(socket: str | Path) -> bool:
    """The socket's directory is ``box``-owned 0700: only root and ``box`` get through."""
    return os.access(Path(socket).parent, os.X_OK)


def check_open_webui(
    socket: str | Path = paths.OPEN_WEBUI_SOCKET, transport: httpx.BaseTransport | None = None
) -> Check:
    with httpx.Client(timeout=5, transport=transport or open_webui_transport(socket)) as c:
        return _get(c, "open-webui", f"{OPEN_WEBUI_URL}/health")


def check_all(
    boxd_url: str = BOXD_URL,
    ollama_url: str = OLLAMA_URL,
    open_webui_socket: str | Path = paths.OPEN_WEBUI_SOCKET,
    transport: httpx.BaseTransport | None = None,
    open_webui: httpx.BaseTransport | None = None,
) -> list[Check]:
    """``transport`` / ``open_webui`` replace the TCP / unix-socket transports (tests)."""
    with httpx.Client(timeout=5, transport=transport) as c:
        checks = [
            _get(c, "boxd", f"{boxd_url}/healthz"),
            _get(c, "ollama", f"{ollama_url}/api/version"),
        ]
    checks.append(check_open_webui(open_webui_socket, open_webui))
    for ch in checks:
        if ch.ok and ch.name == "ollama":
            try:
                ch.detail = "version " + json.loads(ch.detail)["version"]
            except (ValueError, KeyError):
                pass
    return checks
