"""Authenticated agent commerce portal routes.

The portal deliberately keeps all business writes in AgentCommerceService and
keeps query projections local to the current agent.  Secret delivery codes are
only returned by the explicit download endpoint.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import secrets
import hashlib
import hmac
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from app.utils.console_templates import ConsoleTemplates
from app.utils.redaction import mask_email_for_display
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import and_, case, func, literal, or_, select, text, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app import __version__
from app.config import settings
from app.database import get_db
from app.commerce_v3_models import CommerceEvent
from app.dependencies.auth import get_principal, get_customer, customer_session_fingerprint, require_agent, require_super_admin_session
from app.services.contact_profile import (
    CONTACT_POLICY_NOTICE, CONTACT_POLICY_VERSION,
    contact_readiness, normalize_contact, own_application_contact,
)
from app.models import (
    Account,
    AgentCodeAllocation,
    AgentCommissionLedger,
    AgentInviteCode,
    AgentLevel,
    AgentLevelHistory,
    AgentOrder,
    AgentOrderItem,
    AgentPricePolicy,
    AgentPricePolicyItem,
    AgentChannelProfile,
    AgentReferral,
    AgentWallet,
    CardProduct,
    WalletLedger,
    AgentApplication,
    Team,
    TeamSeatPool,
    RedemptionCode,
    CredentialAsset,
    CredentialDeliveryRecord,
    WarrantyTicket,
    AgentCdk,
    AgentCdkLedger,
    ImportedCdk,
    RechargeCard,
    CustomerAccount,
    CustomerWallet,
    CustomerWalletLedger,
    AgentSupplySubmission,
    ManualInventoryItem,
)
from app.services.account_auth import AuthenticationError, account_service
from app.services.auth import auth_service
from app.services.announcements import announcement_service
from app.services.commission_projection import (
    commission_totals_by_order,
    empty_commission_projection,
)
from app.services.commerce_v3 import commerce_v3
from app.services.agent_commerce import (
    agent_commerce_service,
    CommerceError,
    _refund_transaction,
    effective_markup_cap,
    markup_exceeds_cap,
)
from app.services.audit import audit_business_event, enrich_audit_context
from app.services.agent_registration import REUSABLE_INVITE_MAX_USES, agent_registration_service
from app.services.agent_cdk import reserve_funds as _reserve_agent_cdk_funds, release_funds as _release_agent_cdk_funds
from app.services.encryption import encryption_service
from app.services.imported_cdk import imported_cdk_service
from app.services.api_keys import ScopedApiRateLimiter
from app.services.seat_inventory import seat_inventory_service
from app.services.product_inventory import (
    allowed_team_ids, workspace_policy_from_product, product_inventory_mode,
    product_sellable_inventory,
)
from app.utils.time_utils import get_now, to_app_timezone, to_app_timezone_iso
from app.utils.ledger_display import ledger_type_label, reference_display
from app.utils.order_lifecycle import allocation_lifecycle, summarize_order_delivery, card_warranty_projection

logger = logging.getLogger(__name__)
templates = ConsoleTemplates(directory=str(Path(__file__).resolve().parents[1] / "templates"))
router = APIRouter(prefix="/agent", tags=["agent-console"])
from app.routes.support_conversations import agent_router as support_conversation_router
from app.services import support_tickets
from app.services.support_images import ImageInput
router.include_router(support_conversation_router)

_PAGE_SIZE = 20
_MAX_PAGE_SIZE = 100
_PURCHASE_COOLDOWN_SECONDS = 5
_cdk_account_limiter = ScopedApiRateLimiter(max_requests=30, window_seconds=60)
_cdk_ip_limiter = ScopedApiRateLimiter(max_requests=120, window_seconds=60)
# Customer accounts use a separate session namespace, so they also need a
# login guard independent of the agent/admin login limiter.
_customer_login_limiter = ScopedApiRateLimiter(max_requests=10, window_seconds=15 * 60)


def _safe_purchase_url(value: Any) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > 2000 or any(char.isspace() for char in candidate):
        return ""
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
    except ValueError:
        return ""
    return candidate


class PasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8, max_length=255)
    password_confirm: str = Field(..., min_length=8, max_length=255)

    @model_validator(mode="after")
    def passwords_match(self):
        if self.new_password != self.password_confirm:
            raise ValueError("两次密码不一致")
        return self


class ProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=255)


class PricingRequest(BaseModel):
    mode: str = Field(default="percent", pattern="^(percent|fixed)$")
    value: int = Field(default=0, ge=0)
    # 客户端可选择更低上限，但不能借此扩大管理员的商品/系统上限。
    max_markup_bps: int | None = Field(default=None, ge=0, le=10000)
    product_id: int | None = Field(default=None, gt=0)
    fixed_price: int | None = Field(default=None, ge=0)
    markup_percent: str | None = Field(default=None, max_length=32)
    fixed_price_yuan: str | None = Field(default=None, max_length=32)

    @field_validator("markup_percent", "fixed_price_yuan", mode="before")
    @classmethod
    def normalize_decimal_input(cls, value: Any):
        # Number inputs submit JSON numbers; legacy forms submit strings.
        # Keep decimal text for the existing money and percentage conversion.
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            amount = Decimal(str(value))
            if not amount.is_finite() or amount < 0 or amount > Decimal("92233720368547758.07"):
                raise ValueError("加价必须是有效数字")
            return str(value)
        return value

    @field_validator("product_id", "fixed_price", mode="before")
    @classmethod
    def empty_number_is_none(cls, value: Any):
        return None if value in (None, "") else value

    @model_validator(mode="after")
    def infer_fixed_sku_mode(self):
        if self.fixed_price is not None:
            self.mode = "fixed"
        if self.max_markup_bps is not None and markup_exceeds_cap(self.value, self.max_markup_bps):
            raise ValueError("加价超过允许上限")
        return self


class ChannelProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purchase_url: str | None = Field(default=None, max_length=2000)
    contact_type: str | None = Field(default=None, max_length=32)
    contact_value: str | None = Field(default=None, max_length=255)
    support_note: str | None = Field(default=None, max_length=2000)
    enabled: bool = True
    contact_validity_confirmed: bool = False

    @model_validator(mode="after")
    def require_contact(self):
        self.contact_type, self.contact_value = normalize_contact(self.contact_type, self.contact_value)
        return self

    @field_validator("purchase_url")
    @classmethod
    def validate_purchase_url(cls, value):
        if value is None or not str(value).strip():
            return None
        cleaned = _safe_purchase_url(value)
        if not cleaned:
            raise ValueError("购买地址必须是完整的 http/https 地址且不能包含账号密码")
        return cleaned


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 兼容旧客户端字段；新策略固定为长期可重复使用，路由会忽略这两个值。
    max_uses: int | None = Field(default=None, ge=1, le=10000)
    expires_days: int | None = Field(default=None, ge=1, le=3650)


class PurchaseRequest(BaseModel):
    quote_id: str | None = Field(None, max_length=36)
    product_id: int = Field(..., gt=0)
    quantity: int = Field(default=1, ge=1, le=1000)


class CancelOrderRequest(BaseModel):
    reason: str = Field(default="agent_cancelled", max_length=255)


class RechargeRequest(BaseModel):
    card_code: str = Field(..., min_length=1, max_length=255)


def _principal_id(principal: dict[str, Any]) -> int:
    try:
        return int(principal["principal_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=403, detail="会员身份无效") from exc


async def _require_distribution_authorized(db: AsyncSession, agent_id: int) -> Account:
    account = await db.get(Account, agent_id)
    if account is None or account.role != "agent" or account.status != "active":
        raise HTTPException(status_code=403, detail="会员账号不可用")
    if not bool(getattr(account, "distribution_enabled", False)):
        raise HTTPException(status_code=403, detail="当前账号尚未开通分销权限")
    if await commerce_v3.uses_rules(db):
        try:
            await commerce_v3.grant_path(db, agent_id)
        except CommerceError as exc:
            raise HTTPException(status_code=403, detail=exc.message) from exc
    return account


async def _portal_capabilities(db: AsyncSession, agent_id: int) -> dict[str, bool]:
    account = await db.get(Account, agent_id)
    if account is None or account.role != "agent" or account.status != "active":
        raise HTTPException(403, "会员账号不可用")
    enabled = bool(account.distribution_enabled)
    v3 = await commerce_v3.uses_rules(db)
    if enabled and v3:
        try:
            await commerce_v3.grant_path(db, agent_id)
        except CommerceError:
            enabled = False
    return {
        "distribution_enabled": enabled,
        "commerce_v3": v3,
        "cdk_enabled": bool(account.cdk_enabled),
        # CDK issuance/import is platform-managed.  Keep the legacy fields in
        # the projection so old clients fail closed without a schema break.
        "can_view_cdks": False,
        "can_issue_cdks": False,
        "contact_required": False,
        "contact_ready": True,
        "contact_profile_required": False,
    }


def _reject_agent_cdk_management() -> None:
    raise HTTPException(
        status_code=403,
        detail="代理暂不支持发行或导入充值 CDK，请使用平台充值入口",
    )


@router.get("/capabilities")
async def portal_capabilities(principal: dict[str, Any] = Depends(require_agent),
                              db: AsyncSession = Depends(get_db)):
    return JSONResponse(await _portal_capabilities(db, _principal_id(principal)),
                        headers={"Cache-Control": "no-store"})


def _is_json(request: Request) -> bool:
    return "application/json" in request.headers.get("content-type", "").lower()


async def _body(request: Request, model: type[BaseModel]) -> BaseModel:
    try:
        if _is_json(request):
            value = await request.json()
        else:
            form = await request.form()
            value = dict(form)
        # CSRF middleware has already authenticated these transport-only fields
        # before the request reaches a route. Keep strict Pydantic models for
        # business fields without treating the injected token as user input.
        if isinstance(value, dict):
            value = {
                key: item
                for key, item in value.items()
                if key not in {"csrf_token", "_csrf"}
            }
        return model.model_validate(value)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail="请求参数无效") from exc


def _result_or_error(result: dict[str, Any], *, action: str | None = None) -> dict[str, Any]:
    if result.get("success"):
        return result
    code = str(result.get("error_code") or "BUSINESS_ERROR")
    message = str(result.get("error") or "操作失败")
    enrich_audit_context(result="failure", error_code=code, message=message)
    if code == "PURCHASE_COOLDOWN":
        retry_after = max(1, int(result.get("retry_after", _PURCHASE_COOLDOWN_SECONDS)))
        raise HTTPException(status_code=429, detail={"code": code, "message": message}, headers={"Retry-After": str(retry_after)})
    if code in {"INSUFFICIENT_BALANCE"}:
        http_status = 409
    elif code in {"IDEMPOTENCY_CONFLICT"}:
        http_status = 409
    elif code in {"AGENT_NOT_FOUND", "PRODUCT_NOT_FOUND", "ORDER_NOT_FOUND"}:
        http_status = 404
    elif code in {"RECHARGE_CARD_NOT_FOUND", "INVALID_CODE"}:
        http_status = 422
    elif code in {"FORBIDDEN", "NOT_OWNER", "CDK_NOT_AUTHORIZED"}:
        http_status = 403
    else:
        http_status = 400
    raise HTTPException(status_code=http_status, detail={"code": code, "message": message})


def _page(page: int, size: int = _PAGE_SIZE) -> tuple[int, int]:
    return max(1, int(page)), max(1, min(_MAX_PAGE_SIZE, int(size)))


def _pagination(page: int, size: int, total: int, query: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "current_page": page,
        "per_page": size,
        "total": total,
        "total_pages": max(1, (total + size - 1) // size),
    }
    if query:
        result["query"] = query
    return result


def _money(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _scaled_decimal(value: Any, *, scale: int, label: str) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{label}格式不正确") from exc
    if not amount.is_finite() or amount < 0:
        raise HTTPException(status_code=422, detail=f"{label}不能小于 0")
    scaled = amount * scale
    if scaled != scaled.to_integral_value():
        raise HTTPException(status_code=422, detail=f"{label}最多保留两位小数")
    return int(scaled)


def _display_time(value: Any) -> str:
    return value.isoformat(sep=" ", timespec="seconds") if hasattr(value, "isoformat") else str(value or "-")


def _status_label(value: Any) -> str:
    return {
        "active": "正常", "approved": "已通过", "pending": "处理中",
        "paid": "已支付", "completed": "已完成", "refunded": "已退款",
        "cancelled": "已取消", "disabled": "已停用", "unused": "未使用",
        "expired": "已过期", "exhausted": "已用完", "reserved": "已占满",
        "expired_unredeemed": "超期未兑换", "expired_redeemed": "已完成",
        "allocated": "待兑换", "redeemed": "已兑换", "voided": "已作废",
    }.get(str(value or "").lower(), str(value or "处理中"))


def _order_payment_status_label(order: AgentOrder) -> str:
    if order.status == "paid" and _money(order.refunded_amount) > 0:
        return "部分退款"
    return _status_label(order.status)


def _metadata(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _invite_status(invite: AgentInviteCode) -> tuple[str, str]:
    status = str(invite.status or "active").lower()
    if status == "active" and invite.expires_at is not None and invite.expires_at <= get_now():
        status = "expired"
    consumed = int(invite.consumed_uses or 0)
    reserved = int(invite.reserved_uses or 0)
    max_uses = int(invite.max_uses or 0)
    if status == "active" and consumed >= max_uses:
        status = "exhausted"
    elif status == "active" and consumed + reserved >= max_uses:
        status = "reserved"
    return status, _status_label(status)


def _invite_plaintext(invite: AgentInviteCode) -> str | None:
    encrypted = str(getattr(invite, "code_encrypted", "") or "")
    if not encrypted:
        return None
    try:
        return encryption_service.decrypt_token(encrypted)
    except Exception:
        logger.warning("邀请码密文无法解密: invite_id=%s", invite.id)
        return None


async def _stage_reusable_invite(db: AsyncSession, agent_id: int) -> tuple[AgentInviteCode, str]:
    policy = await agent_registration_service.invite_creation_policy(db, agent_id)
    if not policy["can_create"]:
        raise HTTPException(status_code=403, detail=policy["reason"])
    plaintext = "AG-" + secrets.token_urlsafe(18)
    invite = AgentInviteCode(
        agent_id=agent_id,
        invite_type="agent",
        code_hash=agent_registration_service.invite_digest(plaintext),
        code_prefix=plaintext[:9],
        code_encrypted=encryption_service.encrypt_token(plaintext),
        status="active",
        max_uses=REUSABLE_INVITE_MAX_USES,
        reserved_uses=0,
        consumed_uses=0,
        depth=policy["child_depth"],
        root_agent_id=policy["root_agent_id"],
        expires_at=None,
    )
    db.add(invite)
    await db.flush()
    return invite, plaintext


async def _commission_total(
    db: AsyncSession,
    agent_id: int,
    *,
    since: Any = None,
    from_agent_id: int | None = None,
) -> int:
    clauses = [AgentCommissionLedger.to_agent_id == agent_id]
    if since is not None:
        clauses.append(AgentCommissionLedger.created_at >= since)
    if from_agent_id is not None:
        clauses.append(AgentCommissionLedger.from_agent_id == from_agent_id)
    return int((await db.execute(
        select(func.coalesce(func.sum(AgentCommissionLedger.amount), 0)).where(*clauses)
    )).scalar_one())


async def _agent_summary(db: AsyncSession, agent_id: int) -> dict[str, Any]:
    agent = await db.get(Account, agent_id)
    if agent is None or agent.role != "agent" or agent.status != "active":
        raise HTTPException(status_code=403, detail="会员账号不可用")
    wallet = (await db.execute(select(AgentWallet).where(AgentWallet.agent_id == agent_id))).scalar_one_or_none()
    direct_clauses = (
        Account.billing_parent_id == agent_id,
        Account.role == "agent",
        Account.status == "active",
    )
    direct_count = int((await db.execute(
        select(func.count(Account.id)).where(*direct_clauses)
    )).scalar_one())
    month_start = get_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    new_direct_count = int((await db.execute(
        select(func.count(Account.id)).where(*direct_clauses, Account.created_at >= month_start)
    )).scalar_one())
    descendant_count = await _descendant_count(db, agent_id)
    order_total = int((await db.execute(
        select(func.coalesce(func.sum(AgentOrder.total_amount - AgentOrder.refunded_amount), 0)).where(AgentOrder.agent_id == agent_id)
    )).scalar_one())
    pending_orders = int((await db.execute(
        select(func.count(AgentOrder.id)).where(AgentOrder.agent_id == agent_id, AgentOrder.status == "pending")
    )).scalar_one())
    v3 = await commerce_v3.uses_rules(db)
    membership = await commerce_v3.rank(db, agent)
    effective_rank = membership["rank"] if membership else int(agent.current_level_rank or 0)
    levels = list((await db.execute(
        select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank)
    )).scalars().all())
    level = next((item for item in levels if int(item.rank) == effective_rank), None)
    invite = (await db.execute(
        select(AgentInviteCode).where(AgentInviteCode.agent_id == agent_id, AgentInviteCode.status == "active").order_by(AgentInviteCode.id.desc()).limit(1)
    )).scalar_one_or_none()
    if invite is not None and _invite_status(invite)[0] != "active":
        invite = None
    month_commission = await _commission_total(db, agent_id, since=month_start)
    referral = (await db.execute(
        select(AgentReferral).where(AgentReferral.agent_id == agent_id).limit(1)
    )).scalar_one_or_none()
    parent_id = agent.billing_parent_id if v3 else (
        referral.billing_parent_id if referral and referral.billing_parent_id else agent.billing_parent_id)
    parent = await db.get(Account, parent_id) if parent_id else None
    agent_type = "platform" if parent is None else "sub_agent"
    # 客户类型是面向业务的展示分类，和历史价格等级、会员树深度分开。
    # 只有显式授权才进入分销工作台；上级关系仍然独立用于继承价格。
    effective_distribution = bool(getattr(agent, "distribution_enabled", False))
    grant = None
    if effective_distribution and v3:
        try:
            grant = (await commerce_v3.grant_path(db, agent_id))[-1]
        except CommerceError:
            effective_distribution = False
    if effective_distribution:
        customer_type = "distributor"
        customer_type_label = "已授权分销"
        customer_type_description = "已获得分销授权，可使用专属分销页面"
    elif parent is not None:
        customer_type = "direct"
        customer_type_label = "直属客户"
        customer_type_description = "由上级提供采购与售后支持"
    else:
        customer_type = "platform"
        customer_type_label = "平台客户"
        customer_type_description = "直接接入平台，暂无直属客户"
    binding_status = "已绑定邀请码" if referral and referral.invite_code_id else "平台直接注册"
    return {
        "id": agent.id,
        "agent_no": agent.agent_no,
        "display_name": agent.display_name or agent.username,
        "username": agent.username,
        "email": agent.email,
        "balance_minor": _money(getattr(wallet, "balance", 0)),
        "level_rank": effective_rank,
        "level_name": _membership_level_name(level, fallback_rank=effective_rank),
        "commerce_v3": v3,
        "membership": membership,
        "can_delegate": False,
        "sales_path": None,
        "purchase_total_minor": order_total,
        "pending_order_count": pending_orders,
        "direct_descendant_count": direct_count,
        "descendant_count": descendant_count,
        "new_descendant_count": new_direct_count,
        "month_commission_minor": month_commission,
        "agent_type": agent_type,
        "agent_type_label": "平台客户" if agent_type == "platform" else "直属客户",
        "customer_type": customer_type,
        "customer_type_label": customer_type_label,
        "customer_type_description": customer_type_description,
        "distribution_enabled": effective_distribution,
        "cdk_enabled": bool(getattr(agent, "cdk_enabled", False)),
        "can_view_cdks": False,
        "can_issue_cdks": False,
        "distribution_status_label": "已授权" if effective_distribution else "未授权",
        "invite_binding_status": binding_status,
        "invited_by": (parent.display_name or parent.username) if parent is not None else None,
        "invited_by_agent_no": parent.agent_no if parent is not None else None,
        # 邀请码只存不可逆摘要与原始前缀，因此这里只返回数据库中实际存在的前缀。
        "invite_code": invite.code_prefix if invite is not None and invite.code_prefix else None,
        "invite_code_masked": invite.code_prefix if invite is not None and invite.code_prefix else None,
        "invite_code_id": getattr(invite, "id", None),
        "level_progress": _level_progress_projection(agent, levels, membership) if levels else None,
    }


async def _descendant_ids(db: AsyncSession, agent_id: int, *, max_depth: int = 8) -> list[int]:
    """Return IDs only; never return a complete descendant object tree."""
    if await commerce_v3.uses_rules(db):
        return await _current_order_customer_ids(db, agent_id)
    ids: list[int] = []
    frontier = [agent_id]
    for _ in range(max_depth):
        if not frontier:
            break
        # ``billing_parent_id`` is the current fast path, while the referral
        # snapshot is retained for migrated rows.  Resolve both sources so an
        # old row cannot silently bypass or lose the hierarchy check.
        rows = list((await db.execute(
            select(Account.id)
            .outerjoin(AgentReferral, AgentReferral.agent_id == Account.id)
            .where(
                or_(
                    Account.billing_parent_id.in_(frontier),
                    and_(
                        AgentReferral.billing_parent_id.in_(frontier),
                        AgentReferral.status == "active",
                    ),
                ),
                Account.role == "agent",
                Account.status == "active",
            )
            .distinct()
        )).scalars().all())
        if not rows:
            break
        ids.extend(int(row) for row in rows)
        frontier = [int(row) for row in rows]
    return ids


async def _descendant_count(db: AsyncSession, agent_id: int) -> int:
    return len(await _descendant_ids(db, agent_id))


async def _current_order_customer_ids(db: AsyncSession, agent_id: int) -> list[int]:
    """Financial visibility follows the current account tree, never old referral snapshots."""
    from app.services.cdk_scope import current_downstream_ids
    return await current_downstream_ids(db, agent_id)


def _membership_level_name(level: AgentLevel | None, *, fallback_rank: int = 0) -> str:
    """Return the customer-facing name for a membership growth level.

    ``agent_levels.name`` is retained as a compatibility field because older
    deployments stored names such as ``新手会员``. Those legacy names must not
    leak into the customer portal.
    """
    rank = int(getattr(level, "rank", fallback_rank) or fallback_rank)
    raw = str(getattr(level, "name", "") or "").strip()
    if not raw:
        return f"L{rank} 会员"
    return raw.replace("代理", "会员")


def _level_requirement(level: AgentLevel) -> str:
    if int(level.rank or 0) == 0:
        return "注册并审核通过后自动获得"
    return (
        f"成长值达到 {int(level.consumption_threshold or 0) / 100:,.2f}"
    )


def _progress_percent(current: int, target: int) -> float:
    if target <= 0:
        return 100.0
    return round(min(100.0, max(0.0, int(current or 0) * 100 / target)), 1)


def _level_progress_projection(agent: Account, levels: list[AgentLevel], membership=None) -> dict[str, Any]:
    enabled = sorted((level for level in levels if level.enabled), key=lambda row: int(row.rank))
    current_rank = membership["rank"] if membership else int(agent.current_level_rank or 0)
    current = next((level for level in enabled if int(level.rank) == current_rank), None)
    if current is None and enabled:
        current = enabled[0]
        current_rank = int(current.rank)
    next_level = next((level for level in enabled if int(level.rank) > current_rank), None)
    total_recharge = int(agent.total_recharge_amount or 0)
    total_consumption = membership["qualified_amount"] if membership else int(agent.total_consumption_amount or 0)
    recharge_target = int(next_level.recharge_threshold or 0) if next_level else 0
    consumption_target = int(next_level.consumption_threshold or 0) if next_level else 0
    recharge_percent = _progress_percent(total_recharge, recharge_target) if next_level else 100.0
    consumption_percent = _progress_percent(total_consumption, consumption_target) if next_level else 100.0
    current_discount_bps = int(current.discount_bps or 10000) if current else 10000
    next_discount_bps = int(next_level.discount_bps or 10000) if next_level else current_discount_bps
    items = []
    for level in enabled:
        discount_bps = int(level.discount_bps or 10000)
        items.append({
            "rank": int(level.rank),
            "name": _membership_level_name(level),
            "requirement": _level_requirement(level),
            "threshold_minor": int(level.consumption_threshold or 0),
            "growth_threshold_minor": int(level.consumption_threshold or 0),
            "price_percent": f"{discount_bps / 100:g}",
            "saving_percent": f"{max(0, 10000 - discount_bps) / 100:g}",
            "is_current": int(level.rank) == current_rank,
            "is_unlocked": int(level.rank) <= current_rank,
        })
    return {
        "current_rank": current_rank,
        "current_name": _membership_level_name(current, fallback_rank=current_rank),
        "current_price_percent": f"{current_discount_bps / 100:g}",
        "current_saving_percent": f"{max(0, 10000 - current_discount_bps) / 100:g}",
        "manual": membership.get("manual", False) if membership else agent.manual_level is not None,
        "highest": next_level is None,
        "next_level_name": _membership_level_name(next_level) if next_level else None,
        "next_price_percent": f"{next_discount_bps / 100:g}" if next_level else None,
        "next_saving_percent": f"{max(0, 10000 - next_discount_bps) / 100:g}" if next_level else None,
        "growth_value_minor": total_consumption,
        "growth_target_minor": consumption_target,
        "growth_remaining_minor": max(0, consumption_target - total_consumption),
        "growth_unit": "成长值",
        "total_recharge_minor": total_recharge,
        "total_consumption_minor": total_consumption,
        "recharge_target_minor": recharge_target,
        "consumption_target_minor": consumption_target,
        "recharge_remaining_minor": max(0, recharge_target - total_recharge),
        "consumption_remaining_minor": max(0, consumption_target - total_consumption),
        "recharge_percent": recharge_percent,
        "consumption_percent": consumption_percent,
        "overall_percent": consumption_percent,
        "consumption_only": True,
        "unlocked_count": sum(1 for level in enabled if int(level.rank) <= current_rank),
        "level_count": len(enabled),
        "levels": items,
    }


async def _render(request: Request, template: str, principal: dict[str, Any], db: AsyncSession, **context: Any):
    summary = context.pop("agent_summary", None)
    if summary is None:
        summary = await _agent_summary(db, _principal_id(principal))
    notices = await announcement_service.list_active(db, audience="agent", account_id=_principal_id(principal))
    # 品牌信息与管理员后台一致，统一读数据库设置，避免回退到硬编码名称。
    site_name = "运营平台"
    site_logo = "/static/brand/black-cat-logo.png"
    try:
        from app.services.settings import settings_service
        site_name = await settings_service.get_setting(db, "site_name", site_name) or site_name
        site_logo = await settings_service.get_setting(db, "site_logo", site_logo) or site_logo
    except Exception:
        pass
    return templates.TemplateResponse(request, template, {
        "request": request,
        "agent_summary": summary,
        "agent_announcements": [_announcement_projection(item) for item in notices],
        "site_name": site_name,
        "site_logo": site_logo,
        "app_version": __version__,
        **context,
    })


def _announcement_projection(item) -> dict[str, Any]:
    return announcement_service.public_projection(item)


@router.get("/announcements")
async def agent_announcements(
    request: Request,
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    notices = await announcement_service.list_active(db, audience="agent", account_id=_principal_id(principal))
    # This non-secret marker resets when login clears the signed session.
    visit = request.session.setdefault("announcement_visit", secrets.token_hex(12))
    return JSONResponse({"announcements": [_announcement_projection(item) for item in notices], "popup_session": visit},
                        headers={"Cache-Control": "no-store", "Vary": "Cookie"})


@router.get("/distribution/announcements/page", response_class=HTMLResponse)
async def distribution_announcements_page(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    raise HTTPException(403, detail="公告统一由平台管理员发布，分销公告管理已关闭")


async def _order_projection(
    db: AsyncSession,
    order: AgentOrder,
    *,
    include_codes: bool = False,
    viewer_id: int | None = None,
    commission_projection: dict[str, int] | None = None,
) -> dict[str, Any]:
    is_own = viewer_id is None or order.agent_id == viewer_id
    if commission_projection is None:
        commission_projection = (await commission_totals_by_order(
            db,
            [order.id],
            beneficiary_id=viewer_id if viewer_id is not None else order.agent_id,
        )).get(order.id, empty_commission_projection())
    include_codes = include_codes and is_own
    owner = await db.get(Account, order.agent_id)
    items = list(order.items or [])
    first = items[0] if items else None
    product = getattr(first, "product", None)
    all_codes: list[str] = []
    lifecycles: list[dict[str, Any]] = []
    delivery_items: list[dict[str, Any]] = []
    manual_delivery_items: list[dict[str, Any]] = []
    now = get_now()
    from app.utils.refund_status import refunded_order_allocations, mark_refunded
    refunded_allocations = await refunded_order_allocations(db, order.id)
    for item in items:
        for allocation in item.allocations or []:
            code = allocation.redemption_code
            lifecycle = allocation_lifecycle(allocation, now=now)
            if allocation.id in refunded_allocations:
                lifecycle = mark_refunded(lifecycle)
            lifecycles.append(lifecycle)
            if code is None:
                continue
            if include_codes and lifecycle["delivery_status"] not in {"voided", "refunded"}:
                all_codes.append(str(code.code))
                refund_reason = await agent_commerce_service.self_refund_reason(db, allocation, order, owner)
                delivery_items.append({
                    **await card_warranty_projection(db, code),
                    "allocation_id": allocation.id,
                    "can_self_refund": refund_reason is None,
                    "self_refund_reason": refund_reason,
                    "refund_amount_minor": int(item.unit_price or 0),
                    "value": str(code.code),
                    "code": str(code.code),
                    "status": lifecycle["delivery_status"],
                    "status_label": lifecycle["delivery_label"],
                    "timer_status": lifecycle["timer_status"],
                    "timer_label": lifecycle["timer_label"],
                    "timer_start_at": _display_time(lifecycle["timer_start_at"]) if lifecycle["timer_start_at"] else None,
                    "release_at": _display_time(lifecycle["release_at"]) if lifecycle["release_at"] else None,
                    "timer_start_iso": to_app_timezone_iso(lifecycle["timer_start_at"]),
                    "release_at_iso": to_app_timezone_iso(lifecycle["release_at"]),
                    "buffer_minutes": (
                        max(0, round((lifecycle["timer_start_at"] - allocation.allocated_at).total_seconds() / 60))
                        if (
                            lifecycle["timer_start_at"]
                            and allocation.allocated_at
                            and getattr(code, "absolute_expires_at", None) is not None
                        ) else 0
                    ),
                    "valid_hours": int(getattr(code, "valid_hours_after_redeem", 0) or 0),
                })
    if include_codes and items:
        manual_rows = list((await db.execute(
            select(ManualInventoryItem).where(
                ManualInventoryItem.order_item_id.in_([item.id for item in items]),
                ManualInventoryItem.status.in_(("reserved", "delivered")),
            ).order_by(ManualInventoryItem.id.asc())
        )).scalars().all())
        for row in manual_rows:
            if row.status == "delivered":
                try:
                    payload = encryption_service.decrypt_token(row.payload_encrypted)
                except Exception:
                    payload = None
            else:
                payload = None
            manual_delivery_items.append({
                "inventory_id": row.id,
                "payload_kind": row.payload_kind,
                "payload": payload,
                "note": row.note or "",
                "delivered_at": _display_time(row.delivered_at) if row.delivered_at else None,
            })
    delivery_status, delivery_status_label = summarize_order_delivery(order.status, lifecycles)
    fulfillment_status = str(getattr(order, "fulfillment_status", "fulfilled") or "fulfilled").lower()
    if fulfillment_status in {"queued", "fulfilling", "manual_review"}:
        delivery_status = fulfillment_status
        delivery_status_label = {
            "queued": "预约排队中",
            "fulfilling": "发货处理中",
            "manual_review": "待人工处理",
        }.get(fulfillment_status, fulfillment_status)
    if delivery_status == "refunded":
        all_codes = []
        delivery_items = []
    projection = {
        "id": order.id,
        "owner_name": (owner.display_name or owner.username) if owner else "客户",
        "owner_agent_no": owner.agent_no if owner else None,
        "is_own": is_own,
        "can_download": is_own and order.status == "paid" and any(
            lifecycle["delivery_status"] != "voided" for lifecycle in lifecycles
        ),
        "order_no": f"AG-{order.id:08d}",
        "status": order.status,
        "status_label": delivery_status_label,
        "order_type": getattr(order, "order_type", "instant") or "instant",
        "fulfillment_status": fulfillment_status,
        "payment_status_label": _order_payment_status_label(order),
        "total_amount": _money(order.total_amount),
        "amount_minor": _money(order.total_amount),
        "refunded_amount": _money(order.refunded_amount),
        "remaining_amount": max(
            _money(order.total_amount) - _money(order.refunded_amount), 0,
        ),
        **commission_projection,
        "created_at": _display_time(order.created_at),
        "updated_at": _display_time(order.updated_at),
        "product_id": getattr(first, "product_id", None),
        "product_name": getattr(product, "name", None) or "商品",
        "quantity": sum(int(item.quantity or 0) for item in items),
        "items": [{
            "product_id": item.product_id,
            "product_name": _metadata(item.product_snapshot_json).get("name") or getattr(item.product, "name", None) or "商品",
            "quantity": int(item.quantity or 0),
            "unit_price": _money(item.unit_price),
            "line_total": _money(item.line_total),
        } for item in items],
        "delivery_status": delivery_status,
        "delivery_status_label": delivery_status_label,
        "delivery_items": delivery_items if include_codes else [],
        "manual_delivery_items": manual_delivery_items if include_codes else [],
        "can_manual_fulfill": is_own and any(row.get("status") == "reserved" for row in manual_delivery_items),
        "can_cancel": (
            is_own and order.status == "paid"
            and str(getattr(order, "order_type", "instant") or "instant").lower() == "reservation"
            and fulfillment_status in {"queued", "fulfilling", "manual_review"}
            and not any(item.allocations for item in items)
        ),
    }
    if include_codes:
        projection["codes"] = all_codes
    return projection


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    return await products_page(request=request, page=1, principal=principal, db=db)


@router.get("/level", response_class=HTMLResponse)
async def level_page(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    agent = await db.get(Account, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    levels = list((await db.execute(
        select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank)
    )).scalars().all())
    histories = list((await db.execute(
        select(AgentLevelHistory)
        .where(AgentLevelHistory.agent_id == agent_id)
        .order_by(AgentLevelHistory.created_at.desc(), AgentLevelHistory.id.desc())
        .limit(12)
    )).scalars().all())
    level_names = {int(level.rank): _membership_level_name(level) for level in levels}
    source_labels = {
        "manual": "管理员指定会员权益",
        "manual_clear": "恢复按消费记录匹配",
        "recharge": "累计充值达标（兼容条件）",
        "purchase": "累计消费达标",
        "level_config": "会员成长计划调整",
        "level_config_migration": "会员成长计划升级",
        "computed": "系统按消费记录匹配",
    }
    history_items = [{
        "created_at": _display_time(row.created_at),
        "previous_name": level_names.get(int(row.previous_rank), f"L{row.previous_rank}") if row.previous_rank is not None else "首次加入",
        "new_name": level_names.get(int(row.new_rank), f"L{row.new_rank}"),
        "source_label": source_labels.get(str(row.source or "computed"), "系统会员权益计算"),
    } for row in histories]
    return await _render(
        request,
        "agent/level.html",
        principal,
        db,
        agent_active_page="level",
        level_progress=_level_progress_projection(agent, levels,
            await commerce_v3.rank(db, agent)),
        level_history=history_items,
    )


@router.get("/growth")
async def growth_records(page: int = Query(1, ge=1), kind: str = Query("all", pattern="^(all|earned|reversed)$"),
    principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    from app.models import QualifiedConsumption
    clauses = [QualifiedConsumption.account_id == _principal_id(principal), QualifiedConsumption.amount != 0]
    if kind == "earned":
        clauses.append(QualifiedConsumption.amount > 0)
    elif kind == "reversed":
        clauses.append(QualifiedConsumption.amount < 0)
    total = int(await db.scalar(select(func.count(QualifiedConsumption.id)).where(*clauses)) or 0)
    rows = (await db.execute(select(QualifiedConsumption, AgentOrder.id)
        .outerjoin(AgentOrderItem, QualifiedConsumption.order_item_id == AgentOrderItem.id)
        .outerjoin(AgentOrder, AgentOrderItem.order_id == AgentOrder.id)
        .where(*clauses).order_by(QualifiedConsumption.id.desc()).offset((page - 1) * 10).limit(10))).all()
    labels = {"refund": "退款扣回", "verified_legacy_refund": "历史退款扣回", "refund_reconciled": "历史退款核对",
        "recharge_growth_removed": "充值成长纠正", "downline_topup_redeemed": "历史充值成长（已纠正）",
        "consumption_reconciled": "历史消费核对", "verified_legacy_sale": "历史消费", "admin_adjustment": "管理员调整"}
    return JSONResponse({"items": [{"id": row.id, "amount_minor": row.amount, "amount_unit": "成长值", "order_no": f"AG-{order_id:08d}" if order_id else None,
        "label": labels.get(row.reason, "消费获得" if row.amount > 0 else "成长扣减"),
        "created_at": _display_time(row.created_at)} for row, order_id in rows],
        "total": total, "page": page, "page_size": 10}, headers={"Cache-Control": "no-store"})


@router.get("/recharge", response_class=HTMLResponse)
async def recharge_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    page, size = _page(page)
    condition = (WalletLedger.agent_id == agent_id) & (WalletLedger.ledger_type == "recharge")
    total = int(await db.scalar(select(func.count(WalletLedger.id)).where(condition)) or 0)
    rows = (await db.scalars(select(WalletLedger).where(condition).order_by(WalletLedger.id.desc()).offset((page - 1) * size).limit(size))).all()
    records = [{"created_at": _display_time(row.created_at), "method_label": "充值卡", "amount_minor": row.amount,
                "status": "success", "status_label": "已入账", "note": row.description or "充值卡入账"} for row in rows]
    purchase_channel = await _visible_purchase_channel(db, await db.get(Account, agent_id))
    purchase_url = purchase_channel["purchase_url"]
    return await _render(request, "agent/recharge.html", principal, db, agent_active_page="recharge",
                         recharge_records=records, purchase_url=purchase_url, purchase_channel=purchase_channel,
                         pagination=_pagination(page, size, total))

@router.get("/cdks/page", response_class=HTMLResponse)
async def cdks_page(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    """Manage imported external codes and CDKs generated from the agent wallet."""
    _reject_agent_cdk_management()
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    capabilities = await _portal_capabilities(db, agent_id)
    page = max(1, int(request.query_params.get("page", "1"))) if request.query_params.get("page", "1").isdigit() else 1
    status = request.query_params.get("status") or None
    result = _result_or_error(await imported_cdk_service.list_codes(
        db, owner_agent_id=agent_id, page=page, status=status))
    items = await _imported_cdk_items(db, result["items"])
    generated_rows = (await db.execute(
        select(AgentCdk)
        .where(AgentCdk.generated_by_agent_id == agent_id)
        .order_by(AgentCdk.created_at.desc())
        .limit(200)
    )).scalars().all()
    products = (await db.scalars(select(CardProduct).where(CardProduct.status == "active").order_by(CardProduct.id))).all()
    response = await _render(request, "agent/cdks.html", principal, db, agent_active_page="cdks", imported_cdks=items,
        **capabilities,
        generated_cdks=[_cdk_projection(row) for row in generated_rows],
        products=[{"id": product.id, "name": product.name} for product in products],
        pagination=_pagination(
            result["page"], result["page_size"], result["total"],
            urlencode({"status": status}) if status else "",
        ))
    response.headers["Cache-Control"] = "no-store"
    return response


async def _catalog_inventory(db: AsyncSession) -> dict:
    inventory = await seat_inventory_service.overview(db)
    from app.services.json_delivery import available_asset_conditions
    counts = dict((await db.execute(select(CredentialAsset.seat_type, func.count(CredentialAsset.id))
        .where(*available_asset_conditions()).group_by(CredentialAsset.seat_type))).all())
    # Match the stock eligibility used by reserve_asset, independently of invite seats.
    inventory["summary"]["json"] = {"sellable": int(counts.get("standard", 0))}
    inventory["summary"]["json_premium"] = {"sellable": int(counts.get("premium", 0))}
    return inventory


@router.get("/products", response_class=HTMLResponse)
async def products_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    page, size = _page(page)
    total = int((await db.execute(select(func.count(CardProduct.id)).where(CardProduct.status == "active"))).scalar_one())
    products = list((await db.execute(select(CardProduct).where(CardProduct.status == "active").order_by(CardProduct.id).offset((page - 1) * size).limit(size))).scalars().all())
    inventory = await _catalog_inventory(db)
    inventory_summary = inventory.get("summary", {})
    manual_inventory_counts = {
        int(product_id): int(count or 0)
        for product_id, count in (await db.execute(
            select(ManualInventoryItem.product_id, func.count(ManualInventoryItem.id))
            .where(ManualInventoryItem.status == "in_stock")
            .group_by(ManualInventoryItem.product_id)
        )).all()
    }
    purchase_channel = await _visible_purchase_channel(db, await db.get(Account, agent_id))
    purchase_url = purchase_channel["purchase_url"]
    result = []
    scope_cache = {None: inventory}
    for product in products:
        price = _result_or_error(await agent_commerce_service.get_agent_price(db, agent_id=agent_id, product_id=product.id))
        metadata = _metadata(product.metadata_json)
        details = []
        if product.first_redeem_days is not None:
            details.append(f"需在 {int(product.first_redeem_days)} 天内首次兑换")
        elif product.validity_days is not None:
            details.append(f"需在 {int(product.validity_days)} 天内首次兑换")
        if product.valid_hours_after_redeem is not None:
            valid_hours = int(product.valid_hours_after_redeem)
            if valid_hours % 24 == 0:
                details.append(f"兑换后有效 {valid_hours // 24} 天")
            else:
                details.append(f"兑换后有效 {valid_hours} 小时")
        if product.has_warranty and product.warranty_hours is not None:
            details.append(f"含 {int(product.warranty_hours)} 小时质保")
        supply_mode = str(product.supply_mode or "instant").lower()
        inventory_type = "warranty" if product.has_warranty else "normal"
        member_seat_type = product.seat_type or "standard"
        allocation_mode = str(product.seat_allocation_mode or "redeem").lower()
        # All products display current resources. Only order reservations and JSON
        # delivery use that physical count as a card-purchase limit.
        if member_seat_type == "premium":
            inventory_seat_key = "premium_warranty" if product.has_warranty else "premium"
        else:
            inventory_seat_key = inventory_type
        json_product = (product.delivery_mode or "invite") == "json"
        manual_product = (getattr(product, "product_type", None) or "team") == "manual"
        if json_product:
            inventory_seat_key = "json_premium" if member_seat_type == "premium" else "json"
        product_summary = inventory_summary
        scope = allowed_team_ids(workspace_policy_from_product(product))
        if scope is not None and not manual_product and not json_product:
            scope_key = tuple(scope)
            if scope_key not in scope_cache:
                scope_cache[scope_key] = await seat_inventory_service.overview(db, team_ids=scope)
            product_summary = scope_cache[scope_key].get("summary", {})
        seat_summary = product_summary.get(inventory_seat_key, {})
        available_seats = int(seat_summary.get("sellable", 0))
        unredeemed_seats = int(seat_summary.get("unredeemed", 0))
        occupied_seats = int(seat_summary.get("occupied", 0))
        if manual_product:
            # Manual products draw from their encrypted manual inventory, not
            # Team seat pools.  Keep the catalog count consistent with the
            # admin inventory page and avoid displaying unrelated Team seats.
            available_seats = manual_inventory_counts.get(int(product.id), 0)
            unredeemed_seats = 0
            occupied_seats = 0
        if json_product and product.fixed_expires_at:
            available_seats, _ = await product_sellable_inventory(db, product, physical=True)
        inventory_gates_purchase = json_product or allocation_mode == "order"
        purchase_supported = (
            available_seats > 0 if manual_product else supply_mode == "instant"
        )
        purchase_limit = (
            min(1000, max(0, available_seats))
            if (inventory_gates_purchase or manual_product)
            else 1000
        ) if purchase_supported else 0
        if product.sale_mode == "reservation" and purchase_supported:
            purchase_limit = 1000
        inventory_mode = product_inventory_mode(product)
        sellable_inventory = available_seats
        if inventory_mode == "manual":
            sellable_inventory, _ = await product_sellable_inventory(db, product)
            purchase_limit = min(purchase_limit, sellable_inventory)
        fixed_expired = bool(product.fixed_expires_at and product.fixed_expires_at <= get_now())
        if fixed_expired:
            purchase_supported, purchase_limit, sellable_inventory = False, 0, 0
        available_seats_label = "可交付账号" if json_product else "可锁定席位" if allocation_mode == "order" else "当前可兑换席位"
        delay_minutes = max(0, int(product.delivery_delay_minutes or 0))
        timing_label = (
            f"下单即交付，{delay_minutes} 分钟缓冲后开始计时" if delay_minutes
            else "下单即交付并立即开始计时"
        ) if allocation_mode == "order" else "兑换成功后开始计时"
        if json_product:
            timing_label = "兑换成功后开始计时"
        policy = getattr(product, "redemption_policy", None) or "standard"
        if policy == "multi_account":
            duration = product.warranty_duration_hours
            timing_label = (f"采购开卡即计时 {duration} 小时，未兑换也计时"
                if product.warranty_start_mode == "creation" else f"首次成功兑换起算 {duration} 小时")
            quota = "不限次数" if product.max_redemptions is None else f"总计 {product.max_redemptions} 次"
            details = [quota, f"同时最多绑定 {product.max_bindings} 个账号", timing_label, "新增和换绑不续期"]
            if product.warranty_start_mode == "first_success":
                details.append(f"采购后 {product.activation_window_hours} 小时内首次兑换")
        if product.fixed_expires_at:
            timing_label = f"统一到期 {product.fixed_expires_at:%Y-%m-%d %H:%M}（北京时间），到期自动清理"
            details = [timing_label, "购买、兑换及换绑均不延长到期时间"]
            if policy == "multi_account":
                details[:0] = [quota, f"同时最多绑定 {product.max_bindings} 个账号"]
        result.append({
            "fixed_expires_at": to_app_timezone_iso(product.fixed_expires_at),
            "expiry_mode": "fixed" if product.fixed_expires_at else "duration",
            **{key: getattr(product, key, None) for key in (
                "max_redemptions", "max_bindings", "warranty_start_mode", "warranty_duration_hours", "activation_window_hours")},
            "redemption_policy": policy,
            "id": product.id,
            "name": product.name,
            "sku": product.sku,
            "product_type": getattr(product, "product_type", None) or "team",
            "sale_mode": getattr(product, "sale_mode", "instant") or "instant",
            "fulfillment_mode": getattr(product, "fulfillment_mode", "automatic") or "automatic",
            "fulfillment_trigger": getattr(product, "fulfillment_trigger", "resource_ready") or "resource_ready",
            "product_type_label": "手动商品" if manual_product else "Team 商品",
            "price_minor": price["unit_price"],
            "standard_price_minor": price["standard_price"],
            "pickup_price_minor": price["pickup_price"],
            "price_type": price["price_type"],
            "price_label": "提货价" if price["price_type"] == "pickup" else "会员价",
            "validity_days": product.validity_days,
            "description": metadata.get("description") or "；".join(details),
            "delivery_label": metadata.get("delivery_label") or (
                "预约排队，资源补齐后自动生成 CDK"
                if getattr(product, "sale_mode", "instant") == "reservation"
                else "下单后即时生成" if supply_mode == "instant" else "库存模式交付"
            ),
            "delivery_mode": product.delivery_mode or "invite",
            "delivery_mode_label": "客户兑换后下载 JSON" if (product.delivery_mode or "invite") == "json" else "客户填写邮箱接收邀请",
            "supply_label": "即时生成" if supply_mode == "instant" else "库存供货",
            "supply_mode": supply_mode,
            "inventory_gates_purchase": inventory_gates_purchase,
            "sellable_inventory_mode": inventory_mode,
            "sellable_inventory": sellable_inventory,
            "purchase_supported": purchase_supported,
            "purchase_limit": purchase_limit,
            "purchase_allowed": purchase_limit > 0,
            "purchase_limit_label": "已到期，停止销售" if fixed_expired else f"单次可开 {purchase_limit} 张" if inventory_gates_purchase or inventory_mode == "manual" else "单次最多开 1000 张",
            "purchase_note": "手动商品由管理员按库存人工发货" if manual_product else (
                "预约排队，资源补齐后自动生成 CDK"
                if getattr(product, "sale_mode", "instant") == "reservation"
                else "下单按实际资源完成预留" if inventory_gates_purchase else "开卡不锁位，当前无空位也可开卡；实际兑换需有可用席位"
            ),
            "current_redeemable_seats": available_seats,
            "seat_type": inventory_type,
            "seat_type_label": "质保席位" if inventory_type == "warranty" else "非质保席位",
            "member_seat_type": member_seat_type,
            "member_seat_type_label": "高级席位" if member_seat_type == "premium" else "标准席位",
            "inventory_seat_key": inventory_seat_key,
            "warranty_label": "含质保" if product.has_warranty else "不含质保",
            "available_seats": available_seats,
            "unredeemed_seats": unredeemed_seats,
            "occupied_seats": occupied_seats,
            "available_seats_label": available_seats_label,
            "seat_allocation_mode": allocation_mode,
            "seat_allocation_label": "下单预留成品账号" if json_product else ("下单立即占用席位" if allocation_mode == "order" else "兑换成功时占用席位"),
            "timing_label": timing_label,
            "delivery_delay_minutes": delay_minutes,
            "valid_duration_label": (
                f"统一到期 {product.fixed_expires_at:%Y-%m-%d %H:%M}（北京时间）" if product.fixed_expires_at else
                f"{int(product.valid_hours_after_redeem) // 24} 天"
                if product.valid_hours_after_redeem and int(product.valid_hours_after_redeem) % 24 == 0
                else f"{int(product.valid_hours_after_redeem)} 小时"
                if product.valid_hours_after_redeem else "按系统规则"
            ),
        })
    return await _render(
        request,
        "agent/products.html",
        principal,
        db,
        agent_active_page="products",
        products=result,
        seat_inventory=inventory,
        purchase_url=purchase_url,
        purchase_channel=purchase_channel,
        pagination=_pagination(page, size, total),
    )


@router.get("/seat-inventory")
async def seat_inventory_api(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    inventory = await _catalog_inventory(db)
    products = list((await db.scalars(select(CardProduct).where(CardProduct.status == "active"))).all())
    cache = {None: inventory}
    inventory["products"] = {}
    for product in products:
        # Product-specific stock must not be replaced by the global pool on polling.
        count, _ = await product_sellable_inventory(db, product, overview_cache=cache)
        physical, _ = await product_sellable_inventory(db, product, overview_cache=cache, physical=True)
        gated = product.product_type == "manual" or product.delivery_mode == "json" or product.seat_allocation_mode == "order"
        supported = product.product_type == "manual" or product.supply_mode == "instant"
        if product.fixed_expires_at and product.fixed_expires_at <= get_now():
            supported = False
        limit = min(1000, physical) if gated and product.sale_mode != "reservation" else 1000
        if product_inventory_mode(product) == "manual":
            limit = min(limit, count)
        inventory["products"][str(product.id)] = {
            "sellable": count, "mode": product_inventory_mode(product),
            "purchase_limit": limit if supported else 0,
        }
    inventory["cooldown_seconds"] = await agent_commerce_service.purchase_cooldown_remaining(db, _principal_id(principal), _PURCHASE_COOLDOWN_SECONDS)
    return JSONResponse(inventory, headers={"Cache-Control": "no-store"})


@router.get("/pricing", response_class=HTMLResponse)
async def pricing_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    v3 = await commerce_v3.uses_rules(db)
    product_scope = None
    if v3:
        try:
            path = await commerce_v3.grant_path(db, agent_id)
            product_scope = path[-1].product_ids
        except CommerceError as exc:
            raise HTTPException(status_code=403, detail=exc.message) from exc
    markup_disabled = (await agent_commerce_service.effective_pricing_settings(db))["markup_disabled"]
    page, size = _page(page)
    filters = [CardProduct.status == "active"]
    if product_scope is not None:
        filters.append(CardProduct.id.in_(product_scope))
    total = int((await db.execute(select(func.count(CardProduct.id)).where(*filters))).scalar_one())
    products = list((await db.execute(select(CardProduct).where(*filters).order_by(CardProduct.id).offset((page - 1) * size).limit(size))).scalars().all())
    outbound_policy = (await db.execute(
        select(AgentPricePolicy)
        .options(selectinload(AgentPricePolicy.items))
        .where(AgentPricePolicy.agent_id == agent_id, AgentPricePolicy.enabled.is_(True))
        .order_by(AgentPricePolicy.id.desc())
        .limit(1)
    )).scalar_one_or_none()
    policy_items = {
        int(item.product_id): item
        for item in (outbound_policy.items if outbound_policy is not None else [])
        if item.enabled
    }
    pricing = []
    for product in products:
        price = _result_or_error(await agent_commerce_service.get_agent_price(db, agent_id=agent_id, product_id=product.id))
        unit_price = int(price["unit_price"])
        minimum_outbound_price = int(price["customer_base_price"])
        rule_source = policy_items.get(int(product.id))
        rule_mode = str(rule_source.mode or "") if rule_source is not None else ""
        rule_is_override = bool(not markup_disabled and rule_source is not None and rule_mode in {"fixed", "fixed_markup", "percent"})
        semantics_version = int(getattr(rule_source, "pricing_semantics_version", None) or 1) if rule_source is not None else 1
        outbound_percent = None
        if rule_mode in {"fixed", "fixed_markup"}:
            markup_minor = int((getattr(rule_source, "fixed_markup_minor", None) if semantics_version >= 2 else None) or rule_source.value or 0)
            effective_rule_value = minimum_outbound_price + markup_minor if semantics_version >= 2 else max(int(rule_source.value or 0), minimum_outbound_price)
            outbound_rule = (
                f"客户参考价 = 当前基准价 + {markup_minor / 100:,.2f} 积分"
                if semantics_version >= 2
                else f"最终成交价 {effective_rule_value / 100:,.2f} 积分（不叠加等级优惠）"
            )
        elif rule_mode == "percent":
            bps = int(getattr(rule_source, "percent_bps", None) or rule_source.value or 0)
            outbound_percent = f"{bps / 100:.2f}"
            effective_rule_value = int(minimum_outbound_price + (minimum_outbound_price * bps + 9999) // 10000)
            outbound_rule = f"客户参考价 = 当前基准价 + 当前基准价 × {bps / 100:.2f}%"
        else:
            effective_rule_value = 0
            outbound_rule = ""
        if markup_disabled:
            outbound_rule = "平台已禁止会员加价，统一按平台默认采购规则"
        elif not rule_is_override:
            outbound_rule = "未单独设置（下级按自身默认采购规则）"
        if v3:
            mode, value, _cap = agent_commerce_service._policy_terms(outbound_policy, rule_source) if outbound_policy else ("fixed_markup", 0, 0)
            markup_minor = max(0, value - int(product.standard_price)) if mode == "fixed" else value
            semantics_version = 2
            rule_mode = "percent" if mode == "percent" else "fixed"
            outbound_percent = f"{value / 100:.2f}" if mode == "percent" else ""
            effective_rule_value = minimum_outbound_price + ((minimum_outbound_price * value + 5000) // 10000 if mode == "percent" else markup_minor)
            outbound_rule = (f"买家平台会员净价 + {value / 100:g}%" if mode == "percent"
                             else f"买家平台会员净价 + {markup_minor / 100:,.2f} 积分")
            if markup_disabled:
                outbound_rule = "平台已暂停渠道加价交易"
        pricing.append({
            "product_id": product.id,
            "product_name": product.name,
            "agent_price_minor": unit_price,
            "standard_price_minor": int(product.standard_price),
            "pickup_price_minor": price["pickup_price"],
            "minimum_outbound_price_minor": minimum_outbound_price,
            "product_updated_at": _display_time(product.updated_at),
            "outbound_rule": outbound_rule,
            "has_product_override": rule_is_override,
            "outbound_price_yuan": f"{effective_rule_value / 100:.2f}" if rule_is_override else "",
            "outbound_markup_yuan": (
                f"{max(0, effective_rule_value - minimum_outbound_price) / 100:.2f}"
                if rule_is_override and semantics_version >= 2
                else (f"{effective_rule_value / 100:.2f}" if rule_is_override else "")
            ),
            "outbound_input_value_yuan": (
                f"{max(0, effective_rule_value - minimum_outbound_price) / 100:.2f}"
                if rule_is_override and semantics_version >= 2
                else (f"{effective_rule_value / 100:.2f}" if rule_is_override else "0.00")
            ),
            "outbound_input_min_yuan": "0.00" if v3 else f"{minimum_outbound_price / 100:.2f}",
            "pricing_semantics_version": semantics_version,
            "outbound_mode": rule_mode if rule_is_override else "fixed",
            "outbound_percent": outbound_percent or "",
        })
    direct_count = int((await db.execute(select(func.count(Account.id)).where(
        Account.billing_parent_id == agent_id,
        Account.role == "agent",
        Account.status == "active",
    ))).scalar_one())
    return await _render(
        request,
        "agent/pricing.html",
        principal,
        db,
        agent_active_page="pricing",
        pricing=pricing,
        markup_disabled=markup_disabled,
        direct_count=direct_count,
        pagination=_pagination(page, size, total),
    )


@router.get("/invites", response_class=HTMLResponse)
async def invites_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    creation_policy = await agent_registration_service.invite_creation_policy(db, agent_id)
    page, size = _page(page)
    total = int((await db.execute(
        select(func.count(AgentInviteCode.id)).where(AgentInviteCode.agent_id == agent_id)
    )).scalar_one())
    rows = list((await db.execute(
        select(AgentInviteCode)
        .where(AgentInviteCode.agent_id == agent_id)
        .order_by(AgentInviteCode.created_at.desc(), AgentInviteCode.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )).scalars().all())
    invite_codes = []
    for invite in rows:
        status, status_label = _invite_status(invite)
        prefix = str(invite.code_prefix or "")
        plaintext = _invite_plaintext(invite)
        invite_codes.append({
            "id": invite.id,
            "code": plaintext,
            "code_prefix": prefix or None,
            "code_masked": prefix or None,
            "status": status,
            "status_label": status_label,
            "consumed_uses": int(invite.consumed_uses or 0),
            "reserved_uses": int(invite.reserved_uses or 0),
            "max_uses": int(invite.max_uses or 0),
            "expires_at": _display_time(invite.expires_at) if invite.expires_at is not None else "长期有效",
            "created_at": _display_time(invite.created_at),
            "can_disable": str(invite.status or "active").lower() == "active",
            "can_replace": plaintext is None and creation_policy["can_create"],
        })
    direct_count = int((await db.execute(
        select(func.count(Account.id)).where(
            Account.billing_parent_id == agent_id,
            Account.role == "agent",
            Account.status == "active",
        )
    )).scalar_one())
    commission_total = await _commission_total(db, agent_id)
    agent = await db.get(Account, agent_id)
    referral_reward_bps = await agent_commerce_service._customer_referral_reward_bps(db)
    response = await _render(
        request,
        "agent/invites.html",
        principal,
        db,
        agent_active_page="invites",
        invite_summary={
            "direct_count": direct_count,
            "commission_total_minor": commission_total,
            "distribution_enabled": bool(getattr(agent, "distribution_enabled", False)),
            "referral_reward_bps": referral_reward_bps,
            "referral_reward_percent": f"{referral_reward_bps / 100:g}",
        },
        invite_codes=invite_codes,
        can_create=creation_policy["can_create"],
        create_invite_reason=creation_policy["reason"],
        pagination=_pagination(page, size, total),
    )
    response.headers.update({
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
    })
    return response


@router.get("/network", response_class=HTMLResponse)
async def network_page(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    agent = await _require_distribution_authorized(db, agent_id)
    params = request.query_params
    page, size = _page(int(params.get("page", "1")) if params.get("page", "1").isdigit() else 1,
                      int(params.get("per_page", "20")) if params.get("per_page", "20").isdigit() else 20)
    query = str(params.get("q") or "").strip()[:100]
    status = str(params.get("status") or "")
    if status not in {"", "active", "disabled"}:
        raise HTTPException(422, "客户状态无效")
    base = [Account.billing_parent_id == agent_id, Account.role == "agent",
            Account.status.in_(("active", "disabled"))]
    filters = list(base)
    if status:
        filters.append(Account.status == status)
    if query:
        filters.append(or_(*(column.contains(query, autoescape=True) for column in
                           (Account.agent_no, Account.username, Account.display_name, Account.email))))
    total = int(await db.scalar(select(func.count(Account.id)).where(*filters)) or 0)
    direct_count = int(await db.scalar(select(func.count(Account.id)).where(*base)) or 0)
    direct = list((await db.execute(
        select(Account).where(*filters).order_by(Account.id).offset((page - 1) * size).limit(size)
    )).scalars().all())
    descendants = await _descendant_ids(db, agent_id)
    level_rows = list((await db.execute(
        select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank)
    )).scalars().all())
    referrals = list((await db.execute(
        select(AgentReferral).where(AgentReferral.agent_id.in_([child.id for child in direct]))
    )).scalars().all()) if direct else []
    referral_by_agent = {int(row.agent_id): row for row in referrals}
    child_ids = [int(child.id) for child in direct]
    wallets = {row.agent_id: row for row in (await db.scalars(
        select(AgentWallet).where(AgentWallet.agent_id.in_(child_ids)))).all()} if child_ids else {}
    commissions = dict((await db.execute(
        select(AgentCommissionLedger.from_agent_id, func.sum(AgentCommissionLedger.amount))
        .where(AgentCommissionLedger.to_agent_id == agent_id,
               AgentCommissionLedger.from_agent_id.in_(child_ids))
        .group_by(AgentCommissionLedger.from_agent_id))).all()) if child_ids else {}
    child_direct_counts = {
        int(parent_id): int(child_count or 0)
        for parent_id, child_count in (await db.execute(
            select(Account.billing_parent_id, func.count(Account.id))
            .where(Account.billing_parent_id.in_(child_ids), Account.role == "agent", Account.status == "active")
            .group_by(Account.billing_parent_id)
        )).all()
        if parent_id is not None
    } if child_ids else {}
    network = []
    for child in direct:
        child_direct_count = child_direct_counts.get(int(child.id), 0)
        child_effective_distribution = bool(getattr(child, "distribution_enabled", False))
        if child_effective_distribution:
            child_customer_type = "distributor"
            child_customer_type_label = "已授权分销"
        else:
            child_customer_type = "direct"
            child_customer_type_label = "直属客户"
        wallet = wallets.get(child.id)
        network.append({
            "id": child.id,
            "display_name": child.display_name or child.username,
            "agent_no": child.agent_no,
            "email": child.email,
            "balance_minor": int(wallet.balance or 0) if wallet else 0,
            "consumption_minor": int(child.total_consumption_amount or 0),
            "agent_type": "sub_agent",
            "agent_type_label": "直属客户",
            "customer_type": child_customer_type,
            "customer_type_label": child_customer_type_label,
            "distribution_enabled": child_effective_distribution,
            "distribution_status_label": "已授权" if child_effective_distribution else "未授权",
            "direct_customer_count": child_direct_count,
            "invite_binding_status": "已绑定邀请码" if referral_by_agent.get(int(child.id), None) and referral_by_agent[int(child.id)].invite_code_id else "关系已建立",
            "status": child.status,
            "status_label": _status_label(child.status),
            "commission_minor": int(commissions.get(child.id) or 0),
            "relation_type": "direct",
            # Only current direct customers are in this projection. Credentials,
            # card contents and internal pricing never cross the ownership boundary.
        })
    month_start = get_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_new_count = 0
    if descendants:
        month_new_count = int((await db.execute(
            select(func.count(Account.id)).where(Account.id.in_(descendants), Account.created_at >= month_start)
        )).scalar_one())
    membership = await commerce_v3.rank(db, agent)
    current_rank = membership["rank"]
    next_level = next((level for level in level_rows if int(level.rank) > current_rank), None)
    level_progress = None
    if agent.manual_level is not None:
        level_progress = {"manual": True}
    elif next_level is not None:
        level_progress = {
            "next_level_name": _membership_level_name(next_level),
            "consumption_remaining_minor": max(0, int(next_level.consumption_threshold or 0) - membership["qualified_amount"]),
        }
    return await _render(
        request,
        "agent/network.html",
        principal,
        db,
        agent_active_page="network",
        network=network,
        pagination=_pagination(page, size, total),
        filters={"q": query, "status": status},
        network_summary={
            "total_count": len(descendants),
            "direct_count": direct_count,
            "commission_minor": await _commission_total(db, agent_id),
            "month_new_count": month_new_count,
            "level_progress": level_progress,
        },
    )


def _order_date_bounds(start_date: str | None, end_date: str | None) -> tuple[datetime | None, datetime | None]:
    try:
        start = date.fromisoformat(start_date) if start_date else None
        end = date.fromisoformat(end_date) if end_date else None
        if (start and start.isoformat() != start_date) or (end and end.isoformat() != end_date):
            raise ValueError
        if start and end and end < start:
            raise ValueError
        return (
            datetime.combine(start, time.min) if start else None,
            datetime.combine(end + timedelta(days=1), time.min) if end else None,
        )
    except (ValueError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail="日期须为 YYYY-MM-DD，且结束日期不能早于开始日期") from exc


async def _order_statistics(db: AsyncSession, clauses: list[Any], agent_id: int) -> dict[str, Any]:
    settled = AgentOrder.status.in_(("paid", "refunded", "partially_refunded"))
    today_start = get_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = and_(AgentOrder.created_at >= today_start, AgentOrder.created_at < today_start + timedelta(days=1))
    net = case((AgentOrder.total_amount > AgentOrder.refunded_amount, AgentOrder.total_amount - AgentOrder.refunded_amount), else_=0)
    # Aggregate orders directly: joining line items multiplies both amounts and counts.
    totals = (await db.execute(select(
        func.count(AgentOrder.id).label("order_count"),
        func.coalesce(func.sum(case((settled, 1), else_=0)), 0).label("paid_order_count"),
        func.coalesce(func.sum(case((and_(settled, AgentOrder.refunded_amount > 0), 1), else_=0)), 0).label("refunded_order_count"),
        func.coalesce(func.sum(case((settled, AgentOrder.total_amount), else_=0)), 0).label("sales_minor"),
        func.coalesce(func.sum(case((settled, AgentOrder.refunded_amount), else_=0)), 0).label("refund_minor"),
        func.coalesce(func.sum(case((settled, net), else_=0)), 0).label("net_minor"),
        func.coalesce(func.sum(case((and_(settled, today), 1), else_=0)), 0).label("today_order_count"),
        func.coalesce(func.sum(case((and_(settled, today), net), else_=0)), 0).label("today_net_minor"),
    ).where(*clauses))).mappings().one()
    matching_orders = select(AgentOrder.id).where(*clauses, settled)
    original_commission = aliased(AgentCommissionLedger)
    distribution_reversal = select(original_commission.id).where(
        original_commission.order_id == AgentCommissionLedger.order_id,
        original_commission.to_agent_id == AgentCommissionLedger.to_agent_id,
        original_commission.commission_type == "commission",
        func.substr(AgentCommissionLedger.idempotency_key, 1, func.length(original_commission.idempotency_key) + 1)
        == original_commission.idempotency_key + ":",
    ).exists()
    # Referral refunds share the reversal type; correlate reversals to distributor allocations.
    commission_net = int((await db.scalar(select(func.coalesce(func.sum(AgentCommissionLedger.amount), 0)).where(
        AgentCommissionLedger.order_id.in_(matching_orders),
        AgentCommissionLedger.to_agent_id == agent_id,
        or_(AgentCommissionLedger.commission_type == "commission", and_(
            AgentCommissionLedger.commission_type == "commission_reversal", distribution_reversal,
        )),
    ))) or 0)
    return {**{key: int(value) for key, value in totals.items()}, "commission_net_minor": commission_net,
            "timezone": settings.timezone, "date_basis": "created_at"}


@router.get("/orders", response_class=HTMLResponse)
async def orders_page(request: Request, page: int = Query(1, ge=1), status_filter: str | None = Query(default=None, alias="status"), q: str | None = None, scope: str = "own", start_date: str | None = None, end_date: str | None = None, sort: str = "time", order: str = "desc", principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    if scope not in {"own", "customers", "all"}:
        raise HTTPException(status_code=422, detail="订单范围无效")
    account = await db.get(Account, agent_id)
    can_view_customer_orders = bool(account and account.status == "active" and account.role == "agent" and account.distribution_enabled)
    if scope != "own":
        await _require_distribution_authorized(db, agent_id)
        customer_ids = await _current_order_customer_ids(db, agent_id)
        owner_ids = customer_ids + ([agent_id] if scope == "all" else [])
    else:
        owner_ids = [agent_id]
    page, size = _page(page)
    start_at, end_at = _order_date_bounds(start_date, end_date)
    clauses = [AgentOrder.agent_id.in_(owner_ids)]
    if start_at:
        clauses.append(AgentOrder.created_at >= start_at)
    if end_at:
        clauses.append(AgentOrder.created_at < end_at)
    if status_filter == "partially_refunded":
        clauses.append(or_(AgentOrder.status == "partially_refunded", and_(
            AgentOrder.status == "paid", AgentOrder.refunded_amount > 0,
        )))
    elif status_filter:
        clauses.append(AgentOrder.status == status_filter[:32])
    if q and q.strip():
        needle = q.strip()[:200]
        matching_products = select(AgentOrderItem.order_id).join(
            CardProduct, CardProduct.id == AgentOrderItem.product_id
        ).where(CardProduct.name.icontains(needle, autoescape=True))
        matching_customers = select(Account.id).where(or_(
            Account.display_name.icontains(needle, autoescape=True),
            Account.username.icontains(needle, autoescape=True),
            Account.agent_no.icontains(needle, autoescape=True),
        ))
        clauses.append(or_(
            func.printf("AG-%08d", AgentOrder.id).icontains(needle, autoescape=True),
            AgentOrder.id.in_(matching_products),
            AgentOrder.agent_id.in_(matching_customers),
            # EXISTS keeps pagination and totals correct when several cards match.
            AgentOrder.items.any(AgentOrderItem.allocations.any(
                AgentCodeAllocation.redemption_code.has(
                    RedemptionCode.code.icontains(needle, autoescape=True)
                )
            )),
        ))
    total = int((await db.execute(select(func.count(AgentOrder.id)).where(*clauses))).scalar_one())
    sort_columns = {
        "time": AgentOrder.created_at,
        "created_at": AgentOrder.created_at,
        "id": AgentOrder.id,
        "total_amount": AgentOrder.total_amount,
    }
    sort_column = sort_columns.get(str(sort or "").strip().lower(), AgentOrder.created_at)
    descending = str(order or "desc").strip().lower() != "asc"
    ordering = [sort_column.desc() if descending else sort_column.asc()]
    ordering.append(AgentOrder.id.desc() if descending else AgentOrder.id.asc())
    rows = list((await db.execute(
        select(AgentOrder).options(
            selectinload(AgentOrder.agent),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations).selectinload(AgentCodeAllocation.redemption_code),
        ).where(*clauses).order_by(*ordering).offset((page - 1) * size).limit(size)
    )).scalars().all())
    commission_totals = await commission_totals_by_order(
        db, [row.id for row in rows], beneficiary_id=agent_id
    )
    projections = [
        await _order_projection(
            db,
            row,
            viewer_id=agent_id,
            commission_projection=commission_totals.get(
                row.id, empty_commission_projection()
            ),
        )
        for row in rows
    ]
    filters = {"q": q or "", "status": status_filter or "", "scope": scope, "start_date": start_date or "", "end_date": end_date or "",
               "sort": sort or "time", "order": order or "desc"}
    return await _render(request, "agent/orders/list.html", principal, db, agent_active_page="orders", orders=projections,
        filters=filters, order_stats=await _order_statistics(db, clauses, agent_id), can_view_customer_orders=can_view_customer_orders,
        order_page_query=urlencode({key: value for key, value in filters.items() if value}), pagination=_pagination(page, size, total))


async def _owned_order(db: AsyncSession, agent_id: int, order_id: int) -> AgentOrder:
    order = (await db.execute(
        select(AgentOrder).options(
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations).selectinload(AgentCodeAllocation.redemption_code),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations).selectinload(AgentCodeAllocation.seat_reservation),
        ).where(AgentOrder.id == order_id, AgentOrder.agent_id == agent_id)
    )).scalar_one_or_none()
    if order is None:
        # Do not disclose whether an order exists for a different agent.
        raise HTTPException(status_code=404, detail="订单不存在")
    return order


@router.get("/orders/{order_id}", response_class=HTMLResponse)
async def order_detail_page(order_id: int, request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    owner_id = await db.scalar(select(AgentOrder.agent_id).where(AgentOrder.id == order_id))
    if owner_id != agent_id:
        account = await db.get(Account, agent_id)
        if not account or account.status != "active" or account.role != "agent" or not account.distribution_enabled:
            raise HTTPException(status_code=404, detail="订单不存在")
        if owner_id not in await _current_order_customer_ids(db, agent_id):
            raise HTTPException(status_code=404, detail="订单不存在")
    order = await _owned_order(db, owner_id, order_id)
    projection = await _order_projection(db, order, include_codes=owner_id == agent_id, viewer_id=agent_id)
    return await _render(request, "agent/orders/detail.html", principal, db, agent_active_page="order_detail", order=projection)


@router.post("/orders/{order_id}/allocations/{allocation_id}/refund")
async def self_refund_order_card(order_id: int, allocation_id: int,
                                principal: dict[str, Any] = Depends(require_agent),
                                db: AsyncSession = Depends(get_db)):
    result = await agent_commerce_service.agent_refund_allocation(
        db, agent_id=_principal_id(principal), order_id=order_id, allocation_id=allocation_id)
    if not result.get("success"):
        code = result.get("error_code") or result.get("code")
        raise HTTPException(404 if code in {"ORDER_NOT_FOUND", "ALLOCATION_NOT_FOUND"} else
                            403 if code == "SELF_REFUND_FORBIDDEN" else 409,
                            detail=result.get("message") or result.get("error") or "当前卡密不可自助退款")
    enrich_audit_context(target_type="agent_code_allocation", target_id=allocation_id,
                         message="代理自助退款未使用卡密",
                         details={"order_id": order_id, "refunded_amount": result["refunded_amount"],
                                  "idempotent": result.get("idempotent", False)})
    return JSONResponse({"success": True, "message": "已退回原采购积分" if not result.get("idempotent") else "此卡已退款，本次未重复入账",
                         "refunded_amount": result["refunded_amount"], "idempotent": result.get("idempotent", False)},
                        headers={"Cache-Control": "no-store"})


@router.get("/ledger", response_class=HTMLResponse)
async def ledger_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    capabilities = await _portal_capabilities(db, agent_id)
    page, size = _page(page)
    base = WalletLedger.agent_id == agent_id
    total = int((await db.execute(select(func.count(WalletLedger.id)).where(base))).scalar_one())
    rows = list((await db.execute(select(WalletLedger).where(base).order_by(WalletLedger.created_at.desc()).offset((page - 1) * size).limit(size))).scalars().all())
    credit = int((await db.execute(select(func.coalesce(func.sum(WalletLedger.amount), 0)).where(base, WalletLedger.amount > 0))).scalar_one())
    debit = abs(int((await db.execute(select(func.coalesce(func.sum(WalletLedger.amount), 0)).where(base, WalletLedger.amount < 0))).scalar_one()))
    ledger = [{"id": row.id, "created_at": _display_time(row.created_at), "type_label": ledger_type_label(row.ledger_type), "description": row.description or "余额变动", "reference_no": reference_display(row.reference_type, row.reference_id), "amount_minor": row.amount, "balance_minor": row.balance_after,
               "cdk_manageable": row.reference_type == "agent_cdk" and row.ledger_type in ("cdk_issue", "cdk_refund", "cdk_expire"),
               "cdk_id": row.reference_id if row.reference_type == "agent_cdk" else None} for row in rows]
    purchase_channel = await _visible_purchase_channel(db, await db.get(Account, agent_id))
    purchase_url = purchase_channel["purchase_url"]
    return await _render(request, "agent/ledger.html", principal, db, agent_active_page="ledger", ledger=ledger, purchase_url=purchase_url, purchase_channel=purchase_channel, ledger_summary={"credit_minor": credit, "debit_minor": debit, "reconciled_at": _display_time(rows[0].created_at) if rows else "待同步"}, pagination=_pagination(page, size, total), **capabilities)


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent = await db.get(Account, _principal_id(principal))
    return await _render(request, "agent/profile.html", principal, db, agent_active_page="profile", profile={
        "agent_no": agent.agent_no,
        "display_name": agent.display_name or agent.username,
        "email": agent.email,
    })


async def _channel_settings_for_edit(db, agent_id, own_channel):
    values = {
        "purchase_url": _safe_purchase_url(own_channel.purchase_url) if own_channel else "",
        "contact_type": own_channel.contact_type if own_channel else "",
        "contact_value": own_channel.contact_value if own_channel else "",
        "support_note": own_channel.support_note if own_channel else "",
        "enabled": bool(own_channel.enabled) if own_channel else True,
        "prefilled_from_application": False,
        "contact_validity_confirmed": bool(own_channel and own_channel.contact_confirmed_at
            and own_channel.contact_policy_version == CONTACT_POLICY_VERSION),
        "contact_policy_notice": CONTACT_POLICY_NOTICE,
    }
    if not str(values["contact_value"] or "").strip():
        suggestion = await own_application_contact(db, agent_id)
        if suggestion:
            values.update(suggestion, prefilled_from_application=True)
    return values


async def _channel_for_agent(db: AsyncSession, agent: Account) -> dict[str, Any]:
    """只读取当前会员自己的渠道资料，不向会员展示上级联系方式。"""
    profile = await db.scalar(select(AgentChannelProfile).where(
        AgentChannelProfile.agent_id == agent.id,
        AgentChannelProfile.enabled.is_(True),
    ))
    return _channel_projection(agent, profile)


def _channel_projection(agent: Account, profile: AgentChannelProfile | None) -> dict[str, Any]:
    redeem_path = f"/channel/{agent.agent_no}" if agent.agent_no and agent.distribution_enabled and agent.cdk_enabled else ""
    if profile is None:
        return {"purchase_url": "", "contact_type": "", "contact_value": "", "support_note": "请先在个人资料中设置联系方式", "source_agent_id": agent.id, "redeem_path": redeem_path, "redeem_enabled": False}
    return {"purchase_url": _safe_purchase_url(profile.purchase_url), "contact_type": profile.contact_type or "", "contact_value": profile.contact_value or "", "support_note": profile.support_note or "", "source_agent_id": agent.id, "redeem_path": redeem_path, "redeem_enabled": bool(redeem_path and profile.enabled)}


async def _visible_purchase_channel(db: AsyncSession, agent: Account) -> dict[str, Any]:
    from app.services.cdk_scope import recharge_distributor
    return await _purchase_channel_for_distributor(db, await recharge_distributor(db, agent))


async def _purchase_channel_for_distributor(db, parent):
    """All recharge purchases are collected by the platform administrator."""
    try:
        from app.services.settings import settings_service
        platform_url = (await settings_service.get_card_purchase_urls(db)).get("agent", "")
    except Exception:
        platform_url = ""
    return {
        "source_kind": "platform",
        "source_agent_id": None,
        "source_agent_no": None,
        "source_display_name": "平台",
        "purchase_url": _safe_purchase_url(platform_url),
        "contact_type": "",
        "contact_value": "",
        "support_note": "平台充值入口",
    }


async def _visible_purchase_url(db: AsyncSession, agent: Account) -> str:
    """Return the channel appropriate for this agent's consuming role."""
    return (await _visible_purchase_channel(db, agent)).get("purchase_url", "")


