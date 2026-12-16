"""统一认证依赖与兼容旧管理员/API key 认证。"""
from __future__ import annotations

import logging
import hashlib
import hmac
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.config import settings
from app.services.account_auth import (
    AuthenticationError,
    ROLE_AGENT,
    ROLE_SUPER_ADMIN,
    STATUS_ACTIVE,
    get_model,
    public_principal,
)
from app.services.audit import mark_auth_denied, set_actor, set_api_key_actor, set_session_actor

logger = logging.getLogger(__name__)


def _session_user(request: Request) -> dict[str, Any] | None:
    user = request.session.get("user")
    if isinstance(user, dict):
        return user
    # 迁移中允许旧调用方仅写入顶层字段，但不把其误认为 agent。
    principal_id = request.session.get("principal_id")
    if principal_id is None:
        return None
    return {
        "principal_id": principal_id,
        "role": request.session.get("role"),
        "display_name": request.session.get("display_name"),
        "session_version": request.session.get("session_version"),
        "auth_method": request.session.get("auth_method", "session"),
        "username": request.session.get("username"),
        "is_admin": bool(request.session.get("role") == ROLE_SUPER_ADMIN),
    }


def _deny(message: str = "未登录") -> None:
    set_actor(actor_type="anonymous", auth_method="anonymous")
    mark_auth_denied()
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=message)


def customer_session_fingerprint(customer) -> str:
    value = f"customer-session-v1:{customer.customer_id}:{customer.password_hash or ''}"
    return hmac.new(settings.effective_session_secret_key.encode(), value.encode(), hashlib.sha256).hexdigest()


async def get_customer(request: Request, db: AsyncSession):
    from sqlalchemy import select
    from app.models import CustomerAccount
    session = request.session.get("customer")
    if not isinstance(session, dict) or not session.get("customer_id"):
        _deny("请先登录客户账号")
    customer = await db.scalar(select(CustomerAccount).where(
        CustomerAccount.customer_id == str(session["customer_id"]),
        CustomerAccount.status == STATUS_ACTIVE))
    fingerprint = session.get("credential_version")
    if (customer is None or not isinstance(fingerprint, str)
            or not hmac.compare_digest(fingerprint, customer_session_fingerprint(customer))):
        request.session.pop("customer", None)
        _deny("客户登录已失效，请重新登录")
    return customer


# 承载首次强制改密表单的页面；该页自身必须放行，否则用户永远无法完成改密。
_CHANGE_PASSWORD_PAGE_PATHS = {"/admin/settings"}


def _require_initial_password_changed(principal: dict[str, Any], request: Request | None = None) -> None:
    """Block admin resources until the explicitly flagged first password change.

    ``request`` 为空或目标不是强制改密表单页时照常拦截；只有 GET 改密页面放行。
    """
    if principal.get("must_change_password") is not True:
        return
    if request is not None and request.method == "GET" and request.url.path in _CHANGE_PASSWORD_PAGE_PATHS:
        return
    mark_auth_denied()
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="请先修改初始密码",
    )


_CONTACT_SETUP_PATHS = {
    "GET": {"/console-api/session", "/agent/capabilities", "/agent/profile",
            "/agent/profile/channel", "/agent/auth/status", "/auth/status"},
    "POST": {"/agent/profile", "/agent/profile/channel", "/agent/profile/password",
             "/agent/auth/password/change", "/auth/change-password",
             "/agent/auth/logout", "/auth/logout"},
    "PATCH": {"/agent/profile/channel"},
}


async def _require_upstream_contact(request: Request, db: AsyncSession, account_id: int) -> None:
    if request.url.path.rstrip("/") in _CONTACT_SETUP_PATHS.get(request.method, set()):
        return
    from app.services.contact_profile import contact_readiness
    state = await contact_readiness(db, account_id)
    if not state["contact_profile_required"]:
        return
    mark_auth_denied()
    # Legacy HTML navigation must still lead to a usable completion form.
    if (request.method == "GET" and "text/html" in request.headers.get("accept", "")
            and request.headers.get("X-Workspace-Data") != "1"):
        raise HTTPException(303, headers={"Location": "/agent/profile", "Cache-Control": "no-store"})
    raise HTTPException(428, detail={
        "code": "CONTACT_PROFILE_REQUIRED",
        "message": "请先完善分销联系方式并确认真实有效，完成后即可继续使用。",
        "setup_url": "/agent-v2/profile",
    }, headers={"Cache-Control": "no-store"})


