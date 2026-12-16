"""审计日志专用的递归脱敏工具。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.config import settings

_REDACTED = "<redacted>"
_SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "cookie",
    "authorization",
    "apikey",
    "api_key",
    "oauth",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "sessiontoken",
    "clientsecret",
    "credential",
    "codeverifier",
    "oauthcode",
    "otp",
)
_SECRET_EXACT_KEYS = {
    "email",
    "memberemail",
    "useremail",
    "owneremail",
    "pwd",
    "secret",
    "merchantsecret",
    "merchantconfigencrypted",
    "token",
    "auth",
    "bearer",
    "otp",
    "emailotp",
    "verificationcode",
    "xapikey",
    "setcookie",
}
_CODE_KEYS = {
    "code",
    "codes",
    "redeemcode",
    "redemptioncode",
    "originalcode",
    "callbacktext",
}
_PROXY_KEYS = {"proxy", "proxyurl", "http_proxy", "https_proxy", "all_proxy"}
_URL_KEYS = {"url", "uri", "callback", "callbackurl", "redirecturi", "query", "querystring"}
_BASE64_RE = re.compile(r"^[A-Za-z0-9+/=_-]{40,}$")
_JWT_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?$")
_BEARER_RE = re.compile(r"^\s*(?:bearer|basic)\s+\S+", re.IGNORECASE)
_PROXY_CREDENTIAL_RE = re.compile(r"^[a-z][a-z0-9+.-]*://[^/@\s]+@", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")


def mask_email_for_display(value: Any) -> Any:
    """保留可识别域名的局部邮箱摘要，不保存邮箱原文。"""
    if value is None:
        return None
    text = str(value)

    def replace(match: re.Match[str]) -> str:
        local, domain = match.group(0).split("@", 1)
        return f"{local[:1] or '*'}***@{domain}"

    return _EMAIL_RE.sub(replace, text)


def short_redemption_code(value: Any) -> str:
    """只保留兑换码首尾少量字符，供业务时间线安全展示。"""
    text = str(value or "").strip()
    if not text:
        return "兑换码"
    if len(text) <= 8:
        return "兑换码"
    return f"{text[:4]}…{text[-4:]}"


def _normalized_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9_]", "", str(key).lower())


def fingerprint(value: Any, *, purpose: str = "audit") -> str | None:
    """返回不可逆 HMAC 指纹；日志中不得保存 API key、Token 等原值。"""
    if value is None:
        return None
    raw = str(value).encode("utf-8", errors="replace")
    key = settings.effective_session_secret_key.encode("utf-8", errors="replace")
    digest = hmac.new(key, purpose.encode("utf-8") + b"\0" + raw, hashlib.sha256).hexdigest()
    return f"hmac-sha256:{digest[:24]}"


def mask(value: Any, *, purpose: str = "audit") -> str:
    """用长度和 HMAC 指纹替代敏感值，不保留任何原始字符。"""
    if value is None:
        return _REDACTED
    raw = str(value)
    return f"<redacted len={len(raw)} fp={fingerprint(raw, purpose=purpose)}>"


def _sanitize_url(value: str) -> str:
    """保留 URL 的路由信息，移除用户凭据并脱敏 query/fragment。"""
    try:
        parsed = urlsplit(value)
    except Exception:
        return mask(value, purpose="url")

    # 纯 query string 也按键递归处理。
    if not parsed.scheme and not parsed.netloc and ("=" in value or "&" in value):
        pairs = parse_qsl(value.lstrip("?"), keep_blank_values=True)
        return urlencode([
            (key, mask(val, purpose=f"query:{key}")) if val else (key, val)
            for key, val in pairs
        ])

    if not parsed.scheme and not parsed.netloc:
        return value

    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    port = f":{parsed.port}" if parsed.port else ""
    userinfo = "<redacted>@" if parsed.username is not None or parsed.password is not None else ""
    netloc = f"{userinfo}{hostname}{port}"
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    safe_query = urlencode([
        (key, mask(val, purpose=f"query:{key}")) if val else (key, val)
        for key, val in pairs
    ])
    safe_fragment = "<redacted>" if parsed.fragment else ""
    return urlunsplit((parsed.scheme, netloc, parsed.path, safe_query, safe_fragment))


def _is_secret_key(key: str) -> bool:
    compact = key.replace("_", "")
    return compact in _SECRET_EXACT_KEYS or any(part in compact for part in _SECRET_KEY_PARTS)


def redact(value: Any, *, key: Any = "", _depth: int = 0) -> Any:
    """递归脱敏任意 JSON-like 值，并限制递归深度。"""
    if _depth > 20:
        return "<max-depth>"

    normalized = _normalized_key(key)
    compact = normalized.replace("_", "")

    if _is_secret_key(normalized):
        return mask(value, purpose=compact or "secret")
    if compact in {item.replace("_", "") for item in _CODE_KEYS}:
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return [mask(item, purpose="redemption-code") for item in value]
        return mask(value, purpose="redemption-code")
    if normalized in _PROXY_KEYS or compact in {item.replace("_", "") for item in _PROXY_KEYS}:
        return _sanitize_url(str(value)) if value else value

    if isinstance(value, Mapping):
        return {
            str(child_key): redact(child_value, key=child_key, _depth=_depth + 1)
            for child_key, child_value in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact(item, _depth=_depth + 1) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return mask(value.hex(), purpose="binary")
    if not isinstance(value, str):
        return value

    stripped = value.strip()
    if normalized in _URL_KEYS or compact in {item.replace("_", "") for item in _URL_KEYS}:
        return _sanitize_url(value)
    if _BEARER_RE.match(stripped) or _JWT_RE.match(stripped):
        return mask(value, purpose="token")
    if _PROXY_CREDENTIAL_RE.match(stripped) or ("://" in stripped and "?" in stripped):
        return _sanitize_url(value)
    if _BASE64_RE.fullmatch(stripped):
        try:
            decoded = base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
            if len(decoded) >= 16:
                return mask(value, purpose="base64")
        except Exception:
            pass
    return _EMAIL_RE.sub(lambda match: mask(match.group(0), purpose="email"), value)


def serialize_details(details: Any, max_length: int | None = None) -> str | None:
    """返回已脱敏、有效 JSON 且严格限长的详情。"""
    if details is None:
        return None
    limit = max(256, int(max_length or settings.audit_details_max_length))
    safe = redact(details)
    encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded) <= limit:
        return encoded

    summary = {
        "_truncated": True,
        "serialized_length": len(encoded),
        "fingerprint": fingerprint(encoded, purpose="truncated-details"),
    }
    result = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    return result[:limit]
