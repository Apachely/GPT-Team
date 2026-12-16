"""超级管理员 SMTP 与邮箱验证码策略管理。"""
from __future__ import annotations

import logging
import re
import smtplib
import socket
import ssl
from email.utils import parseaddr
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.services.encryption import encryption_service
from app.services.mail import (
    DAILY_LIMIT,
    MAX_ATTEMPTS,
    CODE_TTL_SECONDS,
    SEND_INTERVAL_SECONDS,
    MailSettings,
    SMTP_SETTING_KEYS,
    VERIFICATION_SETTING_KEYS,
    mail_service,
)
from app.services.settings import settings_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["admin-smtp"])

NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
    "Expires": "0",
}

SMTP_HOST_MAX_LENGTH = 255
SMTP_USERNAME_MAX_LENGTH = 255
SMTP_FROM_EMAIL_MAX_LENGTH = 320
SMTP_FROM_NAME_MAX_LENGTH = 255
SMTP_PASSWORD_MAX_LENGTH = 4096

# Settings are deliberately named in one place so the API, HTML page, and
# runtime MailService use precisely the same persisted values.
SMTP_CONFIG_KEYS = (
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_from_email",
    "smtp_from_name",
    "smtp_tls",
    "smtp_starttls",
    *VERIFICATION_SETTING_KEYS,
)


def _json(data: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=data, headers=NO_STORE_HEADERS)


async def _payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        value = await request.json()
        if not isinstance(value, dict):
            raise HTTPException(status_code=422, detail="请求正文必须是 JSON 对象")
        return value
    try:
        form = await request.form()
        return {key: value for key, value in form.items()}
    except Exception as exc:
        raise HTTPException(status_code=422, detail="无法解析请求正文") from exc


