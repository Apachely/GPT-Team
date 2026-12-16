"""登录人机验证：客户端工作量证明 + 签名挑战，抵御脚本爆破。

挑战由服务端签发并签名，客户端须计算 SHA-256(challenge+nonce) 前导零。
无状态校验（挑战内置过期时间与 HMAC 签名），不依赖会话存储。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

from app.config import settings

_POW_TTL_SECONDS = 300
_POW_DIFFICULTY = 4  # 前导 hex 零位数；平均约 6.5 万次尝试


def issue() -> dict[str, Any]:
    challenge = secrets.token_hex(16)
    expires = int(time.time()) + _POW_TTL_SECONDS
    payload = f"{challenge}.{expires}"
    sig = hmac.new(
        settings.effective_session_secret_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "challenge": challenge,
        "expires": expires,
        "sig": sig,
        "difficulty": _POW_DIFFICULTY,
    }


def verify(
    challenge: Any,
    expires: Any,
    sig: Any,
    nonce: Any,
    *,
    difficulty: int | None = None,
) -> bool:
    if not isinstance(challenge, str) or not challenge or len(challenge) > 128:
        return False
    try:
        expires_int = int(expires)
    except (TypeError, ValueError):
        return False
    now = int(time.time())
    if expires_int < now - _POW_TTL_SECONDS or expires_int > now + _POW_TTL_SECONDS:
        return False
    if not isinstance(sig, str) or not sig:
        return False
    payload = f"{challenge}.{expires_int}"
    expected = hmac.new(
        settings.effective_session_secret_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not secrets.compare_digest(expected, sig):
        return False
    if not isinstance(nonce, str) or len(nonce) > 64 or not nonce.isdigit():
        return False
    digest = hashlib.sha256(f"{challenge}{nonce}".encode("utf-8")).hexdigest()
    diff = int(difficulty or _POW_DIFFICULTY)
    return digest.startswith("0" * diff)


def require_pow(data: dict[str, Any]) -> None:
    """登录路由统一入口：校验失败抛出 ValueError，调用方转为 4xx。"""
    if not verify(
        data.get("pow_challenge"),
        data.get("pow_expires"),
        data.get("pow_sig"),
        data.get("pow_nonce"),
    ):
        raise ValueError("人机验证未通过，请刷新页面后重试")
