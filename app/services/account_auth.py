"""统一账号认证服务。

账号相关 SQLAlchemy 模型由 agent-platform 分支提供。本模块刻意延迟解析模型，
使当前分支在模型合并前仍可导入和运行既有功能；调用新认证能力时若模型缺失，
会给出明确的模型契约错误，而不会在这里重复定义数据表。
"""
from __future__ import annotations

import importlib
import logging
import uuid
from datetime import datetime
from typing import Any, Iterable

from pydantic import EmailStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BASE_DIR, settings
from app.services.auth import auth_service
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)

ROLE_SUPER_ADMIN = "super_admin"
ROLE_AGENT = "agent"
STATUS_ACTIVE = "active"
STATUS_PENDING = "pending"
STATUS_DISABLED = "disabled"


class ModelContractError(RuntimeError):
    """认证模型尚未合并或字段契约不完整。"""


class AuthenticationError(ValueError):
    """认证失败；消息可安全返回给调用方。"""


class AccountBootstrapSettings(BaseSettings):
    """从环境或项目 .env 读取超级管理员初始化信息。"""

    super_admin_email: str = "admin@admin.com"
    admin_email: str = ""
    super_admin_username: str = "admin"
    super_admin_display_name: str = "管理员"
    super_admin_initial_password: str = ""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def email(self) -> str:
        return (self.super_admin_email or self.admin_email).strip().lower()

    @property
    def initial_password(self) -> str:
        explicit = self.super_admin_initial_password
        if explicit:
            return explicit
        configured = str(getattr(settings, "admin_password", "") or "")
        # 不把 Settings 类中用于开发兼容的默认密码迁入统一账号表。
        default = type(settings).model_fields.get("admin_password").default
        return "" if configured == default else configured


def get_model(name: str):
    model = getattr(importlib.import_module("app.models"), name, None)
    if model is None:
        raise ModelContractError(
            f"缺少 app.models.{name}；请先合并 agent-platform 数据模型分支"
        )
    return model


def model_values(model: type, **candidates: Any) -> dict[str, Any]:
    """仅保留目标 SQLAlchemy 模型真实存在的列，便于模型分支并行演进。"""
    table = getattr(model, "__table__", None)
    if table is None:
        return candidates
    names = set(table.columns.keys())
    return {key: value for key, value in candidates.items() if key in names}


def account_session_payload(account: Any, auth_method: str) -> dict[str, Any]:
    """生成可写入签名 Cookie Session 的非敏感身份摘要。"""
    role = str(account.role)
    username = str(account.username)
    return {
        "principal_id": account.id,
        "role": role,
        "display_name": str(account.display_name or username),
        "session_version": int(account.session_version or 0),
        "auth_method": auth_method,
        # 兼容既有模板和依赖；agent 永远不会得到 is_admin=True。
        "username": username,
        "is_admin": role == ROLE_SUPER_ADMIN,
    }


def write_principal_session(request: Any, account: Any, auth_method: str) -> dict[str, Any]:
    payload = account_session_payload(account, auth_method)
    request.session.clear()
    request.session["user"] = payload
    if payload["role"] == ROLE_AGENT:
        # Set before concurrent workspace requests can return signed cookies.
        request.session["announcement_visit"] = uuid.uuid4().hex
    # 顶层键保留给逐步迁移中的调用方；均为非敏感身份字段。
    for key in ("principal_id", "role", "display_name", "session_version", "auth_method"):
        request.session[key] = payload[key]
    return payload


def public_principal(account: Any) -> dict[str, Any]:
    return {
        "id": account.id,
        "role": str(account.role),
        "display_name": str(account.display_name or account.username),
        "must_change_password": bool(
            getattr(account, "must_change_password", False)
        ),
    }


