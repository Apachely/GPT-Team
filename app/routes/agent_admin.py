"""Super-administrator agent operations and scoped API-key management."""
from __future__ import annotations

import json
import logging
import re
import secrets
import string
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.utils.list_query import date_filters, ordered
from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (
    Account,
    AgentApplication,
    AgentCodeAllocation,
    AgentCommissionLedger,
    AgentInviteCode,
    AgentInviteUse,
    AgentLevel,
    AgentLevelHistory,
    AgentOrder,
    AgentOrderItem,
    AgentPricePolicy,
    AgentPricePolicyItem,
    AgentReferral,
    AgentSupplySubmission,
    AgentWallet,
    Announcement,
    ApiKey,
    CardProduct,
    CommerceEvent,
    CredentialAsset,
    CredentialDeliveryRecord,
    EpayRechargeOrder,
    ImportedCdk,
    ManualInventoryItem,
    ProductLevelPrice,
    RechargeCard,
    RechargeCardBatch,
    RedemptionCode,
    RedemptionRecord,
    SeatReservation,
    Setting,
    Team,
    TeamImportTask,
    WalletLedger,
    WarrantyTicket,
)
from app.services.account_auth import ROLE_AGENT, ROLE_SUPER_ADMIN, STATUS_ACTIVE
from app.services.agent_commerce import AgentCommerceService, CommerceError, _refund_transaction, agent_commerce_service, compute_level
from app.services.agent_registration import (
    AGENT_APPLICATION_AUTO_REVIEW_SETTING,
    REUSABLE_INVITE_MAX_USES,
    InviteError,
    agent_registration_service,
)
from app.services.agent_number import allocate_agent_no
from app.services.api_keys import ApiKeyError, api_key_service
from app.services.audit import enrich_audit_context
from app.services.auth import auth_service
from app.services.commission_projection import (
    commission_entries_for_order,
    commission_totals_by_order,
    empty_commission_projection,
)
from app.services.encryption import encryption_service
from app.services.mail import mail_service
from app.services.lifecycle_lock import lock_code_lifecycles
from app.services.redemption import redemption_service
from app.services.settings import settings_service
from app.services.seat_inventory import seat_inventory_service
from app.services.product_inventory import (
    allowed_team_ids,
    normalize_workspace_policy,
    product_inventory_mode,
    product_sellable_inventory,
    serialize_workspace_policy,
    workspace_policy_from_product,
)
from app.utils.order_fulfillment import order_fulfillment_projection
from app.utils.time_utils import get_now, to_app_timezone_iso
from app.utils.ledger_display import (
    recharge_source,
    LEDGER_TYPE_LABELS,
    REFERENCE_TYPE_LABELS,
    ledger_type_label,
    minor_to_yuan_display,
    reference_display,
    reference_type_label,
)
from app.utils.order_lifecycle import allocation_lifecycle, summarize_order_delivery
from app.utils.redaction import short_redemption_code

router = APIRouter(tags=["agent-admin"])
logger = logging.getLogger(__name__)
NO_STORE_HEADERS = {"Cache-Control": "no-store, no-cache, no-transform", "Pragma": "no-cache"}
_CODE_ALPHABET = "".join(ch for ch in string.ascii_uppercase + string.digits if ch not in "0OI1")
_API_KEY_SCOPE_PROFILES: dict[str, tuple[str, tuple[str, ...]]] = {
    "import": ("Team 导入", ("team.import",)),
    "read": ("只读查询", ("team.read", "team.status")),
    "full": ("导入与查询", ("team.import", "team.read", "team.status")),
}


def _manageable_product_code_conditions(product_id: int) -> tuple[Any, ...]:
    """Return card lifecycles that may still follow product duration edits."""
    active_record_exists = select(RedemptionRecord.id).where(
        RedemptionRecord.code == RedemptionCode.code,
        RedemptionRecord.status == "active",
    ).exists()
    terminal_allocation_exists = select(AgentCodeAllocation.id).where(
        AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
        AgentCodeAllocation.status.in_((
            "expired_unredeemed",
            "expired_redeemed",
            "voided",
        )),
    ).exists()
    consumed_allocation_exists = select(AgentCodeAllocation.id).where(
        AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
        AgentCodeAllocation.status != "allocated",
    ).exists()
    terminal_reservation_exists = select(SeatReservation.id).where(
        SeatReservation.redemption_code_id == RedemptionCode.id,
        SeatReservation.status.in_((
            "expired_unredeemed",
            "expired_redeemed",
            "voided",
        )),
    ).exists()
    return (
        RedemptionCode.product_id == product_id,
        RedemptionCode.status != "destroyed",
        ~terminal_allocation_exists,
        ~terminal_reservation_exists,
        or_(
            active_record_exists,
            and_(
                RedemptionCode.status == "unused",
                ~consumed_allocation_exists,
            ),
        ),
    )


def _order_payment_status_label(order: AgentOrder) -> str:
    if order.status == "paid" and int(order.refunded_amount or 0) > 0:
        return "部分退款"
    return {
        "paid": "已支付",
        "refunded": "已退款",
        "cancelled": "已取消",
    }.get(order.status, order.status)


def _sales_period(value: str | None, *, default: datetime) -> datetime:
    """Parse a ``YYYY-MM-DD`` query value, falling back to ``default``."""
    if not value:
        return default
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="日期格式应为 YYYY-MM-DD") from exc

def _json(data: Any, *, status_code: int = 200, no_store: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(data),
        headers=NO_STORE_HEADERS if no_store else None,
    )


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "").lower()


async def _admin_page_context(
    request: Request,
    db: AsyncSession,
    principal: dict[str, Any],
    active: str,
    **values: Any,
) -> dict[str, Any]:
    """Build the shared admin context without coupling page routes to admin.py."""
    from app.routes.admin import build_admin_base_context

    context = await build_admin_base_context(request, db, principal, "agents")
    context.update(values)
    context["agent_admin_active"] = active
    return context


def _html_page(request: Request, template: str, context: dict[str, Any], *, no_store: bool = True) -> HTMLResponse:
    from app.main import templates

    return templates.TemplateResponse(
        request,
        template,
        context,
        headers=NO_STORE_HEADERS if no_store else None,
    )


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


def _text(data: dict[str, Any], name: str, *, required: bool = False, max_length: int = 255) -> str | None:
    raw = data.get(name)
    value = str(raw).strip() if raw is not None else ""
    if required and not value:
        raise HTTPException(status_code=422, detail=f"{name} 必填")
    return value[:max_length] if value else None


def _api_key_scopes(data: dict[str, Any], *, preserve_missing: bool = False) -> tuple[str, ...] | None:
    """Accept simple UI profiles while preserving the explicit API contract."""
    profile = _text(data, "profile", max_length=16)
    if profile:
        try:
            return _API_KEY_SCOPE_PROFILES[profile][1]
        except KeyError as exc:
            raise HTTPException(status_code=422, detail="API Key 用途无效") from exc
    if preserve_missing and "scopes" not in data:
        return None
    scopes = data.get("scopes")
    if isinstance(scopes, str):
        return tuple(item for item in scopes.replace(" ", ",").split(",") if item)
    if scopes is None:
        return None if preserve_missing else ("team.import",)
    return tuple(str(item).strip() for item in scopes if str(item).strip())


