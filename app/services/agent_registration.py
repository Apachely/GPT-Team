"""会员邀请码注册、邀请链与审核后开户服务。

模型由 agent-platform 分支提供，本服务不定义模型。为支持模型分支独立合并，
字段写入只使用模型实际存在的列；以下是所依赖的最小契约：
AgentInviteCode(code、status、owner_agent_id、parent_id/parent_code_id、depth、
root_id/root_code_id、max_uses、reserved_uses、consumed_uses、expires_at)，
AgentInviteUse(invite_code_id/code_id、application_id、email、status)，
AgentApplication(account_id、invite_code_id、email、username、status)，
AgentReferral(agent_id、parent_agent_id、root_agent_id、invite_code_id、depth)，
AgentWallet(agent_id)。实际模型可用等价字段名。
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from functools import wraps
from typing import Any

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Setting
from app.services.account_auth import (
    ROLE_AGENT,
    STATUS_ACTIVE,
    STATUS_PENDING,
    get_model,
    model_values,
)
from app.services.agent_number import allocate_agent_no
from app.utils.time_utils import get_now


# Product policy: invitation codes are reusable until their owner explicitly
# disables them.  The existing schema keeps a non-null integer usage ceiling,
# so use the signed 32-bit maximum as the durable "unlimited" sentinel.
REUSABLE_INVITE_MAX_USES = 2_147_483_647
AGENT_APPLICATION_AUTO_REVIEW_SETTING = "agent_application_auto_review"
# 会员创建邀请码时可自填次数上限；此设置限定允许的最大值（防滥用），
# 留空则使用不限次数的哨兵值。管理员可在系统设置中调整该上限。
INVITE_MAX_USES_LIMIT_SETTING = "agent_invite_max_uses_limit"
DEFAULT_INVITE_MAX_USES_LIMIT = 100


class InviteError(ValueError):
    pass


def _rollback_on_error(method):
    """A failed registration/review must never leave partial writes pending."""
    @wraps(method)
    async def wrapped(cls, db, *args, **kwargs):
        try:
            return await method(cls, db, *args, **kwargs)
        except Exception:
            await db.rollback()
            raise
    return wrapped


class AgentRegistrationService:
    # 邀请层级是产品配置语义，不允许通过异常配置无限放大查询范围。
    _MIN_DEPTH = 1
    _MAX_DEPTH = 5

    @staticmethod
    async def auto_review_enabled(db: AsyncSession) -> bool:
        """Read the persisted policy without using a process-local cache."""
        if not callable(getattr(db, "execute", None)):
            return False
        row = (await db.execute(
            select(Setting).where(Setting.key == AGENT_APPLICATION_AUTO_REVIEW_SETTING)
        )).scalar_one_or_none()
        return str(getattr(row, "value", "") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }

    @classmethod
    def referral_max_depth(cls) -> int:
        try:
            configured = int(getattr(settings, "agent_referral_max_depth", 3) or 3)
        except (TypeError, ValueError):
            configured = 3
        return max(cls._MIN_DEPTH, min(cls._MAX_DEPTH, configured))

    @classmethod
    async def effective_referral_max_depth(cls, db: AsyncSession) -> int:
        from app.services.commerce_v3 import commerce_v3
        if callable(getattr(db, "execute", None)) and await commerce_v3.uses_rules(db):
            # A traversal safety bound, not a configurable commercial tier.
            return 1024
        if not callable(getattr(db, "execute", None)):
            return cls.referral_max_depth()
        row = (await db.execute(
            select(Setting).where(Setting.key == "agent_referral_max_depth")
        )).scalar_one_or_none()
        if row is None:
            return cls.referral_max_depth()
        try:
            configured = int(row.value)
        except (TypeError, ValueError):
            return cls.referral_max_depth()
        return max(cls._MIN_DEPTH, min(cls._MAX_DEPTH, configured))

    @classmethod
    async def child_relationship(cls, db: AsyncSession, parent_id: Any | None) -> tuple[Any, int, Any]:
        """Resolve a new child's relationship from the live account chain."""
        if parent_id is None:
            return None, 1, None
        max_depth = await cls.effective_referral_max_depth(db)
        Account = get_model("Account")
        current_id, root_id, parent_depth = parent_id, parent_id, 0
        seen = set()
        while current_id is not None:
            if current_id in seen:
                raise InviteError("邀请关系存在环")
            seen.add(current_id)
            parent_depth += 1
            if parent_depth + 1 > max_depth:
                raise InviteError("已达到最大会员层级，不能继续邀请下级")
            account = await db.get(Account, current_id)
            if account is None or account.role != ROLE_AGENT or account.status != STATUS_ACTIVE:
                raise InviteError("上级会员不存在或不可用")
            root_id = current_id
            current_id = cls._value(account, "billing_parent_id", "parent_agent_id")
        return parent_id, parent_depth + 1, root_id

    @classmethod
    async def invite_creation_policy(cls, db: AsyncSession, agent_id: Any) -> dict[str, Any]:
        from app.services.settings import settings_service
        if not await settings_service.is_agent_invite_creation_enabled(db):
            return {"can_create": False, "reason": "平台已关闭会员创建邀请码"}
        try:
            _, depth, root_id = await cls.child_relationship(db, agent_id)
        except InviteError as exc:
            reason = str(exc)
            if "最大会员层级" in reason:
                # 不向前台暴露具体层级数字。
                reason = "您没有权限创建邀请码"
            return {"can_create": False, "reason": reason}
        return {"can_create": True, "reason": "", "child_depth": depth, "root_agent_id": root_id}

    @classmethod
    async def effective_invite_max_uses_limit(cls, db: AsyncSession) -> int:
        """会员可自填的邀请码次数上限；非法或缺失时回退到默认值。"""
        if not callable(getattr(db, "execute", None)):
            return DEFAULT_INVITE_MAX_USES_LIMIT
        row = (await db.execute(
            select(Setting).where(Setting.key == INVITE_MAX_USES_LIMIT_SETTING)
        )).scalar_one_or_none()
        if row is None:
            return DEFAULT_INVITE_MAX_USES_LIMIT
        try:
            configured = int(str(row.value).strip())
        except (TypeError, ValueError):
            return DEFAULT_INVITE_MAX_USES_LIMIT
        return max(1, min(100_000, configured))

    @classmethod
    async def normalize_invite_max_uses(cls, db: AsyncSession, value: Any) -> int:
        """把会员填写的次数规范为可存库的上限；None/空表示不限次数。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return REUSABLE_INVITE_MAX_USES
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise InviteError("邀请码可用次数必须是整数") from None
        limit = await cls.effective_invite_max_uses_limit(db)
        if parsed < 1 or parsed > limit:
            raise InviteError(f"邀请码可用次数需在 1 到 {limit} 之间；留空表示不限次数")
        return parsed

    @classmethod
    async def provision_account(cls, db: AsyncSession, account: Any, relationship: tuple[Any, int, Any], *, invite_id=None) -> None:
        """Stage wallet and referral with the account in the caller's transaction."""
        parent_id, depth, root_id = relationship
        now = get_now()
        account.billing_parent_id = parent_id
        Wallet = get_model("AgentWallet")
        wallet_col = cls._col(Wallet, "agent_id", "account_id")
        if (await db.execute(select(Wallet).where(wallet_col == account.id))).scalars().first() is None:
            db.add(Wallet(**model_values(Wallet, agent_id=account.id, account_id=account.id,
                                        balance=0, frozen_amount=0, created_at=now, updated_at=now)))
        Referral = get_model("AgentReferral")
        existing = (await db.execute(select(Referral).where(Referral.agent_id == account.id))).scalars().first()
        if existing is not None:
            raise InviteError("会员已有结算关系，请勿重复开户")
        db.add(Referral(**model_values(
            Referral, agent_id=account.id, billing_parent_id=parent_id, parent_agent_id=parent_id,
            root_agent_id=root_id or account.id, invite_code_id=invite_id, depth=depth,
            referral_code=uuid.uuid4().hex[:16].upper(), locked_at=now, created_at=now,
        )))

    @staticmethod
    def _col(model: type, *names: str):
        table = getattr(model, "__table__", None)
        columns = set(table.columns.keys()) if table is not None else set()
        for name in names:
            if name in columns:
                return getattr(model, name)
        return None

    @classmethod
    def _value(cls, obj: Any, *names: str, default: Any = None) -> Any:
        for name in names:
            if hasattr(obj, name):
                value = getattr(obj, name)
                if value is not None:
                    return value
        return default

    @classmethod
    def _set(cls, obj: Any, value: Any, *names: str) -> bool:
        for name in names:
            if hasattr(obj, name):
                setattr(obj, name, value)
                return True
        return False

    @classmethod
    def _where_eq(cls, model: type, value: Any, *names: str):
        col = cls._col(model, *names)
        return col == value if col is not None else None

    @staticmethod
    def invite_digest(code: str) -> str:
        normalized = str(code or "").strip()
        if not normalized:
            return ""
        secret = settings.effective_session_secret_key.encode("utf-8")
        return hmac.new(secret, normalized.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def invite_hash(code: str) -> str:
        """Backward-compatible alias for callers creating invite credentials."""
        return AgentRegistrationService.invite_digest(code)

    @classmethod
    async def get_invite(cls, db: AsyncSession, code: str, *, lock: bool = False) -> Any | None:
        Invite = get_model("AgentInviteCode")
        code_col = cls._col(Invite, "code_hash")
        if code_col is None:
            code_col = cls._col(Invite, "code", "invite_code")
            lookup = code.strip()
        else:
            lookup = cls.invite_digest(code)
        if code_col is None:
            raise InviteError("AgentInviteCode 缺少 code_hash 字段")
        query = select(Invite).where(code_col == lookup)
        if lock:
            query = query.with_for_update()
        return (await db.execute(query)).scalars().first()

    @classmethod
    def _invite_kind(cls, invite: Any) -> str:
        owner = cls._value(invite, "owner_agent_id", "agent_id")
        default = "admin" if owner is None else "agent"
        return str(cls._value(invite, "invite_type", "type", default=default)).strip().lower()

    @classmethod
    async def _validate_invite_state(
        cls,
        db: AsyncSession,
        invite: Any,
        *,
        existing_reservation: bool = False,
    ) -> None:
        if invite is None:
            raise InviteError("邀请码无效")
        invite_status = str(cls._value(invite, "status", default="active")).lower()
        active_statuses = {"active", "unused", "valid"}
        # 兼容旧数据：邀请码可能在仍有预占时被提前标为 consumed；仅允许
        # 对既有预占继续审批，绝不允许继续注册或发送验证码。
        if invite_status not in active_statuses and not (
            existing_reservation and invite_status == "consumed"
        ):
            raise InviteError("邀请码无效或已停用")
        if cls._value(invite, "revoked_at", "disabled_at") is not None:
            raise InviteError("邀请码无效或已停用")
        expires_at = cls._value(invite, "expires_at")
        if expires_at is not None and expires_at <= get_now():
            raise InviteError("邀请码已过期")

        try:
            reserved = int(cls._value(invite, "reserved_uses", default=0) or 0)
            consumed = int(cls._value(invite, "consumed_uses", "used_uses", default=0) or 0)
            max_uses_value = cls._value(invite, "max_uses", "uses_limit", "total_uses")
            max_uses = int(max_uses_value) if max_uses_value is not None else None
        except (TypeError, ValueError) as exc:
            raise InviteError("邀请码使用次数配置无效") from exc
        if reserved < 0 or consumed < 0 or (max_uses is not None and max_uses < 1):
            raise InviteError("邀请码使用次数配置无效")
        if max_uses is not None:
            if reserved + consumed > max_uses:
                raise InviteError("邀请码使用次数配置无效")
            if existing_reservation:
                if reserved < 1 or consumed >= max_uses:
                    raise InviteError("邀请码已用尽")
            elif reserved + consumed >= max_uses:
                raise InviteError("邀请码已用尽")

        owner_id = cls._value(invite, "owner_agent_id", "agent_id")
        if cls._invite_kind(invite) == "admin":
            return
        if owner_id is None:
            raise InviteError("邀请码邀请人无效")
        Account = get_model("Account")
        owner = await db.get(Account, owner_id)
        if owner is None or str(cls._value(owner, "status", default="")).lower() != STATUS_ACTIVE:
            raise InviteError("邀请码邀请人不可用")
        role = cls._value(owner, "role")
        if role is not None and str(role).lower() != ROLE_AGENT:
            raise InviteError("邀请码邀请人无效")

    @classmethod
    async def validate_invite(cls, db: AsyncSession, code: str, *, lock: bool = False) -> Any:
        if not code or not code.strip():
            raise InviteError("邀请码必填")
        invite = await cls.get_invite(db, code, lock=lock)
        await cls._validate_invite_state(db, invite)
        await cls._validate_referral_relationship(db, invite)
        return invite

    @classmethod
    async def _duplicate_account(cls, db: AsyncSession, *, email: str, username: str) -> bool:
        Account = get_model("Account")
        email_col = cls._col(Account, "email")
        username_col = cls._col(Account, "username")
        clauses = []
        if email_col is not None:
            clauses.append(func.lower(email_col) == email.lower())
        if username_col is not None:
            clauses.append(func.lower(username_col) == username.lower())
        if not clauses:
            return False
        result = await db.execute(select(Account).where(or_(*clauses)))
        for account in result.scalars().all():
            if str(cls._value(account, "status", default="active")) in {
                STATUS_ACTIVE, STATUS_PENDING, "disabled", "suspended"
            }:
                return True
        return False

    @classmethod
    def _invite_relationship(cls, invite: Any) -> tuple[Any, int, Any]:
        owner = cls._value(invite, "owner_agent_id", "agent_id")
        root = cls._value(invite, "root_agent_id", "root_id", "root_code_id", default=owner)
        try:
            depth = int(cls._value(invite, "depth", default=1 if owner is None else 2) or 0)
        except (TypeError, ValueError) as exc:
            raise InviteError("邀请链深度无效") from exc
        return owner, depth, root

    @classmethod
    async def _validate_referral_relationship(
        cls,
        db: AsyncSession,
        invite: Any,
        *,
        applicant_account_id: Any | None = None,
    ) -> tuple[Any, int, Any]:
        """按当前账号父链重新计算关系，不能信任邀请码创建时的深度快照。"""
        owner_id, invite_depth, stored_root_id = cls._invite_relationship(invite)
        max_depth = await cls.effective_referral_max_depth(db)
        if cls._invite_kind(invite) == "admin":
            if invite_depth != 1:
                raise InviteError("邀请链深度无效")
            return None, 1, None
        if owner_id is None:
            raise InviteError("邀请码邀请人无效")
        if applicant_account_id is not None and owner_id == applicant_account_id:
            raise InviteError("禁止自邀")

        Account = get_model("Account")
        current_id = owner_id
        seen: set[Any] = set()
        root_id = owner_id
        owner_depth = 0
        while current_id is not None:
            if current_id == applicant_account_id:
                raise InviteError("邀请关系存在环")
            if current_id in seen:
                raise InviteError("邀请关系存在环")
            seen.add(current_id)
            owner_depth += 1
            # 申请人会位于 owner 的下一层；提前终止异常长链，避免无界查询。
            if owner_depth + 1 > max_depth:
                raise InviteError("邀请链已达到最大深度")
            current = await db.get(Account, current_id)
            if current is None:
                raise InviteError("邀请关系无效")
            root_id = current_id
            current_id = cls._value(current, "billing_parent_id", "parent_agent_id")

        # 邀请码里的 depth/root 只是创建时快照；会员层级在迁移或调整后会变化，
        # 一律以当前父链实时重算为准，避免过期快照导致注册整体被拒。
        expected_depth = owner_depth + 1
        if expected_depth > max_depth:
            raise InviteError("邀请链已达到最大深度")
        return owner_id, expected_depth, root_id

    @classmethod
    @_rollback_on_error
    async def reserve_and_create_application(
        cls,
        db: AsyncSession,
        *,
        invite_code: str,
        username: str,
        email: str,
        password_hash: str,
        contact_type: str | None = None,
        contact_value: str | None = None,
        referral: str | None = None,
    ) -> tuple[Any, Any]:
        """在同一事务内锁定邀请码、创建 pending Account/Application/InviteUse。"""
        email = email.strip().lower()
        username = username.strip()
        if not invite_code.strip():
            raise InviteError("邀请码必填")
        if await cls._duplicate_account(db, email=email, username=username):
            raise InviteError("邮箱或用户名已存在")
        invite = await cls.validate_invite(db, invite_code, lock=True)
        Invite = get_model("AgentInviteCode")
        now = get_now()
        # Arithmetic in SQL protects both finite limits and reusable-code counts.
        claimed = await db.execute(update(Invite).where(
            Invite.id == invite.id,
            Invite.status.in_(["active", "unused", "valid"]),
            Invite.revoked_at.is_(None),
            or_(Invite.expires_at.is_(None), Invite.expires_at > now),
            Invite.reserved_uses + Invite.consumed_uses < Invite.max_uses,
        ).values(reserved_uses=Invite.reserved_uses + 1, updated_at=now)
          .execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            raise InviteError("邀请码已用尽或已停用，请重新确认")
        Account = get_model("Account")
        account = Account(**model_values(
            Account,
            agent_uuid=str(uuid.uuid4()),
            agent_no=await allocate_agent_no(db),
            username=username,
            email=email,
            password_hash=password_hash,
            role=ROLE_AGENT,
            status=STATUS_PENDING,
            display_name=username,
            email_verified_at=now,
            session_version=1,
            manual_level=None,
            current_level_rank=0,
            total_recharge_amount=0,
            total_consumption_amount=0,
            created_at=now,
            updated_at=now,
        ))
        db.add(account)
        await db.flush()
        Application = get_model("AgentApplication")
        invite_id = getattr(invite, "id", None)
        app = Application(**model_values(
            Application,
            account_id=getattr(account, "id", None),
            agent_id=getattr(account, "id", None),
            invite_code_id=invite_id,
            code_id=invite_id,
            invite_code=invite_code.strip(),
            referral_code=(referral.strip() if referral else None),
            username=username,
            email=email,
            contact_type=contact_type,
            contact_value=contact_value,
            status="pending",
            created_at=now,
            updated_at=now,
        ))
        db.add(app)
        await db.flush()
        Use = get_model("AgentInviteUse")
        use = Use(**model_values(
            Use,
            invite_code_id=invite_id,
            code_id=invite_id,
            application_id=getattr(app, "id", None),
            account_id=getattr(account, "id", None),
            email=email,
            status="reserved",
            reserved_at=now,
            created_at=now,
            updated_at=now,
        ))
        db.add(use)
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await db.refresh(account)
        return account, app

    @classmethod
    async def _claim_review(cls, db: AsyncSession, application_id: Any, status: str, *, reviewed_by=None, note=None) -> Any:
        Application = get_model("AgentApplication")
        # This conditional write claims the pending application before provisioning.
        # SQLite ignores FOR UPDATE, but serializes this UPDATE with competing reviews.
        values = model_values(Application, status=status, reviewed_at=get_now(),
                              reviewed_by=reviewed_by, review_note=note, updated_at=get_now())
        claimed = await db.execute(update(Application).where(
            Application.id == application_id, Application.status == "pending"
        ).values(**values).execution_options(synchronize_session=False))
        if claimed.rowcount != 1:
            raise InviteError("会员申请不存在或已处理，请刷新查看")
        return (await db.execute(select(Application).where(Application.id == application_id)
                                .execution_options(populate_existing=True))).scalar_one()

    @classmethod
    async def _finish_reservation(cls, db: AsyncSession, application: Any, *, approved: bool) -> None:
        Invite, Use = get_model("AgentInviteCode"), get_model("AgentInviteUse")
        invite_id = application.invite_code_id
        now = get_now()
        consumed_delta = 1 if approved else 0
        values = {"reserved_uses": Invite.reserved_uses - 1,
                  "consumed_uses": Invite.consumed_uses + consumed_delta, "updated_at": now}
        if approved:
            values["status"] = case(
                (Invite.reserved_uses + Invite.consumed_uses >= Invite.max_uses, "consumed"),
                else_=Invite.status,
            )
        else:
            # Release capacity on finite codes previously exhausted by reservations.
            values["status"] = case((Invite.status == "consumed", "active"), else_=Invite.status)
        usage = await db.execute(update(Use).where(
            Use.application_id == application.id, Use.invite_code_id == invite_id,
            Use.account_id == application.account_id, Use.status == "reserved",
        ).values(status="consumed" if approved else "released",
                 **({"consumed_at": now} if approved else {"released_at": now}), updated_at=now)
          .execution_options(synchronize_session=False))
        if usage.rowcount != 1:
            raise InviteError("申请的邀请码预占记录不一致，请核对后再审核")
        count = await db.execute(update(Invite).where(
            Invite.id == invite_id, Invite.reserved_uses > 0,
            Invite.consumed_uses + consumed_delta <= Invite.max_uses,
        ).values(**values).execution_options(synchronize_session=False))
        if count.rowcount != 1:
            raise InviteError("邀请码预占次数不一致，请核对后再审核")

    @classmethod
    @_rollback_on_error
    async def approve_application(cls, db: AsyncSession, application_id: Any, *, reviewed_by=None, note=None) -> Any:
        """Commit one review outcome, provisioning and invitation use atomically."""
        application = await cls._claim_review(db, application_id, "approved", reviewed_by=reviewed_by, note=note)
        Account, Invite = get_model("Account"), get_model("AgentInviteCode")
        account = await db.get(Account, application.account_id)
        if account is None or account.role != ROLE_AGENT or account.status != STATUS_PENDING:
            raise InviteError("申请账号状态不允许审核开户")
        invite = await db.get(Invite, application.invite_code_id, populate_existing=True)
        await cls._validate_invite_state(db, invite, existing_reservation=True)
        relationship = await cls._validate_referral_relationship(db, invite, applicant_account_id=account.id)
        await cls._finish_reservation(db, application, approved=True)
        activated = await db.execute(update(Account).where(
            Account.id == account.id, Account.status == STATUS_PENDING,
        ).values(status=STATUS_ACTIVE, billing_parent_id=relationship[0], updated_at=get_now())
          .execution_options(synchronize_session=False))
        if activated.rowcount != 1:
            raise InviteError("申请账号状态已变更，请刷新查看")
        await db.refresh(account)
        await cls.provision_account(db, account, relationship, invite_id=invite.id)
        await db.commit()
        await db.refresh(account)
        return account

    @classmethod
    @_rollback_on_error
    async def reject_application(cls, db: AsyncSession, application_id: Any, reason: str | None = None, *, reviewed_by=None) -> Any:
        application = await cls._claim_review(db, application_id, "rejected", reviewed_by=reviewed_by, note=reason)
        await cls._finish_reservation(db, application, approved=False)
        Account = get_model("Account")
        await db.execute(update(Account).where(
            Account.id == application.account_id, Account.status == STATUS_PENDING,
        ).values(status="disabled", updated_at=get_now()).execution_options(synchronize_session=False))
        await db.commit()
        return application


agent_registration_service = AgentRegistrationService()