class AccountService:
    """Account 的初始化、登录、密码重置与会话失效管理。"""

    def __init__(self, bootstrap: AccountBootstrapSettings | None = None):
        self.bootstrap = bootstrap or AccountBootstrapSettings()

    @staticmethod
    def normalize_identifier(identifier: str) -> str:
        return str(identifier or "").strip().lower()

    async def find_by_identifier(self, db: AsyncSession, identifier: str) -> Any | None:
        Account = get_model("Account")
        normalized = self.normalize_identifier(identifier)
        if not normalized:
            return None
        stmt = select(Account).where(or_(
            func.lower(Account.email) == normalized,
            func.lower(Account.username) == normalized,
        ))
        return (await db.execute(stmt)).scalars().first()

    async def find_by_email(self, db: AsyncSession, email: str) -> Any | None:
        Account = get_model("Account")
        normalized = self.normalize_identifier(email)
        stmt = select(Account).where(func.lower(Account.email) == normalized)
        return (await db.execute(stmt)).scalars().first()

    async def active_super_admins(self, db: AsyncSession) -> list[Any]:
        Account = get_model("Account")
        result = await db.execute(select(Account).where(
            Account.role == ROLE_SUPER_ADMIN,
            Account.status == STATUS_ACTIVE,
        ))
        return list(result.scalars().all())

    @staticmethod
    def _assert_login_allowed(account: Any, allowed_roles: Iterable[str] | None = None) -> None:
        if str(getattr(account, "status", "")) != STATUS_ACTIVE:
            if str(getattr(account, "status", "")) == STATUS_PENDING:
                raise AuthenticationError("账号正在等待审核通过，请稍后再试")
            if str(getattr(account, "status", "")) == STATUS_DISABLED:
                raise AuthenticationError("账号已被停用，请联系管理员")
            raise AuthenticationError("账号当前不可用，请联系管理员")
        if allowed_roles is not None and str(account.role) not in set(allowed_roles):
            raise AuthenticationError("该账号无权登录此入口")

    async def authenticate_password(
        self,
        db: AsyncSession,
        identifier: str,
        password: str,
        *,
        allowed_roles: Iterable[str] | None = None,
        commit: bool = True,
    ) -> Any:
        account = await self.find_by_identifier(db, identifier)
        if account is None:
            raise AuthenticationError("该账号不存在，请确认邮箱或用户名是否正确")
        self._assert_login_allowed(account, allowed_roles)
        match_path = auth_service._verify_password_detailed(password, account.password_hash)
        if not match_path:
            raise AuthenticationError("密码错误，请重新输入")
        if match_path == "legacy":
            account.password_hash = auth_service.hash_password(password)
        account.last_login_at = get_now()
        if commit:
            await db.commit()
        return account

    async def authenticate_super_admin_password_only(
        self, db: AsyncSession, password: str
    ) -> Any | None:
        """兼容一版旧 password-only 登录，并把旧哈希迁入 Account。"""
        try:
            accounts = await self.active_super_admins(db)
        except ModelContractError:
            accounts = []
        for account in accounts:
            match_path = auth_service._verify_password_detailed(password, account.password_hash)
            if match_path:
                if match_path == "legacy":
                    account.password_hash = auth_service.hash_password(password)
                account.last_login_at = get_now()
                await db.commit()
                return account

        # Once a unified administrator exists, only its current credential is
        # authoritative. Legacy settings must not revive changed or disabled access.
        if accounts:
            raise AuthenticationError("账号或凭据错误")
        try:
            Account = get_model("Account")
            existing_admin = await db.scalar(select(Account.id).where(Account.role == ROLE_SUPER_ADMIN).limit(1))
            if existing_admin is not None:
                raise AuthenticationError("账号或凭据错误")
        except ModelContractError:
            pass
        legacy = await auth_service.verify_admin_login(password, db)
        if not legacy.get("success"):
            raise AuthenticationError("账号或凭据错误")
        try:
            return await self.migrate_legacy_super_admin(db, password=password)
        except ModelContractError:
            return None

    async def migrate_legacy_super_admin(
        self, db: AsyncSession, *, password: str | None = None
    ) -> Any | None:
        """首次旧管理员成功登录后创建统一 Account。"""
        Account = get_model("Account")
        email = self.bootstrap.email
        if not email:
            logger.warning("未配置超级管理员邮箱，暂时保留旧管理员 Session 兼容模式")
            return None
        existing = await self.find_by_email(db, email)
        if existing:
            self._assert_login_allowed(existing, {ROLE_SUPER_ADMIN})
            if not password or not auth_service.verify_password(password, existing.password_hash):
                raise AuthenticationError("账号或凭据错误")
            return existing
        legacy_hash = await auth_service.get_admin_password_hash(db)
        password_hash = legacy_hash or (
            auth_service.hash_password(password) if password else None
        )
        if not password_hash:
            return None
        now = get_now()
        account = Account(**model_values(
            Account,
            agent_uuid=str(uuid.uuid4()),
            username=self.bootstrap.super_admin_username.strip() or "admin",
            email=email,
            password_hash=password_hash,
            role=ROLE_SUPER_ADMIN,
            status=STATUS_ACTIVE,
            display_name=self.bootstrap.super_admin_display_name.strip() or "管理员",
            email_verified_at=now,
            must_change_password=True,
            session_version=1,
            last_login_at=now,
            created_at=now,
            updated_at=now,
        ))
        db.add(account)
        await db.commit()
        await db.refresh(account)
        logger.info("旧管理员凭据已迁移到统一 Account")
        return account

    async def initialize_super_admin(self, db: AsyncSession) -> bool:
        """幂等初始化超级管理员；凭据仅来自环境/.env/已有旧哈希。"""
        try:
            if await self.active_super_admins(db):
                return True
            email = self.bootstrap.email
            if not email:
                logger.warning("未配置 SUPER_ADMIN_EMAIL/ADMIN_EMAIL，跳过统一管理员初始化")
                return False
            # 触发严格邮箱格式校验，但不在异常或日志中打印原值。
            try:
                normalized_email = str(EmailStr._validate(email))
            except Exception:
                logger.error("超级管理员邮箱配置格式无效")
                return False
            legacy_hash = await auth_service.get_admin_password_hash(db)
            initial_password = self.bootstrap.initial_password
            if not legacy_hash and not initial_password:
                logger.error("未配置安全的超级管理员初始密码，跳过统一管理员初始化")
                return False
            Account = get_model("Account")
            now = get_now()
            account = Account(**model_values(
                Account,
                agent_uuid=None,
                username=self.bootstrap.super_admin_username.strip() or "admin",
                email=normalized_email.lower(),
                password_hash=legacy_hash or auth_service.hash_password(initial_password),
                role=ROLE_SUPER_ADMIN,
                status=STATUS_ACTIVE,
                display_name=self.bootstrap.super_admin_display_name.strip() or "管理员",
                email_verified_at=now,
                must_change_password=True,
                session_version=1,
                last_login_at=None,
                created_at=now,
                updated_at=now,
            ))
            db.add(account)
            await db.commit()
            logger.info("统一超级管理员 Account 初始化完成")
            return True
        except ModelContractError as exc:
            logger.warning("统一账号模型暂不可用：%s", exc)
            return False
        except Exception:
            await db.rollback()
            logger.exception("统一超级管理员初始化失败")
            return False

    async def authenticate_email_code(
        self,
        db: AsyncSession,
        email: str,
        code: str,
        verification_service: Any,
        *,
        allowed_roles: Iterable[str] | None = None,
    ) -> Any:
        account = await self.find_by_email(db, email)
        if account is None:
            raise AuthenticationError("账号或验证码错误")
        self._assert_login_allowed(account, allowed_roles)
        await verification_service.verify(
            db, email=email, purpose="login", code=code, commit=False
        )
        account.last_login_at = get_now()
        await db.commit()
        return account

    async def reset_password(
        self,
        db: AsyncSession,
        *,
        email: str,
        code: str,
        new_password: str,
        verification_service: Any,
        allowed_roles: Iterable[str] | None = None,
    ) -> Any:
        account = await self.find_by_email(db, email)
        if account is None:
            raise AuthenticationError("账号或验证码错误")
        self._assert_login_allowed(account, allowed_roles)
        await verification_service.verify(
            db, email=email, purpose="reset", code=code, commit=False
        )
        account.password_hash = auth_service.hash_password(new_password)
        account.must_change_password = False
        account.session_version = int(account.session_version or 0) + 1
        account.updated_at = get_now()
        await db.commit()
        return account

    async def reset_password_verified(
        self,
        db: AsyncSession,
        *,
        email: str,
        new_password: str,
        account_id: int,
        session_version: int,
        allowed_roles: Iterable[str] | None = None,
    ) -> Any:
        """Reset after an earlier session-bound email-code verification."""
        account = await self.find_by_email(db, email)
        if account is None:
            raise AuthenticationError("密码重置授权已失效")
        self._assert_login_allowed(account, allowed_roles)
        if account.id != account_id or int(account.session_version or 0) != session_version:
            raise AuthenticationError("密码重置授权已失效")
        Account = get_model("Account")
        claimed = await db.execute(update(Account).where(
            Account.id == account_id,
            Account.session_version == session_version,
            Account.status == STATUS_ACTIVE,
            Account.role == account.role,
            Account.email == account.email,
        ).values(password_hash=auth_service.hash_password(new_password),
                 must_change_password=False, session_version=Account.session_version + 1,
                 updated_at=get_now()).execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            await db.rollback()
            raise AuthenticationError("密码重置授权已失效")
        await db.commit()
        await db.refresh(account)
        return account

    async def change_password(
        self,
        db: AsyncSession,
        *,
        account: Any,
        old_password: str,
        new_password: str,
    ) -> None:
        if not auth_service.verify_password(old_password, account.password_hash):
            raise AuthenticationError("旧密码错误")
        account.password_hash = auth_service.hash_password(new_password)
        account.must_change_password = False
        account.session_version = int(account.session_version or 0) + 1
        account.updated_at = get_now()
        await db.commit()


account_service = AccountService()
