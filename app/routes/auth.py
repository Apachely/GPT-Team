"""统一账号管理员认证路由，保留旧 password-only 登录兼容。"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from threading import Lock
from typing import Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, EmailStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services.account_auth import (
    AccountService,
    AuthenticationError,
    ModelContractError,
    ROLE_SUPER_ADMIN,
    account_service,
    public_principal,
    write_principal_session,
)
from app.services.audit import audit_business_event, set_session_actor
from app.services.auth import auth_service
from app.services.mail import VerificationError, email_verification_service
from app.services.turnstile import get_request_ip, turnstile_service
from app.dependencies.auth import get_current_user

logger = logging.getLogger(__name__)

_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 10
_login_failures: Dict[str, Tuple[int, float]] = {}
_login_failures_lock = Lock()

router = APIRouter(prefix="/auth", tags=["auth"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates"))


class LoginRequest(BaseModel):
    identifier: str | None = Field(default=None, min_length=1, description="邮箱或用户名")
    # 允许邮箱验证码登录时不提交密码；密码登录仍在路由中强制要求。
    password: str | None = Field(default=None, min_length=1)
    code: str | None = Field(default=None, min_length=6, max_length=6)
    turnstile_token: str | None = Field(default=None, max_length=4096)


class SendCodeRequest(BaseModel):
    email: EmailStr
    purpose: str = Field(default="login", pattern="^(login|reset)$")


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6)
    new_password: str = Field(..., min_length=8)
    confirm_password: str = Field(..., min_length=8)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8)
    confirm_password: str | None = Field(default=None, min_length=8)


class LoginResponse(BaseModel):
    success: bool
    message: Optional[str] = None
    error: Optional[str] = None
    redirect: Optional[str] = None
    must_change_password: bool = False


class LogoutResponse(BaseModel):
    success: bool
    message: str


class ChangePasswordResponse(BaseModel):
    success: bool
    message: Optional[str] = None
    error: Optional[str] = None


def _client_key(request: Request) -> str:
    # 只使用 ASGI 服务器提供的 peer IP；未经可信代理配置时不能信任可伪造的 X-Forwarded-For。
    return (request.client.host if request.client else None) or "unknown"


def _check_login_rate_limit(ip: str) -> Optional[int]:
    now = time.time()
    with _login_failures_lock:
        count, window_start = _login_failures.get(ip, (0, now))
        if now - window_start >= _LOGIN_WINDOW_SECONDS:
            _login_failures.pop(ip, None)
            return None
        if count >= _LOGIN_MAX_FAILURES:
            return max(1, int(_LOGIN_WINDOW_SECONDS - (now - window_start)))
        return None


def _record_login_failure(ip: str) -> None:
    now = time.time()
    with _login_failures_lock:
        count, window_start = _login_failures.get(ip, (0, now))
        if now - window_start >= _LOGIN_WINDOW_SECONDS:
            count, window_start = 0, now
        _login_failures[ip] = (count + 1, window_start)


def _clear_login_failures(ip: str) -> None:
    with _login_failures_lock:
        _login_failures.pop(ip, None)


@router.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
async def forgot_password_page(request: Request):
    return templates.TemplateResponse(request, "auth/forgot_password.html", {"request": request})


@router.get("/reset-password", response_class=HTMLResponse, include_in_schema=False)
async def reset_password_page(request: Request, email: str = Query(default="")):
    return templates.TemplateResponse(
        request,
        "auth/reset_password.html",
        {"request": request, "email": email},
    )


@router.post("/login", response_model=LoginResponse)
async def login(request: Request, login_data: LoginRequest, db: AsyncSession = Depends(get_db)):
    turnstile_config = await turnstile_service.get_config(db)
    if turnstile_config.enabled:
        verification = await turnstile_service.verify(db, login_data.turnstile_token, get_request_ip(request))
        if not verification.success:
            raise HTTPException(status_code=400, detail=verification.error or "人机验证失败")
    ip = _client_key(request)
    retry_after = _check_login_rate_limit(ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"登录失败次数过多，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    try:
        account = None
        password = login_data.password or ""
        if login_data.code:
            if not login_data.identifier or "@" not in login_data.identifier:
                raise AuthenticationError("邮箱验证码登录需要邮箱")
            account = await account_service.authenticate_email_code(
                db, login_data.identifier, login_data.code,
                email_verification_service, allowed_roles={ROLE_SUPER_ADMIN},
            )
        elif login_data.identifier:
            account = await account_service.authenticate_password(
                db, login_data.identifier, password,
                allowed_roles={ROLE_SUPER_ADMIN},
            )
        else:
            account = await account_service.authenticate_super_admin_password_only(db, password)
        if account is None:
            raise AuthenticationError("统一管理员账号未配置，请联系运维")
        account_service._assert_login_allowed(account, {ROLE_SUPER_ADMIN})
        write_principal_session(request, account, "email_code" if login_data.code else "password")
        _clear_login_failures(ip)
        user = request.session.get("user", {})
        set_session_actor(user)
        audit_business_event(
            "auth.login", "authentication", target_type="admin_session",
            target_label=f"登录位置 {ip}", message="管理员登录成功",
            actor_type="admin", actor_name="管理员", details={"ip": ip},
        )
        must_change = bool(account is not None and getattr(account, "must_change_password", False))
        return LoginResponse(
            success=True,
            message="登录成功",
            redirect="/admin/settings#settings-password" if must_change else "/admin",
            must_change_password=must_change,
        )
    except AuthenticationError as exc:
        _record_login_failure(ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号或凭据错误")
    except HTTPException:
        raise
    except Exception:
        _record_login_failure(ip)
        logger.exception("管理员登录失败")
        raise HTTPException(status_code=500, detail="登录失败，请稍后重试")


async def _send_account_code(request: Request, db: AsyncSession, email: str, purpose: str) -> None:
    from app.services.request_limits import retry_after
    for scope, key, limit, seconds in (
        ("admin-email-ip", _client_key(request), 5, 60),
        ("admin-email-global", "all", 30, 60),
        ("admin-email-hourly", "all", 200, 3600),
    ):
        delay = retry_after(scope, key, limit=limit, seconds=seconds)
        if delay:
            raise HTTPException(429, "请求过于频繁，请稍后再试", headers={"Retry-After": str(delay)})
    account = await account_service.find_by_email(db, email)
    if account is None or account.role != ROLE_SUPER_ADMIN or account.status != "active":
        return
    try:
        await email_verification_service.send(db, email=email, purpose=purpose)
    except (VerificationError, ModelContractError):
        logger.info("管理员验证码请求未发送或被限流")
    except Exception:
        logger.exception("验证码发送失败")


@router.post("/send-code")
async def send_code(data: SendCodeRequest, request: Request, db: AsyncSession = Depends(get_db)):
    await _send_account_code(request, db, str(data.email), data.purpose)
    return {"success": True, "message": "如果账号存在，验证码已发送"}


@router.post("/logout", response_model=LogoutResponse)
async def logout(request: Request):
    user = request.session.get("user")
    # 清除 Session 前显式记录 actor，避免 logout 被写成 anonymous。
    if user:
        set_session_actor(user)
    audit_business_event(
        "auth.logout", "authentication", target_type="admin_session",
        target_label="管理员会话", message="管理员登出",
        actor_type="admin", actor_name="管理员",
    )
    request.session.clear()
    return LogoutResponse(success=True, message="登出成功")


@router.post("/forgot")
async def forgot_password(data: SendCodeRequest, request: Request, db: AsyncSession = Depends(get_db)):
    await _send_account_code(request, db, str(data.email), "reset")
    return {
        "success": True,
        "message": "如果账号存在，验证码已发送",
        "redirect": f"/auth/reset-password?email={data.email}",
    }


@router.post("/reset")
async def reset_password(data: ResetPasswordRequest, db: AsyncSession = Depends(get_db)):
    if data.new_password != data.confirm_password:
        raise HTTPException(status_code=422, detail="两次密码不一致")
    try:
        await account_service.reset_password(
            db, email=str(data.email), code=data.code,
            new_password=data.new_password,
            verification_service=email_verification_service,
            allowed_roles={ROLE_SUPER_ADMIN},
        )
    except (AuthenticationError, VerificationError, ModelContractError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    request_message = "密码已重置，请重新登录"
    return {"success": True, "message": request_message}


@router.post("/change-password", response_model=ChangePasswordResponse)
async def change_password(
    request: Request,
    password_data: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if password_data.confirm_password is not None and password_data.new_password != password_data.confirm_password:
        raise HTTPException(status_code=422, detail="两次密码不一致")
    if current_user.get("role") not in {ROLE_SUPER_ADMIN} and not current_user.get("is_admin"):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    try:
        Account = __import__("app.services.account_auth", fromlist=["get_model"]).get_model("Account")
        account = await db.get(Account, current_user.get("principal_id")) if current_user.get("principal_id") else None
        if account is not None:
            await account_service.change_password(
                db, account=account, old_password=password_data.old_password,
                new_password=password_data.new_password,
            )
        else:
            result = await auth_service.change_admin_password(
                password_data.old_password, password_data.new_password, db
            )
            if not result["success"]:
                raise AuthenticationError(result["error"] or "密码修改失败")
        request.session.clear()
        return ChangePasswordResponse(success=True, message="密码修改成功，请重新登录")
    except (AuthenticationError, ModelContractError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/status")
async def get_auth_status(request: Request, db: AsyncSession = Depends(get_db)):
    user = request.session.get("user")
    if not user:
        return {"authenticated": False, "principal": None}
    if user.get("principal_id") is not None:
        try:
            Account = __import__("app.services.account_auth", fromlist=["get_model"]).get_model("Account")
            account = await db.get(Account, user.get("principal_id"))
            valid = bool(
                account
                and str(getattr(account, "status", "")) == "active"
                and int(getattr(account, "session_version", 0) or 0) == int(user.get("session_version", -1))
            )
            return {"authenticated": valid, "principal": public_principal(account) if valid else None}
        except Exception:
            return {"authenticated": False, "principal": None}
    return {"authenticated": False, "principal": None}
