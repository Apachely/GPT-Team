"""Cloudflare Turnstile 配置读取与服务端验证。"""
import hashlib
import logging
from dataclasses import dataclass
from typing import Optional

import httpx
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings import settings_service

logger = logging.getLogger(__name__)

TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class TurnstileConfig:
    enabled: bool
    site_key: str
    secret_key: str

    @property
    def configured(self) -> bool:
        return bool(self.site_key and self.secret_key)

    @property
    def secret_fingerprint(self) -> str:
        if not self.secret_key:
            return ""
        digest = hashlib.sha256(self.secret_key.encode("utf-8")).hexdigest()
        return f"sha256:{digest[:12]}"


@dataclass(frozen=True)
class TurnstileVerification:
    success: bool
    error: Optional[str] = None
    unavailable: bool = False
    misconfigured: bool = False


class TurnstileService:
    """在启用时 fail-closed 验证 Turnstile token。"""

    async def get_config(self, session: AsyncSession) -> TurnstileConfig:
        enabled_raw = await settings_service.get_setting(
            session, "turnstile_enabled", "false"
        )
        return TurnstileConfig(
            enabled=str(enabled_raw).strip().lower() in {"1", "true", "yes", "on"},
            site_key=str(
                await settings_service.get_setting(session, "turnstile_site_key", "") or ""
            ).strip(),
            secret_key=str(
                await settings_service.get_setting(session, "turnstile_secret_key", "") or ""
            ).strip(),
        )

    async def get_public_config(self, session: AsyncSession) -> dict:
        config = await self.get_config(session)
        # 配置不完整时仍向前台标记启用；模板不会加载无 site key 的 widget，
        # 后端则始终 fail-closed，避免错误配置静默绕过防护。
        return {
            "enabled": config.enabled,
            "site_key": config.site_key if config.enabled else "",
        }

    async def verify(
        self,
        session: AsyncSession,
        token: Optional[str],
        remote_ip: Optional[str] = None,
    ) -> TurnstileVerification:
        config = await self.get_config(session)
        if not config.enabled:
            return TurnstileVerification(success=True)
        if not config.configured:
            logger.error("Turnstile 已启用但 Site Key 或 Secret Key 配置不完整")
            return TurnstileVerification(
                success=False,
                error="人机验证服务配置不完整，请联系管理员",
                misconfigured=True,
            )

        response_token = str(token or "").strip()
        if not response_token:
            return TurnstileVerification(success=False, error="请完成人机验证后再提交")
        if len(response_token) > 4096:
            return TurnstileVerification(success=False, error="人机验证失败，请刷新后重试")

        payload = {
            "secret": config.secret_key,
            "response": response_token,
        }
        if remote_ip and remote_ip != "unknown":
            payload["remoteip"] = remote_ip

        try:
            async with httpx.AsyncClient(timeout=TURNSTILE_TIMEOUT_SECONDS) as client:
                response = await client.post(TURNSTILE_SITEVERIFY_URL, data=payload)
                response.raise_for_status()
                result = response.json()
        except (httpx.TimeoutException, httpx.NetworkError):
            logger.warning("Turnstile siteverify 网络请求失败")
            return TurnstileVerification(
                success=False,
                error="人机验证服务暂时不可用，请稍后重试",
                unavailable=True,
            )
        except (httpx.HTTPError, ValueError, TypeError):
            logger.warning("Turnstile siteverify 返回异常")
            return TurnstileVerification(
                success=False,
                error="人机验证服务暂时不可用，请稍后重试",
                unavailable=True,
            )

        if not isinstance(result, dict) or result.get("success") is not True:
            error_codes = result.get("error-codes", []) if isinstance(result, dict) else []
            safe_codes = [str(code)[:80] for code in error_codes if isinstance(code, str)]
            logger.info("Turnstile 验证被拒绝: error_codes=%s", safe_codes)
            return TurnstileVerification(success=False, error="人机验证失败，请刷新后重试")

        return TurnstileVerification(success=True)


def get_request_ip(request: Request) -> str:
    """Use the peer normalized by the ASGI server's explicit proxy allowlist."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


turnstile_service = TurnstileService()