@router.get("/profile/channel")
async def get_channel_profile(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent = await db.get(Account, _principal_id(principal))
    if agent is None:
        raise HTTPException(status_code=404, detail="会员不存在")
    # Compatibility response for old clients.  No member contact data is
    # returned and no member-owned payment channel is exposed.
    platform = await _purchase_channel_for_distributor(db, None)
    return {
        "success": True,
        "channel": platform,
        "own": {
            "purchase_url": "", "contact_type": "", "contact_value": "",
            "support_note": "", "enabled": False,
            "prefilled_from_application": False,
        },
        "contact_required": False,
        "contact_ready": True,
        "contact_profile_required": False,
    }


@router.patch("/profile/channel")
@router.post("/profile/channel")
async def update_channel_profile(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    raise HTTPException(
        status_code=403,
        detail="平台统一收款，会员无需维护客户联系方式或专属收款渠道",
    )


class AgentSupportRequest(BaseModel):
    order_id: int = Field(ge=1)
    code: str = Field(default="", max_length=128)
    reason: str = Field(default="", max_length=4000)
    images: list[ImageInput] = Field(default_factory=list, max_length=3)
    client_key: str | None = Field(default=None, min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")


@router.get("/support", response_class=HTMLResponse)
async def agent_support_page(request: Request, page: int = Query(1, ge=1), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    condition = (WarrantyTicket.requester_type == "agent") & (WarrantyTicket.requester_id == str(agent_id))
    total = int(await db.scalar(select(func.count()).select_from(WarrantyTicket).where(condition)) or 0)
    page, size = _page(page)
    page = min(page, max(1, (total + size - 1) // size))
    tickets = list((await db.execute(select(WarrantyTicket).where(condition).order_by(WarrantyTicket.created_at.desc(), WarrantyTicket.id.desc()).offset((page - 1) * size).limit(size))).scalars())
    from app.routes.admin_transactions import SUPPORT_STATES
    return await _render(request, "agent/support.html", principal, db, agent_active_page="support", tickets=tickets, support_states=SUPPORT_STATES, pagination=_pagination(page, size, total))


@router.post("/support")
async def create_agent_support(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    from app.services import support_images
    payload = (await support_images.read_payload(request, AgentSupportRequest) if _is_json(request)
               else await _body(request, AgentSupportRequest))
    agent_id = _principal_id(principal)
    if not payload.reason.strip() and not payload.images:
        raise HTTPException(status_code=422, detail="请填写问题描述或选择图片")
    client_key = str(payload.client_key or request.headers.get("Idempotency-Key") or "").strip() or None
    if client_key is not None and (
        len(client_key) < 8 or len(client_key) > 80
        or not client_key.isascii() or not all(char.isalnum() or char in "_-" for char in client_key)
    ):
        raise HTTPException(status_code=422, detail="系统操作编号无效，请刷新重试")
    if not await db.scalar(select(AgentOrder.id).where(AgentOrder.id == payload.order_id, AgentOrder.agent_id == agent_id)):
        raise HTTPException(status_code=404, detail="订单不存在")
    images = await support_images.prepare_images(payload.images)
    # Reserve a separate namespace from reply keys without widening the column.
    initial_key = "intake:" + hashlib.sha256(client_key.encode()).hexdigest() if client_key else None
    # The first message owns the client key.  BEGIN IMMEDIATE makes the
    # lookup/create pair atomic on SQLite, where the offline and TEST shards
    # run concurrently during retry drills.
    await db.rollback()
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))
    try:
        await db.scalar(select(Account.id).where(Account.id == agent_id).with_for_update())
        locked = await db.execute(update(AgentOrder).where(
            AgentOrder.id == payload.order_id, AgentOrder.agent_id == agent_id,
        ).values(updated_at=AgentOrder.updated_at))
        if locked.rowcount != 1:
            raise HTTPException(status_code=404, detail="订单不存在")
        code_id, asset_id = None, None
        if payload.code.strip():
            code_id = await db.scalar(
                select(RedemptionCode.id).join(AgentCodeAllocation, AgentCodeAllocation.redemption_code_id == RedemptionCode.id)
                .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
                .where(AgentCodeAllocation.agent_id == agent_id, AgentOrderItem.order_id == payload.order_id, RedemptionCode.code == payload.code.strip())
            )
            if code_id is None:
                raise HTTPException(status_code=404, detail="此订单中不存在该卡密")
            asset_id = await db.scalar(select(CredentialDeliveryRecord.asset_id).where(CredentialDeliveryRecord.redemption_code_id == code_id))
        from app.models import WarrantyTicketMessage
        if client_key:
            existing = await db.scalar(select(WarrantyTicket).join(
                WarrantyTicketMessage, WarrantyTicketMessage.ticket_id == WarrantyTicket.id,
            ).where(
                WarrantyTicket.requester_type == "agent",
                WarrantyTicket.requester_id == str(agent_id),
                WarrantyTicketMessage.sender_type == "agent",
                WarrantyTicketMessage.sender_id == str(agent_id),
                WarrantyTicketMessage.client_key == initial_key,
            ))
            if existing is not None:
                initial = await db.scalar(select(WarrantyTicketMessage).where(
                    WarrantyTicketMessage.ticket_id == existing.id,
                    WarrantyTicketMessage.client_key == initial_key,
                ))
                same_payload = bool(
                    existing.order_id == payload.order_id
                    and existing.redemption_code_id == code_id
                    and initial is not None
                    and initial.body == payload.reason.strip()
                    and await support_images.image_hashes(db, initial.id) == [image["sha256"] for image in images]
                )
                if not same_payload:
                    raise HTTPException(status_code=409, detail="该提交编号已用于其他工单内容，请刷新后重试")
                ticket_id = existing.id
                await db.rollback()
                return {
                    "success": True, "message": "工单已提交", "ticket_id": ticket_id,
                    "existing": True, "idempotent": True, "reload": True,
                }
        existing = await db.scalar(select(WarrantyTicket).where(
            WarrantyTicket.requester_type == "agent", WarrantyTicket.requester_id == str(agent_id),
            WarrantyTicket.order_id == payload.order_id, WarrantyTicket.redemption_code_id == code_id,
            WarrantyTicket.status.in_(("pending", "reviewing", "waiting_user")),
        ))
        if existing:
            ticket_id = existing.id
            await db.rollback()
            return {"success": True, "message": "该订单已有待处理工单，请在原工单补充资料", "ticket_id": ticket_id, "existing": True, "reload": True}
        ticket = WarrantyTicket(
            order_id=payload.order_id, redemption_code_id=code_id, asset_id=asset_id,
            requester_type="agent", requester_id=str(agent_id), reason=payload.reason.strip(), status="pending",
        )
        db.add(ticket)
        await db.flush()
        message = WarrantyTicketMessage(
            ticket_id=ticket.id, sender_type="agent", sender_id=str(agent_id),
            body=ticket.reason, kind="message", status_after="pending", client_key=initial_key,
        )
        db.add(message)
        await support_images.attach_images(db, message, images)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    enrich_audit_context(target_type="warranty_ticket", target_id=ticket.id, message="会员提交售后工单")
    return {"success": True, "message": "售后工单已提交", "ticket_id": ticket.id, "reload": True}


class AgentSupportReply(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


@router.post("/support/{ticket_id}/reply")
async def reply_agent_support(ticket_id: int, request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    payload = await _body(request, AgentSupportReply)
    result = await support_tickets.append_reply(db, ticket_id, sender_id=_principal_id(principal),
        agent_id=_principal_id(principal), body=payload.reason)
    enrich_audit_context(target_type="warranty_ticket", target_id=ticket_id, message="会员补充售后资料")
    return result


@router.post("/recharge/cards")
async def recharge_card(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    _enforce_cdk_redemption_rate(request, {"kind": "agent", "canonical_id": str(_principal_id(principal))})
    payload = await _body(request, RechargeRequest)
    agent_id = _principal_id(principal)
    # Authentication reads open an implicit SQLAlchemy transaction. Commerce
    # services own their transaction boundary, so close that read transaction.
    await db.rollback()
    result = _result_or_error(await agent_commerce_service.redeem_recharge_card(db, agent_id=agent_id, plaintext_code=payload.card_code, hmac_secret=getattr(settings, "effective_encryption_key", "")))
    debt_repaid = int(result.get("debt_repaid", 0) or 0)
    message = (f"充值成功，已优先偿还佣金欠款 {debt_repaid / 100:.2f} 积分，可用余额 {int(result.get('balance', 0)) / 100:.2f} 积分"
               if debt_repaid else "充值成功")
    audit_business_event("agent.recharge", "wallet", target_type="agent_wallet", target_id=agent_id, message="会员充值成功", details={"amount_minor": _money(result.get("amount")), "card_id": result.get("card_id"), "debt_repaid_minor": debt_repaid})
    return {"success": True, "message": message, "balance_minor": result.get("balance", 0), "amount_minor": result.get("amount", 0), "debt_repaid_minor": debt_repaid, "reload": True}


@router.post("/orders")
async def create_order(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    payload = await _body(request, PurchaseRequest)
    key = request.headers.get("Idempotency-Key", "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="系统操作编号缺失，请刷新页面后重试")
    if len(key) < 8 or len(key) > 200:
        raise HTTPException(status_code=422, detail="系统操作编号无效，请刷新页面后重试")
    agent_id = _principal_id(principal)
    await db.rollback()
    result = _result_or_error(await agent_commerce_service.purchase_and_generate_codes(db, agent_id=agent_id, product_id=payload.product_id, quantity=payload.quantity, idempotency_key=key, cooldown_seconds=_PURCHASE_COOLDOWN_SECONDS, quote_id=payload.quote_id))
    order = result.get("order")
    audit_business_event("agent.purchase", "commerce", target_type="agent_order", target_id=getattr(order, "id", None), message="会员采购成功", details={"product_id": payload.product_id, "quantity": payload.quantity, "amount_minor": _money(getattr(order, "total_amount", 0))})
    owned_order = await _owned_order(db, agent_id, order.id)
    projection = await _order_projection(db, owned_order, include_codes=True)
    projection["payment_status"] = "paid" if owned_order.status in {"paid", "partially_refunded"} else owned_order.status
    wallet = (await db.execute(select(AgentWallet).where(AgentWallet.agent_id == agent_id))).scalar_one_or_none()
    remaining = await agent_commerce_service.purchase_cooldown_remaining(db, agent_id, _PURCHASE_COOLDOWN_SECONDS)
    return JSONResponse({"success": True, "message": "下单成功" if not result.get("idempotent") else "已返回原订单", "order_id": order.id, "idempotent": bool(result.get("idempotent")), "reload": True, "order": projection, "balance_minor": int(wallet.balance if wallet else 0), "cooldown_seconds": remaining}, headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})


@router.post("/orders/{order_id}/cancel")
async def cancel_order(order_id: int, request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    # Cancellation is a reservation-only capability.  Keep the endpoint
    # invisible for instant orders so legacy heimao clients continue to see
    # the same 404 contract instead of a validation error.
    existing_order = (await db.execute(
        select(AgentOrder.id).where(
            AgentOrder.id == int(order_id),
            AgentOrder.agent_id == _principal_id(principal),
            AgentOrder.order_type == "reservation",
        )
    )).scalar_one_or_none()
    if existing_order is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    payload = await _body(request, CancelOrderRequest)
    await db.rollback()
    result = _result_or_error(await agent_commerce_service.cancel_preorder(
        db,
        agent_id=_principal_id(principal),
        order_id=order_id,
        reason=payload.reason,
    ))
    order = result.get("order")
    audit_business_event(
        "agent.order.cancel",
        "commerce",
        target_type="agent_order",
        target_id=order_id,
        message="会员取消预约并退款",
        details={"amount_minor": _money(getattr(order, "refunded_amount", 0))},
    )
    return JSONResponse(
        {"success": True, "message": "预约已取消，余额已全额退回", "order_id": order_id, "reload": True},
        headers={"Cache-Control": "no-store, private"},
    )


@router.post("/profile")
async def update_profile(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    payload = await _body(request, ProfileRequest)
    agent = await db.get(Account, _principal_id(principal))
    if payload.display_name is not None:
        agent.display_name = payload.display_name.strip()[:255]
    await db.commit()
    return {"success": True, "message": "资料已保存", "reload": True}


@router.post("/profile/password")
async def change_profile_password(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    payload = await _body(request, PasswordRequest)
    agent = await db.get(Account, _principal_id(principal))
    try:
        await account_service.change_password(db, account=agent, old_password=payload.old_password, new_password=payload.new_password)
    except AuthenticationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_business_event("agent.password.change", "authentication", target_type="agent_account", target_id=agent.id, message="会员密码已修改")
    return {"success": True, "message": "密码修改成功，请重新登录", "redirect": "/agent/login"}


@router.post("/invites")
async def create_invite(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    await _body(request, InviteRequest)
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    try:
        invite, plaintext = await _stage_reusable_invite(db, agent_id)
        await db.commit()
        await db.refresh(invite)
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=409, detail="邀请码创建冲突")
    audit_business_event(
        "agent.invite", "network", target_type="agent_invite", target_id=invite.id,
        message="会员邀请码已创建", details={"policy": "reusable_until_disabled"},
    )
    return JSONResponse(
        content={
            "success": True,
            "message": "邀请码已创建，可在邀请列表中随时复制",
            "invite_id": invite.id,
            "invite_code": plaintext,
            "invite_url": f"{str(request.base_url).rstrip('/')}/agent/register?invite_code={quote(plaintext, safe='')}",
            "invite_code_persisted": True,
            "reload": True,
        },
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private", "Pragma": "no-cache"},
    )


@router.post("/invites/{invite_id}/disable")
async def disable_invite(invite_id: int, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    invite = (await db.execute(select(AgentInviteCode).where(AgentInviteCode.id == invite_id, AgentInviteCode.agent_id == agent_id))).scalar_one_or_none()
    if invite is None:
        raise HTTPException(status_code=404, detail="邀请码不存在")
    invite.status = "disabled"
    invite.revoked_at = invite.revoked_at or get_now()
    await db.commit()
    audit_business_event("agent.invite", "network", target_type="agent_invite", target_id=invite.id, message="会员邀请码已停用")
    return {"success": True, "message": "邀请码已停用", "reload": True}


@router.post("/invites/{invite_id}/replace")
async def replace_legacy_invite(invite_id: int, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    legacy = (await db.execute(select(AgentInviteCode).where(
        AgentInviteCode.id == invite_id,
        AgentInviteCode.agent_id == agent_id,
    ))).scalar_one_or_none()
    if legacy is None:
        raise HTTPException(status_code=404, detail="邀请码不存在")
    if _invite_plaintext(legacy) is not None:
        raise HTTPException(status_code=409, detail="该邀请码完整内容仍可用，无需替换")
    try:
        replacement, _ = await _stage_reusable_invite(db, agent_id)
        legacy.status = "disabled"
        legacy.revoked_at = legacy.revoked_at or get_now()
        await db.commit()
        await db.refresh(replacement)
    except HTTPException:
        await db.rollback()
        raise
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=409, detail="旧版邀请码替换失败")
    audit_business_event(
        "agent.invite.replace", "network", target_type="agent_invite", target_id=replacement.id,
        message="旧版邀请码已替换", details={"legacy_invite_id": legacy.id},
    )
    return {"success": True, "message": "旧版邀请码已停用，新邀请码已生成并可复制", "reload": True}


@router.post("/pricing")
async def update_pricing(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    await _require_distribution_authorized(db, _principal_id(principal))
    if (await agent_commerce_service.effective_pricing_settings(db))["markup_disabled"]:
        raise HTTPException(status_code=403, detail="平台已禁止会员加价，当前统一按平台默认采购规则")
    payload = await _body(request, PricingRequest)
    agent_id = _principal_id(principal)
    v3 = await commerce_v3.uses_rules(db)
    if v3:
        try:
            await commerce_v3.grant_path(db, agent_id, payload.product_id)
        except CommerceError as exc:
            raise HTTPException(status_code=403, detail=exc.message) from exc
    if payload.product_id is None:
        raise HTTPException(status_code=422, detail="请选择商品")
    fixed_value = _scaled_decimal(payload.fixed_price_yuan, scale=100, label="固定加价金额") if payload.fixed_price_yuan is not None else payload.fixed_price
    if payload.mode == "fixed" and fixed_value is None:
        raise HTTPException(status_code=422, detail="请填写固定加价金额")
    percent_bps = None
    if payload.mode == "percent":
        raw_percent = payload.markup_percent
        if raw_percent not in (None, ""):
            try:
                percent_bps = int((Decimal(str(raw_percent)) * Decimal(100)).to_integral_value())
            except (InvalidOperation, ValueError):
                raise HTTPException(status_code=422, detail="百分比格式无效")
        else:
            percent_bps = int(payload.value or 0)
        if percent_bps < 0:
            raise HTTPException(status_code=422, detail="百分比加价不能为负数")
        configured_cap = int((await agent_commerce_service.effective_pricing_settings(db)).get("max_markup_bps", 0) or 0)
        if configured_cap > 0 and percent_bps > configured_cap:
            raise HTTPException(status_code=422, detail="加价超过平台允许上限")
    product = await db.get(CardProduct, payload.product_id)
    if product is None or product.status != "active":
        raise HTTPException(status_code=404, detail="商品不存在")
    if v3:
        path = await commerce_v3.grant_path(db, agent_id, product.id)
        configured = await agent_commerce_service.effective_pricing_settings(db)
        cap = effective_markup_cap(configured["max_markup_bps"], product.max_markup_bps,
                                   *(grant.max_markup_bps for grant in path))
        if cap:
            if payload.mode == "percent" and percent_bps > cap:
                raise HTTPException(422, "加价超过商品或授权上限")
            discounts = list((await db.scalars(select(AgentLevel.discount_bps).where(AgentLevel.enabled.is_(True)))).all())
            lowest_base = max(1, (int(product.standard_price) * min(discounts or [10000]) + 5000) // 10000)
            if payload.mode == "fixed" and int(fixed_value or 0) * 10000 > lowest_base * cap:
                raise HTTPException(422, "固定加价超过最低会员基价对应的授权上限")
    # The server rendered heimao form historically submitted an absolute
    # downstream selling price.  Keep that contract for form posts while the
    # JSON workbench uses the newer explicit markup amount semantics.
    legacy_absolute = not v3 and not _is_json(request) and payload.mode == "fixed"
    if legacy_absolute:
        own_price = (await agent_commerce_service.get_agent_price(
            db, agent_id=agent_id, product_id=payload.product_id,
        )).get("unit_price")
        if own_price is None:
            raise HTTPException(status_code=409, detail="暂时无法计算您的采购价，请稍后重试")
        if int(fixed_value or 0) < int(own_price):
            raise HTTPException(status_code=400, detail="直属下级售价不能低于您的当前采购价")
    policy = (await db.execute(select(AgentPricePolicy).where(AgentPricePolicy.agent_id == agent_id, AgentPricePolicy.enabled.is_(True)).order_by(AgentPricePolicy.id.desc()).limit(1))).scalar_one_or_none()
    policy_created = policy is None
    if policy is None:
        policy = AgentPricePolicy(agent_id=agent_id, mode=payload.mode, value=0, percent=None, fixed=None, max_markup_bps=0, pricing_semantics_version=2, enabled=True)
        db.add(policy)
        await db.flush()
    # The policy-level mode remains the legacy/default percent marker when a
    # product-specific override is edited; the item's v2 fields carry the
    # actual fixed/percent semantics for that SKU.
    if policy_created:
        policy.mode = "percent"
    if policy_created or not v3:
        policy.value = 0
        policy.percent = None
        policy.fixed = None
        policy.max_markup_bps = 0
    # The policy row is a v2 container; a legacy form's absolute-price
    # compatibility is carried by the product item below.  Keeping the
    # container v2 prevents an empty policy (after reset) from being mistaken
    # for an invalid legacy percentage rule.
    if policy_created or not v3:
        policy.pricing_semantics_version = 2
    item = (await db.execute(select(AgentPricePolicyItem).where(AgentPricePolicyItem.policy_id == policy.id, AgentPricePolicyItem.product_id == payload.product_id))).scalar_one_or_none()
    item_value = int(fixed_value or 0)
    item_semantics_version = 1 if legacy_absolute else 2
    item_fixed_markup = None if legacy_absolute else (item_value if payload.mode == "fixed" else None)
    if item is None:
        item = AgentPricePolicyItem(
            policy_id=policy.id,
            product_id=payload.product_id,
            mode=payload.mode,
            value=item_value if payload.mode == "fixed" else percent_bps,
            percent=None,
            fixed=None,
            max_markup_bps=0,
            pricing_semantics_version=item_semantics_version,
            fixed_markup_minor=item_fixed_markup,
            percent_bps=percent_bps if payload.mode == "percent" else None,
            enabled=True,
        )
        db.add(item)
    else:
        item.mode = payload.mode
        item.value = item_value if payload.mode == "fixed" else percent_bps
        item.percent = None
        item.fixed = None
        item.max_markup_bps = 0
        item.pricing_semantics_version = item_semantics_version
        item.fixed_markup_minor = item_fixed_markup
        item.percent_bps = percent_bps if payload.mode == "percent" else None
        item.enabled = True
    await db.commit()
    audit_business_event("agent.pricing", "commerce", target_type="agent_price_policy", target_id=policy.id, message="下级商品加价策略已更新", details={"mode": payload.mode, "product_id": payload.product_id, "fixed_markup_minor": item_fixed_markup, "fixed_price_minor": item_value if legacy_absolute else None, "percent_bps": percent_bps})
    return {"success": True, "message": "直属下级加价策略已更新", "reload": True}


@router.post("/pricing/{product_id}/inherit")
async def reset_product_pricing(product_id: int, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    await _require_distribution_authorized(db, _principal_id(principal))
    if (await agent_commerce_service.effective_pricing_settings(db))["markup_disabled"]:
        raise HTTPException(status_code=403, detail="平台已禁止会员加价，原价格政策已保留")
    agent_id = _principal_id(principal)
    if await commerce_v3.uses_rules(db):
        try:
            await commerce_v3.grant_path(db, agent_id, product_id)
        except CommerceError as exc:
            raise HTTPException(status_code=403, detail=exc.message) from exc
    policy = (await db.execute(select(AgentPricePolicy).where(
        AgentPricePolicy.agent_id == agent_id,
        AgentPricePolicy.enabled.is_(True),
    ).order_by(AgentPricePolicy.id.desc()).limit(1))).scalar_one_or_none()
    if policy is not None:
        item = (await db.execute(select(AgentPricePolicyItem).where(
            AgentPricePolicyItem.policy_id == policy.id,
            AgentPricePolicyItem.product_id == product_id,
        ))).scalar_one_or_none()
        if item is not None:
            await db.delete(item)
            await db.commit()
    audit_business_event("agent.pricing.reset", "commerce", target_type="card_product", target_id=product_id, message="恢复商品下级默认定价")
    return {"success": True, "message": "该商品已恢复按下级自身默认采购规则", "reload": True}


@router.get("/orders/{order_id}/download")
async def download_order(order_id: int, request: Request, format: str = Query("txt", pattern="^(txt|csv)$"), principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    agent_id = _principal_id(principal)
    order = await _owned_order(db, agent_id, order_id)
    if str(order.status or "").lower() == "refunded":
        raise HTTPException(status_code=409, detail="订单已退款，交付文件不可下载")
    projection = await _order_projection(db, order, include_codes=True)
    codes = projection.get("codes", [])
    if format == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["order_id", "product_id", "code"])
        for item in order.items or []:
            for allocation in item.allocations or []:
                code = getattr(getattr(allocation, "redemption_code", None), "code", None)
                if code:
                    writer.writerow([order.id, item.product_id, code])
        body, media = output.getvalue(), "text/csv; charset=utf-8"
        filename = f"order-{order.id}.csv"
    else:
        body, media = "\n".join(codes) + ("\n" if codes else ""), "text/plain; charset=utf-8"
        filename = f"order-{order.id}.txt"
    audit_business_event("agent.download", "sensitive_read", target_type="agent_order", target_id=order.id, message="会员订单卡密已下载", details={"format": format, "count": len(codes)})
    return Response(content=body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store, no-cache, must-revalidate, private", "Pragma": "no-cache", "Expires": "0"})


async def application_status_with_context(request: Request, db: AsyncSession = Depends(get_db)):
    """Context provider for agent_auth's existing public status page.

    The auth router keeps ownership of the route; this endpoint is installed by
    ``app.routes`` as a replacement handler so there is no duplicate path.
    """
    application = None
    user = request.session.get("user") or {}
    principal_id = user.get("principal_id")
    if principal_id is not None:
        application = (await db.execute(
            select(AgentApplication)
            .where(AgentApplication.account_id == int(principal_id))
            .order_by(AgentApplication.id.desc())
        )).scalars().first()
    if application is None and request.session.get("agent_application_id") is not None:
        application = await db.get(AgentApplication, int(request.session["agent_application_id"]))
    context = None
    if application is not None:
        context = {
            "id": application.id,
            "email": application.email,
            "username": application.username,
            "status": application.status,
            "created_at": application.created_at,
            "reviewed_at": application.reviewed_at,
            "review_reason": getattr(application, "review_note", None),
        }
    from app.routes.agent_auth import _public_context
    page_context = await _public_context(request, db)
    page_context["application"] = context
    return templates.TemplateResponse(request, "agent/application_status.html", page_context)


# --- Agent commerce extensions: independent CDK, customer wallet and reports ---
def _cdk_digest(code: str) -> str:
    secret = str(getattr(settings, "effective_encryption_key", "")).encode()
    return hmac.new(secret, code.encode(), hashlib.sha256).hexdigest()


class AgentCdkCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    face_value: int | None = Field(default=None, gt=0, le=10**12, description="兼容字段：金额（分）")
    face_value_yuan: str | Decimal | None = Field(default=None, description="面额（积分），最多两位小数")
    recipient_type: str = Field(default="agent", pattern="^(agent|customer|bearer)$")
    recipient_account_id: str | None = Field(default=None, max_length=128)
    expires_at: Any | None = None
    quantity: int = Field(default=1, ge=1, le=50)

    @field_validator("recipient_account_id")
    @classmethod
    def normalize_recipient(cls, value):
        return str(value).strip() if value not in (None, "") else None

    def amount_minor(self) -> int:
        if self.face_value_yuan not in (None, ""):
            try:
                raw = Decimal(str(self.face_value_yuan))
                if raw.as_tuple().exponent < -2:
                    raise ValueError("金额最多两位小数")
                value = raw.quantize(Decimal("0.01"))
            except Exception as exc:
                raise ValueError("金额格式无效") from exc
            if not value.is_finite() or value <= 0 or value > 10**10:
                raise ValueError("金额必须大于 0 且不超过 100 亿元")
            return int(value * 100)
        if self.face_value is None:
            raise ValueError("请填写 face_value_yuan（积分）")
        return int(self.face_value)


class CdkRedeemRequest(BaseModel):
    code: str = Field(..., min_length=8, max_length=128)
    account_id: str | None = None


class CustomerCreateRequest(BaseModel):
    email: str | None = Field(default=None, max_length=255)
    display_name: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=255)

class CustomerLoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=255)

async def _require_customer(request: Request, db: AsyncSession) -> CustomerAccount:
    return await get_customer(request, db)


async def _require_cdk_redeemer(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Resolve an active customer or agent allowed to redeem an agent CDK.

    Customer sessions are intentionally separate from the legacy ``user``
    session used by agent/admin accounts, so ``require_principal`` cannot
    authenticate them.  Keep the two session types explicit here and reject
    super-admins or any stale/inactive account from the money-moving endpoint.
    """
    if isinstance(request.session.get("customer"), dict):
        customer = await _require_customer(request, db)
        return {"kind": "customer", "canonical_id": customer.customer_id, "row": customer}

    principal = await get_principal(request, db)
    if str(principal.get("role")) != "agent":
        raise HTTPException(status_code=403, detail="请使用客户账号兑换 CDK")
    return {"kind": "agent", "canonical_id": str(principal["principal_id"]), "row": principal}


class ImportedCdkImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)

    codes: list[str] = Field(..., min_length=1, max_length=1000)
    redemption_kind: str = Field(..., pattern="^(wallet|product)$")
    amount_yuan: str | None = Field(default=None, max_length=32)
    product_id: int | None = Field(default=None, gt=0)
    quantity: int = Field(default=1, ge=1, le=1000)
    sale_price_yuan: str | None = Field(default=None, max_length=32)
    expires_at: datetime | None = None

    @field_validator("codes", mode="before")
    @classmethod
    def split_codes(cls, value):
        if isinstance(value, str):
            return [line.strip() for line in value.splitlines() if line.strip()]
        return value

    @field_validator("amount_yuan", "sale_price_yuan", "product_id", "expires_at", mode="before")
    @classmethod
    def empty_is_none(cls, value):
        return None if value in (None, "") else value

    @field_validator("expires_at")
    @classmethod
    def application_time(cls, value):
        return to_app_timezone(value).replace(tzinfo=None) if value is not None else None


class ImportedCdkRedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(..., min_length=1, max_length=255)
    channel_agent_no: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,36}$")

    @field_validator("code", mode="before")
    @classmethod
    def trim_code(cls, value):
        return value.strip() if isinstance(value, str) else value


def _imported_cdk_money(value: str | None, *, label: str, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount.as_tuple().exponent < -2 or amount < 0 or amount > Decimal("10000000000"):
            raise ValueError()
        return int(amount * 100)
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=422, detail=f"{label}须为非负金额，最多两位小数")


async def _imported_cdk_items(db: AsyncSession, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = {item["product_id"] for item in items if item.get("product_id")}
    names = dict((await db.execute(select(CardProduct.id, CardProduct.name).where(CardProduct.id.in_(ids)))).all()) if ids else {}
    return [{**item, "code_prefix": str(item.get("code") or "")[:4],
        "redemption_kind": "wallet" if item["purpose"] == "balance" else "product",
        "amount_minor": item.get("balance_amount", 0), "debit_amount_minor": item.get("debit_amount", 0),
        "product_name": names.get(item.get("product_id"))} for item in items]


def _imported_cdk_receipt(result: dict[str, Any]) -> dict[str, Any]:
    # The recipient can retrieve their delivery, but cannot inspect the
    # distributor's private pickup cost or wallet bookkeeping.
    return {key: value for key, value in {**result,
        "amount_minor": result.get("balance_amount", 0),
        "redemption_kind": "wallet" if result.get("purpose") == "balance" else "product",
    }.items() if key not in {"debit_amount", "debit_amount_minor"}}


@router.get("/cdks/imported")
async def list_imported_cdks(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db),
                             page: int = 1, page_size: int = 50, status: str | None = None):
    _reject_agent_cdk_management()
    await _require_distribution_authorized(db, _principal_id(principal))
    capabilities = await _portal_capabilities(db, _principal_id(principal))
    result = _result_or_error(await imported_cdk_service.list_codes(db, owner_agent_id=_principal_id(principal),
        page=page, page_size=page_size, status=status))
    result["items"] = await _imported_cdk_items(db, result["items"])
    result.update(capabilities)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/cdks/import")
async def import_external_cdks(request: Request, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    _reject_agent_cdk_management()
    await _require_distribution_authorized(db, _principal_id(principal))
    payload = await _body(request, ImportedCdkImportRequest)
    amount = _imported_cdk_money(payload.amount_yuan, label="入账金额", optional=payload.redemption_kind == "product")
    sale_price = _imported_cdk_money(payload.sale_price_yuan, label="对外售价", optional=True)
    owner_id = _principal_id(principal)
    await db.rollback()
    result = _result_or_error(await imported_cdk_service.import_codes(db, owner_agent_id=owner_id,
        codes=payload.codes, purpose="balance" if payload.redemption_kind == "wallet" else "product",
        balance_amount=amount, product_id=payload.product_id, quantity=payload.quantity,
        sale_price_minor=sale_price, expires_at=payload.expires_at,
        idempotency_key=request.headers.get("Idempotency-Key", "")))
    audit_business_event("agent.external_cdk.import", "commerce", target_type="account", target_id=owner_id,
        details={"count": result["imported_count"], "purpose": payload.redemption_kind, "idempotent": result["idempotent"]})
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/cdks/imported/{cdk_id}/disable")
async def disable_imported_cdk(cdk_id: int, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    _reject_agent_cdk_management()
    owner_id = _principal_id(principal)
    await _require_distribution_authorized(db, owner_id)
    await db.rollback()
    result = _result_or_error(await imported_cdk_service.disable_code(db, owner_agent_id=owner_id, cdk_id=cdk_id))
    audit_business_event("agent.external_cdk.disable", "commerce", target_type="imported_cdk", target_id=cdk_id)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _enforce_cdk_redemption_rate(request: Request, redeemer: dict[str, Any]) -> None:
    kind, account_id = redeemer["kind"], redeemer["canonical_id"]
    identity = int(hashlib.sha256(f"{kind}:{account_id}".encode()).hexdigest()[:15], 16)
    retry_after = _cdk_account_limiter.check(key_id=identity, client_ip="account")
    if retry_after is None:
        retry_after = _cdk_ip_limiter.check(key_id=0, client_ip=request.client.host if request.client else None)
    if retry_after:
        raise HTTPException(status_code=429, detail="兑换操作过于频繁，请稍后重试", headers={"Retry-After": str(retry_after)})


@router.post("/cdks/redeem")
async def redeem_imported_cdk(request: Request, redeemer: dict[str, Any] = Depends(_require_cdk_redeemer), db: AsyncSession = Depends(get_db)):
    _enforce_cdk_redemption_rate(request, redeemer)
    kind, account_id = redeemer["kind"], redeemer["canonical_id"]
    payload = await _body(request, ImportedCdkRedeemRequest)
    native = await db.scalar(select(AgentCdk).where(AgentCdk.code_hash == _cdk_digest(payload.code.strip().upper())))
    external_id = await db.scalar(select(ImportedCdk.id).where(
        ImportedCdk.code_hash == imported_cdk_service._digest(payload.code)))
    recharge = await db.scalar(select(RechargeCard).where(RechargeCard.code_hash ==
        agent_commerce_service.code_hash(payload.code, hmac_secret=settings.effective_encryption_key)))
    if sum((native is not None, external_id is not None, recharge is not None)) > 1:
        raise HTTPException(status_code=409, detail="卡密存在重复登记，请联系管理员核对；未扣款")
    if recharge is not None:
        if payload.channel_agent_no is not None:
            raise HTTPException(status_code=404, detail="该卡密不属于此兑换页面")
        if kind != "agent":
            raise HTTPException(status_code=403, detail="请使用平台登录账号兑换此充值卡")
        if recharge.status == "redeemed" and recharge.redeemed_by_agent_id == int(account_id):
            receipt = await _recharge_cdk_receipt(db, recharge)
        else:
            await db.rollback()
            result = _result_or_error(await agent_commerce_service.redeem_recharge_card(
                db, agent_id=int(account_id), plaintext_code=payload.code,
                hmac_secret=settings.effective_encryption_key))
            receipt = await _recharge_cdk_receipt(db, await db.get(RechargeCard, result["card_id"]), idempotent=False)
            audit_business_event("agent.recharge", "wallet", target_type="agent_wallet", target_id=account_id,
                details={"amount_minor": receipt["amount_minor"], "card_id": result["card_id"],
                         "debt_repaid_minor": receipt["debt_offset_amount"]})
        return JSONResponse(receipt, headers={"Cache-Control": "no-store"})
    if native is not None:
        if payload.channel_agent_no is not None:
            from app.services.distribution_channel import public_channel
            owner, _ = await public_channel(db, payload.channel_agent_no)
            if native.generated_by_agent_id != owner.id:
                raise HTTPException(status_code=404, detail="该卡密不属于此兑换页面")
        receipt = await _redeem_generated_cdk(CdkRedeemRequest(code=payload.code), redeemer=redeemer, db=db)
        audit_business_event("agent.cdk.redeem", "wallet", target_type="agent_cdk", target_id=receipt.get("id"),
            message="会员 CDK 兑换成功", details={"amount_minor": receipt.get("amount_minor"),
            "redeemer_kind": kind, "idempotent": bool(receipt.get("idempotent"))})
        return JSONResponse(receipt, headers={"Cache-Control": "no-store"})
    await db.rollback()
    result = _result_or_error(await imported_cdk_service.redeem(db, code=payload.code, redeemer_kind=kind, redeemer_id=account_id, channel_agent_no=payload.channel_agent_no))
    audit_business_event("agent.external_cdk.redeem", "commerce", target_type="imported_cdk", target_id=result["id"],
        details={"kind": kind, "account_id": account_id, "purpose": result["purpose"], "order_id": result.get("order_id"), "idempotent": result["idempotent"]})
    return JSONResponse(_imported_cdk_receipt(result), headers={"Cache-Control": "no-store"})


@router.get("/cdks/redemptions")
async def imported_cdk_redemptions(redeemer: dict[str, Any] = Depends(_require_cdk_redeemer), db: AsyncSession = Depends(get_db),
                                   page: int = 1, page_size: int = 20, channel_agent_no: str | None = None):
    page, page_size = max(1, page), max(1, min(100, page_size))
    filters = [ImportedCdk.status == "redeemed", ImportedCdk.redeemed_kind == redeemer["kind"],
        ImportedCdk.redeemed_account_id == str(redeemer["canonical_id"])]
    generated_filters = [AgentCdk.status == "redeemed", AgentCdk.redeemed_kind == redeemer["kind"],
        AgentCdk.redeemed_account_id == str(redeemer["canonical_id"])]
    if channel_agent_no is not None:
        from app.services.distribution_channel import public_channel
        owner, _ = await public_channel(db, channel_agent_no)
        filters.append(ImportedCdk.owner_agent_id == owner.id)
        generated_filters.append(AgentCdk.generated_by_agent_id == owner.id)
    history_queries = [
        select(literal("imported").label("source"), ImportedCdk.id.label("id"), ImportedCdk.redeemed_at.label("redeemed_at")).where(*filters),
        select(literal("generated").label("source"), AgentCdk.id.label("id"), AgentCdk.redeemed_at.label("redeemed_at")).where(*generated_filters),
    ]
    if redeemer["kind"] == "agent" and channel_agent_no is None:
        history_queries.append(select(literal("recharge").label("source"), RechargeCard.id.label("id"),
            RechargeCard.redeemed_at.label("redeemed_at")).where(RechargeCard.status == "redeemed",
            RechargeCard.redeemed_by_agent_id == int(redeemer["canonical_id"])))
    history = union_all(*history_queries).subquery()
    total = int(await db.scalar(select(func.count()).select_from(history)) or 0)
    entries = (await db.execute(select(history).order_by(history.c.redeemed_at.desc(), history.c.source, history.c.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    rows = list((await db.scalars(select(ImportedCdk).where(ImportedCdk.id.in_([entry.id for entry in entries if entry.source == "imported"])))).all())
    product_ids = {row.product_id for row in rows if row.product_id}
    names = dict((await db.execute(select(CardProduct.id, CardProduct.name).where(CardProduct.id.in_(product_ids)))).all()) if product_ids else {}
    items_by_id = {}
    for row in rows:
        result = await imported_cdk_service._redemption_result(db, row, idempotent=True)
        items_by_id[row.id] = {**_imported_cdk_receipt(result), "product_name": names.get(row.product_id), "redeemed_at": to_app_timezone_iso(row.redeemed_at)}
    items = []
    for entry in entries:
        if entry.source == "generated":
            items.append(await _generated_cdk_receipt(db, await db.get(AgentCdk, entry.id)))
        elif entry.source == "recharge":
            items.append(await _recharge_cdk_receipt(db, await db.get(RechargeCard, entry.id)))
        else:
            items.append(items_by_id[entry.id])
    return JSONResponse({"success": True, "items": items, "total": total, "page": page, "page_size": page_size}, headers={"Cache-Control": "no-store"})


@router.get("/cdks/redemptions/{cdk_id}")
async def imported_cdk_redemption_detail(cdk_id: str, redeemer: dict[str, Any] = Depends(_require_cdk_redeemer), db: AsyncSession = Depends(get_db),
                                        channel_agent_no: str | None = None):
    channel_owner_id = None
    if channel_agent_no is not None:
        from app.services.distribution_channel import public_channel
        owner, _ = await public_channel(db, channel_agent_no)
        channel_owner_id = owner.id
    if cdk_id.startswith("recharge-") and cdk_id[9:].isdigit():
        if redeemer["kind"] != "agent" or channel_agent_no is not None:
            raise HTTPException(status_code=404, detail="兑换记录不存在")
        recharge = await db.scalar(select(RechargeCard).where(RechargeCard.id == int(cdk_id[9:]),
            RechargeCard.status == "redeemed", RechargeCard.redeemed_by_agent_id == int(redeemer["canonical_id"])))
        if recharge is None:
            raise HTTPException(status_code=404, detail="兑换记录不存在")
        return JSONResponse({"success": True, "item": await _recharge_cdk_receipt(db, recharge)}, headers={"Cache-Control": "no-store"})
    if cdk_id.startswith("generated-") and cdk_id[10:].isdigit():
        generated = await db.scalar(select(AgentCdk).where(AgentCdk.id == int(cdk_id[10:]), AgentCdk.status == "redeemed",
            AgentCdk.redeemed_kind == redeemer["kind"], AgentCdk.redeemed_account_id == str(redeemer["canonical_id"])))
        if generated is None or (channel_owner_id is not None and generated.generated_by_agent_id != channel_owner_id):
            raise HTTPException(status_code=404, detail="兑换记录不存在")
        return JSONResponse({"success": True, "item": await _generated_cdk_receipt(db, generated)}, headers={"Cache-Control": "no-store"})
    if not cdk_id.isdigit():
        raise HTTPException(status_code=404, detail="兑换记录不存在")
    row = await db.scalar(select(ImportedCdk).where(ImportedCdk.id == cdk_id, ImportedCdk.status == "redeemed",
        ImportedCdk.redeemed_kind == redeemer["kind"], ImportedCdk.redeemed_account_id == str(redeemer["canonical_id"])))
    if row is None or (channel_owner_id is not None and row.owner_agent_id != channel_owner_id):
        raise HTTPException(status_code=404, detail="兑换记录不存在")
    result = await imported_cdk_service._redemption_result(db, row, idempotent=True)
    product_name = await db.scalar(select(CardProduct.name).where(CardProduct.id == row.product_id)) if row.product_id else None
    return JSONResponse({"success": True, "item": {**_imported_cdk_receipt(result),
        "product_name": product_name, "redeemed_at": to_app_timezone_iso(row.redeemed_at)}}, headers={"Cache-Control": "no-store"})


async def _recharge_cdk_receipt(db, row, *, idempotent=True):
    debt = int(await db.scalar(select(WalletLedger.amount).where(
        WalletLedger.idempotency_key == f"recharge-card:{row.id}:debt-repayment")) or 0)
    return {"success": True, "id": f"recharge-{row.id}", "purpose": "balance", "redemption_kind": "wallet",
            "amount_minor": row.amount, "balance_amount": row.amount,
            "debt_offset_amount": -debt, "credited_amount": row.amount + debt,
            "status": "redeemed", "fulfillment_status": "credited", "idempotent": idempotent,
            "redeemed_at": to_app_timezone_iso(row.redeemed_at)}


async def _generated_cdk_receipt(db, row, *, idempotent=True):
    debt = int(await db.scalar(select(WalletLedger.amount).where(
        WalletLedger.idempotency_key == f"cdk-redeem:{row.id}:debt-repayment")) or 0)
    return {"success": True, "id": f"generated-{row.id}", "purpose": "balance", "redemption_kind": "wallet",
            "amount_minor": row.face_value, "balance_amount": row.face_value,
            "debt_offset_amount": -debt, "credited_amount": row.face_value + debt,
            "status": "redeemed", "idempotent": idempotent, "redeemed_at": to_app_timezone_iso(row.redeemed_at)}


def _cdk_projection(row: AgentCdk, *, include_plaintext: bool = False) -> dict[str, Any]:
    plaintext = None
    if include_plaintext and row.code_encrypted:
        try:
            plaintext = encryption_service.decrypt_token(row.code_encrypted)
        except Exception:
            plaintext = None
    return {
        "id": row.id, "code": plaintext or ("****" + (row.code_hash[-6:] if row.code_hash else "")),
        "generated_by_agent_id": row.generated_by_agent_id, "recipient_type": row.recipient_type,
        "recipient_account_id": row.recipient_account_id, "face_value_minor": row.face_value,
        "face_value": f"{row.face_value / 100:.2f}", "debit_amount_minor": row.debit_amount,
        "status": row.status, "expires_at": to_app_timezone_iso(row.expires_at),
        "redeemed_account_id": row.redeemed_account_id,
        "redeemed_at": to_app_timezone_iso(row.redeemed_at),
        "created_at": to_app_timezone_iso(row.created_at),
        **({"plaintext_code": plaintext} if include_plaintext and plaintext else {}),
    }


@router.post("/cdks")
async def create_agent_cdk(request: Request,
                           principal: dict[str, Any] = Depends(require_agent),
                           db: AsyncSession = Depends(get_db)):
    _reject_agent_cdk_management()
    # The legacy agent form submits urlencoded data when JavaScript is unavailable;
    # parse both JSON (SPA) and form transports through the same strict model.
    payload = await _body(request, AgentCdkCreateRequest)
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    # Older clients called a downstream bearer card "bearer". It no longer
    # grants permission to redeem outside the issuer's current customer tree.
    if payload.recipient_type == "bearer":
        payload.recipient_type = "agent"
    try:
        amount_minor = payload.amount_minor()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    idem = request.headers.get("Idempotency-Key", "").strip()
    if not 8 <= len(idem) <= 128:
        raise HTTPException(status_code=422, detail="Idempotency-Key 须为 8 至 128 个字符")
    if not getattr(await db.get(Account, agent_id), "cdk_enabled", True):
        raise HTTPException(status_code=403, detail="未开通 CDK 权限")
    expires = None
    if payload.expires_at:
        try:
            from app.utils.time_utils import to_app_timezone
            expires = datetime.fromisoformat(str(payload.expires_at).replace("Z", "+00:00"))
            expires = to_app_timezone(expires).replace(tzinfo=None)
        except Exception:
            raise HTTPException(status_code=422, detail="过期时间格式无效")
        if expires <= get_now():
            raise HTTPException(status_code=422, detail="兑换截止时间必须晚于当前时间")
    # Authentication reads open an implicit transaction; reserve atomically.
    await db.rollback()
    try:
        async with _refund_transaction(db):
            authorized = await db.execute(update(Account).where(
                Account.id == agent_id, Account.role == "agent", Account.status == "active",
                Account.distribution_enabled.is_(True), Account.cdk_enabled.is_(True),
            ).values(updated_at=Account.updated_at))
            if authorized.rowcount != 1:
                raise HTTPException(status_code=403, detail="当前账号未获 CDK 发行授权")
            recipient = str(payload.recipient_account_id or "*")
            if recipient != "*":
                from app.services.cdk_scope import require_downstream_recipient
                if payload.recipient_type == "agent" and not recipient.isdigit():
                    recipient_id = await db.scalar(select(Account.id).where(Account.agent_no == recipient))
                    if recipient_id is None:
                        raise HTTPException(403, "接收账号必须是当前下级客户")
                    recipient = str(recipient_id)
                await require_downstream_recipient(db, agent_id, payload.recipient_type, recipient)
                payload.recipient_account_id = recipient
            elif payload.recipient_type == "customer":
                raise HTTPException(422, "旧客户账号须指定接收编号")
            existing = await db.scalar(select(AgentCdk).where(AgentCdk.idempotency_key.in_([idem, f"{idem}:0"])).order_by(AgentCdk.id))
            if existing:
                if (existing.generated_by_agent_id != agent_id or existing.face_value != amount_minor
                    or existing.recipient_type != payload.recipient_type
                    or existing.recipient_account_id != str(payload.recipient_account_id or "*")
                    or existing.expires_at != expires):
                    raise HTTPException(status_code=409, detail="相同操作编号对应不同 CDK 内容")
                batch = list((await db.scalars(select(AgentCdk).where(or_(AgentCdk.idempotency_key == idem, AgentCdk.idempotency_key.like(f"{idem}:%"))).order_by(AgentCdk.id))).all())
                if len(batch) != payload.quantity:
                    raise HTTPException(status_code=409, detail="相同操作编号对应不同 CDK 数量")
                if payload.quantity == 1:
                    return {"success": True, "idempotent": True, "cdk": _cdk_projection(existing, include_plaintext=True)}
                return {"success": True, "idempotent": True, "quantity": len(batch),
                        "cdks": [_cdk_projection(item, include_plaintext=True) for item in batch]}
            for _ in range(20):
                code = "CDK-" + secrets.token_urlsafe(18).replace("-", "").replace("_", "")[:24].upper()
                digest = _cdk_digest(code)
                if (await db.scalar(select(AgentCdk.id).where(AgentCdk.code_hash == digest)) is None
                    and await db.scalar(select(ImportedCdk.id).where(ImportedCdk.code_hash == imported_cdk_service._digest(code))) is None):
                    break
            else:
                raise CommerceError("CDK_GENERATION_CONFLICT", "生成唯一卡密失败，请重试")
            total_amount = amount_minor * payload.quantity
            issue_ledger = await _reserve_agent_cdk_funds(db, agent_id=agent_id, amount=total_amount, idempotency_key=f"cdk:{idem}")
            rows = []
            for index in range(payload.quantity):
                if index:
                    for _ in range(20):
                        code = "CDK-" + secrets.token_urlsafe(18).replace("-", "").replace("_", "")[:24].upper()
                        digest = _cdk_digest(code)
                        if (await db.scalar(select(AgentCdk.id).where(AgentCdk.code_hash == digest)) is None
                            and await db.scalar(select(ImportedCdk.id).where(ImportedCdk.code_hash == imported_cdk_service._digest(code))) is None):
                            break
                row = AgentCdk(code_hash=digest, code_encrypted=encryption_service.encrypt_token(code),
                    generated_by_agent_id=agent_id, recipient_type=payload.recipient_type,
                    recipient_account_id=str(payload.recipient_account_id or "*"), face_value=amount_minor,
                    debit_amount=amount_minor, reserved_amount=amount_minor,
                    expires_at=expires, idempotency_key=f"{idem}:{index}" if index else idem)
                db.add(row); await db.flush()
                db.add(AgentCdkLedger(cdk_id=row.id, action="issued", actor_id=agent_id, amount=amount_minor))
                rows.append((row, code))
            if payload.quantity == 1:
                issue_ledger.reference_id = str(rows[0][0].id)
            await db.flush()
    except Exception as exc:
        await db.rollback()
        if isinstance(exc, CommerceError):
            raise HTTPException(status_code=409, detail=exc.message)
        raise
    result = _cdk_projection(rows[0][0]); result["plaintext_code"] = rows[0][1]
    audit_business_event("agent.cdk.issue", "wallet", target_type="agent_cdk", target_id=result.get("id"),
        message="会员 CDK 创建成功", details={"amount_minor": amount_minor, "quantity": payload.quantity,
        "recipient_type": payload.recipient_type})
    if payload.quantity == 1:
        return {"success": True, "cdk": result}
    return {"success": True, "quantity": payload.quantity,
            "cdk": result, "cdks": [{**_cdk_projection(row, include_plaintext=True), "plaintext_code": plaintext}
                                      for row, plaintext in rows]}


@router.get("/cdks")
async def list_agent_cdks(
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    per_page: int | None = Query(None, ge=1, le=100),
    status: str | None = None,
    cdk_id: int | None = Query(None, ge=1),
    sort: str = "time",
    order: str = "desc",
):
    _reject_agent_cdk_management()
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    page_size = per_page or page_size
    capabilities = await _portal_capabilities(db, agent_id)
    filters = [AgentCdk.generated_by_agent_id == agent_id]
    if status:
        allowed_statuses = {"unused", "redeemed", "expired", "disabled", "voided", "refunded"}
        if status not in allowed_statuses:
            return {"success": True, "items": [], "cdks": [], "page": page, "page_size": page_size, "total": 0, **capabilities}
        filters.append(AgentCdk.status == status)
    if cdk_id is not None:
        filters.append(AgentCdk.id == cdk_id)
    query = select(AgentCdk).where(*filters)
    total = int(await db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    sort_column = {
        "id": AgentCdk.id,
        "amount": AgentCdk.face_value,
        "time": AgentCdk.created_at,
    }.get(sort, AgentCdk.created_at)
    descending = str(order).lower() != "asc"
    query = query.order_by(sort_column.desc() if descending else sort_column.asc(), AgentCdk.id.desc())
    rows = list((await db.execute(query.offset((page - 1) * page_size).limit(page_size))).scalars().all())
    # Lists stay masked; the issuer can retrieve their own encrypted code on demand.
    items = [{**_cdk_projection(row), "code_available": bool(row.code_encrypted)} for row in rows]
    return {"success": True, "items": items, "cdks": items,
            "page": page, "page_size": page_size, "total": total, **capabilities}


@router.get("/cdks/{cdk_id}/plaintext")
async def reveal_agent_cdk(cdk_id: int, principal: dict[str, Any] = Depends(require_agent),
                           db: AsyncSession = Depends(get_db)):
    _reject_agent_cdk_management()
    agent_id = _principal_id(principal)
    await _require_distribution_authorized(db, agent_id)
    row = await db.scalar(select(AgentCdk).where(
        AgentCdk.id == cdk_id, AgentCdk.generated_by_agent_id == agent_id))
    if row is None:
        raise HTTPException(404, "CDK 不存在")
    item = _cdk_projection(row, include_plaintext=True)
    if not item.get("plaintext_code"):
        raise HTTPException(409, "该历史记录没有可恢复的卡密明文，请联系平台核对；不会重新扣款")
    audit_business_event("agent.cdk.reveal", "commerce", target_type="agent_cdk",
                         target_id=row.id, message="发行者查看本人 CDK")
    return JSONResponse({"success": True, "id": row.id, "code": item["plaintext_code"],
                         "status": row.status, "message": f"CDK #{row.id}"},
                        headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"})


@router.post("/wallet/cdk/redeem")
async def redeem_agent_cdk(payload: CdkRedeemRequest, request: Request, redeemer: dict[str, Any] = Depends(_require_cdk_redeemer), db: AsyncSession = Depends(get_db)):
    _enforce_cdk_redemption_rate(request, redeemer)
    receipt = await _redeem_generated_cdk(payload, redeemer=redeemer, db=db)
    audit_business_event("agent.cdk.redeem", "wallet", target_type="agent_cdk", target_id=receipt.get("id"),
        message="会员 CDK 兑换成功", details={"amount_minor": receipt.get("amount_minor"),
        "redeemer_kind": redeemer.get("kind"), "idempotent": bool(receipt.get("idempotent"))})
    return JSONResponse(receipt, headers={"Cache-Control": "no-store"})


async def _redeem_generated_cdk(payload: CdkRedeemRequest, *, redeemer: dict[str, Any], db: AsyncSession):
    canonical_id = str(redeemer["canonical_id"])
    account_id = str(payload.account_id or canonical_id)
    if account_id != canonical_id:
        raise HTTPException(status_code=403, detail="只能使用当前登录账号兑换")
    digest = _cdk_digest(payload.code.strip().upper())
    await db.rollback()
    expired = False
    try:
        async with _refund_transaction(db):
            row = await db.scalar(select(AgentCdk).where(AgentCdk.code_hash == digest).with_for_update())
            if row is None:
                raise HTTPException(status_code=404, detail="CDK 无效")
            if await db.scalar(select(ImportedCdk.id).where(
                ImportedCdk.code_hash == imported_cdk_service._digest(payload.code.strip()))) is not None:
                raise HTTPException(status_code=409, detail="卡密存在重复登记，请联系管理员核对；未扣款")
            now = get_now()
            if row.status == "redeemed" and row.redeemed_account_id == account_id and row.redeemed_kind == redeemer["kind"]:
                return await _generated_cdk_receipt(db, row)
            if row.status != "unused":
                raise HTTPException(status_code=409, detail="CDK 已使用或已失效")
            if row.recipient_type != "bearer" and row.recipient_type != redeemer["kind"]:
                raise HTTPException(status_code=403, detail="当前登录账号类型不匹配此 CDK")
            if row.expires_at and row.expires_at <= now:
                await _release_agent_cdk_funds(
                    db, row, ledger_type="cdk_expire", idempotency_key=f"cdk-expire:{row.id}",
                    refund_to_balance=True, description="CDK 过期，解除余额冻结")
                row.status = "expired"
                expired = True
            if not expired:
                from app.services.cdk_scope import require_downstream_recipient
                await require_downstream_recipient(db, row.generated_by_agent_id, redeemer["kind"], account_id)
                downstream_pool = row.recipient_type == "agent" and str(row.recipient_account_id) == "*"
                if not downstream_pool and row.recipient_type != "bearer" and str(row.recipient_account_id) != account_id:
                    raise HTTPException(status_code=403, detail="当前账号不是指定接收账号")
                if redeemer["kind"] == "agent":
                    target = await db.get(Account, int(account_id))
                    if target is None or target.role != "agent" or target.status != "active":
                        raise HTTPException(status_code=404, detail="会员账号不存在或不可用")
                    if target.id == row.generated_by_agent_id:
                        raise HTTPException(status_code=409, detail="不能兑换自己生成的充值卡密")
                    await agent_commerce_service._adjust_wallet(db, agent_id=target.id, amount=row.face_value, ledger_type="cdk_redeem", idempotency_key=f"cdk-redeem:{row.id}", reference_type="agent_cdk", reference_id=row.id, description="兑换会员 CDK")
                else:
                    target = await db.scalar(select(CustomerAccount).where(
                        CustomerAccount.customer_id == account_id,
                        CustomerAccount.status == "active",
                    ).with_for_update())
                    if target is None:
                        raise HTTPException(status_code=404, detail="客户账号不存在或不可用")
                    wallet = await db.scalar(select(CustomerWallet).where(CustomerWallet.customer_id == target.id).with_for_update())
                    if wallet is None:
                        wallet = CustomerWallet(customer_id=target.id, balance=0); db.add(wallet); await db.flush()
                    await db.execute(update(CustomerWallet).where(CustomerWallet.id == wallet.id).values(
                        balance=CustomerWallet.balance + row.face_value,
                        version=CustomerWallet.version + 1, updated_at=now))
                    await db.refresh(wallet)
                    before = int(wallet.balance) - row.face_value
                    db.add(CustomerWalletLedger(wallet_id=wallet.id, customer_id=target.id, amount=row.face_value, balance_before=before, balance_after=wallet.balance, ledger_type="cdk_redeem", idempotency_key=f"cdk-redeem:{row.id}", reference_type="agent_cdk", reference_id=str(row.id)))
                await _release_agent_cdk_funds(
                    db, row, ledger_type="cdk_redeem", idempotency_key=f"cdk-redeem-release:{row.id}",
                    refund_to_balance=False, description="CDK 已兑换，结算冻结余额")
                row.status = "redeemed"; row.redeemed_account_id = account_id; row.redeemed_at = now
                row.redeemed_kind = redeemer["kind"]
                await db.flush()
                await commerce_v3.qualify_topup(db, row, source="generated_cdk")
    except CommerceError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=exc.message)
    except HTTPException:
        await db.rollback(); raise
    if expired:
        raise HTTPException(status_code=409, detail="CDK 已过期，冻结余额已退回")
    return await _generated_cdk_receipt(db, row, idempotent=False)


@router.post("/admin/agent-cdks/{cdk_id}/refund")
async def refund_agent_cdk(cdk_id: int, principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    await db.rollback()
    async with _refund_transaction(db):
        row = await db.scalar(select(AgentCdk).where(AgentCdk.id == cdk_id).with_for_update())
        if row is None: raise HTTPException(status_code=404, detail="CDK 不存在")
        if row.status == "redeemed": raise HTTPException(status_code=409, detail="已兑换 CDK 不可退款")
        if row.status == "refunded":
            refund = await db.scalar(select(WalletLedger).where(
                WalletLedger.idempotency_key == f"cdk-refund:{row.id}",
                WalletLedger.agent_id == row.generated_by_agent_id,
            ))
            if not refund or refund.amount != row.refunded_amount:
                raise HTTPException(409, detail="退款状态与流水不一致，未再次入账")
            return {"success":True, "status":"refunded", "refund_amount_minor":row.refunded_amount,
                    "idempotent":True, "ledger_id":refund.id}
        if row.status not in {"unused", "disabled"}:
            raise HTTPException(status_code=409, detail="当前 CDK 状态不可退款")
        legacy = int(row.reserved_amount or 0) == 0
        if legacy:
            debit = await db.scalar(select(WalletLedger).where(
                WalletLedger.agent_id == row.generated_by_agent_id,
                WalletLedger.idempotency_key == f"cdk:{row.idempotency_key}",
                WalletLedger.amount == -int(row.debit_amount),
            ))
            if debit is None:
                raise HTTPException(409, detail="没有找到匹配的历史发行扣款，未作废或增加余额")
        await _release_agent_cdk_funds(
            db, row, ledger_type="cdk_refund", idempotency_key=f"cdk-refund:{row.id}",
            refund_to_balance=True, description="管理员作废未使用 CDK，退回历史发行扣款" if legacy
            else "管理员作废未使用 CDK，退回冻结余额")
        row.status = "refunded"; row.refunded_by_admin_id = _principal_id(principal); row.refunded_at = get_now(); row.refunded_amount = row.debit_amount
        await commerce_v3.event(db, row.generated_by_agent_id, f"cdk-refund:{row.id}",
            "cdk_refunded", cdk_id=row.id, actor_id=_principal_id(principal),
            amount_minor=row.debit_amount, funding="legacy_debit" if legacy else "reserved")
    return {"success": True, "status": "refunded", "refund_amount_minor": row.debit_amount, "idempotent":False}


@router.post("/customer/accounts")
async def create_customer_account(
    payload: CustomerCreateRequest,
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    """Create a customer from an authenticated seller context.

    This endpoint used to be anonymous and accepted an empty body, which
    allowed unbounded creation of active, ownerless customer records.  A
    customer is now created by an active agent and is bound to that seller
    from the start; later CDK redemption keeps the first binding stable.
    """
    agent_id = _principal_id(principal)
    normalized_email = payload.email.lower().strip() if payload.email else None
    if payload.email:
        old = await db.scalar(select(CustomerAccount).where(func.lower(CustomerAccount.email) == normalized_email))
        if old:
            if old.billing_agent_id not in (None, agent_id):
                raise HTTPException(status_code=409, detail="该客户已绑定其他卖卡会员")
            if old.billing_agent_id is None:
                old.billing_agent_id = agent_id
                await db.commit()
            return {"success": True, "customer_id": old.customer_id, "id": old.id, "idempotent": True}
    row = CustomerAccount(
        email=normalized_email if payload.email else None,
        display_name=payload.display_name,
        password_hash=auth_service.hash_password(payload.password) if payload.password else None,
        billing_agent_id=agent_id,
    )
    db.add(row); await db.flush(); db.add(CustomerWallet(customer_id=row.id, balance=0)); await db.commit()
    return {"success": True, "customer_id": row.customer_id, "id": row.id}

@router.post("/customer/login")
async def customer_login(payload: CustomerLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    normalized_email = payload.email.lower().strip()
    identity = int(hashlib.sha256(f"customer-login:{normalized_email}".encode()).hexdigest()[:15], 16)
    retry_after = _customer_login_limiter.check(
        key_id=identity,
        client_ip=request.client.host if request.client else None,
    )
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail="登录尝试过于频繁，请稍后重试",
            headers={"Retry-After": str(retry_after)},
        )
    row = await db.scalar(select(CustomerAccount).where(func.lower(CustomerAccount.email) == normalized_email, CustomerAccount.status == "active"))
    if row is None or not row.password_hash or not auth_service.verify_password(payload.password, row.password_hash):
        raise HTTPException(status_code=401, detail="邮箱或密码错误")
    request.session.clear()
    request.session["customer"] = {
        "customer_id": row.customer_id,
        "display_name": row.display_name or row.email,
        "credential_version": customer_session_fingerprint(row),
    }
    return {"success": True, "customer_id": row.customer_id, "display_name": row.display_name or row.email}

@router.post("/customer/logout")
async def customer_logout(request: Request):
    request.session.pop("customer", None)
    return {"success": True}

@router.get("/customer/me")
async def customer_me(request: Request, db: AsyncSession = Depends(get_db)):
    row = await _require_customer(request, db)
    wallet = await db.scalar(select(CustomerWallet).where(CustomerWallet.customer_id == row.id))
    channel = await _customer_purchase_channel(db, row)
    return {"success": True, "customer": {"customer_id": row.customer_id, "email": row.email, "display_name": row.display_name}, "balance_minor": int(wallet.balance if wallet else 0), "balance": f"{int(wallet.balance if wallet else 0)/100:.2f}", "seller_channel": channel}


@router.get("/customer/channel")
async def customer_channel(request: Request, db: AsyncSession = Depends(get_db)):
    row = await _require_customer(request, db)
    return {"success": True, "channel": await _customer_purchase_channel(db, row)}


async def _customer_purchase_channel(db, customer):
    from app.services.cdk_scope import recharge_distributor
    seller = await db.get(Account, customer.billing_agent_id) if customer.billing_agent_id else None
    distributor = await recharge_distributor(db, seller, include_self=True)
    channel = await _purchase_channel_for_distributor(db, distributor)
    channel.update(agent_no=channel["source_agent_no"], display_name=channel["source_display_name"])
    return channel

@router.get("/customer/wallet/ledger")
async def customer_wallet_ledger(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), db: AsyncSession = Depends(get_db)):
    row = await _require_customer(request, db)
    wallet = await db.scalar(select(CustomerWallet).where(CustomerWallet.customer_id == row.id))
    if wallet is None: return {"success": True, "items": [], "total": 0}
    q = select(CustomerWalletLedger).where(CustomerWalletLedger.customer_id == row.id)
    total = await db.scalar(select(func.count()).select_from(q.subquery()))
    rows = (await db.execute(q.order_by(CustomerWalletLedger.created_at.desc()).offset((page-1)*page_size).limit(page_size))).scalars().all()
    return {"success": True, "items": [{"amount_minor": x.amount, "amount": f"{x.amount/100:.2f}", "balance_after_minor": x.balance_after, "type": x.ledger_type, "created_at": to_app_timezone_iso(x.created_at)} for x in rows], "page": page, "page_size": page_size, "total": int(total or 0)}


async def _commerce_order_rows(db: AsyncSession, begin, finish, agent_id: int | None = None) -> tuple[list[dict[str, Any]], int]:
    """Load one row per logical order for commerce reporting.

    The database-level ``(agent_id, idempotency_key)`` constraint is the
    logical-order boundary.  ``request_fingerprint`` is only a request shape
    check and is intentionally not used for reporting deduplication: two
    legitimate purchases can have the same product and quantity.  The raw
    order total remains available as the agent paid amount, while item
    snapshots provide the platform settlement base and the upstream markup.
    """
    filters = [AgentOrder.created_at >= begin, AgentOrder.created_at < finish,
               AgentOrder.status.in_(["paid", "refunded", "partially_refunded"])]
    if agent_id is not None:
        filters.append(AgentOrder.agent_id == agent_id)
    rows = list((await db.execute(
        select(AgentOrder).where(*filters)
        .options(selectinload(AgentOrder.items))
        .order_by(AgentOrder.created_at.asc(), AgentOrder.id.asc())
    )).scalars().all())
    seen: set[tuple[Any, ...]] = set()
    duplicates = 0
    result: list[dict[str, Any]] = []
    for order in rows:
        idempotency_key = str(getattr(order, "idempotency_key", "") or "").strip()
        key = ("idempotency", int(order.agent_id), idempotency_key) if idempotency_key else ("id", int(order.id))
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        total = int(order.total_amount or 0)
        refunded = int(order.refunded_amount or 0)
        platform = sum(int(item.acquisition_price_snapshot or 0) * int(item.quantity or 0) for item in order.items)
        standard = sum(int(item.standard_price_snapshot or 0) * int(item.quantity or 0) for item in order.items)
        platform = min(total, platform or total)
        net = max(0, total - refunded)
        platform_net = max(0, platform - min(refunded, platform))
        gross_markup = max(0, net - platform_net)
        fee_total = max(0, int(getattr(order, "platform_commission_amount", 0) or 0))
        fee_net = min(fee_total, (fee_total * net // total) if total else 0)
        result.append({"id": int(order.id), "created_at": order.created_at, "total": total, "refunded": refunded,
                       "net": net, "platform": platform_net,
                       "standard": standard or platform, "markup": max(0, gross_markup - fee_net),
                       "gross_markup": gross_markup, "platform_commission": fee_net})
    return result, duplicates


def _commerce_trend(orders, begin, finish):
    """Bound chart size while aggregating every settled order, not one table page."""
    hours = (finish - begin).total_seconds() / 3600
    step_hours = 1 if hours <= 24 else 24 * max(1, ((finish - begin).days + 59) // 60)
    step = timedelta(hours=step_hours)
    buckets = []
    cursor = begin
    while cursor < finish:
        buckets.append({"time": to_app_timezone_iso(cursor),
                        "label": cursor.strftime("%H:%M" if step_hours == 1 else "%m-%d"),
                        "sales_amount_minor": 0, "order_count": 0})
        cursor += step
    for row in orders:
        index = int((row["created_at"] - begin) // step)
        if 0 <= index < len(buckets):
            buckets[index]["sales_amount_minor"] += row["net"]
            buckets[index]["order_count"] += 1
    return buckets


@router.get("/commerce/stats")
async def commerce_stats(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db), period: str = "today", start: str | None = None, end: str | None = None):
    begin, finish = _commerce_period(period, start, end)
    aid = _principal_id(principal)
    await _require_distribution_authorized(db, aid)
    orders, duplicate_count = await _commerce_order_rows(db, begin, finish, aid)
    sales = sum(row["net"] for row in orders)
    platform_sales = sum(row["platform"] for row in orders)
    markup = sum(row["markup"] for row in orders)
    platform_commission = sum(row["platform_commission"] for row in orders)
    cdks = (await db.execute(select(AgentCdk).where(AgentCdk.generated_by_agent_id == aid, AgentCdk.status == "redeemed", AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish))).scalars().all()
    csum = sum(int(c.face_value or 0) for c in cdks)
    return {"success": True, "period": {"start": begin.isoformat(), "end": finish.isoformat()},
            "sales_amount_minor": sales, "sales_amount": f"{sales/100:.2f}",
            "platform_sales_amount_minor": platform_sales, "platform_sales_amount": f"{platform_sales/100:.2f}",
            "agent_markup_amount_minor": markup, "agent_markup_amount": f"{markup/100:.2f}",
            "platform_commission_amount_minor": platform_commission, "platform_commission_amount": f"{platform_commission/100:.2f}",
            "order_count": len(orders), "duplicate_order_count": duplicate_count,
            "gross_amount_minor": sum(row["total"] for row in orders),
            "refund_amount_minor": sum(row["refunded"] for row in orders),
            "refunded_order_count": sum(row["refunded"] > 0 for row in orders),
            "trend": _commerce_trend(orders, begin, finish),
            "cdk_recharge_amount_minor": csum, "cdk_recharge_amount": f"{csum/100:.2f}", "cdk_redeemed_count": len(cdks)}

def _commerce_period(period: str, start: str | None, end: str | None):
    from datetime import datetime, timedelta
    import pytz
    now = get_now().replace(tzinfo=None)
    if start or end:
        try:
            begin = datetime.fromisoformat(start) if start else now.replace(hour=0, minute=0, second=0, microsecond=0)
            if begin.tzinfo: begin = begin.astimezone(pytz.timezone(settings.timezone)).replace(tzinfo=None)
        except ValueError: raise HTTPException(status_code=422, detail="开始时间格式无效")
        try:
            finish = datetime.fromisoformat(end) if end else begin + timedelta(days=1)
            if finish.tzinfo: finish = finish.astimezone(pytz.timezone(settings.timezone)).replace(tzinfo=None)
        except ValueError: raise HTTPException(status_code=422, detail="结束时间格式无效")
    elif period == "yesterday":
        finish = now.replace(hour=0, minute=0, second=0, microsecond=0); begin = finish - timedelta(days=1)
    elif period in {"7d", "last7", "last_7_days"}:
        finish = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        begin = finish - timedelta(days=7)
    elif period in {"month", "this_month"}:
        begin = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        finish = (begin.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        begin = now.replace(hour=0, minute=0, second=0, microsecond=0); finish = begin + timedelta(days=1)
    if finish <= begin: raise HTTPException(status_code=422, detail="结束时间必须晚于开始时间")
    return begin, finish


@router.get("/commerce/sales")
async def commerce_sales(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db), page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None, end: str | None = None, user: str | None = None, status: str | None = None, sort: str = "time", order: str = "desc"):
    begin, finish = _commerce_period(period, start, end); page_size = max(1, min(page_size, 100)); aid = _principal_id(principal)
    await _require_distribution_authorized(db, aid)
    q = select(AgentOrder).where(AgentOrder.agent_id == aid, AgentOrder.created_at >= begin, AgentOrder.created_at < finish).options(selectinload(AgentOrder.items).selectinload(AgentOrderItem.product))
    # Commerce views reconcile against settled orders. Pending and cancelled
    # reservations remain visible in order management instead.
    q = q.where(AgentOrder.status.in_(("paid", "refunded", "partially_refunded")))
    if status:
        if status not in {"paid", "refunded", "partially_refunded"}:
            return {"success": True, "items": [], "page": page, "page_size": page_size, "total": 0}
        q = q.where(AgentOrder.status == status)
    rows = list((await db.execute(q)).scalars().all())
    # 与汇总保持同一去重口径：只按数据库幂等键识别同一逻辑订单。
    seen: set[tuple[Any, ...]] = set(); unique_rows = []
    for row in rows:
        idempotency_key = str(getattr(row, "idempotency_key", "") or "").strip()
        key = ("idempotency", int(row.agent_id), idempotency_key) if idempotency_key else ("id", int(row.id))
        if key in seen: continue
        seen.add(key); unique_rows.append(row)
    reverse = order.lower() != "asc"
    unique_rows.sort(key=lambda row: int(row.total_amount or 0) if sort == "amount" else row.created_at, reverse=reverse)
    total = len(unique_rows)
    rows = unique_rows[(page - 1) * page_size: page * page_size]
    items = []
    for o in rows:
        first = (o.items or [None])[0]; product = getattr(first, "product", None)
        net = int(o.total_amount or 0) - int(o.refunded_amount or 0)
        fee = max(0, int(getattr(o, "platform_commission_amount", 0) or 0))
        fee = min(fee, (fee * max(0, net) // max(1, int(o.total_amount or 0)))) if o.total_amount else 0
        items.append({"id": o.id, "order_id": o.id, "agent_id": o.agent_id, "user": f"会员 #{o.agent_id}", "product": getattr(product, "name", None) or "—", "time": to_app_timezone_iso(o.created_at), "amount_minor": net, "amount": f"{net/100:.2f}", "platform_commission_amount_minor": fee, "platform_commission_amount": f"{fee/100:.2f}", "status": o.status})
    return {"success": True, "items": items, "page": page, "page_size": page_size, "total": total}


@router.get("/commerce/cdks")
async def commerce_cdks(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db), page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None, end: str | None = None, status: str | None = None, sort: str = "time", order: str = "desc"):
    _reject_agent_cdk_management()
    begin, finish = _commerce_period(period, start, end); page_size = max(1, min(page_size, 100)); aid = _principal_id(principal); await _require_distribution_authorized(db, aid); q = select(AgentCdk).where(AgentCdk.generated_by_agent_id == aid)
    if status == "redeemed":
        q = q.where(AgentCdk.status == status, AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish)
    elif status:
        q = q.where(AgentCdk.status == status, AgentCdk.created_at >= begin, AgentCdk.created_at < finish)
    else:
        # The summary is keyed to redemption time. Keep unredeemed inventory
        # discoverable by creation time while making redeemed rows reconcile.
        q = q.where(or_(and_(AgentCdk.status == "redeemed", AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish), and_(AgentCdk.status != "redeemed", AgentCdk.created_at >= begin, AgentCdk.created_at < finish)))
    total = await db.scalar(select(func.count()).select_from(q.subquery())); col = AgentCdk.face_value if sort == "amount" else AgentCdk.created_at; q = q.order_by(col.asc() if order.lower() == "asc" else col.desc())
    rows = (await db.execute(q.offset((page-1)*page_size).limit(page_size))).scalars().all()
    return {"success": True, "items": [_cdk_projection(r) for r in rows], "page": page, "page_size": page_size, "total": int(total or 0)}


@router.get("/commerce/admin/stats")
async def commerce_admin_stats(principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db), period: str = "today", start: str | None = None, end: str | None = None, agent_id: int | None = None):
    begin, finish = _commerce_period(period, start, end)
    oq = select(AgentOrder).where(AgentOrder.created_at >= begin, AgentOrder.created_at < finish, AgentOrder.status.in_(["paid", "refunded", "partially_refunded"]))
    cq = select(AgentCdk).where(AgentCdk.status == "redeemed", AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish)
    if agent_id is not None: oq = oq.where(AgentOrder.agent_id == agent_id); cq = cq.where(AgentCdk.generated_by_agent_id == agent_id)
    orders, duplicate_count = await _commerce_order_rows(db, begin, finish, agent_id); cdks = (await db.execute(cq)).scalars().all(); sales = sum(row["net"] for row in orders); platform_sales = sum(row["platform"] for row in orders); markup = sum(row["markup"] for row in orders); platform_commission = sum(row["platform_commission"] for row in orders); csum = sum(c.face_value for c in cdks)
    return {"success": True, "sales_amount_minor": sales, "sales_amount": f"{sales/100:.2f}", "platform_sales_amount_minor": platform_sales, "platform_sales_amount": f"{platform_sales/100:.2f}", "agent_markup_amount_minor": markup, "agent_markup_amount": f"{markup/100:.2f}", "platform_commission_amount_minor": platform_commission, "platform_commission_amount": f"{platform_commission/100:.2f}", "order_count": len(orders), "duplicate_order_count": duplicate_count, "cdk_recharge_amount_minor": csum, "cdk_recharge_amount": f"{csum/100:.2f}", "cdk_redeemed_count": len(cdks)}


@router.get("/commerce/admin/sales")
async def commerce_admin_sales(principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db), page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None, end: str | None = None, agent_id: int | None = None, status: str | None = None, user: str | None = None, sort: str = "time", order: str = "desc"):
    page_size = max(1, min(page_size, 100)); begin, finish = _commerce_period(period, start, end)
    filters = [AgentOrder.created_at >= begin, AgentOrder.created_at < finish,
               AgentOrder.status.in_(("paid", "refunded", "partially_refunded"))]
    if agent_id is not None: filters.append(AgentOrder.agent_id == agent_id)
    if status:
        if status not in {"paid", "refunded", "partially_refunded"}:
            return {"success": True, "items": [], "page": page, "page_size": page_size, "total": 0}
        filters.append(AgentOrder.status == status)
    rows = list((await db.execute(select(AgentOrder).where(*filters).options(
        selectinload(AgentOrder.agent),
        selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
    ))).scalars().all())
    if user and user.strip():
        needle = user.strip().lower()
        rows = [row for row in rows if any(needle in str(value or "").lower() for value in (
            getattr(row.agent, "agent_no", None), getattr(row.agent, "username", None),
            getattr(row.agent, "display_name", None), getattr(row.agent, "email", None),
        ))]
    # Apply the same request-fingerprint deduplication as the summary endpoint
    # so detail totals cannot disagree after a retried request.
    seen: set[tuple[Any, ...]] = set(); unique_rows = []
    for row in rows:
        key = (int(row.agent_id), str(row.request_fingerprint)) if row.request_fingerprint else ("id", int(row.id))
        if key in seen: continue
        seen.add(key); unique_rows.append(row)
    reverse = order.lower() != "asc"
    unique_rows.sort(key=lambda row: int(row.total_amount or 0) if sort == "amount" else row.created_at, reverse=reverse)
    total = len(unique_rows)
    page_rows = unique_rows[(page - 1) * page_size: page * page_size]
    items = []
    for row in page_rows:
        first = (row.items or [None])[0]
        product = getattr(first, "product", None)
        net = max(0, int(row.total_amount or 0) - int(row.refunded_amount or 0))
        items.append({
            "id": row.id,
            "order_id": row.id,
            "agent_id": row.agent_id,
            "agent_no": getattr(row.agent, "agent_no", None),
            "user": getattr(row.agent, "display_name", None) or getattr(row.agent, "username", None) or f"会员 #{row.agent_id}",
            "product": getattr(product, "name", None) or "—",
            "time": to_app_timezone_iso(row.created_at),
            "amount_minor": net,
            "amount": f"{net / 100:.2f}",
            "platform_commission_amount_minor": min(max(0, int(getattr(row, "platform_commission_amount", 0) or 0)), (max(0, int(getattr(row, "platform_commission_amount", 0) or 0)) * net // max(1, int(row.total_amount or 0))) if row.total_amount else 0),
            "platform_commission_amount": f"{min(max(0, int(getattr(row, 'platform_commission_amount', 0) or 0)), (max(0, int(getattr(row, 'platform_commission_amount', 0) or 0)) * net // max(1, int(row.total_amount or 0))) if row.total_amount else 0) / 100:.2f}",
            "status": row.status,
        })
    return {"success": True, "items": items, "page": page, "page_size": page_size, "total": total}


@router.get("/commerce/admin/cdks")
async def commerce_admin_cdks(principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db), page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None, end: str | None = None, agent_id: int | None = None, status: str | None = None, sort: str = "time", order: str = "desc"):
    page_size = max(1, min(page_size, 100)); begin, finish = _commerce_period(period, start, end); q = select(AgentCdk)
    if agent_id is not None: q = q.where(AgentCdk.generated_by_agent_id == agent_id)
    if status == "redeemed":
        q = q.where(AgentCdk.status == status, AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish)
    elif status:
        q = q.where(AgentCdk.status == status, AgentCdk.created_at >= begin, AgentCdk.created_at < finish)
    else:
        q = q.where(or_(and_(AgentCdk.status == "redeemed", AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish), and_(AgentCdk.status != "redeemed", AgentCdk.created_at >= begin, AgentCdk.created_at < finish)))
    total = await db.scalar(select(func.count()).select_from(q.subquery()))
    sort_col = AgentCdk.face_value if sort == "amount" else AgentCdk.created_at
    rows = (await db.execute(q.order_by(sort_col.asc() if order.lower() == "asc" else sort_col.desc()).offset((page-1)*page_size).limit(page_size))).scalars().all()
    return {"success": True, "items": [_cdk_projection(r) for r in rows], "page": page, "page_size": page_size, "total": int(total or 0)}


class SupplySubmissionRequest(BaseModel):
    account_type: str = Field(..., min_length=1, max_length=64)
    seat_type: str = Field(default="standard", pattern="^(standard|premium)$")
    credential: str = Field(..., min_length=1, max_length=10000)
    agent_note: str | None = Field(default=None, max_length=2000)
    suggested_price: int | None = Field(default=None, ge=0)
    support_note: str | None = Field(default=None, max_length=2000)


def _supply_projection(row: AgentSupplySubmission, include_secret: bool = False) -> dict[str, Any]:
    data = {"id": row.id, "agent_id": row.agent_id, "account_type": row.account_type,
            "seat_type": row.seat_type, "suggested_price": row.suggested_price,
            "sale_price": row.sale_price, "settlement_amount": row.settlement_amount,
            "status": row.status, "sale_status": row.sale_status,
            "review_note": row.review_note, "support_note": row.support_note,
            "created_at": to_app_timezone_iso(row.created_at), "reviewed_at": to_app_timezone_iso(row.reviewed_at)}
    if include_secret:
        try: data["credential"] = encryption_service.decrypt_token(row.credential_encrypted)
        except Exception: data["credential"] = None
    return data


@router.post("/supply/submissions")
async def submit_supply(payload: SupplySubmissionRequest, principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    aid = _principal_id(principal)
    account = await db.get(Account, aid)
    if not account or not getattr(account, "supply_upload_enabled", False):
        raise HTTPException(status_code=403, detail="未开通账号供货权限")
    row = AgentSupplySubmission(agent_id=aid, account_type=payload.account_type, seat_type=payload.seat_type,
        credential_encrypted=encryption_service.encrypt_token(payload.credential), agent_note=payload.agent_note,
        suggested_price=payload.suggested_price, support_note=payload.support_note)
    db.add(row); await db.commit(); await db.refresh(row)
    return {"success": True, "submission": _supply_projection(row)}


@router.get("/supply/submissions")
async def list_supply(principal: dict[str, Any] = Depends(require_agent), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(AgentSupplySubmission).where(AgentSupplySubmission.agent_id == _principal_id(principal)).order_by(AgentSupplySubmission.created_at.desc()).limit(200))).scalars().all()
    return {"success": True, "items": [_supply_projection(r) for r in rows]}


class SupplyTermsRequest(BaseModel):
    sale_price: int = Field(..., ge=0)
    settlement_amount: int = Field(..., ge=0)
    support_note: str | None = Field(default=None, max_length=2000)


@router.get("/admin/agent-supply/submissions")
async def admin_list_supply(principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(AgentSupplySubmission).order_by(AgentSupplySubmission.created_at.desc()).limit(500))).scalars().all()
    return {"success": True, "items": [_supply_projection(r, include_secret=True) for r in rows]}


@router.post("/admin/agent-supply/{submission_id}/approve")
async def admin_approve_supply(submission_id: int, principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row: raise HTTPException(status_code=404, detail="供货提交不存在")
    if row.status != "submitted": raise HTTPException(status_code=409, detail="当前状态不可审核")
    row.status = "approved"; row.reviewed_by = _principal_id(principal); row.reviewed_at = get_now(); row.review_note = "审核通过"
    await db.commit(); return {"success": True, "submission": _supply_projection(row)}


@router.post("/admin/agent-supply/{submission_id}/reject")
async def admin_reject_supply(submission_id: int, request: Request, principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row: raise HTTPException(status_code=404, detail="供货提交不存在")
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    row.status = "rejected"; row.reviewed_by = _principal_id(principal); row.reviewed_at = get_now(); row.review_note = str(body.get("review_note") or "审核未通过")
    await db.commit(); return {"success": True, "submission": _supply_projection(row)}


@router.post("/admin/agent-supply/{submission_id}/set-terms")
async def admin_set_supply_terms(submission_id: int, payload: SupplyTermsRequest, principal: dict[str, Any] = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row: raise HTTPException(status_code=404, detail="供货提交不存在")
    if row.status != "approved": raise HTTPException(status_code=409, detail="请先审核通过")
    row.sale_price = payload.sale_price; row.settlement_amount = payload.settlement_amount
    if payload.support_note is not None: row.support_note = payload.support_note
    await db.commit(); return {"success": True, "submission": _supply_projection(row)}
