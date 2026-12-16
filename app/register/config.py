"""引擎配置适配：平台 ProductionConfig → 引擎运行参数（代理/接码/收码）。"""
from __future__ import annotations

import hashlib
import logging
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

SMSBOWER_DEFAULT_URL = "https://smsbower.page/stubs/handler_api.php"
HEROSMS_DEFAULT_URL = "https://hero-sms.com/stubs/handler_api.php"
SMS_DEFAULT_SERVICE = "dr"          # OpenAI
SMS_DEFAULT_COUNTRY = "52"          # 泰国（纯短信通道，本地程序确认的唯一国家）


def normalize_proxy_url(value: str) -> str:
    """统一代理格式：socks5:// → socks5h://（DNS 走代理，防泄漏）。"""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme == "socks5":
            return value.replace("socks5://", "socks5h://", 1)
    except Exception:
        pass
    return value


def select_proxy(cfg, email: str) -> str | None:
    """按运行时配置选择本账号出口代理；直连返回 None。"""
    mode = (cfg.proxy_mode or "direct").strip().lower()
    if mode == "direct":
        return None
    if mode == "static":
        pool = [(line or "").strip() for line in (cfg.proxy_pool or "").splitlines() if (line or "").strip()]
        if pool:
            digest = int(hashlib.sha256((email or "").encode()).hexdigest(), 16)
            return normalize_proxy_url(pool[digest % len(pool)])
        if cfg.proxy_url:
            return normalize_proxy_url(cfg.proxy_url)
        return None
    if mode == "dynamic":
        raise ValueError("动态提取地址不能直接作为代理，请先解析本次任务代理")
    return None


def sms_config_dict(cfg, *, proxy: str | None = None) -> dict | None:
    """把平台 SMS 配置映射为本地 sms_provider.create_sms_provider 的 config。"""
    platform = (cfg.sms_platform or "disabled").strip().lower()
    if platform == "disabled":
        return None
    base_url = (cfg.sms_base_url or "").strip()
    if platform == "smsbower" and not base_url:
        base_url = SMSBOWER_DEFAULT_URL
    if platform == "herosms" and not base_url:
        base_url = HEROSMS_DEFAULT_URL
    return {
        "sms_base_url": base_url,
        "sms_api_key": (cfg.sms_api_key or "").strip(),
        "sms_country": (cfg.sms_country or "").strip() or SMS_DEFAULT_COUNTRY,
        "sms_service": (cfg.sms_service or "").strip() or SMS_DEFAULT_SERVICE,
        "sms_max_price": cfg.sms_max_price,
        "sms_offers": [offer.model_dump() for offer in getattr(cfg, "sms_offers", [])],
        "sms_timeout": cfg.sms_timeout,
        "sms_budget": cfg.sms_budget,
        "sms_proxy": proxy if proxy is not None else select_proxy(cfg, "sms"),
        "sms_reuse_phone": getattr(cfg,"sms_reuse_phone",False),
        "sms_phone_success_max": getattr(cfg,"sms_phone_success_max",1),
    }
