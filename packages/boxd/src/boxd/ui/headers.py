"""Security response headers for the control panel (:80) and the chat gate (:3000).

Chat is the same site as the control panel (another port on the same host), so
``SameSite`` cookies don't stop a Chat page from framing the panel and clicking its
one-click actions (grant support access, reconnect tunnel). The panel refuses all
framing; the gate only allows same-origin frames, which Open WebUI uses itself.
"""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PANEL_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
CHAT_HEADERS = {"Content-Security-Policy": "frame-ancestors 'self'"}


class SecurityHeaders:
    """Pure ASGI middleware (streams untouched): adds each header the response lacks."""

    def __init__(self, app: ASGIApp, headers: dict[str, str]):
        self.app = app
        self.headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    if name not in headers:
                        headers.append(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
