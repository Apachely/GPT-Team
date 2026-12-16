"""会员认证、纯邀请码注册与申请状态路由。"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status as http_status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.config import settings
from app.database import get_db
from app.dependencies.auth import require_agent, require_principal
from app.services.account_auth import (
    AuthenticationError,
    ROLE_AGENT,
    account_service,
    get_model,
    write_principal_session,
)
from app.services.agent_registration import InviteError, agent_registration_service
from app.services.audit import AUDIT_REASON_MESSAGES, audit_business_event, enrich_audit_context, set_session_actor
from app.services.auth import auth_service
from app.services.mail import VerificationError, email_verification_service, mail_service
from app.services.settings import settings_service
from app.services.turnstile import get_request_ip, turnstile_service
from app.utils.redaction import fingerprint, mask_email_for_display
from app.utils.branding import site_logo_url

logger = logging.getLogger(__name__)
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))
router = APIRouter(prefix="/agent", tags=["agent-auth"])

_RATE_WINDOW_SECONDS = 15 * 60
_RATE_LIMITS = {
    "login": 10,
    "register": 10,
    "send-code": 5,
    "send-login-code": 5,
    "forgot": 5,
}
# (操作, IP, 归一化账号) -> (次数, 窗口开始时间)。验证码服务的 DB 邮件频率
# 限制保持不变；这里仅提供入口 IP+账号组合保护。
_rate_attempts: dict[tuple[str, str, str], tuple[int, float]] = {}
_rate_lock = Lock()
_RATE_MAX_KEYS = 20_000
_GENERIC_LOGIN_ERROR = "账号或凭据错误"
_GENERIC_REGISTER_ERROR = "注册信息或邀请码无效"
_INVITE_CONTEXT_SALT = "agent-registration-invite-origin-v1"
_INVITE_CONTEXT_MAX_AGE = 24 * 60 * 60
# 注册阶段可安全回显的邀请码/资料错误（均来自 InviteError 的白名单前缀）。
_REGISTER_SAFE_ERROR_PREFIXES = (
    "邀请码必填", "邀请码无效", "邀请码已", "邀请码邀请人", "邀请链",
    "邮箱或用户名已存在", "禁止自邀", "已达", "已达到最大",
)
_PENDING_LOGIN_ERROR = "账号正在等待审核"
_PENDING_LOGIN_DETAIL = "账号正在等待审核通过，请稍后再试"
# 可信的认证失败文案：account_auth 抛出的这些消息可以安全地原样回显，
# 便于用户区分“账号不存在 / 密码错误 / 账号被停用”，不再笼统提示凭据错误。
_SAFE_LOGIN_ERRORS = frozenset({
    _PENDING_LOGIN_ERROR,
    "该账号不存在，请确认邮箱或用户名是否正确",
    "密码错误，请重新输入",
    "账号已被停用，请联系管理员",
    "账号当前不可用，请联系管理员",
    "该账号无权登录此入口",
    "账号正在等待审核通过，请稍后再试",
})


def _client_ip(request: Request) -> str:
    # Do not trust a client-supplied forwarding header.  Unless the ASGI
    # deployment explicitly normalizes proxy headers, an attacker can rotate
    # X-Forwarded-For on every attempt and bypass the login bucket.
    return str(request.client.host if request.client else "unknown")[:128]


def _account_key(value: str) -> str:
    return str(value or "").strip().lower()[:255] or "unknown"


def _rate_key(request: Request, operation: str, account: str) -> tuple[str, str, str]:
    return operation, _client_ip(request), _account_key(account)


def _retry_after(key: tuple[str, str, str]) -> int | None:
    now = time.monotonic()
    limit = _RATE_LIMITS[key[0]]
    with _rate_lock:
        current = _rate_attempts.get(key)
        if current is None:
            return None
        count, started = current
        elapsed = now - started
        if elapsed >= _RATE_WINDOW_SECONDS:
            _rate_attempts.pop(key, None)
            return None
        if count >= limit:
            return max(1, int(_RATE_WINDOW_SECONDS - elapsed))
        return None


def _record_attempt(key: tuple[str, str, str]) -> None:
    now = time.monotonic()
    with _rate_lock:
        count, started = _rate_attempts.get(key, (0, now))
        if now - started >= _RATE_WINDOW_SECONDS:
            count, started = 0, now
        _rate_attempts[key] = (count + 1, started)
        if len(_rate_attempts) > _RATE_MAX_KEYS:
            expired = [item for item, (_, created) in _rate_attempts.items() if now - created >= _RATE_WINDOW_SECONDS]
            for item in expired:
                _rate_attempts.pop(item, None)
            if len(_rate_attempts) > _RATE_MAX_KEYS:
                oldest = min(_rate_attempts, key=lambda item: _rate_attempts[item][1])
                _rate_attempts.pop(oldest, None)


def _clear_attempts(key: tuple[str, str, str]) -> None:
    with _rate_lock:
        _rate_attempts.pop(key, None)


def clear_login_attempts_for_account(*identifiers: str) -> None:
    """Release login throttles after a verified password reset.

    Login limits include the client IP, so clearing only the current request
    key would leave a user locked out after an administrator resets a password.
    """
    normalized = {_account_key(value) for value in identifiers if str(value or "").strip()}
    if not normalized:
        return
    with _rate_lock:
        stale = [key for key in _rate_attempts if key[0] == "login" and key[2] in normalized]
        for key in stale:
            _rate_attempts.pop(key, None)


def _enforce_attempt_limit(request: Request, operation: str, account: str) -> None:
    key = _rate_key(request, operation, account)
    retry = _retry_after(key)
    if retry is not None:
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail="请求过于频繁，请稍后再试",
            headers={"Retry-After": str(retry)},
        )
    _record_attempt(key)


async def _registration_available(db: AsyncSession) -> bool:
    return await settings_service.is_agent_registration_enabled(db)


async def _require_registration_available(db: AsyncSession) -> None:
    if not await _registration_available(db):
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="会员注册暂未开放",
        )


class SendCodeRequest(BaseModel):
    invite_code: str = Field(..., min_length=1)
    email: EmailStr
    invite_context: str | None = Field(default=None, max_length=512)
    turnstile_token: str | None = Field(default=None, max_length=4096)


class LoginCodeRequest(BaseModel):
    email: EmailStr


class RegisterRequest(BaseModel):
    invite_code: str = Field(..., min_length=1)
    invite_context: str | None = Field(default=None, max_length=512)
    username: str = Field(..., min_length=3, max_length=64)
    email: EmailStr
    contact_type: Literal["qq", "wechat"]
    contact_value: str = Field(..., min_length=1, max_length=128)
    code: str = Field(..., min_length=6, max_length=6)
    password: str = Field(..., min_length=8)
    confirm: str = Field(..., min_length=8)
    display_name: str | None = Field(default=None, max_length=60)


class AgentLoginRequest(BaseModel):
    identifier: str = Field(..., min_length=1)
    password: str | None = Field(default=None, min_length=1)
    code: str | None = Field(default=None, min_length=6, max_length=6)
    turnstile_token: str | None = Field(default=None, max_length=4096)


class ForgotRequest(BaseModel):
    email: EmailStr
    turnstile_token: str | None = Field(default=None, max_length=4096)


class ForgotVerifyRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6)


class ResetRequest(BaseModel):
    email: EmailStr
    code: str | None = Field(default=None, min_length=6, max_length=6)
    password: str = Field(..., min_length=8)
    confirm: str = Field(..., min_length=8)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1)
    password: str = Field(..., min_length=8)
    confirm: str = Field(..., min_length=8)


def _safe_application(app: Any) -> dict[str, Any]:
    return {
        "id": getattr(app, "id", None),
        "email": getattr(app, "email", None),
        "username": getattr(app, "username", None),
        "status": getattr(app, "status", "pending"),
        "created_at": getattr(app, "created_at", None),
        "reviewed_at": getattr(app, "reviewed_at", None),
        "review_reason": getattr(app, "review_reason", None),
    }


async def _public_context(request: Request, db: AsyncSession) -> dict:
    site_name = "运营平台"
    site_logo = "/static/brand/black-cat-logo.png"
    try:
        from app.services.settings import settings_service
        site_name = await settings_service.get_setting(db, "site_name", site_name) or site_name
        site_logo = await settings_service.get_setting(db, "site_logo", site_logo) or site_logo
    except Exception:
        pass
    try:
        turnstile = await turnstile_service.get_public_config(db)
    except Exception:
        logger.exception("读取会员登录 Turnstile 配置失败")
        turnstile = {"enabled": False, "site_key": ""}
    return {
        "request": request,
        "site_name": site_name,
        "site_logo": site_logo_url(site_logo),
        "app_version": __version__,
        "agent_registration_enabled": await _registration_available(db),
        "turnstile_enabled": turnstile["enabled"],
        "turnstile_site_key": turnstile["site_key"],
    }


async def _enforce_public_turnstile(
    db: AsyncSession,
    request: Request,
    token: str | None,
) -> None:
    config = await turnstile_service.get_config(db)
    if not config.enabled:
        return
    verification = await turnstile_service.verify(db, token, get_request_ip(request))
    if not verification.success:
        raise HTTPException(
            status_code=400,
            detail=verification.error or "请先完成人机验证",
        )


def _invite_context_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.effective_session_secret_key, salt=_INVITE_CONTEXT_SALT)


def _issue_invite_context(invite_code: str | None) -> str:
    normalized = str(invite_code or "").strip()
    return _invite_context_serializer().dumps({"invite_code": normalized, "nonce": secrets.token_urlsafe(12)})


def _validate_invite_context(request: Request, invite_code: str, context: str | None) -> None:
    """Bind browser submissions to the invite that opened the registration page."""
    contexts = request.session.get("agent_invite_contexts", [])
    if not context:
        if contexts:
            raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR)
        # Legacy API clients without a registration-page session remain supported.
        return
    try:
        payload = _invite_context_serializer().loads(context, max_age=_INVITE_CONTEXT_MAX_AGE)
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR) from None
    token_id = hashlib.sha256(context.encode()).hexdigest()
    if not isinstance(payload, dict) or token_id not in contexts:
        raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR)
    expected = str(payload.get("invite_code") or "").strip()
    if expected and expected != str(invite_code or "").strip():
        raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR)


@router.get("/register", response_class=HTMLResponse, include_in_schema=False)
async def register_page(
    request: Request,
    ref: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    ctx = await _public_context(request, db)
    selected_invite = str(request.query_params.get("invite_code") or ref or "").strip()
    if len(selected_invite) > 64:
        raise HTTPException(422, "邀请码无效")
    ctx["invite_code"] = selected_invite
    ctx["invite_context"] = _issue_invite_context(selected_invite)
    contexts = request.session.get("agent_invite_contexts", [])
    request.session["agent_invite_contexts"] = [
        *contexts[-7:], hashlib.sha256(ctx["invite_context"].encode()).hexdigest(),
    ]
    ctx["registration_closed"] = not ctx["agent_registration_enabled"]
    return templates.TemplateResponse(
        request, "agent/register.html", ctx,
        status_code=503 if ctx["registration_closed"] else 200,
        headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"},
    )


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request, db: AsyncSession = Depends(get_db)):
    from app.services.distribution_channel import channel_return_path
    ctx = await _public_context(request, db)
    ctx["login_return_to"] = channel_return_path(request.query_params.get("return_to"))
    return templates.TemplateResponse(request, "agent/login.html", ctx)


@router.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
async def forgot_password_page(request: Request, db: AsyncSession = Depends(get_db)):
    ctx = await _public_context(request, db)
    return templates.TemplateResponse(request, "agent/forgot_password.html", ctx)


@router.get("/reset-password", response_class=HTMLResponse, include_in_schema=False)
async def reset_password_page(request: Request, email: str = Query(default=""), db: AsyncSession = Depends(get_db)):
    grant = request.session.get("agent_password_reset") or {}
    if (
        not isinstance(grant, dict)
        or not grant.get("email")
        or float(grant.get("expires_at") or 0) <= time.time()
    ):
        request.session.pop("agent_password_reset", None)
        return RedirectResponse("/agent/forgot-password", status_code=303)
    ctx = await _public_context(request, db)
    ctx["email"] = str(grant["email"])
    return templates.TemplateResponse(request, "agent/reset_password.html", ctx)


@router.get("/application-status", response_class=HTMLResponse, include_in_schema=False)
async def application_status_page(request: Request):
    return templates.TemplateResponse(request, "agent/application_status.html", {"request": request})


@router.post("/auth/send-code")
async def send_register_code(
    data: SendCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    await _require_registration_available(db)
    _enforce_attempt_limit(request, "send-code", str(data.email))
    try:
        _validate_invite_context(request, data.invite_code, data.invite_context)
        await _enforce_public_turnstile(db, request, data.turnstile_token)
        # 发送前必须验证邀请码及邀请人状态，避免无效邀请码消耗邮件额度。
        await agent_registration_service.validate_invite(db, data.invite_code)
        await email_verification_service.send(db, email=str(data.email), purpose="register")
        return {"success": True, "message": "验证码已发送"}
    except (InviteError, VerificationError):
        raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR)
    except HTTPException:
        raise
    except Exception:
        logger.exception("会员注册验证码发送失败")
        raise HTTPException(status_code=500, detail="验证码发送失败，请稍后重试")


@router.post("/auth/login-code")
async def send_login_code(
    data: LoginCodeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """会员邮箱验证码登录：发送 login 用途验证码，无需邀请码、不受注册开关限制。"""
    _enforce_attempt_limit(request, "send-login-code", str(data.email))
    try:
        account = await account_service.find_by_email(db, str(data.email))
        if account is None or str(getattr(account, "role", "")) != ROLE_AGENT:
            raise AuthenticationError(_GENERIC_LOGIN_ERROR)
        account_service._assert_login_allowed(account, {ROLE_AGENT})
        await email_verification_service.send(db, email=str(data.email), purpose="login")
        return {"success": True, "message": "验证码已发送"}
    except AuthenticationError as exc:
        if str(exc) == _PENDING_LOGIN_ERROR or str(exc) == _PENDING_LOGIN_DETAIL or str(exc).startswith(_PENDING_LOGIN_ERROR):
            # Keep the stable public error while accepting the longer internal wording.
            raise HTTPException(status_code=403, detail=_PENDING_LOGIN_ERROR) from exc
        raise HTTPException(status_code=400, detail="无法发送验证码，请检查会员邮箱") from exc
    except VerificationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception:
        logger.exception("会员登录验证码发送失败")
        raise HTTPException(status_code=500, detail="验证码发送失败，请稍后重试")


@router.post("/auth/register")
async def register(
    data: RegisterRequest,
    request: Request,
    ref: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    await _require_registration_available(db)
    _enforce_attempt_limit(request, "register", str(data.email))
    if data.password != data.confirm:
        raise HTTPException(status_code=422, detail="两次密码不一致")
    if data.username.strip().lower() in {"admin", "administrator", "root"}:
        raise HTTPException(status_code=400, detail="用户名不可用")
    contact_value = data.contact_value.strip()
    if not contact_value:
        raise HTTPException(status_code=422, detail="请填写 QQ 或微信联系方式")
    _validate_invite_context(request, data.invite_code, data.invite_context)
    try:
        # commit=False 保证邀请码预占与申请创建处于同一个事务。
        await email_verification_service.verify(
            db, email=str(data.email), purpose="register", code=data.code, commit=False
        )
        account, application = await agent_registration_service.reserve_and_create_application(
            db,
            invite_code=data.invite_code,
            username=data.username,
            email=str(data.email),
            contact_type=data.contact_type,
            contact_value=contact_value,
            password_hash=auth_service.hash_password(data.password),
            referral=ref or request.query_params.get("ref"),
        )
        display_name = str(data.display_name or "").strip()
        if display_name:
            account.display_name = display_name
            application.display_name = display_name
            await db.commit()
        auto_approved = False
        mail_sent = False
        if await agent_registration_service.auto_review_enabled(db):
            try:
                account = await agent_registration_service.approve_application(db, application.id)
            except Exception:
                # The pending application was committed before approval; preserve it
                # for manual review if policy validation or provisioning fails.
                await db.rollback()
                logger.exception("会员申请自动审核失败，已保留人工审核: application_id=%s", application.id)
            else:
                auto_approved = True
                reviewed_application = await db.get(get_model("AgentApplication"), application.id)
                if reviewed_application is not None:
                    reviewed_application.review_note = "系统自动审核通过"
                    await db.commit()
                    application = reviewed_application
                try:
                    await mail_service.send_application_result(
                        str(data.email),
                        approved=True,
                        display_name=display_name or data.username,
                        login_url=f"{str(request.base_url).rstrip('/')}/agent/login",
                        db=db,
                    )
                    mail_sent = True
                except Exception:
                    logger.exception("发送会员自动审核通过通知失败: application_id=%s", application.id)
        request.session["agent_application_id"] = int(getattr(application, "id"))
        audit_business_event(
            "agent.application.submit", "authentication", target_type="agent_application",
            target_id=getattr(application, "id", None), target_label=str(data.email),
            message="会员申请已自动通过" if auto_approved else "会员申请已提交",
        )
        if auto_approved:
            message = "申请已自动审核通过，可直接登录会员中心"
            if not mail_sent:
                message += "；通知邮件发送失败，请联系管理员检查 SMTP 配置"
            return {
                "success": True,
                "message": message,
                "application_id": getattr(application, "id", None),
                "status": "approved",
                "mail_sent": mail_sent,
                "redirect": "/agent/login",
            }
        return {
            "success": True,
            "message": "申请已提交，请等待管理员审核",
            "application_id": getattr(application, "id", None),
            "status": "pending",
            "redirect": "/agent/application-status",
        }
    except InviteError as exc:
        await db.rollback()
        # 邀请码/资料类错误回显具体原因，方便用户自己判断并修正；
        # 统一走白名单前缀，避免把内部实现细节带出去。
        detail = str(exc)
        if any(detail.startswith(prefix) for prefix in _REGISTER_SAFE_ERROR_PREFIXES):
            raise HTTPException(status_code=400, detail=detail) from exc
        logger.info("会员注册被拒绝: %s", detail)
        raise HTTPException(status_code=400, detail=_GENERIC_REGISTER_ERROR) from exc
    except VerificationError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc) or _GENERIC_REGISTER_ERROR) from exc
    except Exception:
        await db.rollback()
        logger.exception("会员注册失败")
        raise HTTPException(status_code=500, detail="注册失败，请稍后重试")


@router.post("/auth/login")
async def login(data: AgentLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    # This is an unverified login attempt, never an authenticated actor identity.
    identifier = _account_key(data.identifier)
    masked_identifier = mask_email_for_display(identifier) if "@" in identifier else None
    identifier_ref = fingerprint(identifier, purpose="login-identifier")
    attempted_identifier = masked_identifier if masked_identifier and masked_identifier != identifier else identifier_ref
    enrich_audit_context(target_type="agent_session", target_label="会员登录会话",
                         details={"login_method": "email_code" if data.code else "password",
                                  "attempted_identifier": attempted_identifier,
                                  "attempted_identifier_fingerprint": identifier_ref})

    def audit_failure(reason_code: str):
        enrich_audit_context(
            result="error" if reason_code == "agent_login_internal_error" else "failure",
            error_code=reason_code, message=AUDIT_REASON_MESSAGES[reason_code],
            details={"reason_code": reason_code, "reason_recorded": True},
        )

    turnstile_config = await turnstile_service.get_config(db)
    if turnstile_config.enabled:
        verification = await turnstile_service.verify(db, data.turnstile_token, get_request_ip(request))
        if not verification.success:
            audit_failure("agent_login_challenge_rejected" if data.turnstile_token else "agent_login_challenge_missing")
            raise HTTPException(status_code=400, detail=verification.error or "人机验证失败")
    if not data.password and not data.code:
        audit_failure("agent_login_credentials_missing")
        raise HTTPException(status_code=422, detail="密码或邮箱验证码必填")
    rate_key = _rate_key(request, "login", data.identifier)
    retry = _retry_after(rate_key)
    if retry is not None:
        audit_failure("agent_login_rate_limited")
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail="登录失败次数过多，请稍后再试",
            headers={"Retry-After": str(retry)},
        )
    try:
        if data.code:
            if "@" not in data.identifier:
                raise AuthenticationError(_GENERIC_LOGIN_ERROR)
            account = await account_service.authenticate_email_code(
                db, data.identifier, data.code, email_verification_service,
                allowed_roles={ROLE_AGENT},
            )
            method = "email_code"
        else:
            account = await account_service.authenticate_password(
                db, data.identifier, data.password or "", allowed_roles={ROLE_AGENT}
            )
            method = "password"
        write_principal_session(request, account, method)
        _clear_attempts(rate_key)
        set_session_actor(request.session.get("user"))
        enrich_audit_context(target_id=account.id, target_label=account.display_name,
                             message="会员登录成功", result="success")
        audit_business_event(
            "agent.login", "authentication", target_type="agent_session",
            target_id=account.id, target_label=account.display_name,
            message="会员登录成功", actor_type="agent", actor_name=account.display_name,
        )
        return {"success": True, "message": "登录成功", "principal": {"id": account.id, "role": ROLE_AGENT, "display_name": account.display_name}}
    except AuthenticationError as exc:
        message = str(exc)
        if message.startswith(_PENDING_LOGIN_ERROR):
            # Pending applications are a workflow state, not a bad credential;
            # keep the public wording stable and do not consume the retry bucket.
            audit_failure("agent_login_pending_review")
            raise HTTPException(status_code=403, detail=_PENDING_LOGIN_ERROR) from exc
        if message in _SAFE_LOGIN_ERRORS or any(term in message for term in ("停用", "不可用", "无权")):
            audit_failure("agent_login_account_unavailable" if ("停用" in message or "不可用" in message or "无权" in message)
                          else "agent_login_credentials_rejected")
            _record_attempt(rate_key)
            raise HTTPException(status_code=401, detail=message if message in _SAFE_LOGIN_ERRORS else _GENERIC_LOGIN_ERROR) from exc
        audit_failure("agent_login_credentials_rejected")
        _record_attempt(rate_key)
        raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR) from exc
    except VerificationError:
        audit_failure("agent_login_email_code_rejected")
        _record_attempt(rate_key)
        raise HTTPException(status_code=401, detail=_GENERIC_LOGIN_ERROR)
    except HTTPException:
        raise
    except Exception:
        audit_failure("agent_login_internal_error")
        _record_attempt(rate_key)
        logger.exception("会员登录失败")
        raise HTTPException(status_code=500, detail="登录失败，请稍后重试")


@router.post("/auth/logout")
async def logout(request: Request):
    user = request.session.get("user")
    if user:
        set_session_actor(user)
    audit_business_event(
        "agent.logout", "authentication", target_type="agent_session",
        target_id=(user or {}).get("principal_id"), message="会员登出",
        actor_type="agent", actor_name=(user or {}).get("display_name", "会员"),
    )
    request.session.clear()
    return {"success": True, "message": "登出成功"}


@router.get("/auth/status")
async def status(request: Request, db: AsyncSession = Depends(get_db)):
    user = request.session.get("user")
    if not user or user.get("principal_id") is None:
        return {"authenticated": False, "principal": None}
    try:
        Account = get_model("Account")
        account = await db.get(Account, user["principal_id"])
        valid = bool(
            account and getattr(account, "role", None) == ROLE_AGENT
            and getattr(account, "status", None) == "active"
            and int(getattr(account, "session_version", 0) or 0) == int(user.get("session_version", -1))
        )
        return {
            "authenticated": valid,
            "principal": {
                "id": account.id, "role": ROLE_AGENT,
                "display_name": account.display_name,
            } if valid else None,
        }
    except Exception:
        return {"authenticated": False, "principal": None}


@router.get("/auth/application")
async def application_for_agent(
    principal: dict = Depends(require_principal), db: AsyncSession = Depends(get_db)
):
    try:
        Application = get_model("AgentApplication")
        account_col = getattr(Application, "account_id", None)
        if account_col is None:
            account_col = getattr(Application, "agent_id", None)
        if account_col is None:
            raise RuntimeError("AgentApplication 缺少 account_id")
        app = (await db.execute(select(Application).where(account_col == principal["principal_id"]).order_by(Application.id.desc()))).scalars().first()
        return {"application": _safe_application(app) if app else None}
    except Exception:
        logger.exception("读取会员申请状态失败")
        raise HTTPException(status_code=500, detail="读取申请状态失败")


@router.get("/auth/application-status")
async def public_application_status(request: Request, db: AsyncSession = Depends(get_db)):
    application_id = request.session.get("agent_application_id")
    if application_id is None:
        return {"application": None}
    application = await db.get(get_model("AgentApplication"), int(application_id))
    return {"application": _safe_application(application) if application else None}


@router.post("/auth/forgot")
async def forgot(
    data: ForgotRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    _enforce_attempt_limit(request, "forgot", str(data.email))
    try:
        await _enforce_public_turnstile(db, request, data.turnstile_token)
        account = await account_service.find_by_email(db, str(data.email))
        if account is not None and str(account.role) == ROLE_AGENT and str(account.status) == "active":
            await email_verification_service.send(db, email=str(data.email), purpose="reset")
    except (VerificationError, RuntimeError):
        # 不泄露账号是否存在；配置/发送频率错误仍给出安全通用响应。
        logger.info("会员重置验证码请求被限制")
    return {
        "success": True,
        "message": "如果账号存在，验证码已发送；请填写验证码继续",
        "next_step": "verify",
    }


@router.post("/auth/forgot/verify")
async def verify_forgot_code(
    data: ForgotVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    try:
        account = await account_service.find_by_email(db, str(data.email))
        if account is None or str(getattr(account, "role", "")) != ROLE_AGENT:
            raise VerificationError("验证码错误或已失效")
        account_service._assert_login_allowed(account, {ROLE_AGENT})
        await email_verification_service.verify(
            db,
            email=str(data.email),
            purpose="reset",
            code=data.code,
        )
        request.session["agent_password_reset"] = {
            "email": str(data.email).strip().lower(),
            "account_id": account.id,
            "session_version": int(account.session_version or 0),
            "expires_at": time.time() + 600,
        }
        return {
            "success": True,
            "message": "邮箱验证通过",
            "redirect": "/agent/reset-password",
        }
    except (AuthenticationError, VerificationError):
        raise HTTPException(status_code=400, detail="验证码错误或已失效")


@router.post("/auth/reset")
async def reset(
    data: ResetRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if data.password != data.confirm:
        raise HTTPException(status_code=422, detail="两次密码不一致")
    try:
        grant = request.session.get("agent_password_reset") or {}
        grant_valid = bool(
            isinstance(grant, dict)
            and str(grant.get("email") or "").lower() == str(data.email).strip().lower()
            and type(grant.get("account_id")) is int
            and type(grant.get("session_version")) is int
            and float(grant.get("expires_at") or 0) > time.time()
        )
        if grant_valid:
            account = await account_service.reset_password_verified(
                db,
                email=str(data.email),
                new_password=data.password,
                account_id=grant["account_id"],
                session_version=grant["session_version"],
                allowed_roles={ROLE_AGENT},
            )
        elif data.code:
            account = await account_service.reset_password(
                db, email=str(data.email), code=data.code, new_password=data.password,
                verification_service=email_verification_service, allowed_roles={ROLE_AGENT},
            )
        else:
            raise AuthenticationError("密码重置授权已失效，请重新验证邮箱")
        request.session.pop("agent_password_reset", None)
        clear_login_attempts_for_account(account.username, account.email)
        return {"success": True, "message": "密码已重置，请重新登录"}
    except (AuthenticationError, VerificationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/auth/password/change")
async def change_password(
    data: ChangePasswordRequest,
    principal: dict = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    if data.password != data.confirm:
        raise HTTPException(status_code=422, detail="两次密码不一致")
    try:
        Account = get_model("Account")
        account = await db.get(Account, principal["principal_id"])
        await account_service.change_password(
            db, account=account, old_password=data.old_password, new_password=data.password
        )
        return {"success": True, "message": "密码修改成功，请重新登录"}
    except (AuthenticationError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
