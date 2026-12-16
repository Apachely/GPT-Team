"""Baseline browser security response headers."""
from __future__ import annotations

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class SecurityHeadersMiddleware:
    """Add conservative headers that do not interfere with existing assets."""

    def __init__(self, app: ASGIApp, *, enable_hsts: bool = False) -> None:
        self.app = app
        self.enable_hsts = enable_hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                path = scope.get("path", "")
                if any(path == prefix or path.startswith(prefix + "/") for prefix in ("/admin", "/admin-v2", "/agent", "/agent-v2", "/auth")):
                    if "no-store" not in headers.get("cache-control", "").lower():
                        headers["Cache-Control"] = "no-store, private"
                if "x-content-type-options" not in headers:
                    headers["X-Content-Type-Options"] = "nosniff"
                if "x-frame-options" not in headers:
                    headers["X-Frame-Options"] = "DENY"
                if "referrer-policy" not in headers:
                    headers["Referrer-Policy"] = "same-origin"
                if "permissions-policy" not in headers:
                    headers["Permissions-Policy"] = (
                        "camera=(), microphone=(), geolocation=()"
                    )
                if self.enable_hsts and "strict-transport-security" not in headers:
                    headers["Strict-Transport-Security"] = (
                        "max-age=31536000; includeSubDomains"
                    )
            await send(message)

        await self.app(scope, receive, send_with_headers)
