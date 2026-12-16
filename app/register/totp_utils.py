"""TOTP 密钥规范化与 RFC 6238 动态验证码生成。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
from urllib.parse import parse_qs, urlparse


def normalize_totp_secret(value: str) -> str:
    """接受 Base32 密钥或 otpauth URI，返回无分隔符的大写 Base32。"""
    raw = str(value or "").strip()
    if raw.lower().startswith("otpauth://"):
        parsed = urlparse(raw)
        raw = (parse_qs(parsed.query).get("secret") or [""])[0]
    secret = "".join(ch for ch in raw.upper() if not ch.isspace() and ch != "-")
    if len(secret) < 8 or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for ch in secret):
        raise ValueError("2FA 密钥格式无效，请填写 Base32 密钥")
    try:
        base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    except Exception as exc:
        raise ValueError("2FA 密钥格式无效，请填写 Base32 密钥") from exc
    return secret


def generate_totp(secret: str, *, timestamp: float | None = None, period: int = 30) -> str:
    """生成 SHA-1、6 位、30 秒周期的标准 TOTP 验证码。"""
    normalized = normalize_totp_secret(secret)
    key = base64.b32decode(normalized + "=" * (-len(normalized) % 8), casefold=True)
    counter = int((time.time() if timestamp is None else timestamp) // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"