def _integer(
    data: dict[str, Any],
    name: str,
    *,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    raw = data.get(name)
    if raw in (None, ""):
        if required:
            raise HTTPException(status_code=422, detail=f"{name} 必填且必须为整数")
        return None
    if isinstance(raw, bool) or isinstance(raw, float):
        raise HTTPException(status_code=422, detail=f"{name} 必须为整数")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{name} 必须为整数") from exc
    if str(raw).strip() not in {str(value), f"+{value}"}:
        raise HTTPException(status_code=422, detail=f"{name} 必须为整数")
    if minimum is not None and value < minimum:
        raise HTTPException(status_code=422, detail=f"{name} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise HTTPException(status_code=422, detail=f"{name} 不能大于 {maximum}")
    return value


def _scaled_decimal(
    data: dict[str, Any],
    name: str,
    *,
    scale: int,
    label: str,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    """Convert a human decimal input into an integer storage unit.

    Admin forms use yuan and percentages, while the database and JSON API keep
    integer minor units and basis points. Values with more than two decimal
    places are rejected instead of silently rounded.
    """
    raw = data.get(name)
    if raw in (None, ""):
        if required:
            raise HTTPException(status_code=422, detail=f"{label}必填")
        return None
    if isinstance(raw, bool):
        raise HTTPException(status_code=422, detail=f"{label}格式不正确")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{label}格式不正确") from exc
    if not value.is_finite():
        raise HTTPException(status_code=422, detail=f"{label}格式不正确")
    scaled = value * scale
    if scaled != scaled.to_integral_value():
        raise HTTPException(status_code=422, detail=f"{label}最多保留两位小数")
    result = int(scaled)
    if minimum is not None and result < minimum:
        raise HTTPException(status_code=422, detail=f"{label}不能小于 {Decimal(minimum) / scale:g}")
    if maximum is not None and result > maximum:
        raise HTTPException(status_code=422, detail=f"{label}不能大于 {Decimal(maximum) / scale:g}")
    return result


def _money_minor(
    data: dict[str, Any],
    *,
    yuan_field: str,
    minor_field: str,
    label: str,
    required: bool = False,
) -> int | None:
    if yuan_field in data:
        return _scaled_decimal(
            data,
            yuan_field,
            scale=100,
            label=label,
            required=required,
            minimum=0,
        )
    return _integer(data, minor_field, required=required, minimum=0)


def _percentage_bps(
    data: dict[str, Any],
    *,
    percent_field: str,
    bps_field: str,
    label: str,
    required: bool = False,
    minimum_bps: int = 0,
    maximum_bps: int | None = None,
) -> int | None:
    if percent_field in data:
        return _scaled_decimal(
            data,
            percent_field,
            scale=100,
            label=label,
            required=required,
            minimum=minimum_bps,
            maximum=maximum_bps,
        )
    return _integer(
        data,
        bps_field,
        required=required,
        minimum=minimum_bps,
        maximum=maximum_bps,
    )


def _days_hours(
    data: dict[str, Any],
    *,
    days_field: str,
    hours_field: str,
    label: str,
    required: bool = False,
    maximum_hours: int | None = None,
) -> int | None:
    if days_field in data:
        return _scaled_decimal(
            data,
            days_field,
            scale=24,
            label=label,
            required=required,
            minimum=1,
            maximum=maximum_hours,
        )
    return _integer(
        data,
        hours_field,
        required=required,
        minimum=1,
        maximum=maximum_hours,
    )


def _duration_hours(
    data: dict[str, Any],
    *,
    value_field: str,
    unit_field: str,
    legacy_days_field: str,
    legacy_hours_field: str,
    label: str,
    required: bool = False,
    maximum_hours: int | None = None,
) -> int | None:
    """Accept a business-facing duration plus unit while preserving old fields."""
    if value_field not in data and unit_field not in data:
        return _days_hours(
            data,
            days_field=legacy_days_field,
            hours_field=legacy_hours_field,
            label=label,
            required=required,
            maximum_hours=maximum_hours,
        )

    raw_unit = (_text(data, unit_field, required=True, max_length=16) or "").lower()
    factors = {"hour": 1, "hours": 1, "day": 24, "days": 24}
    factor = factors.get(raw_unit)
    if factor is None:
        raise HTTPException(status_code=422, detail=f"{label}单位只能选择小时或天")
    maximum_value = maximum_hours // factor if maximum_hours is not None else None
    value = _integer(
        data,
        value_field,
        required=True,
        minimum=1,
        maximum=maximum_value,
    )
    return int(value) * factor


async def _allocate_product_sku(db: AsyncSession) -> str:
    for _ in range(24):
        suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        candidate = f"TEAM-{suffix}"
        exists = (
            await db.execute(select(CardProduct.id).where(CardProduct.sku == candidate))
        ).scalar_one_or_none()
        if exists is None:
            return candidate
    raise HTTPException(status_code=503, detail="暂时无法生成商品 SKU，请稍后重试")


def _boolean(data: dict[str, Any], name: str, default: bool = False) -> bool:
    value = data.get(name, default)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _datetime(value: Any, name: str) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone().replace(tzinfo=None)
        return parsed
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{name} 必须是 ISO 8601 时间") from exc


def _application_dto(item: AgentApplication) -> dict[str, Any]:
    contact_type = getattr(item, "contact_type", None)
    return {
        "id": item.id,
        "reference": f"APP-{item.id:06d}",
        "account_id": item.account_id,
        "username": item.username,
        "email": item.email,
        # 兼容旧前端字段，但不再返回掩码值。
        "email_masked": item.email,
        "contact_type": contact_type,
        "contact_value": getattr(item, "contact_value", None),
        "contact_label": {"qq": "QQ", "wechat": "微信"}.get(contact_type or "", "未填写"),
        "invite_code_id": item.invite_code_id,
        "display_name": item.display_name or item.username,
        "status": item.status,
        "status_label": {"pending": "待审核", "approved": "已通过", "rejected": "已拒绝"}.get(item.status, item.status),
        "reviewed_by": item.reviewed_by,
        "reviewed_at": item.reviewed_at,
        "review_note": item.review_note,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _agent_dto(
    account: Account,
    wallet: AgentWallet | None = None,
    level_name: str | None = None,
    direct_customer_count: int = 0,
) -> dict[str, Any]:
    effective_distribution = bool(getattr(account, "distribution_enabled", False))
    if effective_distribution:
        customer_type = "distributor"
        customer_type_label = "已授权分销"
        customer_type_description = "已获得分销授权，可使用专属分销页面"
    elif account.billing_parent_id is not None:
        customer_type = "direct"
        customer_type_label = "直属客户"
        customer_type_description = "由关联客户提供采购与售后支持"
    else:
        customer_type = "platform"
        customer_type_label = "平台客户"
        customer_type_description = "直接接入平台，暂无直属客户"
    dto = {
        "id": account.id,
        "agent_no": account.agent_no,
        "agent_uuid": account.agent_uuid,
        "username": account.username,
        "display_name": account.display_name or account.username,
        "email": account.email,
        "email_masked": account.email,
        "role": account.role,
        "status": account.status,
        "status_label": {"active": "正常", "pending": "待激活", "disabled": "已停用", "deleted": "已注销"}.get(account.status, account.status),
        "manual_level": account.manual_level,
        "current_level_rank": account.current_level_rank,
        "level_name": level_name or f"L{account.current_level_rank or 0}",
        "customer_type": customer_type,
        "customer_type_label": customer_type_label,
        "customer_type_description": customer_type_description,
        "distribution_enabled": effective_distribution,
        "distribution_status_label": "已授权" if effective_distribution else "未授权",
        "cdk_enabled": bool(getattr(account, "cdk_enabled", False)),
        "direct_customer_count": int(direct_customer_count),
        "total_recharge_amount": int(account.total_recharge_amount or 0),
        "total_consumption_amount": int(account.total_consumption_amount or 0),
        "total_recharge_yuan": minor_to_yuan_display(account.total_recharge_amount),
        "total_consumption_yuan": minor_to_yuan_display(account.total_consumption_amount),
        "billing_parent_id": account.billing_parent_id,
        "session_version": int(account.session_version or 0),
        "created_at": account.created_at,
        "updated_at": account.updated_at,
        "last_login_at": account.last_login_at,
    }
    dto.update({
        "balance_minor": int(wallet.balance if wallet else 0),
        "frozen_minor": int(wallet.frozen_amount if wallet else 0),
        "balance_yuan": minor_to_yuan_display(wallet.balance if wallet else 0),
        "frozen_yuan": minor_to_yuan_display(wallet.frozen_amount if wallet else 0),
    })
    return dto


def _apply_agent_delete_preview(dto: dict[str, Any], descendant_count: int) -> dict[str, Any]:
    blockers: list[str] = []
    if int(dto.get("balance_minor") or 0) != 0 or int(dto.get("frozen_minor") or 0) != 0:
        blockers.append("请先结清可用余额和冻结余额")
    if descendant_count > 0:
        blockers.append(f"仍有 {descendant_count} 个直属下级")
    dto.update({
        "descendant_count": descendant_count,
        "delete_allowed": not blockers,
        "delete_action_label": "删除/注销" if not blockers else "暂不能删除",
        "delete_blocker_label": "；".join(blockers),
    })
    return dto


async def _agent_delete_blockers(db: AsyncSession, account: Account) -> list[str]:
    """Return business records that make a permanent account deletion unsafe."""
    blockers: list[str] = []
    from app.models import CommerceMembership, CommerceQuote, DistributionGrant, CommerceEvent
    if (await db.get(CommerceMembership, account.id) or
        await db.scalar(select(CommerceQuote.id).where(CommerceQuote.account_id == account.id).limit(1)) or
        await db.scalar(select(DistributionGrant.id).where(DistributionGrant.account_id == account.id).limit(1)) or
        await db.scalar(select(CommerceEvent.id).where(CommerceEvent.account_id == account.id).limit(1))):
        blockers.append("账户已有新版会员或分销记录")
    wallet = (
        await db.execute(select(AgentWallet).where(AgentWallet.agent_id == account.id))
    ).scalar_one_or_none()
    if wallet is not None and (
        int(wallet.balance or 0) != 0 or int(wallet.frozen_amount or 0) != 0
    ):
        blockers.append("账户仍有可用或冻结余额")
    if (
        int(account.total_recharge_amount or 0) != 0
        or int(account.total_consumption_amount or 0) != 0
    ):
        blockers.append("账户已有累计充值或采购数据")

    async def count_rows(model: Any, *conditions: Any) -> int:
        result = await db.execute(select(func.count(model.id)).where(*conditions))
        return int(result.scalar_one())

    if await count_rows(WalletLedger, WalletLedger.agent_id == account.id):
        blockers.append("账户已有钱包账本")
    if await count_rows(AgentApplication, AgentApplication.account_id == account.id):
        blockers.append("账户已有申请审核记录")
    if await count_rows(AgentInviteUse, AgentInviteUse.account_id == account.id):
        blockers.append("账户已有邀请码使用记录")
    if await count_rows(AgentInviteCode, AgentInviteCode.agent_id == account.id):
        blockers.append("账户已有已发行邀请码")
    if await count_rows(AgentOrder, AgentOrder.agent_id == account.id):
        blockers.append("账户已有采购订单")
    owned_notice = await count_rows(Announcement, Announcement.owner_agent_id == account.id)
    targeted_notice = any(
        account.id in (target_ids or []) for target_ids in (await db.scalars(
            select(Announcement.target_account_ids)
        )).all()
    )
    if owned_notice or targeted_notice:
        blockers.append("账户已有公告发布或定向接收记录")
    if await count_rows(
        ImportedCdk,
        or_(
            ImportedCdk.owner_agent_id == account.id,
            and_(
                ImportedCdk.redeemed_kind == "agent",
                ImportedCdk.redeemed_account_id == str(account.id),
            ),
        ),
    ):
        blockers.append("账户已有外部卡密导入或兑换记录")
    if await count_rows(Account, Account.billing_parent_id == account.id):
        blockers.append("账户仍有直属下级")
    if await count_rows(
        AgentReferral,
        AgentReferral.agent_id != account.id,
        or_(
            AgentReferral.billing_parent_id == account.id,
            AgentReferral.root_agent_id == account.id,
        ),
    ):
        blockers.append("账户仍在会员网络中作为上级")
    if await count_rows(
        AgentCommissionLedger,
        or_(
            AgentCommissionLedger.from_agent_id == account.id,
            AgentCommissionLedger.to_agent_id == account.id,
        ),
    ):
        blockers.append("账户已有佣金流水")
    if await count_rows(TeamImportTask, TeamImportTask.agent_id == account.id):
        blockers.append("账户已有 Team 导入任务")
    if await count_rows(AgentCodeAllocation, AgentCodeAllocation.agent_id == account.id):
        blockers.append("账户已有卡密交付记录")
    if await count_rows(SeatReservation, SeatReservation.agent_id == account.id):
        blockers.append("账户已有席位占用记录")
    return blockers


async def _admin_account_id(db: AsyncSession, principal: dict[str, Any]) -> int:
    principal_id = principal.get("principal_id")
    if principal_id is not None:
        account = await db.get(Account, int(principal_id))
        if account is not None and account.role == ROLE_SUPER_ADMIN:
            return account.id
    account = (await db.execute(
        select(Account).where(Account.role == ROLE_SUPER_ADMIN, Account.status == STATUS_ACTIVE).order_by(Account.id)
    )).scalars().first()
    if account is None:
        raise HTTPException(status_code=409, detail="缺少可用于归属系统凭据的超级管理员账号")
    return account.id


# Application routes precede /agents/{agent_id}, so the static segment cannot be
# consumed as a dynamic integer path.
@router.get("/agents/applications")
async def list_applications(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    q: str | None = None,
    application_status: str | None = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = []
    if application_status:
        filters.append(AgentApplication.status == application_status)
    if q:
        pattern = f"%{q.strip()}%"
        filters.append(or_(
            AgentApplication.email.ilike(pattern),
            AgentApplication.username.ilike(pattern),
            AgentApplication.display_name.ilike(pattern),
            AgentApplication.contact_value.ilike(pattern),
        ))
    total = int((await db.execute(select(func.count(AgentApplication.id)).where(*filters))).scalar_one())
    items = list((await db.execute(
        select(AgentApplication).where(*filters).order_by(AgentApplication.created_at.desc(), AgentApplication.id.desc())
        .offset((page - 1) * per_page).limit(per_page)
    )).scalars().all())
    dto = [_application_dto(item) for item in items]
    auto_review_enabled = await agent_registration_service.auto_review_enabled(db)
    pagination = {"current_page": page, "per_page": per_page, "total": total, "total_pages": max(1, (total + per_page - 1) // per_page)}
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "agents")
        counts = {
            key: int((await db.execute(select(func.count(AgentApplication.id)).where(AgentApplication.status == key))).scalar_one())
            for key in ("pending", "approved", "rejected")
        }
        context.update({
            "applications": dto,
            "application_stats": [
                {"label": "待审核", "value": counts["pending"]},
                {"label": "已通过", "value": counts["approved"]},
                {"label": "已拒绝", "value": counts["rejected"]},
            ],
            "filters": {"q": q or "", "status": application_status or ""},
            "pagination": pagination,
            "auto_review_enabled": auto_review_enabled,
        })
        return templates.TemplateResponse(request, "admin/agents/applications.html", context, headers=NO_STORE_HEADERS)
    return _json({
        "items": dto,
        "pagination": pagination,
        "auto_review_enabled": auto_review_enabled,
    }, no_store=True)


@router.post("/agents/applications/auto-review")
async def update_application_auto_review(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    enabled = _boolean(data, "enabled")
    label = "开启" if enabled else "关闭"
    enrich_audit_context(
        target_type="setting",
        target_id=AGENT_APPLICATION_AUTO_REVIEW_SETTING,
        message=f"{label}会员申请自动审核",
        details={"enabled": enabled, "operator_id": principal.get("principal_id")},
    )
    if not await settings_service.update_setting(
        db,
        AGENT_APPLICATION_AUTO_REVIEW_SETTING,
        "true" if enabled else "false",
    ):
        raise HTTPException(status_code=500, detail="自动审核设置保存失败")
    message = "自动审核已开启，新申请验证通过后将自动批准" if enabled else "自动审核已关闭，新申请将进入人工审核队列"
    return _json({"success": True, "enabled": enabled, "message": message}, no_store=True)


@router.get("/agents/applications/{application_id}")
async def application_detail(
    application_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    item = await db.get(AgentApplication, application_id)
    if item is None:
        raise HTTPException(status_code=404, detail="会员申请不存在")
    account = await db.get(Account, item.account_id) if item.account_id else None
    application = {**_application_dto(item), "email": item.email}
    account_dto = _agent_dto(account) if account else None
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "agents")
        context.update({"application": application, "account": account_dto})
        return templates.TemplateResponse(
            request,
            "admin/agents/application_detail.html",
            context,
            headers=NO_STORE_HEADERS,
        )
    return _json({"application": application, "account": account_dto}, no_store=True)


@router.post("/agents/applications/{application_id}/approve")
async def approve_application(
    application_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    note = _text(data, "note", max_length=1000)
    enrich_audit_context(target_type="agent_application", target_id=application_id, message="审核通过会员申请")
    try:
        account = await agent_registration_service.approve_application(
            db, application_id, reviewed_by=principal.get("principal_id"), note=note,
        )
        item = await db.get(AgentApplication, application_id)
        enrich_audit_context(target_type="agent", target_id=account.id, details={"application_id": application_id})
        mail_sent = False
        if item is not None:
            try:
                await mail_service.send_application_result(
                    item.email,
                    approved=True,
                    display_name=item.display_name or item.username or account.display_name or account.username,
                    login_url="https://team.gptshop.xyz/agent/login",
                    db=db,
                )
                mail_sent = True
            except Exception:
                logger.exception("发送会员审核通过通知失败: application_id=%s", application_id)
        message = "会员申请已通过，通知邮件已发送" if mail_sent else "会员申请已通过；通知邮件发送失败，请检查 SMTP 配置"
        return _json({"success": True, "message": message, "agent_id": account.id, "mail_sent": mail_sent}, no_store=True)
    except InviteError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/agents/applications/{application_id}/reject")
async def reject_application(
    application_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    reason = _text(data, "reason", max_length=1000) or _text(data, "note", max_length=1000)
    if not reason:
        raise HTTPException(status_code=422, detail="请填写拒绝原因")
    enrich_audit_context(target_type="agent_application", target_id=application_id, message="拒绝会员申请")
    try:
        item = await agent_registration_service.reject_application(
            db, application_id, reason, reviewed_by=principal.get("principal_id"),
        )
        mail_sent = False
        try:
            await mail_service.send_application_result(
                item.email,
                approved=False,
                display_name=item.display_name or item.username or "会员申请人",
                reason=reason,
                login_url="https://team.gptshop.xyz/agent/login",
                db=db,
            )
            mail_sent = True
        except Exception:
            logger.exception("发送会员审核拒绝通知失败: application_id=%s", application_id)
        message = "会员申请已拒绝，通知邮件已发送" if mail_sent else "会员申请已拒绝；通知邮件发送失败，请检查 SMTP 配置"
        return _json({"success": True, "message": message, "mail_sent": mail_sent}, no_store=True)
    except InviteError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/agents")
async def list_agents(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    q: str | None = None,
    agent_status: str | None = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = [Account.role == ROLE_AGENT]
    if agent_status:
        filters.append(Account.status == agent_status)
    else:
        filters.append(Account.status != "deleted")
    if q:
        filters.append(or_(*(column.icontains(q.strip(), autoescape=True) for column in
            (Account.username, Account.email, Account.display_name, Account.agent_no, Account.agent_uuid))))
    total = int((await db.execute(select(func.count(Account.id)).where(*filters))).scalar_one())
    accounts = list((await db.execute(
        select(Account).where(*filters).options(selectinload(Account.wallet)).order_by(Account.created_at.desc(), Account.id.desc())
        .offset((page - 1) * per_page).limit(per_page)
    )).scalars().all())
    level_names = {row.rank: row.name for row in (await db.execute(select(AgentLevel))).scalars().all()}
    account_ids = [int(item.id) for item in accounts]
    child_counts = {
        int(parent_id): int(child_count or 0)
        for parent_id, child_count in (await db.execute(
            select(Account.billing_parent_id, func.count(Account.id))
            .where(
                Account.billing_parent_id.in_(account_ids),
                Account.status != "deleted",
            )
            .group_by(Account.billing_parent_id)
        )).all()
        if parent_id is not None
    } if account_ids else {}
    items = [
        _apply_agent_delete_preview(
            _agent_dto(
                item,
                item.wallet,
                level_names.get(item.current_level_rank),
                child_counts.get(int(item.id), 0),
            ),
            child_counts.get(int(item.id), 0),
        )
        for item in accounts
    ]
    from app.services.admin_account_summary import account_pricing_projection, account_summary
    projections = await account_pricing_projection(db, accounts)
    for item in items:
        item.update(projections[item["id"]])
    summary = await account_summary(db, keyword=q)
    pagination = {"current_page": page, "per_page": per_page, "total": total, "total_pages": max(1, (total + per_page - 1) // per_page)}
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "agents")
        active = int((await db.execute(select(func.count(Account.id)).where(Account.role == ROLE_AGENT, Account.status == "active"))).scalar_one())
        pending = int((await db.execute(select(func.count(AgentApplication.id)).where(AgentApplication.status == "pending"))).scalar_one())
        context.update({
            "agents": items,
            "levels": list((await db.execute(select(AgentLevel).order_by(AgentLevel.rank))).scalars().all()),
            "admin_stats": [{"label": "会员总数", "value": total}, {"label": "正常会员", "value": active}, {"label": "待审核", "value": pending}],
            "filters": {"q": q or "", "status": agent_status or ""},
            "pagination": pagination,
        })
        return templates.TemplateResponse(request, "admin/agents/index.html", context, headers=NO_STORE_HEADERS)
    return _json({"items": items, "pagination": pagination, "account_stats": summary}, no_store=True)


@router.post("/agents")
async def create_agent(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    username = _text(data, "username", required=True, max_length=128)
    email = (_text(data, "email", required=True, max_length=255) or "").lower()
    password = _text(data, "password", required=True, max_length=1024) or ""
    if len(password) < 8:
        raise HTTPException(status_code=422, detail="password 至少需要 8 个字符")
    if "@" not in email:
        raise HTTPException(status_code=422, detail="email 格式无效")
    try:
        relationship = await agent_registration_service.child_relationship(
            db, _integer(data, "billing_parent_id", minimum=1),
        )
    except InviteError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    account = Account(
        agent_no=await allocate_agent_no(db),
        username=username,
        email=email,
        password_hash=auth_service.hash_password(password),
        role=ROLE_AGENT,
        status="active",
        display_name=_text(data, "display_name", max_length=255) or username,
        email_verified_at=get_now(),
        session_version=1,
        billing_parent_id=relationship[0],
    )
    db.add(account)
    try:
        await db.flush()
        await agent_registration_service.provision_account(db, account, relationship)
        await db.commit()
    except InviteError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="用户名或邮箱已存在") from exc
    enrich_audit_context(target_type="agent", target_id=account.id, target_label=account.display_name, message="管理员创建会员")
    return _json({"success": True, "message": "会员已创建", "agent_id": account.id}, status_code=201, no_store=True)


@router.get("/agents/{agent_id}")
async def agent_detail(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = (await db.execute(
        select(Account).where(Account.id == agent_id, Account.role == ROLE_AGENT).options(selectinload(Account.wallet))
    )).scalar_one_or_none()
    if account is None:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    level = (await db.execute(select(AgentLevel).where(AgentLevel.rank == account.current_level_rank))).scalar_one_or_none()
    recent_orders = list((await db.execute(
        select(AgentOrder).where(AgentOrder.agent_id == agent_id)
        .options(selectinload(AgentOrder.items).selectinload(AgentOrderItem.product))
        .order_by(AgentOrder.created_at.desc()).limit(10)
    )).scalars().all())
    direct_descendants = int((await db.execute(
        select(func.count(Account.id)).where(
            Account.billing_parent_id == agent_id,
            Account.status != "deleted",
        )
    )).scalar_one())
    parent = await db.get(Account, account.billing_parent_id) if account.billing_parent_id else None
    item = _agent_dto(account, account.wallet, level.name if level else None, direct_descendants)
    from app.services.admin_account_summary import account_pricing_projection
    item.update((await account_pricing_projection(db, [account]))[account.id])
    _apply_agent_delete_preview(item, direct_descendants)
    item.update({
        "direct_descendant_count": direct_descendants,
        "direct_parent_label": (
            f"{parent.display_name or parent.username} · {parent.agent_no or f'会员 #{parent.id}'}"
            if parent else "平台直属"
        ),
    })
    order_dto = [{
        "id": row.id, "order_no": f"ORD-{row.id:08d}", "total_amount": int(row.total_amount or 0),
        "total_amount_yuan": minor_to_yuan_display(row.total_amount),
        "refunded_amount": int(row.refunded_amount or 0), "status": row.status,
        "status_label": _order_payment_status_label(row),
        "product_name": ", ".join(item.product.name for item in row.items if item.product is not None) or "—",
        "quantity": sum(int(order_item.quantity or 0) for order_item in row.items), "created_at": row.created_at,
    } for row in recent_orders]
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "agents")
        context.update({"agent": item, "recent_orders": order_dto, "levels": list((await db.execute(select(AgentLevel).order_by(AgentLevel.rank))).scalars().all())})
        return templates.TemplateResponse(request, "admin/agents/detail.html", context, headers=NO_STORE_HEADERS)
    from app.services.wallet_refund_advice import wallet_refund_advice
    return _json({"agent": item, "recent_orders": order_dto,
                 "refund_advice": await wallet_refund_advice(db, agent_id)}, no_store=True)


@router.get("/agents/{agent_id}/refund-advice")
async def agent_refund_advice(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    from app.services.wallet_refund_advice import wallet_refund_advice
    return _json(await wallet_refund_advice(db, agent_id), no_store=True)


async def _assert_reviewed_account(db: AsyncSession, account: Account) -> None:
    # Both status endpoints and the generic editor use this guard; disabling a
    # pending account must not create a route around application approval.
    latest = (await db.execute(select(AgentApplication.status).where(
        AgentApplication.account_id == account.id,
    ).order_by(AgentApplication.id.desc()).limit(1))).scalar_one_or_none()
    if account.status not in {"active", "disabled", "suspended"} or latest in {"pending", "rejected"}:
        raise HTTPException(status_code=409, detail="未通过审核的账号不能直接启停，请通过申请审核完成开户")


@router.post("/agents/{agent_id}")
@router.patch("/agents/{agent_id}")
async def update_agent_profile(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Update only fields represented by the Account model; there is no fake permissions API."""
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    data = await _payload(request)
    from app.services.commerce_v3 import commerce_v3
    if "distribution_enabled" in data and await commerce_v3.uses_rules(db):
        raise HTTPException(status_code=409, detail="请通过平台分销权限操作授予或撤销资格")
    if "status" in data or "distribution_enabled" in data or "cdk_enabled" in data:
        await _assert_reviewed_account(db, account)
    changed = False
    if "display_name" in data:
        account.display_name = _text(data, "display_name", max_length=255) or account.username
        changed = True
    if "email" in data:
        email = (_text(data, "email", required=True, max_length=255) or "").lower()
        if "@" not in email:
            raise HTTPException(status_code=422, detail="email 格式无效")
        duplicate = (await db.execute(select(Account.id).where(Account.email == email, Account.id != agent_id))).scalar_one_or_none()
        if duplicate is not None:
            raise HTTPException(status_code=409, detail="邮箱已存在")
        account.email = email
        changed = True
    if "status" in data:
        new_status = (_text(data, "status", required=True, max_length=32) or "").lower()
        if new_status not in {"active", "disabled"}:
            raise HTTPException(status_code=422, detail="status 只能是 active 或 disabled")
        if account.status != new_status:
            account.status = new_status
            account.session_version = int(account.session_version or 0) + 1
            changed = True
    if "distribution_enabled" in data:
        new_distribution = _boolean(data, "distribution_enabled")
        if bool(account.distribution_enabled) != new_distribution:
            account.distribution_enabled = new_distribution
            changed = True
        # The channel link is built from the public agent number, so granting
        # distribution to a legacy row without one would leave the专属兑换页
        # unreachable. Allocate it once, on first grant.
        if new_distribution and not account.agent_no:
            account.agent_no = await allocate_agent_no(db)
            changed = True
        from app.services.commerce_v3 import commerce_v3
        from app.models import DistributionGrant
        if await commerce_v3.uses_rules(db):
            grant = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == account.id))
            if grant is None and new_distribution:
                grant = DistributionGrant(account_id=account.id, active=True, can_delegate=False,
                    remaining_depth=1, max_markup_bps=0, version=1)
                db.add(grant)
            elif grant is not None:
                grant.active = new_distribution
                grant.version += 1
            account.session_version = int(account.session_version or 0) + 1
            changed = True
    if "cdk_enabled" in data:
        new_cdk = _boolean(data, "cdk_enabled")
        if bool(account.cdk_enabled) != new_cdk:
            account.cdk_enabled = new_cdk
            changed = True
    if not changed:
        raise HTTPException(status_code=422, detail="没有可更新的资料字段")
    account.updated_at = get_now()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="会员资料已存在冲突") from exc
    enrich_audit_context(target_type="agent", target_id=agent_id, message="更新会员资料")
    if _wants_html(request):
        return _json({"success": True, "message": "会员资料已更新", "redirect": f"/admin/agents/{agent_id}"}, no_store=True)
    return _json({"success": True, "message": "会员资料已更新", "agent": _agent_dto(account)}, no_store=True)


@router.post("/agents/{agent_id}/disable")
async def disable_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    await _assert_reviewed_account(db, account)
    if account.status == "disabled":
        return _json({"success": True, "message": "会员已处于停用状态"}, no_store=True)
    account.status = "disabled"
    account.session_version = int(account.session_version or 0) + 1
    account.updated_at = get_now()
    await db.commit()
    enrich_audit_context(target_type="agent", target_id=agent_id, message="停用会员并失效会话")
    return _json({"success": True, "message": "会员已停用，现有会话已失效"}, no_store=True)


@router.post("/agents/{agent_id}/enable")
async def enable_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    await _assert_reviewed_account(db, account)
    if account.status == "active":
        return _json({"success": True, "message": "会员已处于正常状态"}, no_store=True)
    account.status = "active"
    account.session_version = int(account.session_version or 0) + 1
    account.updated_at = get_now()
    await db.commit()
    enrich_audit_context(target_type="agent", target_id=agent_id, message="重新启用会员")
    return _json({"success": True, "message": "会员已重新启用，可以正常登录"}, no_store=True)


@router.post("/agents/{agent_id}/delete")
async def delete_agent(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    blockers = await _agent_delete_blockers(db, account)
    if blockers:
        wallet = (await db.execute(
            select(AgentWallet).where(AgentWallet.agent_id == account.id)
        )).scalar_one_or_none()
        archive_blockers: list[str] = []
        if wallet is not None and (
            int(wallet.balance or 0) != 0 or int(wallet.frozen_amount or 0) != 0
        ):
            archive_blockers.append("请先将可用余额和冻结余额结清为 0")
        child_count = int((await db.execute(
            select(func.count(Account.id)).where(
                Account.billing_parent_id == account.id,
                Account.status != "deleted",
            )
        )).scalar_one())
        if child_count:
            archive_blockers.append(f"仍有 {child_count} 个直属下级，请先调整其直属上级")
        if archive_blockers:
            raise HTTPException(
                status_code=409,
                detail=f"该会员暂不能注销：{'；'.join(archive_blockers)}。订单、账本等历史数据不要求清空。",
            )

        account_label = account.display_name or account.username
        token = secrets.token_hex(6)
        account.status = "deleted"
        account.username = f"deleted_{agent_id}_{token}"
        account.email = f"deleted-{agent_id}-{token}@invalid.local"
        account.display_name = f"已注销会员 · {account_label}"
        account.password_hash = auth_service.hash_password(secrets.token_urlsafe(32))
        account.session_version = int(account.session_version or 0) + 1
        account.updated_at = get_now()
        await db.execute(
            AgentInviteCode.__table__.update()
            .where(AgentInviteCode.agent_id == agent_id, AgentInviteCode.status == "active")
            .values(status="disabled", revoked_at=get_now(), updated_at=get_now())
        )
        await db.execute(
            ApiKey.__table__.update()
            .where(ApiKey.agent_id == agent_id, ApiKey.status == "active")
            .values(status="revoked", revoked_at=get_now())
        )
        await db.commit()
        enrich_audit_context(
            target_type="agent",
            target_id=agent_id,
            target_label=account_label,
            message="注销会员账号并保留历史业务记录",
            details={"preserved_records": blockers},
        )
        return _json(
            {"success": True, "message": "会员已注销，历史订单和账本已保留", "redirect": "/admin/agents"},
            no_store=True,
        )
    account_label = account.display_name or account.username
    enrich_audit_context(
        target_type="agent",
        target_id=agent_id,
        target_label=account_label,
        message="永久删除空会员账号",
    )
    try:
        # Empty newly provisioned agents also have their own referral row.
        # Remove that row first: its root may reference the same account with
        # a restrictive FK. Business/descendant references were checked above.
        await db.execute(delete(AgentReferral).where(AgentReferral.agent_id == agent_id))
        await db.execute(
            delete(Account).where(Account.id == agent_id, Account.role == ROLE_AGENT)
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="该会员仍有关联业务记录，不能删除；可改为停用会员。",
        ) from exc
    return _json(
        {"success": True, "message": "空会员账号已删除", "redirect": "/admin/agents"},
        no_store=True,
    )


@router.post("/agents/{agent_id}/reset-password")
async def reset_agent_password(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    password = _text(data, "new_password", required=True, max_length=1024) or ""
    if len(password) < 8:
        raise HTTPException(status_code=422, detail="new_password 至少需要 8 个字符")
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    password_hash = auth_service.hash_password(password)
    if not auth_service.verify_password(password, password_hash):
        raise HTTPException(status_code=500, detail="密码安全处理失败，请稍后重试")
    account.password_hash = password_hash
    account.must_change_password = False
    account.session_version = int(account.session_version or 0) + 1
    account.updated_at = get_now()
    await db.commit()
    from app.routes.agent_auth import clear_login_attempts_for_account
    clear_login_attempts_for_account(account.username, account.email)
    enrich_audit_context(target_type="agent", target_id=agent_id, message="重置会员密码并失效会话")
    return _json({"success": True, "message": "密码已重置，可立即使用新密码登录；现有会话已失效"}, no_store=True)


@router.post("/agents/{agent_id}/session-version")
async def invalidate_agent_sessions(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    account.session_version = int(account.session_version or 0) + 1
    account.updated_at = get_now()
    await db.commit()
    enrich_audit_context(target_type="agent", target_id=agent_id, message="失效会员全部会话")
    return _json({"success": True, "message": "会员会话已失效", "session_version": account.session_version}, no_store=True)


@router.get("/agents/{agent_id}/balance")
async def get_agent_balance(
    agent_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    wallet = (await db.execute(select(AgentWallet).where(AgentWallet.agent_id == agent_id))).scalar_one_or_none()
    if wallet is None:
        raise HTTPException(status_code=404, detail="会员钱包不存在")
    enrich_audit_context(target_type="agent_wallet", target_id=wallet.id, details={"agent_id": agent_id})
    return _json({"amount_minor": wallet.balance, "frozen_minor": wallet.frozen_amount}, no_store=True)


@router.post("/agents/{agent_id}/balance")
async def adjust_agent_balance(
    agent_id: int,
    request: Request,
    idempotency_header: str | None = Header(None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    if "amount_yuan" in data:
        amount = _scaled_decimal(data, "amount_yuan", scale=100, label="调账金额", required=True)
    else:
        # Keep the JSON/API minor-unit field compatible for existing clients.
        amount = _integer(data, "amount", required=True)
    key = (idempotency_header or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="系统操作编号缺失，请刷新页面后重试")
    if len(key) < 8 or len(key) > 200:
        raise HTTPException(status_code=422, detail="系统操作编号无效，请刷新页面后重试")
    description = _text(data, "description", max_length=255)
    if not description:
        raise HTTPException(status_code=422, detail="必须填写调账原因")
    if not amount:
        raise HTTPException(status_code=422, detail="调账金额不能为零")
    reason_code = _text(data, "reason_code", max_length=40) or "manual"
    if reason_code not in {"manual", "negative_markup_recovery", "direct_referral_correction"}:
        raise HTTPException(status_code=422, detail="调账原因类型无效")
    if reason_code == "negative_markup_recovery" and amount > 0:
        raise HTTPException(status_code=422, detail="负加价补扣必须为扣减金额")
    order_id = _integer(data, "order_id", minimum=1) if data.get("order_id") not in (None, "") else None
    if reason_code != "manual" and order_id is None:
        raise HTTPException(status_code=422, detail="历史补账必须关联原始订单")
    actor_id = int(principal["principal_id"])
    event_key = f"wallet:admin:{key}"
    facts = {"actor_id": actor_id, "amount_minor": amount, "reason": description,
             "reason_code": reason_code, "order_id": order_id,
             "batch_id": _text(data, "batch_id", max_length=64) or None}
    enrich_audit_context(target_type="agent_wallet", target_id=agent_id, message="管理员余额调账", details={"amount": amount, "ledger_type": "admin_adjust"})
    # Authentication performed a read on this shared session. End that implicit
    # transaction before invoking the commerce service's explicit transaction.
    await db.rollback()
    try:
        async with _refund_transaction(db):
            if await db.get(Account, agent_id) is None:
                raise HTTPException(404, "会员不存在")
            if order_id and await db.get(AgentOrder, order_id) is None:
                raise HTTPException(404, "关联订单不存在")
            old = await db.scalar(select(WalletLedger).where(WalletLedger.idempotency_key == f"admin:{key}"))
            event = await db.scalar(select(CommerceEvent).where(CommerceEvent.event_key == event_key))
            if old:
                if (old.agent_id != agent_id or old.amount != amount or old.description != description
                        or old.reference_id != str(actor_id) or old.ledger_type != "admin_adjust"
                        or (event and any(event.payload.get(k) != v for k, v in facts.items()))
                        or (not event and (reason_code != "manual" or order_id or facts["batch_id"]))):
                    raise HTTPException(409, "相同操作编号对应不同调账内容")
                ledger = old
            else:
                ledger = await agent_commerce_service._adjust_wallet(
                    db, agent_id=agent_id, amount=amount, ledger_type="admin_adjust",
                    idempotency_key=f"admin:{key}", reference_type="admin_adjust",
                    reference_id=actor_id, description=description)
                db.add(CommerceEvent(account_id=agent_id, event_key=event_key, kind="wallet_adjusted",
                    payload={**facts, "ledger_id": ledger.id, "balance_before": ledger.balance_before,
                             "balance_after": ledger.balance_after}))
            balance = ledger.balance_after
            ledger_id = ledger.id
    except CommerceError as exc:
        raise HTTPException(400, {"error_code": exc.code, "error": exc.message}) from exc
    return _json({"success": True, "message": "余额调账完成", "balance_minor": balance,
        "balance_yuan": minor_to_yuan_display(balance), "ledger_id": ledger_id,
        "idempotent": old is not None}, no_store=True)


@router.post("/agents/{agent_id}/manual-level")
async def set_manual_level(
    agent_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    rank = _integer(data, "rank", minimum=0)
    account = await db.get(Account, agent_id)
    if account is None or account.role != ROLE_AGENT:
        raise HTTPException(status_code=404, detail="会员账号不存在")
    levels = list((await db.execute(select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank))).scalars().all())
    if rank is not None and not any(level.rank == rank for level in levels):
        raise HTTPException(status_code=422, detail="指定等级不存在")
    previous = int(account.current_level_rank or 0)
    account.manual_level = rank
    from app.services.commerce_v3 import commerce_v3
    new_rank = (await commerce_v3.rank(db, account))["rank"]
    if await commerce_v3.uses_rules(db):
        member = await commerce_v3.member(db, account)
        days = _integer(data, "valid_days", minimum=1) or 30
        if days > 365:
            raise HTTPException(status_code=422, detail="人工等级有效期最多 365 天")
        member.manual_until = get_now() + timedelta(days=days) if rank is not None else None
        new_rank = (await commerce_v3.rank(db, account))["rank"]
    account.current_level_rank = new_rank
    db.add(AgentLevelHistory(
        agent_id=agent_id,
        level_id=next((level.id for level in levels if level.rank == new_rank), None),
        previous_rank=previous,
        new_rank=new_rank,
        source="manual" if rank is not None else "manual_clear",
        reference_type="super_admin",
        reference_id=str(principal.get("principal_id") or "legacy-admin"),
    ))
    await db.commit()
    message = "人工会员等级已更新" if rank is not None else "已恢复自动会员等级"
    enrich_audit_context(target_type="agent", target_id=agent_id, message=message, details={"previous_rank": previous, "new_rank": new_rank})
    return _json({"success": True, "message": message, "manual_level": rank, "current_level_rank": new_rank}, no_store=True)


async def _recompute_automatic_agent_levels(db: AsyncSession, *, source: str = "level_config") -> int:
    levels = list((await db.execute(
        select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank)
    )).scalars().all())
    accounts = list((await db.execute(
        select(Account).where(Account.role == ROLE_AGENT, Account.manual_level.is_(None))
    )).scalars().all())
    changed = 0
    from app.services.commerce_v3 import commerce_v3
    for account in accounts:
        previous = int(account.current_level_rank or 0)
        new_rank = (await commerce_v3.rank(db, account))["rank"]
        if new_rank == previous:
            continue
        account.current_level_rank = new_rank
        db.add(AgentLevelHistory(
            agent_id=account.id,
            level_id=next((level.id for level in levels if level.rank == new_rank), None),
            previous_rank=previous,
            new_rank=new_rank,
            source=source,
            reference_type="agent_level_config",
            reference_id="global",
        ))
        changed += 1
    return changed


@router.get("/agent-levels")
async def list_agent_levels(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    levels = list((await db.execute(select(AgentLevel).order_by(AgentLevel.rank))).scalars().all())
    items = [{"id": row.id, "rank": row.rank, "name": row.name, "display_name": (str(row.name or "").replace("代理", "会员") or f"L{int(row.rank)} 会员"), "discount_bps": row.discount_bps, "enabled": bool(row.enabled), "recharge_threshold": row.recharge_threshold, "consumption_threshold": row.consumption_threshold, "created_at": row.created_at, "updated_at": row.updated_at} for row in levels]
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "agents")
        for item in items:
            item.update({
                "sort_order": item["rank"],
                "requirement_label": (
                    "注册审核通过后自动获得"
                    if int(item["rank"]) == 0 else
                    f"成长值达到 {minor_to_yuan_display(item['consumption_threshold'])}"
                ),
                "status": "active" if item["enabled"] else "disabled",
                "status_label": "启用" if item["enabled"] else "停用",
            })
        context.update({"levels": items, "level_stats": [{"label": "等级数", "value": len(items)}]})
        return templates.TemplateResponse(request, "admin/agent_levels/index.html", context, headers=NO_STORE_HEADERS)
    return _json({"items": items}, no_store=True)


@router.post("/agent-levels")
async def create_agent_level(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    baseline = (await db.execute(select(AgentLevel).where(AgentLevel.rank == 0))).scalar_one_or_none()
    if baseline is None:
        db.add(AgentLevel(
            rank=0,
            name="新手会员",
            discount_bps=10000,
            recharge_threshold=0,
            consumption_threshold=0,
            enabled=True,
        ))
        await db.flush()
    rank = _integer(data, "rank", minimum=0)
    if rank is None:
        max_rank = (await db.execute(select(func.max(AgentLevel.rank)))).scalar_one_or_none()
        rank = int(max_rank if max_rank is not None else -1) + 1
    recharge_minor_field = "recharge_threshold" if "recharge_threshold" in data else "requirement_minor"
    recharge_threshold = _money_minor(
        data,
        yuan_field="recharge_threshold_yuan",
        minor_field=recharge_minor_field,
        label="累计充值门槛",
    )
    consumption_threshold = _money_minor(
        data,
        yuan_field="consumption_threshold_yuan",
        minor_field="consumption_threshold",
        label="累计消费门槛",
    )
    discount_bps = _percentage_bps(
        data,
        percent_field="discount_percent",
        bps_field="discount_bps",
        label="拿货价比例",
        minimum_bps=1,
        maximum_bps=10000,
    )
    if rank == 0:
        raise HTTPException(status_code=409, detail="新手会员等级已由系统内置，无需重复创建")
    if int(consumption_threshold or 0) <= 0:
        raise HTTPException(status_code=422, detail="晋升等级的成长值门槛必须大于 0")
    level = AgentLevel(
        rank=rank,
        name=_text(data, "name", required=True, max_length=64),
        discount_bps=discount_bps if discount_bps is not None else 10000,
        enabled=_boolean(data, "enabled", True),
        recharge_threshold=recharge_threshold if recharge_threshold is not None else 0,
        consumption_threshold=consumption_threshold if consumption_threshold is not None else 0,
    )
    db.add(level)
    try:
        await db.flush()
        changed_agents = await _recompute_automatic_agent_levels(db)
        await db.commit()
        await db.refresh(level)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="等级 rank 已存在") from exc
    enrich_audit_context(target_type="agent_level", target_id=level.id, message="创建会员等级", details={"rank": rank})
    return _json({"success": True, "message": "等级已创建并重新计算自动等级", "id": level.id, "changed_agents": changed_agents}, status_code=201, no_store=True)


@router.get("/agent-levels/{level_id}")
async def get_agent_level(level_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(AgentLevel, level_id)
    if row is None:
        raise HTTPException(status_code=404, detail="等级不存在")
    return _json({"id": row.id, "rank": row.rank, "name": row.name, "discount_bps": row.discount_bps, "enabled": bool(row.enabled), "recharge_threshold": row.recharge_threshold, "consumption_threshold": row.consumption_threshold}, no_store=True)


@router.put("/agent-levels/{level_id}", include_in_schema=False)
@router.post("/agent-levels/{level_id}", include_in_schema=False)
@router.patch("/agent-levels/{level_id}")
async def update_agent_level(level_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(AgentLevel, level_id)
    if row is None:
        raise HTTPException(status_code=404, detail="等级不存在")
    data = await _payload(request)
    if "rank" in data:
        raise HTTPException(status_code=422, detail="等级顺序由系统自动维护，不能手动修改")
    if "name" in data:
        row.name = _text(data, "name", required=True, max_length=64)
    if "recharge_threshold_yuan" in data or "recharge_threshold" in data or "requirement_minor" in data:
        recharge_minor_field = "recharge_threshold" if "recharge_threshold" in data else "requirement_minor"
        row.recharge_threshold = int(_money_minor(
            data,
            yuan_field="recharge_threshold_yuan",
            minor_field=recharge_minor_field,
            label="累计充值门槛",
            required=True,
        ))
    if "consumption_threshold_yuan" in data or "consumption_threshold" in data:
        row.consumption_threshold = int(_money_minor(
            data,
            yuan_field="consumption_threshold_yuan",
            minor_field="consumption_threshold",
            label="累计消费门槛",
            required=True,
        ))
    if "discount_percent" in data or "discount_bps" in data:
        row.discount_bps = int(_percentage_bps(
            data,
            percent_field="discount_percent",
            bps_field="discount_bps",
            label="拿货价比例",
            required=True,
            minimum_bps=1,
            maximum_bps=10000,
        ))
    if "enabled" in data:
        row.enabled = _boolean(data, "enabled")
    if int(row.rank) == 0:
        if (
            int(row.discount_bps or 0) != 10000
            or int(row.recharge_threshold or 0) != 0
            or int(row.consumption_threshold or 0) != 0
            or not bool(row.enabled)
        ):
            raise HTTPException(status_code=422, detail="新手会员必须保持 100% 采购价、零门槛并启用")
    elif int(row.consumption_threshold or 0) <= 0:
        raise HTTPException(status_code=422, detail="晋升等级的成长值门槛必须大于 0")
    try:
        await db.flush()
        changed_agents = await _recompute_automatic_agent_levels(db)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="等级 rank 已存在") from exc
    enrich_audit_context(target_type="agent_level", target_id=level_id, message="更新会员等级")
    return _json({"success": True, "message": "等级已更新并重新计算自动等级", "changed_agents": changed_agents}, no_store=True)


@router.delete("/agent-levels/{level_id}")
@router.post("/agent-levels/{level_id}/delete")
async def delete_agent_level(level_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(AgentLevel, level_id)
    if row is None:
        raise HTTPException(status_code=404, detail="等级不存在")
    if int(row.rank) == 0:
        raise HTTPException(status_code=409, detail="系统内置的新手会员等级不能删除")
    in_use = int((await db.execute(select(func.count(Account.id)).where(or_(Account.manual_level == row.rank, Account.current_level_rank == row.rank)))).scalar_one())
    if in_use:
        raise HTTPException(status_code=409, detail="等级仍被会员账号使用，不能删除")
    await db.delete(row)
    await db.commit()
    enrich_audit_context(target_type="agent_level", target_id=level_id, message="删除会员等级")
    return _json({"success": True, "message": "等级已删除"}, no_store=True)


PRODUCT_WARRANTY_FIELDS = (
    "redemption_policy", "max_redemptions", "max_bindings", "warranty_start_mode",
    "warranty_duration_hours", "activation_window_hours",
)


def _apply_product_warranty(row: CardProduct, data: dict[str, Any]) -> None:
    """Validate explicit product rules; existing issued cards keep their snapshots."""
    from app.services.multi_account_warranty import validate_product_policy
    previous = getattr(row, "redemption_policy", None) or "standard"
    policy = str(data.get("redemption_policy", previous) or "").strip()
    if policy not in {"standard", "multi_account"}:
        raise HTTPException(422, "商品兑换规则不正确")
    row.redemption_policy = policy
    if policy == "standard":
        for key in PRODUCT_WARRANTY_FIELDS[1:]:
            setattr(row, key, None)
        return
    if (previous != "multi_account" or row.id is None) and "max_redemptions" not in data:
        raise HTTPException(422, "请明确填写每卡兑换次数，null 表示不限次数")
    for key in PRODUCT_WARRANTY_FIELDS[1:]:
        if key not in data:
            continue
        value = data[key]
        if key == "warranty_start_mode":
            setattr(row, key, str(value or "").strip())
        elif value is None and key in {"max_redemptions", "activation_window_hours", "warranty_duration_hours"}:
            setattr(row, key, None)
        else:
            if isinstance(value, bool):
                raise HTTPException(422, f"{key} 必须是整数")
            maximum = 1000 if key == "max_bindings" else 87600 if key in {"warranty_duration_hours", "activation_window_hours"} else None
            setattr(row, key, _integer(data, key, required=True, minimum=1, maximum=maximum))
    row.has_warranty = True
    from app.services.product_expiry import apply_product_expiry
    try:
        apply_product_expiry(row, data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        rules = validate_product_policy(row)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    row.warranty_hours = rules["warranty_duration_hours"]
    row.valid_hours_after_redeem = rules["warranty_duration_hours"]
    window = rules["activation_window_hours"]
    row.first_redeem_days = row.validity_days = (window + 23) // 24 if window else None


def _apply_product_fulfillment(row: CardProduct, data: dict) -> None:
    kind = str(data.get("product_type", row.product_type) or "team")
    if kind not in {"team", "manual"}:
        raise HTTPException(422, "商品类型不正确")
    row.product_type = kind
    for field, choices, default in (
        ("sale_mode", {"instant", "reservation"}, "instant"),
        ("fulfillment_mode", {"automatic", "manual"}, "automatic"),
        ("fulfillment_trigger", {"resource_ready", "admin_release", "scheduled"}, "resource_ready"),
    ):
        value = str(data.get(field, getattr(row, field, None)) or default).lower()
        if value not in choices:
            raise HTTPException(status_code=422, detail="销售或履约方式不正确")
        setattr(row, field, value)
    if row.product_type == "manual":
        if row.fulfillment_mode != "manual":
            raise HTTPException(status_code=422, detail="手动商品必须使用人工履约")
        delivery_type = str(data.get("delivery_type", getattr(row, "delivery_type", None)) or "manual_text").lower()
        if delivery_type not in {"manual_text", "manual_file"}:
            raise HTTPException(status_code=422, detail="手动商品交付类型不正确")
        # Manual inventory is independent of Team's delivery-mode switch.  It
        # may be displayed as an instant product while the order remains in a
        # manual-review state until an administrator releases the stock.
        row.delivery_type = delivery_type
        row.supply_mode = "inventory"
        row.seat_allocation_mode = "redeem"
        row.redemption_policy = "standard"
        row.has_warranty = False
        row.fixed_expires_at = None
        row.valid_hours_after_redeem = row.warranty_hours = row.first_redeem_days = row.validity_days = None
        return
    row.delivery_type = "cdk"
    if row.sale_mode == "reservation" and (
        (row.product_type or "team") != "team" or row.delivery_mode != "invite"
        or (row.delivery_type or "cdk") != "cdk"
    ):
        raise HTTPException(status_code=422, detail="预约销售目前支持 Team 邀请卡密")


def _product_dto(row: CardProduct) -> dict[str, Any]:
    from app.services.product_expiry import expiry_snapshot
    valid_hours = int(row.valid_hours_after_redeem) if row.valid_hours_after_redeem else None
    if valid_hours and valid_hours % 24 == 0:
        duration_value, duration_unit = valid_hours // 24, "days"
        duration_label = f"{duration_value} 天"
    elif valid_hours:
        duration_value, duration_unit = valid_hours, "hours"
        duration_label = f"{duration_value} 小时"
    else:
        duration_value, duration_unit, duration_label = None, "days", "不限"
    workspace_policy = workspace_policy_from_product(row)
    workspace_team_ids = list(workspace_policy.get("team_ids") or [])
    inventory_mode = product_inventory_mode(row)
    return {
        "id": row.id, "sku": row.sku, "name": row.name, "product_type": row.product_type or "team", "delivery_type": row.delivery_type or "cdk",
        **{key: getattr(row, key, None) for key in PRODUCT_WARRANTY_FIELDS},
        "seat_type": row.seat_type or "standard",
        "seat_type_label": "高级席位" if row.seat_type == "premium" else "标准席位",
        "standard_price": row.standard_price, "supply_mode": row.supply_mode,
        "pickup_price": agent_commerce_service.pickup_price(row),
        "pickup_price_yuan": minor_to_yuan_display(agent_commerce_service.pickup_price(row)),
        "pickup_price_is_default": getattr(row, "pickup_price", None) is None,
        "sale_mode": row.sale_mode or "instant",
        "fulfillment_mode": row.fulfillment_mode or "automatic",
        "fulfillment_trigger": row.fulfillment_trigger or "resource_ready",
        "seat_allocation_mode": row.seat_allocation_mode or "redeem",
        "seat_allocation_label": "下单即锁定" if row.seat_allocation_mode == "order" else "兑换时占用",
        "delivery_delay_minutes": int(row.delivery_delay_minutes or 0),
        "first_redeem_days": row.first_redeem_days, "validity_days": row.validity_days,
        "has_warranty": bool(row.has_warranty), "warranty_hours": row.warranty_hours,
        "valid_hours_after_redeem": row.valid_hours_after_redeem,
        **expiry_snapshot(row),
        "expiry_mode": "fixed" if row.fixed_expires_at else "duration",
        "delivery_mode": row.delivery_mode or "invite",
        "delivery_mode_label": "商品内容" if row.product_type == "manual" else "JSON 账号" if (row.delivery_mode or "invite") == "json" else "邮箱邀请",
        "inventory_min": int(row.inventory_min or 0),
        "inventory_target": int(row.inventory_target or 0),
        "inventory_max": int(row.inventory_max or 0),
        "workspace_policy": workspace_policy,
        "workspace_team_ids": workspace_team_ids,
        "workspace_policy_label": (
            f"指定 {len(workspace_team_ids)} 个母号 Team"
            if workspace_team_ids else "分配规则异常，暂停分配"
            if "team_ids" in workspace_policy else "全部可用 Team"
        ),
        "sellable_inventory_mode": inventory_mode,
        "sellable_inventory_limit": row.sellable_inventory_limit,
        "valid_duration_value": duration_value, "valid_duration_unit": duration_unit,
        "valid_duration_label": f"统一到期 {row.fixed_expires_at:%Y-%m-%d %H:%M}（北京时间）" if row.fixed_expires_at else duration_label,
        "max_markup_bps": row.max_markup_bps, "status": row.status,
        "status_label": "上架" if row.status == "active" else "下架",
        "metadata": json.loads(row.metadata_json) if row.metadata_json else None,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


async def _validate_workspace_policy(
    db: AsyncSession,
    data: dict[str, Any],
    *,
    preserve_missing: bool = False,
) -> dict[str, list[int]] | None:
    if "workspace_policy" in data:
        raw = data.get("workspace_policy")
    elif "team_ids" in data:
        raw = {"team_ids": data.get("team_ids")}
    elif preserve_missing:
        return None
    else:
        raw = {}
    try:
        policy = normalize_workspace_policy(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    ids = policy.get("team_ids") or []
    if ids:
        rows = list((await db.scalars(select(Team.id).where(
            Team.id.in_(ids),
            Team.pool_type == "normal",
            Team.status != "deleted",
        ))).all())
        missing = sorted(set(ids) - {int(value) for value in rows})
        if missing:
            raise HTTPException(status_code=422, detail=f"指定的 Team 不存在或已停用：{', '.join(map(str, missing))}")
    return policy


async def _product_sellable_inventory(
    db: AsyncSession,
    row: CardProduct,
    *,
    overview_cache: dict[tuple[int, ...] | None, dict[str, Any]] | None = None,
    json_cache: dict[str, int] | None = None,
) -> tuple[int | None, str]:
    return await product_sellable_inventory(db, row, overview_cache=overview_cache, json_cache=json_cache)


@router.get("/card-products")
async def list_card_products(request: Request, q: str | None = None, product_status: str | None = Query(None, alias="status"), db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    filters = []
    if q:
        filters.append(or_(CardProduct.name.ilike(f"%{q.strip()}%"), CardProduct.sku.ilike(f"%{q.strip()}%")))
    if product_status:
        filters.append(CardProduct.status == product_status)
    rows = list((await db.execute(select(CardProduct).where(*filters).order_by(CardProduct.id.desc()))).scalars().all())
    items = [_product_dto(row) for row in rows]
    # One persisted order per (agent, idempotency key); equal payloads may be distinct sales.
    quantities = dict((await db.execute(
        select(AgentOrderItem.product_id, func.sum(AgentOrderItem.quantity))
        .join(AgentOrder, AgentOrder.id == AgentOrderItem.order_id)
        .where(AgentOrder.status.in_(("paid", "partially_refunded", "refunded")))
        .group_by(AgentOrderItem.product_id)
    )).all())
    for item in items:
        item["sales_quantity"] = int(quantities.get(item["id"], 0))
    from app.models import CredentialAsset
    from app.services.json_delivery import available_asset_conditions
    json_inventory = {
        seat_type: int((await db.execute(
            select(func.count(CredentialAsset.id)).where(
                *available_asset_conditions(seat_type),
            )
        )).scalar_one() or 0)
        for seat_type in ("standard", "premium")
    }
    overview_cache: dict[tuple[int, ...] | None, dict[str, Any]] = {}
    for item in items:
        if item.get("product_type") == "manual":
            item["inventory_ready"] = int(await db.scalar(select(func.count(ManualInventoryItem.id)).where(
                ManualInventoryItem.product_id == item["id"], ManualInventoryItem.status == "in_stock")) or 0)
        elif item.get("delivery_mode") == "json":
            item["inventory_ready"] = json_inventory.get("premium" if item.get("seat_type") == "premium" else "standard", 0)
    seat_inventory = await seat_inventory_service.overview(db)
    overview_cache[None] = seat_inventory
    summary = seat_inventory.get("summary", {})
    for row, item in zip(rows, items):
        current, source_label = await _product_sellable_inventory(
            db, row, overview_cache=overview_cache, json_cache=json_inventory,
        )
        item["sellable_inventory"] = current
        item["sellable_inventory_label"] = source_label
        item["available_seats_label"] = "可锁定席位" if item.get("seat_allocation_mode") == "order" else "当前可兑换席位"
        if item.get("product_type") == "manual":
            item["available_seats"] = current
        else:
            if item.get("seat_type") == "premium":
                bucket = "premium_warranty" if item.get("has_warranty") else "premium"
            else:
                bucket = "warranty" if item.get("has_warranty") else "normal"
            scope = allowed_team_ids(workspace_policy_from_product(row))
            scope_key = tuple(scope) if scope is not None else None
            if scope_key not in overview_cache:
                overview_cache[scope_key] = await seat_inventory_service.overview(db, team_ids=scope)
            inventory = overview_cache[scope_key].get("summary", {}).get(bucket, {})
            item["available_seats"] = int(inventory.get("sellable", inventory.get("available", 0)) or 0)
    if _wants_html(request):
        from app.main import templates
        from app.routes.admin import build_admin_base_context
        context = await build_admin_base_context(request, db, principal, "card_products")
        for item in items:
            item.update({"status_label": "上架" if item["status"] == "active" else "下架", "price_minor": item["standard_price"]})
        normal = seat_inventory.get("summary", {}).get("normal", {})
        warranty = seat_inventory.get("summary", {}).get("warranty", {})
        context.update({"products": items, "seat_inventory": seat_inventory, "product_stats": [{"label": "商品数", "value": len(items)}, {"label": "非质保可售席位", "value": normal.get("sellable", 0)}, {"label": "质保可售席位", "value": warranty.get("sellable", 0)}], "filters": {"q": q or "", "status": product_status or ""}})
        return templates.TemplateResponse(request, "admin/card_products/index.html", context, headers=NO_STORE_HEADERS)
    return _json({"items": items}, no_store=True)


@router.get("/card-products/team-options")
async def card_product_team_options(
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    rows = list((await db.scalars(select(Team).where(
        Team.pool_type == "normal",
        Team.status != "deleted",
    ).order_by(Team.id.asc()))).all())
    items = []
    for row in rows:
        items.append({
            "id": int(row.id),
            "label": f"Team #{row.id} · {row.email or row.team_name or '未命名母号'}",
            "name": row.team_name,
            "email": row.email,
            "status": row.status,
        })
    return _json({"items": items}, no_store=True)


@router.post("/card-products")
async def create_card_product(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    price_field = "standard_price" if "standard_price" in data else "price_minor"
    sku = _text(data, "sku", max_length=128) or await _allocate_product_sku(db)
    standard_price = _money_minor(
        data,
        yuan_field="standard_price_yuan",
        minor_field=price_field,
        label="标准售价",
        required=True,
    )
    pickup_price = _money_minor(data, yuan_field="pickup_price_yuan", minor_field="pickup_price", label="提货价")
    if pickup_price is not None and pickup_price > standard_price:
        raise HTTPException(status_code=422, detail="提货价不能高于平台价")
    if "redeem_deadline_days" in data:
        redeem_deadline_days = _integer(data, "redeem_deadline_days", required=True, minimum=1, maximum=3650)
        first_redeem_days = redeem_deadline_days
        validity_days = redeem_deadline_days
    else:
        first_redeem_days = _integer(data, "first_redeem_days", minimum=1, maximum=3650)
        validity_days = _integer(data, "validity_days", minimum=1, maximum=3650)
    has_warranty = _boolean(data, "has_warranty")
    warranty_hours = _days_hours(
        data,
        days_field="warranty_days",
        hours_field="warranty_hours",
        label="质保天数",
        maximum_hours=87600,
    )
    valid_hours_after_redeem = _duration_hours(
        data,
        value_field="valid_duration_value",
        unit_field="valid_duration_unit",
        legacy_days_field="valid_days_after_redeem",
        legacy_hours_field="valid_hours_after_redeem",
        label="兑换后有效时间",
        maximum_hours=8760,
    )
    seat_allocation_mode = _text(data, "seat_allocation_mode", max_length=16) or "redeem"
    if seat_allocation_mode not in {"redeem", "order"}:
        raise HTTPException(status_code=422, detail="席位占用模式不正确")
    delivery_delay_minutes = int(_integer(
        data, "delivery_delay_minutes", minimum=0, maximum=10080,
    ) or 0)
    metadata = data.get("metadata")
    if metadata is not None:
        from app.services.commerce_v3 import validate_metadata
        try:
            validate_metadata(metadata)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    seat_type = _text(data, "seat_type", max_length=32) or "standard"
    if seat_type not in {"standard", "premium"}:
        raise HTTPException(status_code=422, detail="商品席位类型不正确")
    delivery_mode = (_text(data, "delivery_mode", max_length=16) or "invite").lower()
    if delivery_mode not in {"invite", "json"}:
        raise HTTPException(status_code=422, detail="商品交付方式不正确")
    product_type = (_text(data, "product_type", max_length=16) or "team").lower()
    if product_type not in {"team", "manual"}:
        raise HTTPException(status_code=422, detail="商品类型不正确")
    if product_type == "team" and not await settings_service.is_delivery_mode_allowed(db, delivery_mode):
        raise HTTPException(status_code=409, detail="当前系统交付模式不允许创建该类型商品")
    if product_type == "manual" and _text(data, "fulfillment_mode", max_length=16) not in {None, "manual"}:
        raise HTTPException(status_code=422, detail="手动商品必须使用人工履约")
    sale_mode = (_text(data, "sale_mode", max_length=16) or "instant").lower()
    fulfillment_trigger = (_text(data, "fulfillment_trigger", max_length=32) or "resource_ready").lower()
    if sale_mode not in {"instant", "reservation"}:
        raise HTTPException(status_code=422, detail="销售模式不正确")
    if fulfillment_trigger not in {"resource_ready", "admin_release", "scheduled"}:
        raise HTTPException(status_code=422, detail="履约触发方式不正确")
    if sale_mode == "reservation" and product_type != "team":
        raise HTTPException(status_code=422, detail="预约销售仅支持 Team 商品")
    inventory_min = int(_integer(data, "inventory_min" if "inventory_min" in data else "stock_min", minimum=0, maximum=1_000_000) or 0)
    inventory_target = int(_integer(data, "inventory_target" if "inventory_target" in data else "stock_target", minimum=0, maximum=1_000_000) or 0)
    inventory_max = int(_integer(data, "inventory_max" if "inventory_max" in data else "stock_max", minimum=0, maximum=1_000_000) or 0)
    if inventory_max and inventory_target > inventory_max:
        raise HTTPException(status_code=422, detail="目标库存不能大于最高库存")
    if inventory_target < inventory_min:
        raise HTTPException(status_code=422, detail="目标库存不能低于最低库存")
    inventory_mode = (_text(data, "sellable_inventory_mode", max_length=16) or "auto").lower()
    if inventory_mode not in {"auto", "manual"}:
        raise HTTPException(status_code=422, detail="可售库存模式只能是自动读取或手动设置")
    inventory_limit = _integer(data, "sellable_inventory_limit", minimum=0, maximum=1_000_000)
    if inventory_mode == "manual" and inventory_limit is None:
        raise HTTPException(status_code=422, detail="手动可售库存必须填写数量上限")
    workspace_policy = await _validate_workspace_policy(db, data)
    row = CardProduct(
        sku=sku,
        name=_text(data, "name", required=True, max_length=255),
        standard_price=standard_price,
        pickup_price=pickup_price,
        sale_mode=sale_mode,
        seat_type=seat_type,
        supply_mode=_text(data, "supply_mode", max_length=16) or "instant",
        seat_allocation_mode=seat_allocation_mode,
        delivery_delay_minutes=delivery_delay_minutes,
        first_redeem_days=first_redeem_days,
        validity_days=validity_days,
        has_warranty=has_warranty,
        warranty_hours=warranty_hours if has_warranty else None,
        valid_hours_after_redeem=valid_hours_after_redeem,
        max_markup_bps=0,
        status=_text(data, "status", max_length=32) or "active",
        metadata_json=json.dumps(metadata, ensure_ascii=False, separators=(",", ":")) if isinstance(metadata, dict) else None,
        delivery_mode=delivery_mode,
        workspace_policy_json=json.dumps(workspace_policy, ensure_ascii=False, separators=(",", ":")) if isinstance(workspace_policy, dict) else None,
        sellable_inventory_mode=inventory_mode,
        sellable_inventory_limit=inventory_limit,
        inventory_min=inventory_min,
        inventory_target=inventory_target,
        inventory_max=inventory_max,
    )
    _apply_product_fulfillment(row, data)
    from app.services.product_expiry import apply_product_expiry
    try:
        apply_product_expiry(row, data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _apply_product_warranty(row, data) if row.product_type != "manual" else None
    if row.seat_allocation_mode == "order" and not (row.valid_hours_after_redeem or row.fixed_expires_at):
        raise HTTPException(status_code=422, detail="下单占位商品必须配置有效时长")
    db.add(row)
    try:
        await db.commit()
        await db.refresh(row)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="商品 SKU 已存在") from exc
    enrich_audit_context(target_type="card_product", target_id=row.id, message="创建卡商品", details={"price_minor": row.standard_price, "pickup_price_minor": row.pickup_price})
    return _json({"success": True, "message": "商品已创建", "product": _product_dto(row), "reload": True}, status_code=201, no_store=True)


@router.get("/card-products/{product_id}")
async def get_card_product(product_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(CardProduct, product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    item = _product_dto(row)
    item["sellable_inventory"], item["sellable_inventory_label"] = await _product_sellable_inventory(db, row)
    return _json(item, no_store=True)


@router.put("/card-products/{product_id}", include_in_schema=False)
@router.post("/card-products/{product_id}", include_in_schema=False)
@router.patch("/card-products/{product_id}")
async def update_card_product(product_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(CardProduct, product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    original_seat_allocation_mode = str(row.seat_allocation_mode or "redeem")
    original_redemption_policy = str(row.redemption_policy or "standard")
    data = await _payload(request)
    if data.get("product_type", row.product_type) != row.product_type and await db.scalar(select(AgentOrderItem.id).where(AgentOrderItem.product_id == product_id).limit(1)):
        raise HTTPException(409, "该商品已有订单，请新增商品后选择新的商品类型")

    if "delivery_mode" in data:
        delivery_mode = (_text(data, "delivery_mode", required=True, max_length=16) or "invite").lower()
        if delivery_mode not in {"invite", "json"}:
            raise HTTPException(status_code=422, detail="商品交付方式不正确")
        if (_text(data, "product_type", max_length=16) or row.product_type or "team").lower() == "team" and not await settings_service.is_delivery_mode_allowed(db, delivery_mode):
            raise HTTPException(status_code=409, detail="当前系统交付模式不允许使用该交付方式")
        row.delivery_mode = delivery_mode
    if "sellable_inventory_mode" in data or "sellable_inventory_limit" in data:
        inventory_mode = (_text(data, "sellable_inventory_mode", max_length=16) or product_inventory_mode(row)).lower()
        if inventory_mode not in {"auto", "manual"}:
            raise HTTPException(status_code=422, detail="可售库存模式只能是自动读取或手动设置")
        inventory_limit = _integer(
            data,
            "sellable_inventory_limit",
            minimum=0,
            maximum=1_000_000,
        ) if "sellable_inventory_limit" in data else row.sellable_inventory_limit
        if inventory_mode == "manual" and inventory_limit is None:
            raise HTTPException(status_code=422, detail="手动可售库存必须填写数量上限")
        row.sellable_inventory_mode = inventory_mode
        row.sellable_inventory_limit = inventory_limit
    for inventory_field, aliases in (("inventory_min", ("inventory_min", "stock_min")), ("inventory_target", ("inventory_target", "stock_target")), ("inventory_max", ("inventory_max", "stock_max"))):
        field = next((name for name in aliases if name in data), None)
        if field:
            setattr(row, inventory_field, int(_integer(data, field, minimum=0, maximum=1_000_000) or 0))
    if row.inventory_max and row.inventory_target > row.inventory_max:
        raise HTTPException(status_code=422, detail="目标库存不能大于最高库存")
    if row.inventory_target < row.inventory_min:
        raise HTTPException(status_code=422, detail="目标库存不能低于最低库存")
    policy = await _validate_workspace_policy(db, data, preserve_missing=True)
    if policy is not None:
        row.workspace_policy_json = serialize_workspace_policy(policy)
    for field, limit in (("sku", 128), ("name", 255), ("status", 32)):
        if field in data:
            setattr(row, field, _text(data, field, required=True, max_length=limit))
    price_field = "standard_price" if "standard_price" in data else "price_minor" if "price_minor" in data else None
    if "standard_price_yuan" in data or price_field:
        row.standard_price = int(_money_minor(
            data,
            yuan_field="standard_price_yuan",
            minor_field=price_field or "standard_price",
            label="标准售价",
            required=True,
        ))
    if "pickup_price_yuan" in data or "pickup_price" in data:
        row.pickup_price = _money_minor(data, yuan_field="pickup_price_yuan", minor_field="pickup_price", label="提货价")
    if agent_commerce_service.pickup_price(row) > row.standard_price:
        raise HTTPException(status_code=422, detail="提货价不能高于平台价，请同时调整提货价")
    if "redeem_deadline_days" in data:
        redeem_deadline_days = int(_integer(data, "redeem_deadline_days", required=True, minimum=1, maximum=3650))
        row.first_redeem_days = redeem_deadline_days
        row.validity_days = redeem_deadline_days
    for int_field, maximum in (
        ("first_redeem_days", 3650), ("validity_days", 3650),
        ("warranty_hours", 87600), ("valid_hours_after_redeem", 8760),
    ):
        if int_field in data:
            value = _integer(data, int_field, minimum=0, maximum=maximum)
            setattr(row, int_field, value)
    if "warranty_days" in data:
        row.warranty_hours = _days_hours(
            data,
            days_field="warranty_days",
            hours_field="warranty_hours",
            label="质保天数",
            maximum_hours=87600,
        )
    if "valid_duration_value" in data or "valid_duration_unit" in data:
        row.valid_hours_after_redeem = _duration_hours(
            data,
            value_field="valid_duration_value",
            unit_field="valid_duration_unit",
            legacy_days_field="valid_days_after_redeem",
            legacy_hours_field="valid_hours_after_redeem",
            label="兑换后有效时间",
            maximum_hours=8760,
        )
    elif "valid_days_after_redeem" in data:
        row.valid_hours_after_redeem = _days_hours(
            data,
            days_field="valid_days_after_redeem",
            hours_field="valid_hours_after_redeem",
            label="兑换后有效时间",
            maximum_hours=8760,
        )
    if "max_markup_percent" in data or "max_markup_bps" in data:
        # 兼容旧客户端字段；固定商品售价已不设加价上限。
        row.max_markup_bps = 0
    if "supply_mode" in data:
        row.supply_mode = _text(data, "supply_mode", required=True, max_length=16)
    if "seat_type" in data:
        seat_type = _text(data, "seat_type", required=True, max_length=32)
        if seat_type not in {"standard", "premium"}:
            raise HTTPException(status_code=422, detail="商品席位类型不正确")
        if seat_type != (row.seat_type or "standard"):
            linked_codes = int((await db.execute(
                select(func.count(RedemptionCode.id)).where(
                    RedemptionCode.product_id == row.id,
                    RedemptionCode.status.in_(("unused", "used", "warranty_active")),
                )
            )).scalar_one())
            if linked_codes:
                raise HTTPException(status_code=409, detail="商品已有有效卡密，不能直接切换席位类型")
        row.seat_type = seat_type
    if "seat_allocation_mode" in data:
        mode = _text(data, "seat_allocation_mode", required=True, max_length=16)
        if mode not in {"redeem", "order"}:
            raise HTTPException(status_code=422, detail="席位占用模式不正确")
        multi_snapshot_switch = original_redemption_policy == "multi_account" and str(data.get("redemption_policy", original_redemption_policy)) == "multi_account"
        if mode != original_seat_allocation_mode and not multi_snapshot_switch:
            live_codes = int((await db.execute(
                select(func.count(RedemptionCode.id)).where(
                    *_manageable_product_code_conditions(row.id),
                )
            )).scalar_one())
            if live_codes:
                raise HTTPException(
                    status_code=409,
                    detail="商品已有未结束卡密，不能切换席位占用模式；请新建商品",
                )
        row.seat_allocation_mode = mode
    if "delivery_delay_minutes" in data:
        row.delivery_delay_minutes = int(_integer(
            data, "delivery_delay_minutes", minimum=0, maximum=10080,
        ) or 0)
    if "has_warranty" in data:
        row.has_warranty = _boolean(data, "has_warranty")
        if not row.has_warranty:
            row.warranty_hours = None
    if "metadata" in data:
        from app.services.commerce_v3 import validate_metadata
        try:
            validate_metadata(data["metadata"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        row.metadata_json = json.dumps(data["metadata"], ensure_ascii=False, separators=(",", ":"))
    # Product edits define future issuance; existing card entitlements are snapshots.
    _apply_product_fulfillment(row, data)
    from app.services.product_expiry import apply_product_expiry
    try:
        apply_product_expiry(row, data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _apply_product_warranty(row, data) if row.product_type != "manual" else None
    if row.seat_allocation_mode == "order" and not (row.valid_hours_after_redeem or row.fixed_expires_at):
        raise HTTPException(status_code=422, detail="下单占位商品必须配置有效时长")
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="商品 SKU 已存在") from exc
    enrich_audit_context(target_type="card_product", target_id=product_id, message="更新卡商品", details={"price_minor": row.standard_price, "pickup_price_minor": row.pickup_price, "synchronized_codes": 0})
    return _json({"success": True, "message": "商品已更新，已发行卡密保持原规则", "product": _product_dto(row), "synchronized_codes": 0, "reload": True}, no_store=True)


@router.delete("/card-products/{product_id}")
async def delete_card_product(product_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(CardProduct, product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    if int((await db.execute(select(func.count(AgentOrderItem.id)).where(AgentOrderItem.product_id == product_id))).scalar_one()):
        raise HTTPException(status_code=409, detail="商品已有订单，不能删除；请改为下架")
    await db.delete(row)
    await db.commit()
    enrich_audit_context(target_type="card_product", target_id=product_id, message="删除卡商品")
    return _json({"success": True, "message": "商品已删除"}, no_store=True)


@router.post("/card-products/{product_id}/toggle")
async def toggle_card_product(product_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(CardProduct, product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    row.status = "disabled" if row.status == "active" else "active"
    await db.commit()
    enrich_audit_context(target_type="card_product", target_id=product_id, message="切换卡商品状态", details={"status": row.status})
    return _json({"success": True, "message": "商品状态已更新", "status": row.status}, no_store=True)


@router.get("/card-products/{product_id}/price")
async def get_card_product_price(product_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(CardProduct, product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    return _json({"amount_minor": row.standard_price}, no_store=True)


def _price_dto(row: ProductLevelPrice, *, product: CardProduct | None = None, level: AgentLevel | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "product_id": row.product_id,
        "product_name": product.name if product else None,
        "sku": product.sku if product else None,
        "level_id": row.level_id,
        "level_rank": row.level_rank,
        "level_name": level.name if level else None,
        "price": int(row.price),
        "price_minor": int(row.price),
        "price_yuan": f"{int(row.price) / 100:.2f}",
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _pricing_settings(db: AsyncSession) -> dict[str, Any]:
    rows = list((await db.execute(select(Setting).where(Setting.key.in_({"agent_referral_max_depth", "agent_max_markup_bps", "agent_markup_disabled", "agent_platform_commission_bps", "agent_customer_referral_reward_bps"})))).scalars().all())
    values = {row.key: row.value for row in rows}
    try:
        persisted_depth = int(values.get("agent_referral_max_depth", settings.agent_referral_max_depth))
    except (TypeError, ValueError):
        persisted_depth = int(settings.agent_referral_max_depth)
    try:
        persisted_markup = int(values.get("agent_max_markup_bps", settings.agent_max_markup_bps))
    except (TypeError, ValueError):
        persisted_markup = int(settings.agent_max_markup_bps)
    try:
        platform_commission_bps = int(values.get("agent_platform_commission_bps", 0) or 0)
    except (TypeError, ValueError):
        platform_commission_bps = 0
    try:
        customer_referral_reward_bps = int(values.get("agent_customer_referral_reward_bps", 2) or 0)
    except (TypeError, ValueError):
        customer_referral_reward_bps = 2
    return {
        "max_depth": max(1, min(5, persisted_depth)),
        "max_markup_bps": max(0, persisted_markup),
        "max_markup_percent": f"{max(0, persisted_markup) / 100:g}",
        "markup_disabled": _boolean(values, "agent_markup_disabled"),
        "platform_commission_bps": max(0, min(10000, platform_commission_bps)),
        "platform_commission_percent": f"{max(0, min(10000, platform_commission_bps)) / 100:g}",
        "customer_referral_reward_bps": max(0, min(10000, customer_referral_reward_bps)),
        "customer_referral_reward_percent": f"{max(0, min(10000, customer_referral_reward_bps)) / 100:g}",
        "invite_creation_enabled": await settings_service.is_agent_invite_creation_enabled(db),
        "application_scope": "保存后立即用于客户邀请返现、注册、报价和下单校验。",
    }


@router.get("/agent-pricing")
async def agent_pricing_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    from app.services.commerce_v3 import commerce_v3
    v3 = await commerce_v3.uses_rules(db)
    policies = list((await db.execute(select(AgentPricePolicy).options(
        selectinload(AgentPricePolicy.agent), selectinload(AgentPricePolicy.items).selectinload(AgentPricePolicyItem.product)
    ).order_by(AgentPricePolicy.updated_at.desc(), AgentPricePolicy.id.desc()))).scalars().all())
    policy_items = []
    for policy in policies:
        for item in policy.items:
            try:
                mode, value, _cap = agent_commerce_service._policy_terms(policy, item)
                valid = True
            except CommerceError:
                mode, value, valid = "invalid", 0, False
            labels = {"fixed": "历史固定售价", "fixed_markup": "固定金额加价", "percent": "百分比加价"}
            value_label = f"{value / 100:g}%" if mode == "percent" else f"{value / 100:.2f} 元"
            if mode == "fixed" and v3 and item.product:
                value_label = f"+{max(0, value - int(item.product.standard_price)) / 100:.2f} 元"
                labels["fixed"] = "历史售价折算加价"
            policy_items.append({
                "id": item.id,
                "policy_id": policy.id,
                "agent_id": policy.agent_id,
                "agent_name": (
                    policy.agent.display_name or policy.agent.username
                    if policy.agent else f"会员 #{policy.agent_id}"
                ),
                "mode": mode,
                "mode_label": labels.get(mode, "配置无效"),
                "value": value,
                "value_label": value_label if valid else "配置无效",
                "standard_price_minor": item.product.standard_price if item.product else None,
                "product_id": item.product_id,
                "product_name": item.product.name if item.product else "—",
                "enabled": bool(valid and item.enabled and policy.enabled),
            })
    setting_values = await _pricing_settings(db)
    payload = {"settings": setting_values, "policies": policy_items}
    if _wants_html(request):
        context = await _admin_page_context(request, db, principal, "pricing", pricing_settings=setting_values, pricing_policies=policy_items)
        return _html_page(request, "admin/agent_pricing/index.html", context)
    return _json(payload, no_store=True)


@router.post("/agent-pricing/settings")
async def update_agent_pricing_settings(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    from app.services.commerce_v3 import commerce_v3
    v3 = await commerce_v3.uses_rules(db)
    if v3 and ({"max_depth", "platform_commission_bps", "platform_commission_percent"} & data.keys()):
        raise HTTPException(status_code=422, detail="平台抽佣与关系层数设置已取消，请刷新页面")
    current = await _pricing_settings(db)
    max_depth = (_integer(data, "max_depth", required=True, minimum=1, maximum=5)
                 if "max_depth" in data else current["max_depth"])
    markup_disabled = _boolean(data, "markup_disabled", current["markup_disabled"])
    invite_creation_enabled = _boolean(data, "invite_creation_enabled", current["invite_creation_enabled"])
    platform_commission_bps = (_integer(data, "platform_commission_bps", required=True, minimum=0, maximum=10000)
                              if "platform_commission_bps" in data else current["platform_commission_bps"])
    if "customer_referral_reward_percent" in data:
        customer_referral_reward_bps = _percentage_bps(
            data,
            percent_field="customer_referral_reward_percent",
            bps_field="customer_referral_reward_bps",
            label="邀请返现比例",
            required=True,
            minimum_bps=0,
            maximum_bps=10000,
        )
    elif "customer_referral_reward_bps" in data:
        customer_referral_reward_bps = _integer(data, "customer_referral_reward_bps", required=True, minimum=0, maximum=10000)
    else:
        customer_referral_reward_bps = current["customer_referral_reward_bps"]
    # 会员转售已改为逐商品固定价，0 是永久的“不限制”哨兵。
    max_markup = 0
    for key, value, description in (
        ("agent_referral_max_depth", max_depth, "会员注册与结算链允许的最大层级"),
        ("agent_max_markup_bps", max_markup, "会员向下级销售时允许的全局最高加价比例"),
        ("agent_markup_disabled", "true" if markup_disabled else "false", "禁止会员加价，统一按平台基础等级价格直接采购"),
        ("agent_platform_commission_bps", platform_commission_bps, "平台从会员加价部分抽取的佣金比例，单位为基点"),
        ("agent_customer_referral_reward_bps", customer_referral_reward_bps, "平台客户与直属客户邀请返现比例，单位为基点；不发放给授权分销客户"),
        ("agent_invite_creation_enabled", "true" if invite_creation_enabled else "false", "允许会员创建或替换邀请码，仍受最大会员层级限制"),
    ):
        if v3 and key in {"agent_referral_max_depth", "agent_platform_commission_bps"}:
            continue
        row = (await db.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
        if row is None:
            row = Setting(key=key, value=str(value), description=description)
            db.add(row)
        else:
            row.value = str(value)
            row.description = description
    await db.commit()
    enrich_audit_context(target_type="agent_pricing_settings", target_id="global", message="更新全局客户定价与邀请返现策略", details={"max_depth": max_depth, "max_markup_bps": max_markup, "markup_disabled": markup_disabled, "platform_commission_bps": platform_commission_bps, "customer_referral_reward_bps": customer_referral_reward_bps, "invite_creation_enabled": invite_creation_enabled})
    return _json({"success": True, "message": "全局定价策略已保存并立即生效", "restart_required": False, "settings": await _pricing_settings(db)}, no_store=True)


@router.get("/product-level-prices")
@router.get("/agent-pricing/product-level-prices")
async def list_product_level_prices(db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    rows = list((await db.execute(select(ProductLevelPrice).options(
        selectinload(ProductLevelPrice.product), selectinload(ProductLevelPrice.level)
    ).order_by(ProductLevelPrice.product_id, ProductLevelPrice.level_rank, ProductLevelPrice.id))).scalars().all())
    return _json({"items": [_price_dto(row, product=row.product, level=row.level) for row in rows]}, no_store=True)


@router.post("/product-level-prices")
@router.post("/agent-pricing/product-level-prices")
async def create_product_level_price(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    raise HTTPException(
        status_code=410,
        detail="商品等级专属价已停用，请在会员等级中设置统一拿货价比例",
    )
    data = await _payload(request)
    product_id = _integer(data, "product_id", required=True, minimum=1)
    legacy_price_field = "price" if "price" in data else "price_minor"
    price = _money_minor(
        data,
        yuan_field="price_yuan",
        minor_field=legacy_price_field,
        label="等级售价",
        required=True,
    )
    product = await db.get(CardProduct, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    level_id = _integer(data, "level_id", minimum=1)
    level_rank = _integer(data, "level_rank", minimum=0)
    level = await db.get(AgentLevel, level_id) if level_id is not None else None
    if level_id is not None and level is None:
        raise HTTPException(status_code=404, detail="等级不存在")
    if level is not None:
        level_rank = level.rank
    if level_rank is None:
        raise HTTPException(status_code=422, detail="level_id 或 level_rank 必填")
    existing = (await db.execute(select(ProductLevelPrice).where(ProductLevelPrice.product_id == product_id, ProductLevelPrice.level_rank == level_rank))).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="该商品等级价已存在，请使用更新接口")
    row = ProductLevelPrice(product_id=product_id, level_id=level.id if level else None, level_rank=level_rank, price=price)
    db.add(row)
    try:
        await db.commit()
        await db.refresh(row)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该商品等级价已存在") from exc
    enrich_audit_context(target_type="product_level_price", target_id=row.id, message="创建商品等级价", details={"product_id": product_id, "level_rank": level_rank, "price_minor": price})
    return _json({"success": True, "message": "商品等级价已创建", "price": _price_dto(row, product=product, level=level)}, status_code=201, no_store=True)


@router.get("/product-level-prices/{price_id}")
@router.get("/agent-pricing/product-level-prices/{price_id}")
async def get_product_level_price(price_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = (await db.execute(select(ProductLevelPrice).where(ProductLevelPrice.id == price_id).options(selectinload(ProductLevelPrice.product), selectinload(ProductLevelPrice.level)))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="商品等级价不存在")
    return _json(_price_dto(row, product=row.product, level=row.level), no_store=True)


@router.patch("/product-level-prices/{price_id}")
@router.patch("/agent-pricing/product-level-prices/{price_id}")
@router.post("/product-level-prices/{price_id}", include_in_schema=False)
async def update_product_level_price(price_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    raise HTTPException(
        status_code=410,
        detail="商品等级专属价已停用，请在会员等级中设置统一拿货价比例",
    )
    row = await db.get(ProductLevelPrice, price_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品等级价不存在")
    data = await _payload(request)
    if "price_yuan" in data or "price" in data or "price_minor" in data:
        legacy_price_field = "price" if "price" in data else "price_minor"
        row.price = int(_money_minor(
            data,
            yuan_field="price_yuan",
            minor_field=legacy_price_field,
            label="等级售价",
            required=True,
        ))
    if "product_id" in data:
        product_id = int(_integer(data, "product_id", required=True, minimum=1))
        if await db.get(CardProduct, product_id) is None:
            raise HTTPException(status_code=404, detail="商品不存在")
        row.product_id = product_id
    if "level_id" in data or "level_rank" in data:
        level_id = _integer(data, "level_id", minimum=1) if "level_id" in data else row.level_id
        level_rank = _integer(data, "level_rank", minimum=0) if "level_rank" in data else row.level_rank
        level = await db.get(AgentLevel, level_id) if level_id is not None else None
        if level_id is not None and level is None:
            raise HTTPException(status_code=404, detail="等级不存在")
        row.level_id = level.id if level else None
        row.level_rank = level.rank if level else level_rank
    try:
        await db.commit()
        await db.refresh(row)
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="该商品等级价已存在") from exc
    product = await db.get(CardProduct, row.product_id)
    level = await db.get(AgentLevel, row.level_id) if row.level_id is not None else None
    enrich_audit_context(target_type="product_level_price", target_id=price_id, message="更新商品等级价", details={"price_minor": row.price})
    return _json({"success": True, "message": "商品等级价已更新", "price": _price_dto(row, product=product, level=level)}, no_store=True)


@router.delete("/product-level-prices/{price_id}")
@router.delete("/agent-pricing/product-level-prices/{price_id}")
@router.post("/product-level-prices/{price_id}/delete", include_in_schema=False)
async def delete_product_level_price(price_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(ProductLevelPrice, price_id)
    if row is None:
        raise HTTPException(status_code=404, detail="商品等级价不存在")
    await db.delete(row)
    await db.commit()
    enrich_audit_context(target_type="product_level_price", target_id=price_id, message="删除商品等级价")
    return _json({"success": True, "message": "商品等级价已删除"}, no_store=True)


@router.get("/recharge-cards")
async def list_recharge_batches(
    request: Request,
    page: int = Query(1, ge=1), per_page: int = Query(25, ge=1, le=100),
    q: str = "", batch_status: str | None = Query(None, alias="status"),
    start_date: str | None = None, end_date: str | None = None,
    sort: str | None = None, order: str = "desc",
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = date_filters(RechargeCardBatch.created_at, start_date, end_date)
    if q.strip():
        filters.append(RechargeCardBatch.batch_no.icontains(q.strip(), autoescape=True))
    if batch_status:
        filters.append(RechargeCardBatch.status == batch_status)
    total, card_total = (await db.execute(select(func.count(RechargeCardBatch.id),
        func.coalesce(func.sum(RechargeCardBatch.quantity), 0)).where(*filters))).one()
    page = min(page, max(1, (total + per_page - 1) // per_page))
    rows = list((await db.scalars(ordered(select(RechargeCardBatch).where(*filters),
        {"id": RechargeCardBatch.id, "created_at": RechargeCardBatch.created_at,
         "amount": RechargeCardBatch.amount, "quantity": RechargeCardBatch.quantity,
         "expires_at": RechargeCardBatch.expires_at}, sort, order)
        .offset((page - 1) * per_page).limit(per_page))).all())
    all_counts = dict((await db.execute(select(RechargeCard.status, func.count(RechargeCard.id))
        .join(RechargeCardBatch, RechargeCardBatch.id == RechargeCard.batch_id).where(*filters)
        .group_by(RechargeCard.status))).all())
    items = []
    for row in rows:
        counts = dict((await db.execute(
            select(RechargeCard.status, func.count(RechargeCard.id))
            .where(RechargeCard.batch_id == row.id)
            .group_by(RechargeCard.status)
        )).all())
        used_count = sum(int(counts.get(status, 0)) for status in ("used", "redeemed"))
        items.append({
            "id": row.id, "batch_no": row.batch_no,
            "amount": row.amount, "quantity": row.quantity, "status": row.status,
            "status_label": "可用" if row.status == "active" else "已禁用",
            "expires_at": row.expires_at, "created_at": row.created_at,
            "unused_count": int(counts.get("unused", 0)), "used_count": used_count,
            "expired_count": int(counts.get("expired", 0)),
        })
    from app.services.settings import settings_service
    purchase_url = (await settings_service.get_card_purchase_urls(db))["agent"]
    pagination = {"current_page": page, "per_page": per_page, "total": total,
                  "total_pages": max(1, (total + per_page - 1) // per_page)}
    payload = {"items": items, "pagination": pagination, "purchase_url": purchase_url, "stats": {
        "batches": total, "cards": card_total,
        "unused": int(all_counts.get("unused", 0)),
        "used": sum(int(all_counts.get(status, 0)) for status in ("used", "redeemed")),
    }}
    if _wants_html(request):
        context = await _admin_page_context(request, db, principal, "cards", batches=items, purchase_url=purchase_url,
            pagination=pagination, previous_page_url=str(request.url.include_query_params(page=max(1, page - 1))),
            next_page_url=str(request.url.include_query_params(page=min(pagination["total_pages"], page + 1))), card_stats=[
            {"label": "批次数", "value": payload["stats"]["batches"]},
            {"label": "卡总数", "value": payload["stats"]["cards"]},
            {"label": "未使用", "value": payload["stats"]["unused"]},
            {"label": "已使用", "value": payload["stats"]["used"]},
        ])
        return _html_page(request, "admin/recharge_cards/index.html", context)
    return _json(payload, no_store=True)


@router.post("/recharge-cards/purchase-link")
async def update_recharge_card_purchase_link(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    purchase_url = str(data.get("purchase_url") or "").strip()
    if len(purchase_url) > 2000:
        raise HTTPException(status_code=422, detail="购卡链接不能超过 2000 个字符")
    from app.services.settings import settings_service
    if purchase_url and not settings_service.normalize_purchase_url(purchase_url):
        raise HTTPException(status_code=422, detail="购卡链接必须是完整且不含账号密码的 http(s) 地址")
    if not await settings_service.update_setting(
        db, "agent_card_purchase_url", purchase_url,
    ):
        raise HTTPException(status_code=500, detail="保存会员端购卡链接失败")
    enrich_audit_context(
        target_type="setting",
        target_id="agent_card_purchase_url",
        message="更新会员端充值卡购买链接",
        details={"enabled": bool(purchase_url)},
    )
    return _json({
        "success": True,
        "message": "购卡入口已更新" if purchase_url else "购卡入口已关闭",
        "reload": True,
    }, no_store=True)


@router.post("/recharge-cards")
@router.post("/recharge-cards/batches")
async def generate_recharge_cards(
    request: Request,
    response_format: str = Query("json", pattern="^(json|download)$"),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    data = await _payload(request)
    amount = int(_integer(data, "amount", required=True, minimum=1))
    quantity = int(_integer(data, "quantity", required=True, minimum=1, maximum=1000))
    expiry_mode = (_text(data, "expiry_mode", max_length=16) or "").lower()
    if expiry_mode not in {"", "permanent", "scheduled"}:
        raise HTTPException(status_code=422, detail="有效期类型无效")
    expires_at = None if expiry_mode == "permanent" else _datetime(data.get("expires_at"), "expires_at")
    if expiry_mode == "scheduled" and expires_at is None:
        raise HTTPException(status_code=422, detail="请选择充值卡过期时间")
    if expires_at is not None and expires_at <= get_now():
        raise HTTPException(status_code=422, detail="expires_at 必须晚于当前时间")
    owner_id = await _admin_account_id(db, principal)
    product_id = _integer(data, "card_product_id", minimum=1)
    if product_id is not None and await db.get(CardProduct, product_id) is None:
        raise HTTPException(status_code=404, detail="关联商品不存在")
    batch = RechargeCardBatch(
        batch_no=f"RCB-{get_now().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4).upper()}",
        card_product_id=product_id,
        amount=amount,
        quantity=quantity,
        status="active",
        created_by_agent_id=owner_id,
        expires_at=expires_at,
    )
    db.add(batch)
    await db.flush()
    hasher = AgentCommerceService(hmac_secret=settings.effective_encryption_key)
    plaintext_codes: list[str] = []
    generated_hashes: set[str] = set()
    for _ in range(quantity):
        for _attempt in range(20):
            raw = "RC-" + "-".join("".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(4))
            digest = hasher.code_hash(raw)
            if digest not in generated_hashes and (await db.execute(select(RechargeCard.id).where(RechargeCard.code_hash == digest))).scalar_one_or_none() is None:
                generated_hashes.add(digest)
                break
        else:
            await db.rollback()
            raise HTTPException(status_code=500, detail="生成唯一充值卡失败")
        db.add(RechargeCard(
            batch_id=batch.id,
            code_hash=digest,
            code_encrypted=encryption_service.encrypt_token(raw),
            amount=amount,
            status="unused",
            expires_at=expires_at,
        ))
        plaintext_codes.append(raw)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="充值卡批次或 HMAC 冲突") from exc
    enrich_audit_context(target_type="recharge_card_batch", target_id=batch.id, message="生成充值卡批次", details={"quantity": quantity, "amount": amount})
    if response_format == "download":
        return PlainTextResponse(
            "\n".join(plaintext_codes) + "\n",
            headers={**NO_STORE_HEADERS, "Content-Disposition": f'attachment; filename="{batch.batch_no}.txt"', "X-Recharge-Batch-ID": str(batch.id)},
        )
    return _json({
        "success": True,
        "message": "充值卡已生成，稍后仍可在批次中查看和复制",
        "batch": {"id": batch.id, "batch_no": batch.batch_no, "amount": amount, "quantity": quantity, "expires_at": expires_at},
        "codes": plaintext_codes,
        "codes_persisted": True,
        "reload": True,
    }, status_code=201, no_store=True)


@router.post("/recharge-cards/batches/{batch_id}/disable")
async def disable_recharge_batch(batch_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    batch = await db.get(RechargeCardBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="充值卡批次不存在")
    batch.status = "disabled"
    result = await db.execute(select(RechargeCard).where(RechargeCard.batch_id == batch_id, RechargeCard.status == "unused"))
    cards = list(result.scalars().all())
    for card in cards:
        card.status = "disabled"
    await db.commit()
    enrich_audit_context(target_type="recharge_card_batch", target_id=batch_id, message="禁用充值卡批次及未使用卡", details={"disabled_unused_cards": len(cards)})
    return _json({"success": True, "message": "批次及其未使用卡已禁用", "disabled_unused_cards": len(cards)}, no_store=True)


@router.post("/recharge-cards/{card_id}/disable")
async def disable_unused_recharge_card(card_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    card = await db.get(RechargeCard, card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="充值卡不存在")
    if card.status != "unused":
        raise HTTPException(status_code=409, detail="只有未使用充值卡可以禁用")
    card.status = "disabled"
    await db.commit()
    enrich_audit_context(target_type="recharge_card", target_id=card_id, message="禁用未使用充值卡", details={"batch_id": card.batch_id})
    return _json({"success": True, "message": "未使用充值卡已禁用"}, no_store=True)


@router.get("/recharge-cards/batches/{batch_id}/unused")
async def list_unused_recharge_cards(batch_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    batch = await db.get(RechargeCardBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="充值卡批次不存在")
    rows = list((await db.execute(select(RechargeCard).where(RechargeCard.batch_id == batch_id, RechargeCard.status == "unused").order_by(RechargeCard.id))).scalars().all())
    # code_hash and plaintext are intentionally excluded.
    return _json({"items": [{"id": row.id, "amount": row.amount, "status": row.status, "expires_at": row.expires_at, "created_at": row.created_at} for row in rows]}, no_store=True)


@router.get("/recharge-cards/batches/{batch_id}/cards")
async def reveal_recharge_batch_cards(batch_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    batch = await db.get(RechargeCardBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="充值卡批次不存在")
    rows = list((await db.execute(
        select(RechargeCard)
        .where(RechargeCard.batch_id == batch_id)
        .order_by(RechargeCard.id)
    )).scalars().all())
    codes: list[str] = []
    unavailable_count = 0
    for row in rows:
        encrypted = str(row.code_encrypted or "").strip()
        if not encrypted:
            unavailable_count += 1
            continue
        try:
            codes.append(encryption_service.decrypt_token(encrypted))
        except Exception:
            unavailable_count += 1
    message = f"已读取 {len(codes)} 张充值卡"
    if unavailable_count:
        message += f"；另有 {unavailable_count} 张历史卡未保存可恢复明文"
    return _json({
        "success": True,
        "message": message,
        "codes": codes,
        "codes_persisted": True,
        "recharge_card_list": True,
        "unavailable_count": unavailable_count,
        "reload": False,
    }, no_store=True)


@router.get("/sales-stats")
async def sales_stats(
    start_date: str | None = None,
    end_date: str | None = None,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Return deduplicated order-backed sales metrics for the admin dashboard."""
    now = get_now()
    end_at = _sales_period(end_date, default=datetime(now.year, now.month, now.day) + timedelta(days=1))
    if end_date:
        end_at += timedelta(days=1)
    start_at = _sales_period(start_date, default=end_at - timedelta(days=30))
    if end_at <= start_at:
        raise HTTPException(status_code=422, detail="结束日期必须晚于开始日期")
    if end_at - start_at > timedelta(days=366):
        raise HTTPException(status_code=422, detail="统计区间不能超过 366 天")
    # Keep dashboard reconciliation aligned with commerce reporting: a
    # partially refunded order is still a settled sale row.
    scope = (AgentOrder.created_at >= start_at, AgentOrder.created_at < end_at, AgentOrder.status.in_(("paid", "refunded", "partially_refunded")))
    raw_orders = list((await db.execute(
        select(AgentOrder).where(*scope).options(
            selectinload(AgentOrder.agent),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
        ).order_by(AgentOrder.created_at.asc(), AgentOrder.id.asc())
    )).scalars().all())
    # The database-level (agent_id, idempotency_key) constraint identifies one
    # logical order.  A request fingerprint describes the payload only; it is
    # not a safe dedupe key because repeated legitimate purchases may have the
    # same product and quantity.
    seen: set[tuple[Any, ...]] = set()
    orders: list[AgentOrder] = []
    duplicate_order_count = 0
    for order in raw_orders:
        idempotency_key = str(getattr(order, "idempotency_key", "") or "").strip()
        key = ("idempotency", int(order.agent_id), idempotency_key) if idempotency_key else ("id", int(order.id))
        if key in seen:
            duplicate_order_count += 1
            continue
        seen.add(key)
        orders.append(order)

    def amounts(order: AgentOrder) -> tuple[int, int, int, int]:
        total = int(order.total_amount or 0)
        refunded = int(order.refunded_amount or 0)
        platform = sum(int(item.acquisition_price_snapshot or 0) * int(item.quantity or 0) for item in order.items)
        platform = min(total, platform or total)
        net = max(0, total - refunded)
        if order.items and all(item.agent_markup_amount is not None for item in order.items):
            markup = min(total, sum(int(item.agent_markup_amount or 0) for item in order.items))
            remaining_markup = markup * net // total if total else 0
            platform_net = net - remaining_markup
        else:
            platform_net = max(0, platform - min(refunded, platform))
        return total, refunded, net, platform_net

    gross = sum(amounts(order)[0] for order in orders)
    refunded_total = sum(amounts(order)[1] for order in orders)
    net_total = sum(amounts(order)[2] for order in orders)
    platform_total = sum(amounts(order)[3] for order in orders)
    markup_total = sum(max(0, amounts(order)[2] - amounts(order)[3]) for order in orders)
    platform_commission_total = sum(
        min(
            max(0, int(getattr(order, "platform_commission_amount", 0) or 0)),
            (max(0, int(getattr(order, "platform_commission_amount", 0) or 0)) * amounts(order)[2] // amounts(order)[0])
            if amounts(order)[0] else 0,
        )
        for order in orders
    )
    counts = {
        "paid": sum(1 for order in orders if order.status == "paid"),
        "refunded": sum(1 for order in orders if order.status == "refunded"),
        "partially_refunded": sum(1 for order in orders if order.status == "partially_refunded"),
    }
    daily: dict[str, dict[str, int | str]] = {}
    for order in orders:
        day = order.created_at.strftime("%Y-%m-%d")
        entry = daily.setdefault(day, {"date": day, "order_count": 0, "gross_amount": 0, "refunded_amount": 0, "net_amount": 0})
        total, refunded, net, _ = amounts(order)
        entry["order_count"] = int(entry["order_count"]) + 1
        entry["gross_amount"] = int(entry["gross_amount"]) + total
        entry["refunded_amount"] = int(entry["refunded_amount"]) + refunded
        entry["net_amount"] = int(entry["net_amount"]) + net
    trend = []
    cursor = start_at
    while cursor < end_at:
        day = cursor.strftime("%Y-%m-%d")
        trend.append(daily.get(day, {"date": day, "order_count": 0, "gross_amount": 0, "refunded_amount": 0, "net_amount": 0}))
        cursor += timedelta(days=1)
    product_totals: dict[int, dict[str, int | str]] = {}
    for order in orders:
        for item in order.items:
            product = item.product
            if product is None:
                continue
            entry = product_totals.setdefault(int(product.id), {"product_id": int(product.id), "product_name": product.name, "quantity": 0, "gross_amount": 0})
            entry["quantity"] = int(entry["quantity"]) + int(item.quantity or 0)
            entry["gross_amount"] = int(entry["gross_amount"]) + int(item.line_total or 0)
    product_rows = sorted(product_totals.values(), key=lambda row: (-int(row["gross_amount"]), int(row["product_id"])))[:10]
    agent_totals: dict[int, dict[str, int | str]] = {}
    for order in orders:
        account = order.agent
        if account is None:
            continue
        entry = agent_totals.setdefault(int(account.id), {"agent_id": int(account.id), "agent_no": account.agent_no, "agent_name": account.display_name or account.username or f"会员 #{account.id}", "order_count": 0, "gross_amount": 0, "refunded_amount": 0, "net_amount": 0})
        total, refunded, net, _ = amounts(order)
        entry["order_count"] = int(entry["order_count"]) + 1
        entry["gross_amount"] = int(entry["gross_amount"]) + total
        entry["refunded_amount"] = int(entry["refunded_amount"]) + refunded
        entry["net_amount"] = int(entry["net_amount"]) + net
    agent_rows = sorted(agent_totals.values(), key=lambda row: (-int(row["gross_amount"]), int(row["agent_id"])))[:10]
    reservation_orders = [order for order in orders if order.order_type == "reservation"]
    reservation = (
        len(reservation_orders),
        sum(amounts(order)[0] for order in reservation_orders),
        sum(amounts(order)[1] for order in reservation_orders),
    )
    cancelled_rows = list((await db.execute(
        select(AgentOrder).where(
            AgentOrder.created_at >= start_at,
            AgentOrder.created_at < end_at,
            AgentOrder.order_type == "reservation",
            AgentOrder.status == "cancelled",
        ).order_by(AgentOrder.created_at.asc(), AgentOrder.id.asc())
    )).scalars().all())
    cancelled_seen: set[tuple[Any, ...]] = set()
    cancelled_reservation_refund = 0
    for cancelled in cancelled_rows:
        key = (int(cancelled.agent_id), str(cancelled.request_fingerprint)) if cancelled.request_fingerprint else ("id", int(cancelled.id))
        if key in cancelled_seen:
            continue
        cancelled_seen.add(key)
        cancelled_reservation_refund += int(cancelled.refunded_amount or 0)
    reservation_fulfilled_orders = [order for order in reservation_orders if order.fulfillment_status == "fulfilled"]
    reservation_pending_orders = [order for order in reservation_orders if order.fulfillment_status in {"queued", "fulfilling", "manual_review"}]
    reservation_refunded = int(reservation[2] or 0) + int(cancelled_reservation_refund)
    # Online payments and recharge cards share a ledger type; their recorded
    # reference identifies the source. Unknown historical sources stay separate.
    ledger_rows = list((await db.execute(
        select(WalletLedger).where(
            WalletLedger.created_at >= start_at,
            WalletLedger.created_at < end_at,
        ).order_by(WalletLedger.created_at.asc(), WalletLedger.id.asc())
    )).scalars().all())
    ledger_inflow = sum(max(int(row.amount or 0), 0) for row in ledger_rows)
    ledger_outflow = sum(max(-int(row.amount or 0), 0) for row in ledger_rows)
    ledger_net = sum(int(row.amount or 0) for row in ledger_rows)
    recharge_rows = {source: [] for source in ("online", "cdk", "other")}
    for row in ledger_rows:
        source = recharge_source(row.ledger_type, row.reference_type)
        if source is not None and int(row.amount or 0) > 0:
            recharge_rows[source].append(row)
    cdk_rows = recharge_rows["cdk"]
    cdk_recharge_amount = sum(int(row.amount or 0) for row in cdk_rows)
    # 18 bps is the currently used 0.18% reference fee.  Keep it as a
    # separate estimate so external settlement fees never alter wallet data.
    cdk_fee_amount = (cdk_recharge_amount * 18 + 5000) // 10000
    admin_inflow = sum(int(row.amount or 0) for row in ledger_rows if row.ledger_type == "admin_adjust" and int(row.amount or 0) > 0)
    admin_outflow = sum(-int(row.amount or 0) for row in ledger_rows if row.ledger_type == "admin_adjust" and int(row.amount or 0) < 0)
    ledger_breakdown: dict[str, dict[str, int | str]] = {}
    for row in ledger_rows:
        ledger_type = str(row.ledger_type or "other")
        entry = ledger_breakdown.setdefault(ledger_type, {
            "ledger_type": ledger_type,
            "label": ledger_type_label(ledger_type),
            "count": 0,
            "inflow_amount": 0,
            "outflow_amount": 0,
            "net_amount": 0,
        })
        amount = int(row.amount or 0)
        entry["count"] = int(entry["count"]) + 1
        entry["inflow_amount"] = int(entry["inflow_amount"]) + max(amount, 0)
        entry["outflow_amount"] = int(entry["outflow_amount"]) + max(-amount, 0)
        entry["net_amount"] = int(entry["net_amount"]) + amount
    ledger_daily: dict[str, dict[str, int | str]] = {}
    for row in ledger_rows:
        day = row.created_at.strftime("%Y-%m-%d")
        entry = ledger_daily.setdefault(day, {
            "ledger_inflow_amount": 0,
            "ledger_outflow_amount": 0,
            "ledger_net_amount": 0,
            "cdk_recharge_amount": 0,
            "online_recharge_amount": 0,
            "other_recharge_amount": 0,
            "admin_adjust_in_amount": 0,
            "admin_adjust_out_amount": 0,
        })
        amount = int(row.amount or 0)
        entry["ledger_inflow_amount"] = int(entry["ledger_inflow_amount"]) + max(amount, 0)
        entry["ledger_outflow_amount"] = int(entry["ledger_outflow_amount"]) + max(-amount, 0)
        entry["ledger_net_amount"] = int(entry["ledger_net_amount"]) + amount
        source = recharge_source(row.ledger_type, row.reference_type)
        if source is not None and amount > 0:
            key = f"{source}_recharge_amount"
            entry[key] = int(entry[key]) + amount
        if row.ledger_type == "admin_adjust":
            if amount > 0:
                entry["admin_adjust_in_amount"] = int(entry["admin_adjust_in_amount"]) + amount
            elif amount < 0:
                entry["admin_adjust_out_amount"] = int(entry["admin_adjust_out_amount"]) + -amount
    for entry in trend:
        entry.update(ledger_daily.get(str(entry["date"]), {
            "ledger_inflow_amount": 0,
            "ledger_outflow_amount": 0,
            "ledger_net_amount": 0,
            "cdk_recharge_amount": 0,
            "online_recharge_amount": 0,
            "other_recharge_amount": 0,
            "admin_adjust_in_amount": 0,
            "admin_adjust_out_amount": 0,
        }))
    summary = {"order_count": len(orders), "paid_order_count": counts.get("paid", 0), "refunded_order_count": counts.get("refunded", 0) + counts.get("partially_refunded", 0), "partially_refunded_order_count": counts.get("partially_refunded", 0), "duplicate_order_count": duplicate_order_count, "gross_amount": gross, "refunded_amount": refunded_total, "net_amount": net_total, "platform_sales_amount": platform_total, "agent_markup_amount": markup_total, "platform_commission_amount": platform_commission_total, "distributor_markup_amount": max(0, markup_total - platform_commission_total), "cdk_recharge_amount": cdk_recharge_amount, "cdk_redeemed_count": len(cdk_rows), "cdk_fee_amount": cdk_fee_amount, "ledger_inflow_amount": ledger_inflow, "ledger_outflow_amount": ledger_outflow, "ledger_net_amount": ledger_net, "admin_adjust_in_amount": admin_inflow, "admin_adjust_out_amount": admin_outflow, "admin_adjust_net_amount": admin_inflow - admin_outflow, "reservation_order_count": len(reservation_orders), "reservation_gross_amount": sum(amounts(order)[0] for order in reservation_orders), "reservation_refunded_amount": reservation_refunded, "reservation_fulfilled_order_count": len(reservation_fulfilled_orders), "reservation_fulfilled_gross_amount": sum(amounts(order)[0] for order in reservation_fulfilled_orders), "reservation_pending_order_count": len(reservation_pending_orders), "reservation_pending_gross_amount": sum(amounts(order)[0] for order in reservation_pending_orders)}
    for source in ("online", "other"):
        summary[f"{source}_recharge_amount"] = sum(int(row.amount or 0) for row in recharge_rows[source])
        summary[f"{source}_recharge_count"] = len(recharge_rows[source])
    for key in ("gross_amount", "refunded_amount", "net_amount", "platform_sales_amount", "agent_markup_amount", "platform_commission_amount", "distributor_markup_amount", "cdk_recharge_amount", "online_recharge_amount", "other_recharge_amount", "cdk_fee_amount", "ledger_inflow_amount", "ledger_outflow_amount", "ledger_net_amount", "admin_adjust_in_amount", "admin_adjust_out_amount", "admin_adjust_net_amount"):
        summary[f"{key}_minor"] = summary[key]
    return _json({"period": {"start_date": start_at.strftime("%Y-%m-%d"), "end_date": (end_at - timedelta(days=1)).strftime("%Y-%m-%d")}, "summary": summary, "trend": trend, "ledger_breakdown": sorted(ledger_breakdown.values(), key=lambda row: str(row["ledger_type"])), "products": list(product_rows), "agents": list(agent_rows), "reservation": {"order_count": len(reservation_orders), "gross_amount": sum(amounts(order)[0] for order in reservation_orders), "refunded_amount": reservation_refunded, "fulfilled_order_count": len(reservation_fulfilled_orders), "fulfilled_gross_amount": sum(amounts(order)[0] for order in reservation_fulfilled_orders), "pending_order_count": len(reservation_pending_orders), "pending_gross_amount": sum(amounts(order)[0] for order in reservation_pending_orders)}}, no_store=True)


@router.get("/dashboard")
async def admin_dashboard_data(
    start_date: str | None = None,
    end_date: str | None = None,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """Return the single read-only aggregate used by the operations dashboard."""
    now = get_now()
    end_at = _sales_period(end_date, default=datetime(now.year, now.month, now.day) + timedelta(days=1))
    if end_date:
        end_at += timedelta(days=1)
    start_at = _sales_period(start_date, default=end_at - timedelta(days=7))
    if end_at <= start_at:
        raise HTTPException(status_code=422, detail="结束日期必须晚于开始日期")
    if end_at - start_at > timedelta(days=366):
        raise HTTPException(status_code=422, detail="统计区间不能超过 366 天")

    # Keep every monetary number and the product ranking identical to the
    # existing sales-stats endpoint. The dashboard adds operational counters
    # around that report in the same request.
    sales_response = await sales_stats(
        start_date=start_at.strftime("%Y-%m-%d"),
        end_date=(end_at - timedelta(days=1)).strftime("%Y-%m-%d"),
        db=db,
        principal=principal,
    )
    sales_payload = json.loads(sales_response.body)

    async def grouped_counts(model, column, *conditions):
        rows = (await db.execute(
            select(column, func.count()).select_from(model).where(*conditions).group_by(column)
        )).all()
        return {str(key or "unknown"): int(count) for key, count in rows}

    card_conditions = (RedemptionCode.pool_type == "normal",)
    card_status = await grouped_counts(RedemptionCode, RedemptionCode.status, *card_conditions)
    refunded_count = int(await db.scalar(select(func.count(RedemptionCode.id)).where(
        *card_conditions, redemption_service._refunded_expression(),
    )) or 0)
    card_total = int(sum(card_status.values()))
    cards = {
        "total": card_total,
        "unused": int(card_status.get("unused", 0)),
        "used": int(card_status.get("used", 0) + card_status.get("warranty_active", 0)),
        "expired": int(card_status.get("expired", 0)),
        "destroyed": int(card_status.get("destroyed", 0)),
        "refunded": refunded_count,
    }

    asset_status = await grouped_counts(CredentialAsset, CredentialAsset.status)
    manual_status = await grouped_counts(ManualInventoryItem, ManualInventoryItem.status)
    from app.routes.admin_task_history import history_query, page_summaries

    # Ordinary/JSON redemptions and multi-account adds share the existing
    # read-only task projection; replacements and background jobs stay out.
    task_source = history_query(include_search=False, workbench=True)
    redemption_tasks = select(task_source).where(task_source.c.type == "redemption").subquery()
    job_status = {
        state: int(count) for state, count in (await db.execute(
            select(redemption_tasks.c.status, func.count())
            .group_by(redemption_tasks.c.status)
        )).all()
    }

    available_json = int(await db.scalar(select(func.count(CredentialAsset.id)).where(
        CredentialAsset.status == "ready",
        or_(CredentialAsset.credential_expires_at.is_(None), CredentialAsset.credential_expires_at > now),
    )) or 0)
    available_manual = int(await db.scalar(select(func.count(ManualInventoryItem.id)).where(
        ManualInventoryItem.status == "in_stock",
    )) or 0)
    unused_agent_balance = int(await db.scalar(
        select(func.coalesce(func.sum(AgentWallet.balance), 0))
        .select_from(AgentWallet)
        .join(Account, Account.id == AgentWallet.agent_id)
        .where(Account.role == ROLE_AGENT, Account.status != "deleted")
    ) or 0)
    agent_counts = await grouped_counts(
        Account, Account.status, Account.role == ROLE_AGENT,
    )
    active_agents = int(agent_counts.get("active", 0))
    distribution_agents = int(await db.scalar(select(func.count(Account.id)).where(
        Account.role == ROLE_AGENT, Account.distribution_enabled.is_(True), Account.status != "deleted",
    )) or 0)

    latest_orders = list((await db.execute(
        select(AgentOrder).where(
            AgentOrder.created_at >= start_at,
            AgentOrder.created_at < end_at,
        ).options(
            selectinload(AgentOrder.agent),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
        ).order_by(AgentOrder.created_at.desc(), AgentOrder.id.desc()).limit(12)
    )).scalars().all())
    orders = []
    for order in latest_orders:
        products = " / ".join(item.product.name for item in order.items if item.product) or "订单商品"
        orders.append({
            "id": order.id,
            "order_no": f"ORD-{order.id:08d}",
            "product_name": products,
            "agent_name": (order.agent.display_name or order.agent.username) if order.agent else f"会员 #{order.agent_id}",
            "amount": int(order.total_amount or 0),
            "status": order.status,
            "fulfillment_status": order.fulfillment_status,
            "created_at": order.created_at,
        })

    # The cockpit is an operational queue, not a failure archive. Terminal
    # redemption failures remain searchable in task history but must not look
    # like current work or create a permanent todo.
    active_job_statuses = ("queued", "processing", "running", "needs_review", "review", "waiting_user")
    current_redemption_statuses = ("queued", "processing", "running", "needs_review", "review", "waiting_user")
    latest_jobs = (await db.execute(
        select(redemption_tasks)
        .where(redemption_tasks.c.status.in_(current_redemption_statuses))
        .order_by(redemption_tasks.c.created_at.desc(), redemption_tasks.c.kind,
                  redemption_tasks.c.identifier.desc()).limit(12)
    )).mappings().all()
    task_views = await page_summaries(db, latest_jobs)
    jobs = [{
        "id": job["key"],
        "reference": f"{'M' if job['kind'] == 'warranty' else 'R'}-{job['id']}",
        "title": "多账号兑换" if job["kind"] == "warranty" else
                 "JSON 兑换" if job.get("delivery_mode") == "json" else "邮箱兑换",
        "email": job.get("email") or job.get("subject_label") or "JSON 凭证交付",
        "stage": job.get("stage"),
        "status": job["status"],
        "status_label": job["status_label"],
        "created_at": job["created_at"],
    } for job in task_views]

    # The right-hand cockpit feed is a redemption log for the selected period,
    # not only the currently queued worker jobs. RedemptionRecord is the
    # canonical source for invite and fixed-workspace JSON redemptions. A JSON
    # delivery without a fixed workspace has no RedemptionRecord, so include
    # its delivery row as a fallback while avoiding duplicate code entries.
    redemption_result = await db.execute(
        select(RedemptionRecord, RedemptionCode, CardProduct.name, Team.team_name)
        .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
        .outerjoin(CardProduct, CardProduct.id == RedemptionCode.product_id)
        .outerjoin(Team, Team.id == RedemptionRecord.team_id)
        .where(
            RedemptionRecord.redeemed_at >= start_at,
            RedemptionRecord.redeemed_at < end_at,
        )
        .order_by(RedemptionRecord.redeemed_at.desc(), RedemptionRecord.id.desc())
    )
    redemption_records = list(redemption_result.all())
    recorded_code_ids = {int(code.id) for _, code, _, _ in redemption_records}
    delivery_conditions = [
        or_(
            and_(
                CredentialDeliveryRecord.delivered_at.is_not(None),
                CredentialDeliveryRecord.delivered_at >= start_at,
                CredentialDeliveryRecord.delivered_at < end_at,
            ),
            and_(
                CredentialDeliveryRecord.delivered_at.is_(None),
                CredentialDeliveryRecord.created_at >= start_at,
                CredentialDeliveryRecord.created_at < end_at,
            ),
        ),
    ]
    if recorded_code_ids:
        delivery_conditions.append(~CredentialDeliveryRecord.redemption_code_id.in_(recorded_code_ids))
    delivery_result = await db.execute(
        select(CredentialDeliveryRecord, CredentialAsset.email_normalized,
               RedemptionCode, CardProduct.name)
        .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
        .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
        .outerjoin(CardProduct, CardProduct.id == RedemptionCode.product_id)
        .where(*delivery_conditions)
        .order_by(
            func.coalesce(CredentialDeliveryRecord.delivered_at, CredentialDeliveryRecord.created_at).desc(),
            CredentialDeliveryRecord.id.desc(),
        )
    )
    delivery_records = list(delivery_result.all())
    redemption_logs = []
    for record, code, product_name, team_name in redemption_records:
        redemption_logs.append({
            "id": f"record:{record.id}",
            "record_id": int(record.id),
            "code_id": int(code.id),
            "code_ref": short_redemption_code(code.code),
            "product_name": product_name or "独立卡密",
            "email": record.email,
            "team_name": team_name or f"Team #{record.team_id}",
            "mode": "json" if code.delivery_mode_snapshot == "json" else "invite",
            "seat_type": record.seat_type,
            "status": record.status,
            "status_label": {
                "active": "已生效",
                "revoked": "已撤回",
                "expired": "已到期",
            }.get(record.status, record.status or "未知"),
            "occurred_at": record.redeemed_at,
            "path": f"/transactions?tab=records&record_id={record.id}&detail={record.id}",
        })
    for delivery, email, code, product_name in delivery_records:
        occurred_at = delivery.delivered_at or delivery.created_at
        redemption_logs.append({
            "id": f"delivery:{delivery.id}",
            "delivery_id": int(delivery.id),
            "code_id": int(code.id),
            "code_ref": short_redemption_code(code.code),
            "product_name": product_name or "JSON 账号",
            "email": email,
            "team_name": "JSON 成品交付",
            "mode": "json",
            "seat_type": code.seat_type,
            "status": delivery.status,
            "status_label": {
                "pending": "待领取",
                "delivered": "已交付",
                "replaced": "已替换",
                "revoked": "已撤销",
            }.get(delivery.status, delivery.status or "未知"),
            "occurred_at": occurred_at,
            "path": "/transactions?tab=deliveries&mode=json",
        })
    redemption_logs.sort(
        key=lambda row: (row.get("occurred_at") or datetime.min, str(row["id"])),
        reverse=True,
    )
    redemption_summary = {
        "total": len(redemption_logs),
        "effective": sum(row["status"] in {"active", "delivered"} for row in redemption_logs),
        "pending": sum(row["status"] in {"pending"} for row in redemption_logs),
        "closed": sum(row["status"] in {"revoked", "expired", "replaced"} for row in redemption_logs),
    }

    todos = []
    attention_tasks = sum(job_status.get(state, 0) for state in ("needs_review", "review", "waiting_user"))
    if attention_tasks:
        todos.append({
            "key": "jobs",
            "title": "兑换任务待核对",
            "count": int(attention_tasks),
            "tone": "warning",
        })
    pending_tickets = int(await db.scalar(select(func.count(WarrantyTicket.id)).where(
        WarrantyTicket.status.in_(("pending", "reviewing", "waiting_user")),
    )) or 0)
    if pending_tickets:
        todos.append({
            "key": "support",
            "title": "售后工单需要处理",
            "count": pending_tickets,
            "path": "/transactions?tab=support",
            "tone": "danger",
        })
    team_anomaly_count = int(await db.scalar(select(func.count(Team.id)).where(
        Team.status != "deleted",
        or_(
            Team.status.in_(("error", "banned", "expired", "delinquent", "deactivated")),
            and_(Team.expires_at.is_not(None), Team.expires_at <= now),
        ),
    )) or 0)
    if team_anomaly_count:
        todos.append({
            "key": "team_anomalies",
            "title": "工作区账号异常",
            "count": team_anomaly_count,
            "path": "/",
            "tone": "danger",
        })
    asset_anomaly_count = int(await db.scalar(select(func.count(CredentialAsset.id)).where(
        or_(
            CredentialAsset.status == "quarantined",
            and_(CredentialAsset.validation_error.is_not(None), CredentialAsset.status != "revoked"),
        ),
    )) or 0)
    if asset_anomaly_count:
        todos.append({
            "key": "asset_anomalies",
            "title": "成品账号异常",
            "count": asset_anomaly_count,
            "path": "/inventory?tab=assets&health=abnormal",
            "tone": "danger",
        })
    # 预警按卡密实际使用期限计算：未来 30 分钟内到期的正常卡密，
    # 包括统一到期、时效卡和质保卡的独立到期字段。
    expiring_until = now + timedelta(minutes=30)
    expiring_fields = (
        RedemptionCode.expires_at,
        RedemptionCode.absolute_expires_at,
        RedemptionCode.valid_until_at,
        RedemptionCode.warranty_deadline,
        RedemptionCode.warranty_expires_at,
        RedemptionCode.fixed_expires_at,
    )
    expiring_codes = int(await db.scalar(select(func.count(RedemptionCode.id)).where(
        RedemptionCode.pool_type == "normal",
        RedemptionCode.status.in_(("unused", "used", "warranty_active")),
        or_(*(
            and_(field.is_not(None), field > now, field <= expiring_until)
            for field in expiring_fields
        )),
    )) or 0)
    if expiring_codes:
        todos.append({
            "key": "expiring_codes",
            "title": "卡密时长不足",
            "count": expiring_codes,
            "path": "/catalog?tab=codes",
            "tone": "warning",
        })
    pending_applications = int(await db.scalar(select(func.count(AgentApplication.id)).where(
        AgentApplication.status == "pending",
    )) or 0)
    if pending_applications:
        todos.append({"key": "applications", "title": "待审核会员申请", "count": pending_applications, "path": "/agents?tab=applications", "tone": "danger"})
    pending_orders = int(await db.scalar(select(func.count(AgentOrder.id)).where(
        AgentOrder.status.in_(("paid", "partially_refunded")),
        AgentOrder.fulfillment_status.in_(("queued", "fulfilling", "manual_review")),
    )) or 0)
    if pending_orders:
        todos.append({"key": "orders", "title": "待履约订单", "count": pending_orders, "path": "/transactions?tab=orders", "tone": "primary"})

    summary = sales_payload.get("summary", {})
    redemption_daily: dict[str, int] = {}
    redemption_rows = list((await db.execute(
        select(RedemptionRecord.redeemed_at).where(
            RedemptionRecord.redeemed_at >= start_at,
            RedemptionRecord.redeemed_at < end_at,
        )
    )).scalars().all())
    delivery_rows = list((await db.execute(
        select(CredentialDeliveryRecord.delivered_at).where(
            CredentialDeliveryRecord.delivered_at >= start_at,
            CredentialDeliveryRecord.delivered_at < end_at,
            CredentialDeliveryRecord.status.in_(("delivered", "replaced", "revoked")),
        )
    )).scalars().all())
    for redeemed_at in [*redemption_rows, *delivery_rows]:
        if redeemed_at is not None:
            day = redeemed_at.strftime("%Y-%m-%d")
            redemption_daily[day] = redemption_daily.get(day, 0) + 1
    trend = sales_payload.get("trend", [])
    for row in trend:
        row["redemption_count"] = redemption_daily.get(str(row["date"]), 0)

    channel_rows = list((await db.execute(
        select(
            EpayRechargeOrder.payment_type,
            func.count(EpayRechargeOrder.id),
            func.coalesce(func.sum(EpayRechargeOrder.amount_minor), 0),
        ).where(
            EpayRechargeOrder.status == "paid",
            func.coalesce(EpayRechargeOrder.paid_at, EpayRechargeOrder.created_at) >= start_at,
            func.coalesce(EpayRechargeOrder.paid_at, EpayRechargeOrder.created_at) < end_at,
        ).group_by(EpayRechargeOrder.payment_type)
    )).all())
    recharge_channels = [{
        "channel": str(payment_type or "unknown"),
        "order_count": int(order_count or 0),
        "amount": int(amount or 0),
    } for payment_type, order_count, amount in channel_rows]
    recharge_channels.sort(key=lambda row: (-row["amount"], row["channel"]))

    seat_overview = await seat_inventory_service.overview(db)
    return _json({
        "period": sales_payload.get("period"),
        "summary": summary,
        "trend": trend,
        "products": sales_payload.get("products", []),
        "consumers": sales_payload.get("agents", []),
        "recharge_channels": recharge_channels,
        "cards": cards,
        "inventory": {
            "json_available": available_json,
            "manual_available": available_manual,
            "json_status": asset_status,
            "manual_status": manual_status,
        },
        "seats": {
            "available": int(seat_overview.get("available_seats", 0)),
            "standard_available": int(seat_overview.get("standard_available_seats", 0)),
            "premium_available": int(seat_overview.get("premium_available_seats", 0)),
            "sync": seat_overview.get("sync", {}),
        },
        "agents": {
            "active": active_agents,
            "distribution": distribution_agents,
            "unused_balance": unused_agent_balance,
            "status": agent_counts,
        },
        "tasks": {"active": int(sum(job_status.get(key, 0) for key in active_job_statuses)), "status": job_status, "items": jobs},
        "redemptions": redemption_logs,
        "redemption_summary": redemption_summary,
        "orders": orders,
        "todos": todos,
        "accounting": {
            "platform_settlement": int(summary.get("platform_sales_amount", 0)),
            "agent_markup": int(summary.get("agent_markup_amount", 0)),
            "platform_commission": int(summary.get("platform_commission_amount", 0)),
            "distributor_markup": int(summary.get("distributor_markup_amount", 0)),
            "online_recharge": int(summary.get("online_recharge_amount", 0)),
            "cdk_recharge": int(summary.get("cdk_recharge_amount", 0)),
        },
    }, no_store=True)


@router.get("/commerce/stats")
async def admin_commerce_stats_compat(
    period: str = "today", start: str | None = None, end: str | None = None,
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session),
):
    """Canonical admin URL for the commerce summary resource."""
    from app.routes.agent_portal import commerce_admin_stats
    return await commerce_admin_stats(principal=principal, db=db, period=period, start=start, end=end)


@router.get("/commerce/sales")
async def admin_commerce_sales_compat(
    page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None,
    end: str | None = None, agent_id: int | None = None, status: str | None = None,
    user: str | None = None, sort: str = "time", order: str = "desc",
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session),
):
    """Canonical admin URL for deduplicated commerce sales details."""
    from app.routes.agent_portal import commerce_admin_sales
    return await commerce_admin_sales(principal=principal, db=db, page=page, page_size=page_size,
        period=period, start=start, end=end, agent_id=agent_id, status=status, user=user,
        sort=sort, order=order)


@router.get("/commerce/cdks")
async def admin_commerce_cdks_compat(
    page: int = 1, page_size: int = 20, period: str = "today", start: str | None = None,
    end: str | None = None, agent_id: int | None = None, status: str | None = None,
    sort: str = "time", order: str = "desc",
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session),
):
    """Canonical admin URL for commerce CDK details."""
    from app.routes.agent_portal import commerce_admin_cdks
    return await commerce_admin_cdks(principal=principal, db=db, page=page, page_size=page_size,
        period=period, start=start, end=end, agent_id=agent_id, status=status,
        sort=sort, order=order)


@router.get("/agent-orders")
async def list_agent_orders(
    request: Request,
    agent_id: int | None = None,
    order_status: str | None = Query(None, alias="status"),
    q: str = Query("", max_length=200),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    product_id: int | None = None, order_type: str | None = None,
    fulfillment_status: str | None = None,
    start_date: str | None = None, end_date: str | None = None,
    sort: str | None = None, order: str = "desc",
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = []
    if agent_id is not None:
        filters.append(AgentOrder.agent_id == agent_id)
    if order_status:
        filters.append(AgentOrder.status == order_status)
    if product_id:
        filters.append(AgentOrder.items.any(AgentOrderItem.product_id == product_id))
    if order_type:
        filters.append(AgentOrder.order_type == order_type)
    if fulfillment_status:
        filters.append(AgentOrder.fulfillment_status == fulfillment_status)
    filters.extend(date_filters(AgentOrder.created_at, start_date, end_date))
    keyword = q.strip()
    if keyword:
        # Relationship EXISTS clauses keep one row per order even when several
        # cards or products match, and search before applying pagination.
        contains = lambda column: func.lower(column).contains(keyword.lower(), autoescape=True)
        matches = [
            AgentOrder.agent.has(or_(*(contains(column) for column in (
                Account.agent_no, Account.username, Account.display_name, Account.email,
            )))),
            AgentOrder.items.any(AgentOrderItem.product.has(contains(CardProduct.name))),
            AgentOrder.items.any(AgentOrderItem.allocations.any(
                AgentCodeAllocation.redemption_code.has(contains(RedemptionCode.code))
            )),
        ]
        order_number = re.fullmatch(r"(?:ORD-)?(\d+)", keyword, flags=re.IGNORECASE)
        if order_number and 0 < int(order_number[1]) <= 2**63 - 1:
            matches.append(AgentOrder.id == int(order_number[1]))
        filters.append(or_(*matches))
    total = int(await db.scalar(select(func.count(AgentOrder.id)).where(*filters)))
    rows = list((await db.execute(ordered(
        select(AgentOrder).where(*filters).options(
            selectinload(AgentOrder.agent),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations).selectinload(AgentCodeAllocation.redemption_code),
        ), {"id": AgentOrder.id, "created_at": AgentOrder.created_at,
            "total_amount": AgentOrder.total_amount, "refunded_amount": AgentOrder.refunded_amount,
            "fulfilled_at": AgentOrder.fulfilled_at}, sort, order)
        .offset((page - 1) * per_page).limit(per_page)
    )).scalars().all())
    commission_totals = await commission_totals_by_order(db, [row.id for row in rows])
    items = []
    for row in rows:
        product_names = [item.product.name for item in row.items if item.product is not None]
        lifecycles = [
            allocation_lifecycle(allocation, now=get_now())
            for item in row.items for allocation in item.allocations
        ]
        delivery_status, delivery_status_label = summarize_order_delivery(row.status, lifecycles)
        commission = commission_totals.get(row.id, empty_commission_projection())
        items.append({
            "id": row.id, "order_no": f"ORD-{row.id:08d}", "agent_id": row.agent_id,
            "agent_name": row.agent.display_name or row.agent.username if row.agent else f"会员 #{row.agent_id}",
            "agent_no": row.agent.agent_no if row.agent else None,
            "status": row.status, "status_label": delivery_status_label,
            "delivery_status": delivery_status,
            "payment_status_label": _order_payment_status_label(row),
            "total_amount": row.total_amount, "total_amount_yuan": minor_to_yuan_display(row.total_amount),
            "refunded_amount": row.refunded_amount, "refunded_amount_yuan": minor_to_yuan_display(row.refunded_amount),
            **commission,
            "commission_gross_amount_yuan": minor_to_yuan_display(commission["commission_gross_amount"]),
            "commission_reversed_amount_yuan": minor_to_yuan_display(commission["commission_reversed_amount"]),
            "commission_net_amount_yuan": minor_to_yuan_display(commission["commission_net_amount"]),
            "product_name": ", ".join(product_names) or "—", "created_at": row.created_at, "updated_at": row.updated_at,
            "quantity": sum(item.quantity for item in row.items),
            **order_fulfillment_projection(row, lifecycles),
        })
    pagination = {"page": page, "current_page": page, "per_page": per_page, "total": total,
                  "total_pages": max(1, (total + per_page - 1) // per_page)}
    payload = {"items": items, "pagination": pagination}
    if _wants_html(request):
        context = await _admin_page_context(request, db, principal, "orders", orders=items,
            pagination=pagination, filters={"agent_id": agent_id or "", "status": order_status or "", "q": keyword},
            previous_page_url=str(request.url.include_query_params(page=max(1, page - 1))),
            next_page_url=str(request.url.include_query_params(page=min(pagination["total_pages"], page + 1))))
        return _html_page(request, "admin/agent_orders/index.html", context)
    return _json(payload, no_store=True)


@router.get("/agent-orders/{order_id}")
async def get_agent_order(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    row = (await db.execute(
        select(AgentOrder).where(AgentOrder.id == order_id).options(
            selectinload(AgentOrder.agent), selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations).selectinload(AgentCodeAllocation.redemption_code),
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    now = get_now()
    from app.utils.card_usage import ordinary_card_usage
    ordinary_usage = await ordinary_card_usage(db, [
        allocation.redemption_code for item in row.items for allocation in item.allocations
    ])
    order_codes = [
        allocation.redemption_code.code
        for item in row.items
        for allocation in item.allocations
        if allocation.redemption_code is not None
    ]
    active_codes: set[str] = set()
    admin_refund_closed_codes: set[str] = set()
    if order_codes:
        record_rows = (await db.execute(
            select(
                RedemptionRecord.code,
                RedemptionRecord.status,
                RedemptionRecord.revoke_reason,
            ).where(RedemptionRecord.code.in_(order_codes))
        )).all()
        active_codes = {
            str(record.code)
            for record in record_rows
            if record.status == "active"
        }
        admin_refund_closed_codes = {
            str(record.code)
            for record in record_rows
            if record.revoke_reason == "admin_allocation_refund"
        }
    from app.models import CredentialAsset, CredentialDeliveryRecord
    asset_links = {}
    delivery_rows = (await db.execute(
        select(CredentialDeliveryRecord.redemption_code_id, CredentialAsset.id, CredentialAsset.email_normalized)
        .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
        .where(CredentialDeliveryRecord.order_id == order_id)
    )).all()
    for code_id, asset_id, email in delivery_rows:
        asset_links.setdefault(code_id, []).append({"id": asset_id, "email": email})
    lifecycles = []
    items = []
    from app.utils.refund_status import refunded_order_allocations, mark_refunded
    refunded_allocations = await refunded_order_allocations(db, order_id)
    for item in row.items:
        allocations = []
        for allocation in item.allocations:
            lifecycle = allocation_lifecycle(allocation, now=now)
            if allocation.id in refunded_allocations:
                lifecycle = mark_refunded(lifecycle)
            lifecycles.append(lifecycle)
            code = allocation.redemption_code
            unredeemed_refundable = bool(
                row.status == "paid"
                and allocation.status == "allocated"
                and code is not None
                and code.status == "unused"
                and code.used_at is None
                and code.redeeming_token is None
            )
            active_refundable = bool(
                row.status == "paid"
                and allocation.status == "redeemed"
                and code is not None
                and code.status == "used"
                and code.code in active_codes
                and code.redeeming_token is None
            )
            retry_refundable = bool(
                row.status == "paid"
                and allocation.status in {"redeemed", "expired_redeemed"}
                and code is not None
                and code.status == "destroyed"
                and code.code in admin_refund_closed_codes
                and code.redeeming_token is None
            )
            from app.utils.order_lifecycle import card_warranty_projection
            warranty_data = await card_warranty_projection(db, code, ordinary_usage=ordinary_usage)
            if warranty_data["redemption_policy"] == "multi_account":
                # Used multi-account cards can be refunded through the same
                # safe close-then-refund flow as ordinary used cards.
                unredeemed_refundable = bool(unredeemed_refundable
                    and not warranty_data["used_redemptions"]
                    and not warranty_data["reserved_redemptions"]
                    and not warranty_data["binding_count"]
                    and not warranty_data["busy"]
                    and warranty_data["warranty_state"] in {"inactive", "active"})
            closed_unredeemed_refundable = bool(
                row.status == "paid" and allocation.status == "expired_unredeemed"
                and code is not None and code.redemption_policy == "multi_account"
                and code.status == code.warranty_state == "destroyed"
                and code.used_at is None and code.redeeming_token is None
                and not warranty_data.get("used_redemptions")
                and not warranty_data.get("reserved_redemptions")
                and not warranty_data.get("binding_count") and not warranty_data.get("busy")
            )
            refundable = unredeemed_refundable or active_refundable or retry_refundable or closed_unredeemed_refundable
            # 被订单预留锁定、但从未真正兑换的卡：正常路径会因"占用"被拒，
            # 这里额外暴露 force_refundable，让管理员可强制退款并释放占用名额。
            force_refundable = bool(
                not refundable
                and row.status == "paid"
                and allocation.status == "allocated"
                and code is not None
                and code.status == "unused"
                and code.used_at is None
                and code.redeeming_token is None
                and not warranty_data.get("used_redemptions")
                and not warranty_data.get("reserved_redemptions")
                and not warranty_data.get("binding_count")
                and not warranty_data.get("busy")
            )
            allocations.append({
                **warranty_data,
                "id": allocation.id,
                "redemption_code_id": allocation.redemption_code_id,
                "assets": asset_links.get(allocation.redemption_code_id, []),
                "code": code.code if code else None,
                "status": lifecycle["delivery_status"],
                "status_label": lifecycle["delivery_label"],
                "refundable": refundable,
                "force_refundable": force_refundable,
                "entire_order_refundable": unredeemed_refundable,
                "refund_requires_destroy": active_refundable or retry_refundable,
                "timer_status": lifecycle["timer_status"],
                "timer_label": lifecycle["timer_label"],
                "timer_start_at": lifecycle["timer_start_at"].strftime("%Y-%m-%d %H:%M:%S") if lifecycle["timer_start_at"] else "—",
                "release_at": lifecycle["release_at"].strftime("%Y-%m-%d %H:%M:%S") if lifecycle["release_at"] else "—",
                "buffer_minutes": (
                    max(0, round((lifecycle["timer_start_at"] - allocation.allocated_at).total_seconds() / 60))
                    if (
                        lifecycle["timer_start_at"]
                        and allocation.allocated_at
                        and getattr(allocation.redemption_code, "absolute_expires_at", None) is not None
                    ) else 0
                ),
                "valid_hours": int(getattr(allocation.redemption_code, "valid_hours_after_redeem", 0) or 0),
                "allocated_at": allocation.allocated_at,
                "redeemed_at": allocation.redeemed_at,
                "voided_at": allocation.voided_at,
            })
        items.append({
            "id": item.id,
            "product_id": item.product_id,
            "product_name": item.product.name if item.product else "—",
            "quantity": item.quantity,
            "standard_price": item.standard_price_snapshot,
            "pickup_price": item.pickup_price_snapshot,
            "acquisition_price": item.acquisition_price_snapshot,
            "agent_markup_amount": item.agent_markup_amount,
            "unit_price": item.unit_price,
            "unit_price_yuan": minor_to_yuan_display(item.unit_price),
            "line_total": item.line_total,
            "line_total_yuan": minor_to_yuan_display(item.line_total),
            "allocations": allocations,
        })
    delivery_status, delivery_status_label = summarize_order_delivery(row.status, lifecycles)
    all_allocations = [
        allocation
        for item in items
        for allocation in item["allocations"]
    ]
    commission = (await commission_totals_by_order(db, [row.id])).get(
        row.id, empty_commission_projection()
    )
    commission_entries = await commission_entries_for_order(db, row.id)
    fulfillment = order_fulfillment_projection(row, lifecycles)
    from app.services.manual_inventory import manual_delivery_projection
    manual_deliveries = await manual_delivery_projection(db, row, include_content=True)
    order = {"id": row.id, "order_no": f"ORD-{row.id:08d}", "agent_id": row.agent_id,
             "agent_name": row.agent.display_name or row.agent.username if row.agent else f"会员 #{row.agent_id}",
             "agent_no": row.agent.agent_no if row.agent else None,
             "status": row.status,
             "status_label": delivery_status_label,
             "delivery_status": delivery_status,
             "payment_status_label": _order_payment_status_label(row),
             "total_amount": row.total_amount, "total_amount_yuan": minor_to_yuan_display(row.total_amount),
             "refunded_amount": row.refunded_amount, "refunded_amount_yuan": minor_to_yuan_display(row.refunded_amount),
             **commission,
             "commission_gross_amount_yuan": minor_to_yuan_display(commission["commission_gross_amount"]),
             "commission_reversed_amount_yuan": minor_to_yuan_display(commission["commission_reversed_amount"]),
             "commission_net_amount_yuan": minor_to_yuan_display(commission["commission_net_amount"]),
             "commission_entries": commission_entries,
             "refunded_at": row.refunded_at, "created_at": row.created_at, "updated_at": row.updated_at,
             "manual_deliveries": manual_deliveries,
             "can_refund_entire_order": (row.status == "paid" and any(x["status"] == "delivered" for x in manual_deliveries)) or fulfillment["can_cancel"] or (bool(all_allocations) and all(item["entire_order_refundable"] for item in all_allocations)),
             "refundable_count": sum(1 for item in all_allocations if item["refundable"]),
             "items": items, **fulfillment}
    if _wants_html(request):
        context = await _admin_page_context(request, db, principal, "orders", order=order)
        return _html_page(request, "admin/agent_orders/detail.html", context)
    return _json({"order": order}, no_store=True)


@router.post("/agent-orders/{order_id}/manual-fulfill")
async def manual_fulfill_agent_order(order_id: int, request: Request, db: AsyncSession = Depends(get_db),
                                   principal: dict = Depends(require_super_admin_session)):
    """Fulfill a reservation or deliver reserved manual inventory once.

    heimao already supported manual inventory for instant products.  Keep that
    path alongside team-gpt's reservation fulfillment instead of routing every
    order through ``fulfill_preorder`` (which correctly rejects instant orders).
    """
    enrich_audit_context(target_type="agent_order", target_id=order_id, message="管理员人工发货订单")
    payload = await _payload(request)
    content = payload.get("content")
    if content is not None and (not isinstance(content, list) or len(content) > 1000):
        raise HTTPException(422, "交付内容格式无效")
    await db.rollback()
    existing = (await db.execute(select(AgentOrder).where(AgentOrder.id == order_id))).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    is_reservation = str(getattr(existing, "order_type", "instant") or "instant").lower() == "reservation"
    await db.rollback()
    if is_reservation:
        result = await agent_commerce_service.fulfill_preorder(
            db, order_id=order_id, allow_manual=True, content=content,
            admin_id=principal.get("id") or principal.get("account_id"),
        )
        if not result.get("success"):
            raise HTTPException(status_code=409, detail={"error_code": result.get("error_code"), "error": result.get("error")})
        return _json({"success": True, "message": "预约订单已人工发货", "order_id": order_id,
                      "codes": result.get("codes", []), "idempotent": result.get("idempotent", False)}, no_store=True)

    # The read above opened an implicit transaction.  Manual inventory owns a
    # separate write transaction so a failed lookup cannot leak a read lock.
    from app.services.agent_commerce import _refund_transaction
    async with _refund_transaction(db):
        order = (await db.execute(select(AgentOrder).where(AgentOrder.id == order_id).options(
            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
        ).with_for_update())).scalar_one_or_none()
        if order is None:
            raise HTTPException(status_code=404, detail="订单不存在")
        if order.status != "paid" or order.fulfillment_status not in {"manual_review", "fulfilling"}:
            raise HTTPException(status_code=409, detail="订单当前不可人工发货")
        item_ids = [item.id for item in order.items if (item.product and (item.product.product_type or "team") == "manual")]
        if not item_ids or len(item_ids) != len(order.items):
            raise HTTPException(status_code=422, detail="订单不包含可人工发货的手动商品")
        rows = list((await db.execute(select(ManualInventoryItem).where(
            ManualInventoryItem.order_item_id.in_(item_ids), ManualInventoryItem.status == "reserved"
        ).order_by(ManualInventoryItem.id.asc()).with_for_update())).scalars().all())
        expected = sum(int(item.quantity or 0) for item in order.items)
        if len(rows) != expected:
            raise HTTPException(status_code=409, detail="手动库存预留不完整，请人工核对")
        delivered = []
        for row in rows:
            try:
                value = encryption_service.decrypt_token(row.payload_encrypted)
            except Exception as exc:
                raise HTTPException(status_code=500, detail="手动库存解密失败，请停止发货并检查密钥") from exc
            row.status = "delivered"
            row.delivered_at = get_now()
            delivered.append({"inventory_id": row.id, "payload_kind": row.payload_kind,
                              "payload": value, "note": row.note or ""})
        order.fulfillment_status = "fulfilled"
        order.fulfilled_at = get_now()
        for item in order.items:
            if json.loads(item.pricing_snapshot_json or "{}").get("version") == 3:
                await agent_commerce_service._settle_order_markups(db, order, item)
            else:
                from app.services.commerce_v3 import commerce_v3
                await commerce_v3.settle_legacy_growth(db, order, item)
    enrich_audit_context(target_type="agent_order", target_id=order_id, message="管理员人工发货手动商品",
                         details={"count": len(delivered)})
    return _json({"success": True, "message": "手动商品已发货", "order_id": order_id,
                  "items": delivered}, no_store=True)


@router.post("/agent-orders/{order_id}/cancel")
async def cancel_agent_order(order_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    enrich_audit_context(target_type="agent_order", target_id=order_id, message="管理员取消未履约预约订单")
    await db.rollback()
    result = await agent_commerce_service.admin_cancel_order(db, order_id=order_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail={"error_code": result.get("error_code"), "error": result.get("error")})
    return _json({"success": True, "message": "订单已取消并退款", "refunded_amount": result.get("refunded_amount"), "idempotent": result.get("idempotent")}, no_store=True)


@router.post("/agent-orders/{order_id}/refund")
async def refund_agent_order(order_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    enrich_audit_context(target_type="agent_order", target_id=order_id, message="管理员退款")
    await db.rollback()
    result = await agent_commerce_service.admin_refund_order(db, order_id=order_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail={"error_code": result.get("error_code"), "error": result.get("error")})
    return _json({"success": True, "message": "订单退款完成", "refunded_amount": result.get("refunded_amount"), "idempotent": result.get("idempotent")}, no_store=True)


@router.post("/agent-orders/{order_id}/allocations/{allocation_id}/refund")
async def refund_agent_order_allocation(
    order_id: int,
    allocation_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    enrich_audit_context(
        target_type="agent_order_allocation",
        target_id=allocation_id,
        target_label=f"订单 {order_id} / 卡密分配 {allocation_id}",
        message="管理员单卡退款",
    )
    await db.rollback()
    force = False
    try:
        payload = await request.json()
        force = bool(isinstance(payload, dict) and payload.get("force"))
    except Exception:
        force = False
    result = await redemption_service.destroy_and_refund_agent_allocation(
        order_id=order_id,
        allocation_id=allocation_id,
        db_session=db,
        force=force,
    )
    if not result.get("success"):
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": result.get("error_code"),
                "error": result.get("error"),
            },
        )
    return _json({
        "success": True,
        "message": "单张卡密退款完成",
        "allocation_id": result.get("allocation_id"),
        "code": result.get("code"),
        "refunded_amount": result.get("refunded_amount"),
        "total_refunded_amount": result.get("total_refunded_amount"),
        "debt_amount": result.get("debt_amount"),
        "idempotent": result.get("idempotent"),
    }, no_store=True)


@router.get("/wallet-adjustments")
async def list_wallet_adjustments(
    agent_id: int | None = Query(None, gt=0), actor_id: int | None = Query(None, gt=0),
    order_id: int | None = Query(None, gt=0), reason_code: str | None = None,
    start_date: str | None = None, end_date: str | None = None,
    page: int = Query(1, ge=1), per_page: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session),
):
    filters = [WalletLedger.ledger_type == "admin_adjust"]
    if agent_id is not None:
        filters.append(WalletLedger.agent_id == agent_id)
    if actor_id is not None:
        filters.extend([WalletLedger.reference_type == "admin_adjust",
                        WalletLedger.reference_id == str(actor_id)])
    if order_id is not None or reason_code:
        match = [CommerceEvent.event_key == "wallet:" + WalletLedger.idempotency_key]
        if order_id is not None:
            match.append(CommerceEvent.payload["order_id"].as_integer() == order_id)
        if reason_code:
            match.append(CommerceEvent.payload["reason_code"].as_string() == reason_code)
        filters.append(select(CommerceEvent.id).where(*match).exists())
    filters.extend(date_filters(WalletLedger.created_at, start_date, end_date))
    total = int(await db.scalar(select(func.count(WalletLedger.id)).where(*filters)))
    rows = list((await db.scalars(select(WalletLedger).where(*filters)
        .order_by(WalletLedger.id.desc()).offset((page - 1) * per_page).limit(per_page))).all())
    keys = ["wallet:" + row.idempotency_key for row in rows]
    events = {row.event_key: row.payload for row in (await db.scalars(
        select(CommerceEvent).where(CommerceEvent.event_key.in_(keys)))).all()} if keys else {}
    ids = {row.agent_id for row in rows}
    ids.update(int(row.reference_id) for row in rows
        if row.reference_type == "admin_adjust" and str(row.reference_id or "").isdigit())
    people = {row.id: row.display_name or row.username for row in (await db.scalars(
        select(Account).where(Account.id.in_(ids)))).all()} if ids else {}
    labels = {"manual": "人工余额调整", "negative_markup_recovery": "负加价补扣",
              "direct_referral_correction": "直接邀请返佣补差"}
    items = []
    for row in rows:
        meta = events.get("wallet:" + row.idempotency_key, {})
        actor = (int(row.reference_id) if row.reference_type == "admin_adjust"
                 and str(row.reference_id or "").isdigit() else None)
        items.append({"id": row.id, "agent_id": row.agent_id, "agent_name": people.get(row.agent_id),
            "actor_id": actor, "actor_name": people.get(actor, f"历史管理员 #{actor}" if actor else "历史未记录"),
            "amount": row.amount, "balance_before": row.balance_before, "balance_after": row.balance_after,
            "reason": row.description or "历史未记录", "reason_code": meta.get("reason_code"),
            "reason_label": labels.get(meta.get("reason_code"), "历史调账"),
            "order_id": meta.get("order_id"), "batch_id": meta.get("batch_id"),
            "evidence_complete": bool(meta), "created_at": row.created_at})
    sums = (await db.execute(select(
        func.coalesce(func.sum(WalletLedger.amount), 0),
        func.coalesce(func.sum(WalletLedger.amount).filter(WalletLedger.amount > 0), 0),
        func.coalesce(func.sum(-WalletLedger.amount).filter(WalletLedger.amount < 0), 0),
    ).where(*filters))).one()
    return _json({"items": items, "page": page, "per_page": per_page, "total": total,
        "summary": {"net_minor": sums[0], "credit_minor": sums[1], "debit_minor": sums[2]}}, no_store=True)


@router.get("/wallet-ledger")
async def list_wallet_ledger(
    request: Request,
    agent_id: int | None = None,
    ledger_type: str | None = None,
    reference_type: str | None = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=500),
    start_date: str | None = None, end_date: str | None = None,
    sort: str | None = None, order: str = "desc",
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = []
    if agent_id is not None:
        filters.append(WalletLedger.agent_id == agent_id)
    if ledger_type:
        filters.append(WalletLedger.ledger_type == ledger_type)
    if reference_type:
        filters.append(WalletLedger.reference_type == reference_type)
    filters.extend(date_filters(WalletLedger.created_at, start_date, end_date))
    total = int((await db.execute(select(func.count(WalletLedger.id)).where(*filters))).scalar_one())
    statement = ordered(select(WalletLedger).where(*filters).options(selectinload(WalletLedger.agent)),
        {"id": WalletLedger.id, "created_at": WalletLedger.created_at, "amount": WalletLedger.amount,
         "balance_after": WalletLedger.balance_after}, sort, order)
    rows = list((await db.execute(statement.offset((page - 1) * per_page).limit(per_page))).scalars().all())
    items = [{
        "id": row.id,
        "wallet_id": row.wallet_id,
        "agent_id": row.agent_id,
        "agent_name": row.agent.display_name or row.agent.username if row.agent else f"会员 #{row.agent_id}",
        "amount": row.amount,
        "amount_yuan": minor_to_yuan_display(row.amount, signed=True),
        "balance_before": row.balance_before,
        "balance_after": row.balance_after,
        "balance_after_yuan": minor_to_yuan_display(row.balance_after),
        "ledger_type": row.ledger_type,
        "ledger_type_label": ledger_type_label(row.ledger_type),
        "reference_type": row.reference_type,
        "reference_type_label": reference_type_label(row.reference_type),
        "reference_id": row.reference_id,
        "reference_display": reference_display(row.reference_type, row.reference_id),
        "description": row.description,
        "created_at": row.created_at,
        "created_at_display": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else "—",
    } for row in rows]
    pagination = {"page": page, "current_page": page, "per_page": per_page, "total": total, "total_pages": max(1, (total + per_page - 1) // per_page)}
    payload = {"items": items, "pagination": pagination}
    if _wants_html(request):
        context = await _admin_page_context(
            request,
            db,
            principal,
            "ledger",
            ledger=items,
            pagination=pagination,
            filters={"agent_id": agent_id or "", "ledger_type": ledger_type or "", "reference_type": reference_type or ""},
            ledger_type_options=LEDGER_TYPE_LABELS,
            reference_type_options=REFERENCE_TYPE_LABELS,
        )
        return _html_page(request, "admin/wallet_ledger/index.html", context)
    return _json(payload, no_store=True)


@router.get("/epay-recharge-orders")
async def list_epay_recharge_orders(
    request: Request,
    agent_id: int | None = None,
    status_filter: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    filters = []
    if agent_id is not None:
        filters.append(EpayRechargeOrder.agent_id == agent_id)
    if status_filter:
        filters.append(EpayRechargeOrder.status == status_filter)
    total = int((await db.execute(select(func.count(EpayRechargeOrder.id)).where(*filters))).scalar_one())
    rows = list((await db.execute(
        select(EpayRechargeOrder)
        .where(*filters)
        .options(selectinload(EpayRechargeOrder.agent))
        .order_by(EpayRechargeOrder.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )).scalars().all())
    status_labels = {
        "pending": "待支付", "paid": "已到账", "failed": "支付失败",
        "expired": "已过期", "reconciling": "待核对",
    }
    payment_labels = {"alipay": "支付宝", "wxpay": "微信", "qqpay": "QQ 钱包", "bank": "网银"}
    items = [{
        "id": row.id,
        "order_no": row.order_no,
        "agent_id": row.agent_id,
        "agent_name": (row.agent.display_name or row.agent.username) if row.agent else f"会员 #{row.agent_id}",
        "amount_minor": row.amount_minor,
        "credited_amount_minor": (
            int(row.amount_minor) - int(row.debt_offset_minor or 0)
            if row.status == "paid" else 0
        ),
        "debt_offset_minor": int(row.debt_offset_minor or 0),
        "fee_rate_bps": int(getattr(row, "fee_rate_bps", 0) or 0),
        "fee_amount_minor": int(getattr(row, "fee_amount_minor", 0) or 0),
        "payment_amount_minor": int(
            getattr(row, "payment_amount_minor", 0) or row.amount_minor
        ),
        "payment_type": row.payment_type,
        "payment_type_label": payment_labels.get(row.payment_type, row.payment_type),
        "status": row.status,
        "status_label": status_labels.get(row.status, row.status),
        "gateway_trade_no": row.gateway_trade_no,
        "callback_count": row.callback_count or 0,
        "last_callback_status": row.last_callback_status,
        "failure_reason": row.failure_reason,
        "created_at": row.created_at,
        "paid_at": row.paid_at,
    } for row in rows]
    pagination = {
        "page": page, "current_page": page, "per_page": per_page, "total": total,
        "total_pages": max(1, (total + per_page - 1) // per_page),
    }
    return _json({"items": items, "pagination": pagination}, no_store=True)


def _invite_plaintext(row: AgentInviteCode) -> str | None:
    encrypted = str(getattr(row, "code_encrypted", "") or "")
    if not encrypted:
        return None
    try:
        return encryption_service.decrypt_token(encrypted)
    except Exception:
        return None


async def _admin_invite_items(db: AsyncSession) -> list[dict[str, Any]]:
    rows = list((await db.execute(
        select(AgentInviteCode)
        .where(AgentInviteCode.invite_type == "admin")
        .order_by(AgentInviteCode.created_at.desc())
    )).scalars().all())
    return [{
        "id": row.id,
        "code": _invite_plaintext(row),
        "code_prefix": row.code_prefix,
        "owner_agent_id": None,
        "status": row.status,
        "reserved_uses": row.reserved_uses,
        "consumed_uses": row.consumed_uses,
        "created_at": row.created_at,
    } for row in rows]


async def _api_key_items(db: AsyncSession) -> list[dict[str, Any]]:
    rows = list((await db.execute(
        select(ApiKey)
        .where(
            ApiKey.status == "active",
            ApiKey.revoked_at.is_(None),
            or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > get_now()),
        )
        .options(selectinload(ApiKey.agent)).order_by(ApiKey.created_at.desc()).limit(500)
    )).scalars().all())
    items: list[dict[str, Any]] = []
    for row in rows:
        metadata = api_key_service.metadata(row)
        items.append({
            "id": row.id,
            "agent_id": row.agent_id,
            "agent_name": (row.agent.display_name or row.agent.username) if row.agent else f"会员 #{row.agent_id}",
            "name": metadata["name"],
            "prefix": metadata["prefix"],
            "scopes": sorted(metadata["scopes"]),
            "ip_allowlist": list(api_key_service.ip_allowlist(row)),
            "status": row.status,
            "expires_at": row.expires_at,
            "last_used_at": row.last_used_at,
            "created_at": row.created_at,
            "revoked_at": row.revoked_at,
        })
    return items


async def build_settings_tool_context(db: AsyncSession) -> dict[str, Any]:
    """Build the three embedded System Tools panels without making HTTP subrequests."""
    agents = list((await db.execute(
        select(Account).where(Account.role == ROLE_AGENT).order_by(Account.username)
    )).scalars().all())
    return {
        "invites": await _admin_invite_items(db),
        "api_keys": await _api_key_items(db),
        "agents": agents,
    }


@router.get("/agent-invite-codes")
@router.get("/agent-invites")
async def list_admin_invites(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    items = await _admin_invite_items(db)
    payload = {"items": items}
    if _wants_html(request):
        context = await _admin_page_context(request, db, principal, "invites", invites=items)
        return _html_page(request, "admin/agent_invites/index.html", context)
    return _json(payload, no_store=True)


@router.post("/agent-invite-codes")
async def create_admin_invite(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    await _payload(request)
    raw_code = "AINV-" + "-".join("".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(3))
    digest = agent_registration_service.invite_digest(raw_code)
    row = AgentInviteCode(
        agent_id=None,
        invite_type="admin",
        code_hash=digest,
        code_prefix=raw_code[:9],
        code_encrypted=encryption_service.encrypt_token(raw_code),
        status="active",
        max_uses=REUSABLE_INVITE_MAX_USES,
        reserved_uses=0,
        consumed_uses=0,
        depth=1,
        expires_at=None,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    enrich_audit_context(
        target_type="agent_invite_code", target_id=row.id, message="创建管理员邀请码",
        details={"policy": "reusable_until_disabled"},
    )
    return _json({
        "success": True,
        "message": "管理员邀请码已创建，可在列表中随时复制",
        "invite": {"id": row.id, "owner_agent_id": None},
        "code": raw_code,
        "invite_code_persisted": True,
        "reload": True,
    }, status_code=201, no_store=True)


@router.post("/agent-invite-codes/{invite_id}/disable")
async def disable_admin_invite(invite_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    row = await db.get(AgentInviteCode, invite_id)
    if row is None or row.invite_type != "admin":
        raise HTTPException(status_code=404, detail="管理员邀请码不存在")
    row.status = "disabled"
    await db.commit()
    enrich_audit_context(target_type="agent_invite_code", target_id=invite_id, message="禁用管理员邀请码")
    return _json({"success": True, "message": "邀请码已禁用"}, no_store=True)


@router.get("/api-keys")
async def list_api_keys(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    items = await _api_key_items(db)
    payload = {"items": items}
    if _wants_html(request):
        agents = list((await db.execute(select(Account).where(Account.role == ROLE_AGENT).order_by(Account.username))).scalars().all())
        context = await _admin_page_context(request, db, principal, "api_keys", api_keys=items, agents=agents)
        return _html_page(request, "admin/api_keys/index.html", context)
    return _json(payload, no_store=True)


@router.post("/api-keys")
async def create_api_key(request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    owner_id = _integer(data, "agent_id", minimum=1) or await _admin_account_id(db, principal)
    profile = _text(data, "profile", max_length=16)
    scopes = _api_key_scopes(data)
    default_name = _API_KEY_SCOPE_PROFILES.get(profile or "", ("Team 导入", ()))[0]
    expires_at = _datetime(data.get("expires_at"), "expires_at")
    try:
        row, raw_key, key_principal = await api_key_service.create(
            db,
            agent_id=int(owner_id),
            name=_text(data, "name", max_length=24) or default_name,
            scopes=scopes,
            expires_at=expires_at,
            ip_allowlist=data.get("ip_allowlist", data.get("ip_allowlist_json")),
        )
    except ApiKeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    allowlist = list(api_key_service.ip_allowlist(row))
    enrich_audit_context(target_type="api_key", target_id=row.id, message="创建 scoped API Key", details={"agent_id": row.agent_id, "prefix": key_principal.prefix, "scopes": sorted(key_principal.scopes), "ip_allowlist": allowlist})
    return _json({"success": True, "message": "API Key 已创建；完整密钥仅本次返回", "api_key": raw_key, "key": {"id": row.id, "agent_id": row.agent_id, "prefix": key_principal.prefix, "name": key_principal.name, "scopes": sorted(key_principal.scopes), "ip_allowlist": allowlist, "expires_at": row.expires_at}}, status_code=201, no_store=True)


@router.post("/api-keys/{key_id}/rotate")
async def rotate_api_key(key_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    scopes = _api_key_scopes(data, preserve_missing=True)
    expires_at = _datetime(data.get("expires_at"), "expires_at") if "expires_at" in data else None
    try:
        row, raw_key, key_principal, old_row = await api_key_service.rotate(
            db,
            key_id,
            revoke_old=_boolean(data, "revoke_old", True),
            name=_text(data, "name", max_length=24) if "name" in data else None,
            scopes=scopes,
            expires_at=expires_at,
            ip_allowlist=(
                data.get("ip_allowlist", data.get("ip_allowlist_json"))
                if "ip_allowlist" in data or "ip_allowlist_json" in data
                else None
            ),
        )
    except ApiKeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    allowlist = list(api_key_service.ip_allowlist(row))
    enrich_audit_context(
        target_type="api_key",
        target_id=row.id,
        message="轮换 scoped API Key",
        details={
            "old_key_id": old_row.id,
            "old_key_revoked": old_row.status == "revoked",
            "agent_id": row.agent_id,
            "prefix": key_principal.prefix,
            "scopes": sorted(key_principal.scopes),
            "ip_allowlist": allowlist,
        },
    )
    return _json({
        "success": True,
        "message": "API Key 已轮换；完整新密钥仅本次返回",
        "api_key": raw_key,
        "old_key": {"id": old_row.id, "status": old_row.status, "revoked_at": old_row.revoked_at},
        "key": {
            "id": row.id,
            "agent_id": row.agent_id,
            "prefix": key_principal.prefix,
            "name": key_principal.name,
            "scopes": sorted(key_principal.scopes),
            "ip_allowlist": allowlist,
            "expires_at": row.expires_at,
        },
    }, status_code=201, no_store=True)


@router.post("/api-keys/{key_id}/revoke")
async def revoke_api_key(key_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    try:
        row = await api_key_service.revoke(db, key_id)
    except ApiKeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    enrich_audit_context(target_type="api_key", target_id=key_id, message="撤销 scoped API Key")
    return _json({"success": True, "message": "API Key 已撤销", "revoked_at": row.revoked_at}, no_store=True)


def _supply_projection(row: AgentSupplySubmission, include_secret: bool = False) -> dict[str, Any]:
    data = {"id": row.id, "agent_id": row.agent_id, "account_type": row.account_type,
            "seat_type": row.seat_type, "suggested_price": row.suggested_price,
            "sale_price": row.sale_price, "settlement_amount": row.settlement_amount,
            "status": row.status, "sale_status": row.sale_status,
            "review_note": row.review_note, "support_note": row.support_note,
            "created_at": to_app_timezone_iso(row.created_at), "reviewed_at": to_app_timezone_iso(row.reviewed_at)}
    if include_secret:
        try:
            data["credential"] = encryption_service.decrypt_token(row.credential_encrypted)
        except Exception:
            data["credential"] = None
    return data


@router.get("/agent-supply/submissions")
async def admin_list_supply(principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(AgentSupplySubmission).order_by(AgentSupplySubmission.created_at.desc()).limit(500))).scalars().all()
    return _json({"success": True, "items": [_supply_projection(r, include_secret=True) for r in rows]}, no_store=True)


@router.post("/agent-supply/{submission_id}/approve")
async def admin_approve_supply(submission_id: int, principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row:
        raise HTTPException(status_code=404, detail="供货提交不存在")
    if row.status != "submitted":
        raise HTTPException(status_code=409, detail="当前状态不可审核")
    row.status = "approved"
    row.reviewed_by = principal.get("principal_id")
    row.reviewed_at = get_now()
    row.review_note = "审核通过"
    enrich_audit_context(target_type="agent_supply", target_id=submission_id, message="会员供货审核通过")
    await db.commit()
    return _json({"success": True, "submission": _supply_projection(row)}, no_store=True)


@router.post("/agent-supply/{submission_id}/reject")
async def admin_reject_supply(submission_id: int, request: Request, principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row:
        raise HTTPException(status_code=404, detail="供货提交不存在")
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    row.status = "rejected"
    row.reviewed_by = principal.get("principal_id")
    row.reviewed_at = get_now()
    row.review_note = str(body.get("review_note") or "审核未通过")
    enrich_audit_context(target_type="agent_supply", target_id=submission_id, message="会员供货审核拒绝")
    await db.commit()
    return _json({"success": True, "submission": _supply_projection(row)}, no_store=True)


class SupplyTermsRequest(BaseModel):
    sale_price: int = Field(..., ge=0)
    settlement_amount: int = Field(..., ge=0)
    support_note: str | None = Field(default=None, max_length=2000)


@router.post("/agent-supply/{submission_id}/set-terms")
async def admin_set_supply_terms(submission_id: int, payload: SupplyTermsRequest, principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.get(AgentSupplySubmission, submission_id)
    if not row:
        raise HTTPException(status_code=404, detail="供货提交不存在")
    if row.status != "approved":
        raise HTTPException(status_code=409, detail="请先审核通过")
    row.sale_price = payload.sale_price
    row.settlement_amount = payload.settlement_amount
    if payload.support_note is not None:
        row.support_note = payload.support_note
    enrich_audit_context(target_type="agent_supply", target_id=submission_id, message="会员供货条款已设置")
    await db.commit()
    return _json({"success": True, "submission": _supply_projection(row)}, no_store=True)


from app.routes.sales_delivery_admin import router as sales_delivery_router
router.include_router(sales_delivery_router)