async def get_principal(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """每次从 DB 校验 active 与 session_version，不信任 Cookie 中的角色。"""
    session_user = _session_user(request)
    customer_session = request.session.get("customer")
    if isinstance(customer_session, dict) and customer_session.get("customer_id"):
        customer = await get_customer(request, db)
        return {"principal_id": customer.customer_id, "customer_id": customer.customer_id, "role": "customer", "display_name": customer.display_name or customer.email, "auth_method": "session", "is_admin": False}
    if not session_user:
        _deny()
    principal_id = session_user.get("principal_id")
    if principal_id is None:
        # Unversioned cookies cannot prove that they predate password revocation.
        # Require a fresh login instead of upgrading a replayable legacy cookie.
        _deny("登录已失效，请重新登录")
    try:
        Account = get_model("Account")
        account = await db.get(Account, principal_id)
    except Exception:
        logger.exception("加载登录主体失败")
        _deny()
    if account is None or str(getattr(account, "status", "")) != STATUS_ACTIVE:
        _deny("登录已失效")
    stored_version = int(getattr(account, "session_version", 0) or 0)
    session_version = session_user.get("session_version")
    try:
        valid_version = int(session_version) == stored_version
    except (TypeError, ValueError):
        valid_version = False
    if not valid_version:
        _deny("登录已失效")
    principal = public_principal(account)
    principal.update({
        "principal_id": account.id,
        "username": account.username,
        "session_version": stored_version,
        "auth_method": session_user.get("auth_method", "session"),
        "is_admin": str(account.role) == ROLE_SUPER_ADMIN,
    })
    set_session_actor(principal)
    return principal


async def require_super_admin_session(
    request: Request,
    principal: dict[str, Any] = Depends(get_principal),
) -> dict[str, Any]:
    if str(principal.get("role")) != ROLE_SUPER_ADMIN:
        set_actor(actor_type="agent" if principal.get("role") == ROLE_AGENT else "anonymous", auth_method="session")
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要超级管理员权限")
    _require_initial_password_changed(principal, request)
    return principal


async def require_agent(
    principal: dict[str, Any] = Depends(get_principal),
) -> dict[str, Any]:
    if str(principal.get("role")) != ROLE_AGENT:
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要会员账号权限")
    return principal


async def require_principal(
    principal: dict[str, Any] = Depends(get_principal),
) -> dict[str, Any]:
    return principal


async def get_current_user(
    principal: dict[str, Any] = Depends(get_principal),
) -> dict[str, Any]:
    """兼容旧命名；统一走主体校验。"""
    return principal


async def require_admin(request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    """所有管理员资源只接受统一 Account 的超级管理员 Session。"""
    principal = await get_principal(request, db)
    if principal.get("role") == ROLE_SUPER_ADMIN:
        _require_initial_password_changed(principal, request)
        return principal
    if principal.get("role") == ROLE_AGENT:
        set_actor(actor_type="agent", actor_id=str(principal.get("principal_id")), actor_name=principal.get("display_name"), auth_method="session")
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="会员账号不能访问管理员资源")
    _deny("需要统一超级管理员 Session")


async def require_session_admin(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """操作日志仅允许 Session 超级管理员，明确拒绝 API key 和 agent。"""
    principal = await get_principal(request, db)
    if principal.get("role") == ROLE_SUPER_ADMIN:
        _require_initial_password_changed(principal, request)
        return principal
    mark_auth_denied()
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅管理员可访问")


def optional_user(request: Request) -> dict[str, Any] | None:
    return _session_user(request)
