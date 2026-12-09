"""boxd's admin-socket client against a fake box-manager on a unix socket."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from boxd import manager_client
from boxd.manager_client import ManagerClient, ManagerUnavailable


async def serve(path: Path, reply: bytes):
    async def handle(reader, writer):
        await reader.readline()
        writer.write(reply + b"\n")
        await writer.drain()
        writer.close()

    return await asyncio.start_unix_server(handle, str(path))


@pytest.fixture
def socket_path():
    # Short path: unix socket paths are limited to ~108 bytes.
    with tempfile.TemporaryDirectory(prefix="mc") as d:
        yield Path(d) / "s"


async def test_long_replies_are_read_and_oversized_ones_are_unavailable(socket_path, monkeypatch):
    sessions = [
        {"user": "support-ro", "from_ip": "100.64.0.2", "started_at": "2026-01-01T00:00:00Z"}
    ] * 2000  # well over asyncio's default 64 KiB line limit
    reply = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"sessions": sessions}}).encode()
    assert len(reply) > 64 * 1024
    server = await serve(socket_path, reply)
    try:
        result = await ManagerClient(socket_path).call("support_sessions")
        assert len(result["sessions"]) == 2000

        monkeypatch.setattr(manager_client, "MAX_REPLY", 1024)
        with pytest.raises(ManagerUnavailable, match="too long"):
            await ManagerClient(socket_path).call("support_sessions")
    finally:
        server.close()
        await server.wait_closed()