def _first(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data:
            return data[name]
    return default


def _text(
    data: dict[str, Any],
    *names: str,
    default: str = "",
    max_length: int = 255,
) -> str:
    raw = _first(data, *names, default=default)
    value = str(raw).strip() if raw is not None else ""
    if len(value) > max_length:
        raise HTTPException(status_code=422, detail=f"{names[0]} 长度不能超过 {max_length} 个字符")
    return value


def _integer(
    data: dict[str, Any],
    *names: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = _first(data, *names, default=default)
    if raw in (None, ""):
        value = default
    else:
        if isinstance(raw, bool):
            raise HTTPException(status_code=422, detail=f"{names[0]} 必须是整数")
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"{names[0]} 必须是整数") from exc
        if str(raw).strip() not in {str(value), f"+{value}"}:
            raise HTTPException(status_code=422, detail=f"{names[0]} 必须是整数")
    if value < minimum or value > maximum:
        raise HTTPException(
            status_code=422,
            detail=f"{names[0]} 必须在 {minimum} 到 {maximum} 之间",
        )
    return value


def _boolean(data: dict[str, Any], *names: str, default: bool) -> bool:
    raw = _first(data, *names, default=default)
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _valid_email(value: str) -> bool:
    if not value or len(value) > SMTP_FROM_EMAIL_MAX_LENGTH:
        return False
    display, address = parseaddr(value)
    if display or address != value:
        return False
    return bool(re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+", value))


def _setting_values_to_config(values: dict[str, str], env_config: MailSettings) -> MailSettings:
    """Use MailService's canonical runtime overlay without exposing secrets."""
    # The public runtime resolver is the single source of truth for precedence,
    # type conversion, and .env fallback.
    from app.services.mail import _runtime_config  # local to keep this module API-focused

    return _runtime_config(env_config, values)


async def _current_config(db: AsyncSession) -> tuple[MailSettings, dict[str, str]]:
    # Read through MailService so DB changes are effective immediately, including
    # after process restart, while preserving environment compatibility.
    config = await mail_service.get_runtime_config(db)
    # Re-read only non-secret metadata for the response.  The encrypted value is
    # used solely to calculate password_configured and is never returned.
    from app.services.mail import _read_mail_settings

    values = await _read_mail_settings(db)
    return config, values


def _public_config(config: MailSettings) -> dict[str, Any]:
    return {
        "smtp_host": config.smtp_host,
        "smtp_port": int(config.smtp_port),
        "smtp_username": config.smtp_username,
        "smtp_from_email": config.from_address if config.smtp_from_email or config.smtp_from else config.smtp_from_email,
        "smtp_from_name": config.smtp_from_name,
        "smtp_tls": bool(config.smtp_tls),
        "smtp_starttls": bool(config.smtp_starttls),
        "verification_code_ttl_seconds": int(config.verification_code_ttl_seconds),
        "verification_send_interval_seconds": int(config.verification_send_interval_seconds),
        "verification_daily_limit": int(config.verification_daily_limit),
        "verification_max_attempts": int(config.verification_max_attempts),
        "password_configured": bool(config.smtp_password_encrypted),
    }


def _response_config(config: MailSettings) -> dict[str, Any]:
    # Never include config.smtp_password_encrypted in this structure.
    return {"success": True, "config": _public_config(config)}


async def build_smtp_settings_context(db: AsyncSession) -> dict[str, Any]:
    """Return the non-secret SMTP values used by standalone and embedded views."""
    config, _values = await _current_config(db)
    return _public_config(config)


@router.get("/smtp", response_class=HTMLResponse, include_in_schema=False)
async def smtp_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """SMTP settings page; restricted to a session-authenticated super admin."""
    from app.main import templates
    from app.routes.admin import build_admin_base_context

    context = await build_admin_base_context(request, db, principal, "agents")
    context.update({"smtp_config": await build_smtp_settings_context(db)})
    return templates.TemplateResponse(
        request,
        "admin/smtp/index.html",
        context,
        headers=NO_STORE_HEADERS,
    )


@router.get("/smtp/config")
async def get_smtp_config(
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Return SMTP and verification settings without any password material."""
    config, _values = await _current_config(db)
    return _json(_response_config(config))


async def _save_smtp_config(
    request: Request,
    db: AsyncSession,
) -> JSONResponse:
    data = await _payload(request)
    host = _text(data, "smtp_host", "host", max_length=SMTP_HOST_MAX_LENGTH)
    port = _integer(data, "smtp_port", "port", default=587, minimum=1, maximum=65535)
    username = _text(data, "smtp_username", "username", max_length=SMTP_USERNAME_MAX_LENGTH)
    from_email = _text(
        data,
        "smtp_from_email",
        "from_email",
        "smtp_from",
        "from",
        max_length=SMTP_FROM_EMAIL_MAX_LENGTH,
    )
    from_name = _text(
        data,
        "smtp_from_name",
        "from_name",
        max_length=SMTP_FROM_NAME_MAX_LENGTH,
    )
    smtp_tls = _boolean(data, "smtp_tls", "tls", default=True)
    smtp_starttls = _boolean(data, "smtp_starttls", "starttls", default=True)
    ttl_seconds = _integer(
        data,
        "verification_code_ttl_seconds",
        "code_ttl_seconds",
        "ttl_seconds",
        default=CODE_TTL_SECONDS,
        minimum=1,
        maximum=86400,
    )
    send_interval_seconds = _integer(
        data,
        "verification_send_interval_seconds",
        "send_interval_seconds",
        default=SEND_INTERVAL_SECONDS,
        minimum=0,
        maximum=86400,
    )
    daily_limit = _integer(
        data,
        "verification_daily_limit",
        "daily_limit",
        default=DAILY_LIMIT,
        minimum=1,
        maximum=100000,
    )
    max_attempts = _integer(
        data,
        "verification_max_attempts",
        "max_attempts",
        default=MAX_ATTEMPTS,
        minimum=1,
        maximum=1000,
    )

    if from_email and not _valid_email(from_email):
        raise HTTPException(status_code=422, detail="from email 格式无效")
    # An empty host is allowed for an explicitly disabled/unconfigured setup;
    # test/send operations will return a safe SMTP 未配置 error.
    password = _text(
        data,
        "password",
        "smtp_password",
        "smtp_password_plaintext",
        default="",
        max_length=SMTP_PASSWORD_MAX_LENGTH,
    )
    clear_password = _boolean(data, "clear_password", default=False)

    values: dict[str, str] = {
        "smtp_host": host,
        "smtp_port": str(port),
        "smtp_username": username,
        "smtp_from_email": from_email,
        # Keep the old .env/Setting spelling in sync for older service readers.
        "smtp_from": from_email,
        "smtp_from_name": from_name,
        "smtp_tls": str(smtp_tls).lower(),
        "smtp_starttls": str(smtp_starttls).lower(),
        "verification_code_ttl_seconds": str(ttl_seconds),
        "verification_send_interval_seconds": str(send_interval_seconds),
        "verification_daily_limit": str(daily_limit),
        "verification_max_attempts": str(max_attempts),
    }
    if password:
        values["smtp_password_encrypted"] = encryption_service.encrypt_token(password)
    elif clear_password:
        values["smtp_password_encrypted"] = ""
    else:
        # Do not overwrite an existing encrypted password when the password
        # field is left blank.  Setting.update_settings needs only changed keys.
        current = await mail_service.get_runtime_config(db)
        if current.smtp_password_encrypted:
            values.pop("smtp_password_encrypted", None)

    success = await settings_service.update_settings(db, values)
    if not success:
        return _json({"success": False, "error": "SMTP 配置保存失败，请稍后重试"}, status_code=500)

    config = await mail_service.get_runtime_config(db)
    logger.info(
        "管理员更新 SMTP 配置: host=%s, port=%s, username_configured=%s, from_configured=%s, password_configured=%s, tls=%s, starttls=%s",
        config.smtp_host,
        config.smtp_port,
        bool(config.smtp_username),
        bool(config.from_address),
        bool(config.smtp_password_encrypted),
        config.smtp_tls,
        config.smtp_starttls,
    )
    return _json({
        "success": True,
        "message": "SMTP 配置已保存",
        "config": _public_config(config),
    })


@router.post("/smtp")
async def save_smtp_config(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Persist SMTP and verification policy settings."""
    return await _save_smtp_config(request, db)


@router.post("/smtp/config")
async def save_smtp_config_alias(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """JSON/API alias for the form-oriented POST /admin/smtp endpoint."""
    return await _save_smtp_config(request, db)


@router.post("/smtp/test")
async def test_smtp(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Send a test message to the explicitly submitted recipient."""
    data = await _payload(request)
    recipient = _text(
        data,
        "recipient",
        "to_email",
        "email",
        max_length=SMTP_FROM_EMAIL_MAX_LENGTH,
    )
    if not _valid_email(recipient):
        raise HTTPException(status_code=422, detail="测试邮件收件地址格式无效")

    config = await mail_service.get_runtime_config(db)
    try:
        await mail_service.send(
            recipient,
            "SMTP 配置测试邮件",
            "这是一封 SMTP 配置测试邮件。若您收到此邮件，说明 SMTP 配置已生效。",
            db=db,
            config=config,
        )
    except Exception:
        # Do not return low-level SMTP details, which may include server names or
        # credentials.  The audit middleware records no request body/password.
        logger.exception("SMTP 测试邮件发送失败")
        return _json({"success": False, "error": "测试邮件发送失败，请检查 SMTP 配置"}, status_code=400)

    logger.info("SMTP 测试邮件已发送: recipient=%s", recipient)
    return _json({"success": True, "message": "测试邮件已发送", "recipient": recipient})


@router.post("/smtp/test-connection")
async def test_smtp_connection(
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Check SMTP transport and authentication without sending a message."""
    config = await mail_service.get_runtime_config(db)
    try:
        await mail_service.test_connection(db=db, config=config)
    except smtplib.SMTPAuthenticationError:
        logger.exception("SMTP 连通性测试失败: authentication")
        return _json(
            {"success": False, "error": "SMTP 登录失败，请确认用户名和邮箱授权码是否正确"},
            status_code=400,
        )
    except (socket.gaierror, ConnectionRefusedError, TimeoutError, smtplib.SMTPConnectError):
        logger.exception("SMTP 连通性测试失败: transport")
        return _json(
            {"success": False, "error": "无法连接 SMTP 服务器，请检查服务器地址和端口"},
            status_code=400,
        )
    except (ssl.SSLError, smtplib.SMTPNotSupportedError):
        logger.exception("SMTP 连通性测试失败: encryption")
        return _json(
            {"success": False, "error": "SMTP 加密协商失败，请检查加密方式和端口是否匹配"},
            status_code=400,
        )
    except Exception:
        # Keep transport and authentication details server-side because SMTP
        # errors can contain hostnames, usernames, and provider-specific data.
        logger.exception("SMTP 连通性测试失败")
        return _json(
            {"success": False, "error": "SMTP 连通性测试失败，请检查服务器、端口、加密方式和登录信息"},
            status_code=400,
        )

    logger.info("SMTP 连通性测试成功: host=%s, port=%s", config.smtp_host, config.smtp_port)
    return _json({"success": True, "message": "SMTP 连接正常"})
