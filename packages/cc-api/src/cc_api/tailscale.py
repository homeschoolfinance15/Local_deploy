"""Remote access keys (SPEC §6.3 step 6, §7.1). The CC mints a single-use, pre-authorized,
tagged auth key at enrollment; box-manager (milestone 6) joins the tailnet with it.

``RemoteAccessProvider`` is the seam: Tailscale's API today; Headscale (SPEC §18 Q4) would
be another implementation with a ``login_server``. Tagged devices have key expiry disabled
by default, so a box stays on the tailnet without re-auth.
"""

import logging
import time
from typing import Protocol

import httpx

from cc_api.settings import Settings
from remote_deploy_shared.device import TailscaleJoin

log = logging.getLogger("cc_api.tailscale")

KEY_EXPIRY_S = 7 * 24 * 3600  # matches the claim code: the install may wait on the bench
# What boxes are told when the Tailscale API fails; the details go to the CC log only.
API_FAILED = "The Command Center couldn't create a Tailscale key (details in its log)."


class RemoteAccessError(Exception):
    """``str(e)`` is sent to the box: keep it free of API responses and credentials."""


class RemoteAccessProvider(Protocol):
    name: str
    configured: bool

    async def mint_join(self, hostname: str) -> TailscaleJoin: ...

    async def aclose(self) -> None: ...


class NotConfigured:
    name = "none"
    configured = False

    async def mint_join(self, hostname: str) -> TailscaleJoin:
        raise RemoteAccessError(
            "Remote access not set up: no Tailscale credentials in the Command Center."
        )

    async def aclose(self) -> None:
        pass


class TailscaleAPI:
    """Tailscale API v2 with an API access token or an OAuth client (scope ``auth_keys``,
    allowed to use the box tags)."""

    name = "tailscale"
    configured = True

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.tailnet = settings.tailscale_tailnet
        self.tags = list(settings.tailscale_tags)
        self.login_server = settings.tailscale_login_server
        self._api_key = settings.tailscale_api_key
        self._oauth = (settings.tailscale_oauth_client_id, settings.tailscale_oauth_client_secret)
        self._token: tuple[str, float] | None = None  # (OAuth access token, expires at)
        self._http = httpx.AsyncClient(
            base_url=settings.tailscale_api_url, timeout=20, transport=transport
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _bearer(self) -> str:
        if self._api_key:
            return self._api_key
        if self._token and self._token[1] > time.monotonic() + 60:
            return self._token[0]
        client_id, secret = self._oauth
        r = await self._http.post(
            "/api/v2/oauth/token",
            data={
                "client_id": client_id,
                "client_secret": secret,
                "grant_type": "client_credentials",
            },
        )
        if r.status_code != 200:
            log.error("Tailscale OAuth failed (%s): %s", r.status_code, r.text[:500])
            raise RemoteAccessError(API_FAILED)
        try:
            data = r.json()
            token, expires_in = str(data["access_token"]), int(data.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as e:
            log.error("Tailscale OAuth: unexpected response: %r", r.text[:500])
            raise RemoteAccessError(API_FAILED) from e
        self._token = (token, time.monotonic() + expires_in)
        return self._token[0]

    async def mint_join(self, hostname: str) -> TailscaleJoin:
        body = {
            "capabilities": {
                "devices": {
                    "create": {
                        "reusable": False,
                        "ephemeral": False,
                        "preauthorized": True,
                        "tags": self.tags,
                    }
                }
            },
            "expirySeconds": KEY_EXPIRY_S,
            "description": f"box {hostname}"[:50],
        }
        try:
            token = await self._bearer()
            r = await self._http.post(
                f"/api/v2/tailnet/{self.tailnet}/keys",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.HTTPError as e:
            log.error("Tailscale API unreachable: %s", e or type(e).__name__)
            raise RemoteAccessError(API_FAILED) from e
        if r.status_code != 200:
            log.error("Tailscale API error (%s): %s", r.status_code, r.text[:500])
            raise RemoteAccessError(API_FAILED)
        try:
            key = str(r.json()["key"])
        except (ValueError, KeyError, TypeError) as e:
            log.error("Tailscale API: unexpected response: %r", r.text[:500])
            raise RemoteAccessError(API_FAILED) from e
        return TailscaleJoin(
            auth_key=key, hostname=hostname, tags=self.tags, login_server=self.login_server
        )


def make_provider(settings: Settings) -> RemoteAccessProvider:
    oauth = settings.tailscale_oauth_client_id and settings.tailscale_oauth_client_secret
    if settings.tailscale_api_key or oauth:
        return TailscaleAPI(settings)
    return NotConfigured()
