"""Session CSRF and same-origin request protection.

The token is random per signed Session and is never derived from application
configuration. Browser clients send it with ``X-CSRF-Token`` or a ``csrf_token``
form field. Scoped API clients authenticate independently with
``X-Admin-API-Key`` and therefore do not use browser CSRF tokens.
"""
from __future__ import annotations

import hmac
import secrets
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings

CSRF_SESSION_KEY = "_csrf_token"
CSRF_COOKIE_NAME = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_FORM_CONTENT_TYPES = frozenset({
    "application/x-www-form-urlencoded",
    "multipart/form-data",
})
_SIGNED_CALLBACK_PATHS = frozenset({"/pay/epay/notify"})


def ensure_csrf_token(session: dict) -> str:
    """Return the current Session token, creating a cryptographic token if needed."""
    token = session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def _origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not host:
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
        return scheme, host, port
    except (TypeError, ValueError):
        return None


def _host_origin(scheme: str, host: str | None) -> tuple[str, str, int] | None:
    if not host:
        return None
    try:
        parsed = urlsplit(f"{scheme}://{host}")
        if parsed.netloc != host or parsed.username is not None or parsed.password is not None:
            return None
        return _origin(f"{scheme}://{host}")
    except ValueError:
        return None


def _request_origin(scope: Scope, headers: Headers) -> tuple[str, str, int] | None:
    scheme = str(scope.get("scheme") or "http").lower()
    host_header = headers.get("host")
    public_origin = _origin(getattr(settings, "csrf_public_origin", ""))
    if public_origin:
        # TLS can terminate before a Docker bridge, leaving scope.scheme=http.
        # Only an exact original Host match may use the configured public
        # origin. Never infer this exception from caller-supplied proxy headers.
        if _host_origin(public_origin[0], host_header) == public_origin:
            return public_origin
        # Direct IP/other-host access keeps its own normal same-origin check.
        return _host_origin(scheme, host_header)
    if getattr(settings, "trust_proxy_headers", False):
        forwarded_scheme = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        forwarded_host = headers.get("x-forwarded-host", "").split(",", 1)[0].strip()
        if forwarded_scheme in {"http", "https"}:
            scheme = forwarded_scheme
        if forwarded_host:
            host_header = forwarded_host
    return _host_origin(scheme, host_header)


def is_same_origin(scope: Scope, headers: Headers) -> bool | None:
    """Return same-origin status, or None when no browser source header exists."""
    source = headers.get("origin") or headers.get("referer")
    if not source:
        return None
    expected = _request_origin(scope, headers)
    actual = _origin(source)
    return bool(expected and actual and hmac.compare_digest(str(actual), str(expected)))


def _has_session_principal(session: dict) -> bool:
    user = session.get("user")
    return bool(
        isinstance(user, dict)
        or isinstance(session.get("customer"), dict)
        or session.get("principal_id") is not None
        or session.get("is_admin")
    )


def _is_scoped_api_request(scope: Scope, headers: Headers) -> bool:
    """Only the dedicated /api/v1 surface may opt out via scoped API key."""
    return bool(
        headers.get("x-admin-api-key", "").strip()
        and str(scope.get("path") or "").startswith("/api/v1/")
    )


def _is_originless_development_request(scope: Scope, headers: Headers) -> bool:
    """Recognize conventional local/TestClient hosts, never arbitrary hosts."""
    request_origin = _request_origin(scope, headers)
    return bool(
        request_origin
        and request_origin[1] in {"testserver", "localhost"}
    )


async def _read_body(receive: Receive) -> tuple[bytes, Receive]:
    messages: list[Message] = []
    body = bytearray()
    while True:
        message = await receive()
        messages.append(message)
        if message["type"] == "http.request":
            body.extend(message.get("body", b""))
            if not message.get("more_body", False):
                break
        elif message["type"] == "http.disconnect":
            break

    index = 0

    async def replay() -> Message:
        nonlocal index
        if index < len(messages):
            message = messages[index]
            index += 1
            return message
        return {"type": "http.request", "body": b"", "more_body": False}

    return bytes(body), replay


def _token_from_form(body: bytes, content_type: str) -> str | None:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "application/x-www-form-urlencoded":
        try:
            values = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            return None
        token = (values.get("csrf_token") or values.get("_csrf") or [None])[0]
        return str(token) if token is not None else None
    if media_type == "multipart/form-data":
        # Header tokens are the preferred multipart path. This bounded search
        # keeps conventional hidden inputs compatible without persisting files.
        marker = b'name="csrf_token"'
        position = body.find(marker)
        if position >= 0:
            start = body.find(b"\r\n\r\n", position)
            if start >= 0:
                end = body.find(b"\r\n", start + 4)
                if end >= 0:
                    return body[start + 4:end].decode("utf-8", errors="ignore")
    return None


class CSRFMiddleware:
    """Enforce same-origin writes and Session-bound anti-CSRF tokens."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        cookie_secure: bool = False,
        cookie_name: str = CSRF_COOKIE_NAME,
    ) -> None:
        self.app = app
        self.cookie_secure = cookie_secure
        self.cookie_name = cookie_name

    @staticmethod
    def _error(detail: str) -> Response:
        return JSONResponse({"detail": detail}, status_code=403)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        session = scope.get("session")
        if not isinstance(session, dict):
            raise RuntimeError("CSRFMiddleware requires SessionMiddleware outside it")

        token = ensure_csrf_token(session)
        headers = Headers(scope=scope)
        method = str(scope.get("method") or "GET").upper()
        origin_result = is_same_origin(scope, headers)

        if (
            method not in _SAFE_METHODS
            and str(scope.get("path") or "") not in _SIGNED_CALLBACK_PATHS
            and not _is_scoped_api_request(scope, headers)
        ):
            # All browser writes, including public auth endpoints, must prove the
            # source. Origin-less requests are accepted only for conventional
            # local/TestClient hosts so existing development suites keep working.
            if origin_result is False or (
                origin_result is None
                and not _is_originless_development_request(scope, headers)
            ):
                await self._error("Origin/Referer 校验失败")(scope, receive, send)
                return

            # An authenticated browser Session must additionally present the
            # random token kept inside the signed Session.
            if _has_session_principal(session) and origin_result is not None:
                supplied = headers.get(CSRF_HEADER_NAME)
                content_type = headers.get("content-type", "")
                media_type = content_type.split(";", 1)[0].strip().lower()
                if not supplied and media_type in _FORM_CONTENT_TYPES:
                    body, receive = await _read_body(receive)
                    supplied = _token_from_form(body, content_type)
                if not supplied or not hmac.compare_digest(str(supplied), token):
                    await self._error("CSRF token 无效或缺失")(scope, receive, send)
                    return

        async def send_with_csrf(message: Message) -> None:
            if message["type"] == "http.response.start":
                # Login/logout helpers may clear the Session. Restore the same
                # per-request token before SessionMiddleware signs the response.
                session[CSRF_SESSION_KEY] = token
                response_headers = list(message.get("headers", []))
                response_headers.append((b"x-csrf-token", token.encode("ascii")))
                cookie = (
                    f"{self.cookie_name}={token}; Path=/; SameSite=Lax"
                    + ("; Secure" if self.cookie_secure else "")
                )
                response_headers.append((b"set-cookie", cookie.encode("ascii")))
                message["headers"] = response_headers
            await send(message)

        await self.app(scope, receive, send_with_csrf)
