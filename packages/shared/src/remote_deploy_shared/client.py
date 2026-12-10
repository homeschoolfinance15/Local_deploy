"""HTTP client for the Command Center's device API, used by boxd (config, heartbeat) and
box-manager (enroll, progress, check-in). Thin on purpose: retries and backoff belong to
the caller's loop."""

import json
import zlib
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from remote_deploy_shared.catalog import Catalog
from remote_deploy_shared.device import (
    BOX_VERSION_HEADER,
    METRICS_HEADER,
    PROTOCOL_HEADER,
    PROTOCOL_VERSION,
    BoxConfig,
    CheckinRequest,
    CheckinResponse,
    DeviceConfig,
    EnrollRequest,
    EnrollResponse,
    Heartbeat,
    HeartbeatAck,
    InstallProgress,
    RemoteAccessResponse,
)

M = TypeVar("M", bound=BaseModel)

# A CC response bigger than this (after decompression) is refused: a malicious or broken
# CC must not be able to exhaust a box's memory. Real responses are a few KiB.
MAX_RESPONSE_BYTES = 1024 * 1024


class DeviceAPIError(Exception):
    """The CC answered with an error (``status`` 0 = it couldn't be reached)."""

    def __init__(self, status: int, message: str, code: str = "error"):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class DeviceRevoked(DeviceAPIError):
    """401: the device token is unknown or was revoked in the CC. Retrying won't help
    until the box is re-enrolled."""


def _invalid(why: str) -> DeviceAPIError:
    return DeviceAPIError(502, f"invalid response from Command Center ({why})", "invalid_response")


def _error_from(resp: httpx.Response, body: bytes) -> DeviceAPIError:
    code, message = "error", resp.reason_phrase or f"HTTP {resp.status_code}"
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, dict):
        code = str(detail.get("code", code))
        message = str(detail.get("message", message))
    elif isinstance(detail, str):
        message = detail
    cls = DeviceRevoked if resp.status_code == 401 else DeviceAPIError
    return cls(resp.status_code, message[:500], code[:64])


async def _read_capped(resp: httpx.Response, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """The decoded body, refusing more than ``limit`` bytes. Decompresses itself (httpx's
    decoders have no output limit, so a small gzip/zstd bomb would expand in one chunk)."""
    encoding = resp.headers.get("content-encoding", "identity").strip().lower()
    if encoding in ("", "identity"):
        decoder = None
    elif encoding in ("gzip", "x-gzip", "deflate"):
        decoder = zlib.decompressobj(zlib.MAX_WBITS | 32)  # gzip or zlib header
    else:
        raise _invalid(f"unsupported Content-Encoding {encoding[:20]!r}")
    out = bytearray()

    def add(data: bytes) -> None:
        out.extend(data)
        if len(out) > limit:
            raise _invalid(f"more than {limit} bytes")

    try:
        # The transport's raw stream (not aiter_raw: a mock response may already be read).
        assert isinstance(resp.stream, httpx.AsyncByteStream)
        async for chunk in resp.stream:
            if decoder is None:
                add(chunk)
                continue
            while chunk:
                add(decoder.decompress(chunk, limit + 1 - len(out)))
                chunk = decoder.unconsumed_tail
        if decoder is not None:
            add(decoder.flush())
    except zlib.error as e:
        raise _invalid("bad compressed body") from e
    return bytes(out)


class DeviceClient:
    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 20.0,
        user_agent: str = "remote-deploy-device",
    ):
        headers = {
            PROTOCOL_HEADER: str(PROTOCOL_VERSION),
            "User-Agent": user_agent,
            "Accept-Encoding": "gzip",  # the only encodings _read_capped decodes
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "DeviceClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    async def _send(self, method: str, path: str, **kwargs: Any) -> tuple[httpx.Response, bytes]:
        """``(response, body)``; the body is read with a size cap (MAX_RESPONSE_BYTES)."""
        try:
            async with self._http.stream(method, path, **kwargs) as resp:
                body = await _read_capped(resp)
        except httpx.HTTPError as e:
            raise DeviceAPIError(0, f"Command Center unreachable: {e or type(e).__name__}") from e
        if resp.status_code >= 400:
            raise _error_from(resp, body)
        return resp, body

    @staticmethod
    def _parse(body: bytes, out: type[M]) -> M:
        try:
            return out.model_validate_json(body)
        except ValidationError as e:
            raise _invalid(f"{out.__name__}: {e.error_count()} invalid field(s)") from e

    async def _post(self, path: str, body: BaseModel, out: type[M]) -> M:
        _, raw = await self._send("POST", path, json=body.model_dump(mode="json"))
        return self._parse(raw, out)

    async def enroll(self, req: EnrollRequest) -> EnrollResponse:
        return await self._post("/device/enroll", req, EnrollResponse)

    async def get_config(
        self, etag: str | None = None, *, box_version: str = "", metrics_enabled: bool = True
    ) -> tuple[DeviceConfig | None, str | None]:
        """``(config, etag)``; config is ``None`` when unchanged since ``etag`` (304)."""
        headers = {
            BOX_VERSION_HEADER: box_version,
            METRICS_HEADER: "on" if metrics_enabled else "off",
        }
        if etag:
            headers["If-None-Match"] = etag
        resp, raw = await self._send("GET", "/device/config", headers=headers)
        new_etag = resp.headers.get("ETag", etag)
        if new_etag and len(new_etag) > 200:
            raise _invalid("ETag too long")
        if resp.status_code == 304:
            return None, new_etag
        return self._parse(raw, DeviceConfig), new_etag

    async def catalog(self) -> Catalog:
        """The CC's published model catalog (boxd fetches it when the config's
        ``catalog_version`` differs from its own)."""
        _, raw = await self._send("GET", "/device/catalog")
        return self._parse(raw, Catalog)

    async def heartbeat(self, hb: Heartbeat) -> HeartbeatAck:
        return await self._post("/device/heartbeat", hb, HeartbeatAck)

    async def progress(self, p: InstallProgress) -> None:
        await self._send("POST", "/device/progress", json=p.model_dump(mode="json"))

    async def checkin(self, req: CheckinRequest) -> CheckinResponse:
        return await self._post("/device/checkin", req, CheckinResponse)

    async def box_config(self) -> BoxConfig:
        """Full install config; 409 ``not_assigned`` for an unassigned machine."""
        _, raw = await self._send("GET", "/device/box-config")
        return self._parse(raw, BoxConfig)

    async def remote_access(self) -> RemoteAccessResponse:
        _, raw = await self._send("POST", "/device/remote-access")
        return self._parse(raw, RemoteAccessResponse)
