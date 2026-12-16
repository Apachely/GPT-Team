"""Authenticated v3 quotes, permissions and replayable account-scoped events."""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_agent, require_super_admin_session
from app.models import (Account, AgentOrderItem, AgentOrder, AgentLevel, CardProduct,
    CommerceBenefit, CommerceEvent, DistributionGrant, QualifiedConsumption, Setting)
from app.services.agent_commerce import CommerceError, _refund_transaction
from app.services.api_keys import ScopedApiRateLimiter
from app.services.commerce_v3 import commerce_v3, digest
from app.utils.time_utils import to_app_timezone, to_app_timezone_iso

def private_response(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(tags=["commerce-v3"], dependencies=[Depends(private_response)])
quote_limiter = ScopedApiRateLimiter(max_requests=60, window_seconds=60)


class QuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: StrictInt = Field(gt=0)
    quantity: StrictInt = Field(ge=1, le=1000)
    channel_id: StrictInt | None = Field(None, gt=0)


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: StrictInt = Field(gt=0)
    active: bool = True
    can_delegate: bool = False
    product_ids: list[StrictInt] | None = Field(None, max_length=1000)
    max_markup_bps: StrictInt = Field(0, ge=0, le=1000000)
    expires_at: datetime | None = None
    expected_version: StrictInt | None = Field(None, ge=0)


class OpeningAdjustmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor: StrictInt = Field(ge=-1000000000, le=1000000000)
    reason: str = Field(min_length=5, max_length=500)
    expected_version: StrictInt = Field(ge=0)
    event_id: str = Field(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


def grant_projection(grant):
    return {"id": grant.id, "account_id": grant.account_id, "parent_id": grant.parent_id,
        "active": bool(grant.active), "can_delegate": False,
        "remaining_depth": 0, "product_ids": grant.product_ids,
        "max_markup_bps": grant.max_markup_bps, "expires_at": to_app_timezone_iso(grant.expires_at),
        "version": grant.version}


async def enabled(db):
    if not await commerce_v3.enabled(db):
        raise HTTPException(status_code=409, detail="新交易规则尚未启用")


@router.post("/agent/commerce/quotes")
async def create_quote(payload: QuoteRequest, request: Request, principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    account_id = int(principal["principal_id"])
    retry = quote_limiter.check(key_id=account_id, client_ip="account")
    if retry:
        raise HTTPException(status_code=429, detail="报价请求过于频繁", headers={"Retry-After": str(retry)})
    await db.rollback()
    try:
        async with _refund_transaction(db):
            await enabled(db)
            quote = await commerce_v3.quote(db, account_id, payload.product_id, payload.quantity, payload.channel_id)
            result = {"success": True, "quote_id": quote.id, "expires_at": to_app_timezone_iso(quote.expires_at),
                "channel_id": quote.snapshot["channel_id"], "unit_price_minor": quote.snapshot["unit_price"],
                "total_minor": quote.snapshot["total"], "qualified_minor": quote.snapshot["qualified_amount"],
                "channel": quote.snapshot["channel"]}
        return result
    except CommerceError as exc:
        raise HTTPException(status_code=409, detail={"error_code": exc.code, "error": exc.message}) from exc


@router.get("/agent/commerce/state")
async def state(after: int = Query(0, ge=0), principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    account_id = int(principal["principal_id"])
    active = await commerce_v3.uses_rules(db)
    if not active:
        return {"success": True, "enabled": False, "events": [], "cursor": after}
    account = await db.get(Account, account_id)
    member = await commerce_v3.rank(db, account)
    grant = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == account_id))
    effective_grant = None
    if grant:
        try:
            await commerce_v3.grant_path(db, account_id)
            effective_grant = grant_projection(grant)
        except CommerceError:
            pass
    events = list((await db.scalars(select(CommerceEvent).where(
        CommerceEvent.account_id == account_id, CommerceEvent.id > after,
    ).order_by(CommerceEvent.id).limit(200))).all())
    pending = await db.scalar(select(func.coalesce(func.sum(CommerceBenefit.amount - CommerceBenefit.reversed_amount), 0)).where(
        CommerceBenefit.beneficiary_id == account_id, CommerceBenefit.state.in_(("pending", "held"))))
    catalog_revision = digest({
        "products": [(r.id, str(r.updated_at)) for r in (await db.execute(
            select(CardProduct.id, CardProduct.updated_at))).all()],
        "levels": [(r.rank, r.discount_bps, r.consumption_threshold, r.enabled) for r in (await db.execute(
            select(AgentLevel.rank, AgentLevel.discount_bps, AgentLevel.consumption_threshold, AgentLevel.enabled))).all()],
        "settings": [(r.key, r.value) for r in (await db.execute(select(Setting.key, Setting.value).where(
            Setting.key.in_(("agent_customer_referral_reward_bps", "agent_platform_commission_bps",
                            "agent_max_markup_bps", "agent_markup_disabled"))))).all()],
    })
    return {"success": True, "enabled": True, "quotes_allowed": await commerce_v3.enabled(db), "membership": member, "grant": effective_grant,
        "catalog_revision": catalog_revision,
        "pending_benefits_minor": int(pending or 0), "cursor": events[-1].id if events else after,
        "events": [{"id": e.id, "kind": e.kind, "payload": e.payload} for e in events]}


@router.get("/agent/commerce/channels")
async def channels(principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    from app.services.cdk_scope import recharge_distributor
    await enabled(db)
    account = await db.get(Account, int(principal["principal_id"]))
    # Compatibility projection only; the server chooses the purchase channel.
    result = []
    distributor = await recharge_distributor(db, account)
    if distributor is not None:
        try:
            await commerce_v3.grant_path(db, distributor.id)
            result.append({"id": distributor.id, "name": distributor.display_name or distributor.username})
        except CommerceError:
            pass
    return {"success": True, "channels": result}


async def save_grant(payload, principal, db):
    actor_id = int(principal.get("principal_id") or principal.get("id") or principal.get("account_id"))
    await db.rollback()
    try:
        async with _refund_transaction(db):
            await enabled(db)
            actor, target = await db.get(Account, actor_id), await db.get(Account, payload.account_id)
            values = payload.model_dump(exclude={"account_id"})
            if values["expires_at"] and values["expires_at"].tzinfo:
                values["expires_at"] = to_app_timezone(values["expires_at"]).replace(tzinfo=None)
            grant = await commerce_v3.configure_grant(db, actor, target, **values)
            result = grant_projection(grant)
        return {"success": True, "message": "分销授权已更新", "grant": result}
    except CommerceError as exc:
        raise HTTPException(status_code=409 if exc.code == "GRANT_CHANGED" else 403,
            detail={"error_code": exc.code, "error": exc.message}) from exc


@router.post("/agent/commerce/grants")
async def delegate(payload: GrantRequest, principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    raise HTTPException(status_code=403, detail="只有平台管理员可以授予或撤销分销资格")


@router.post("/admin/commerce/grants")
async def grant(payload: GrantRequest, principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    return await save_grant(payload, principal, db)


@router.get("/admin/commerce/grants/{account_id}")
async def inspect_grant(account_id: int, principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    row = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == account_id))
    return {"success": True, "grant": grant_projection(row) if row else None}


@router.get("/admin/commerce/memberships/{account_id}")
async def inspect_membership(account_id: int, principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    account = await db.get(Account, account_id)
    if not account or account.role != "agent":
        raise HTTPException(404, "客户不存在")
    rows = list((await db.scalars(select(QualifiedConsumption).where(
        QualifiedConsumption.account_id == account_id).order_by(QualifiedConsumption.id.desc()).limit(200))).all())
    return {"success": True, "membership": await commerce_v3.rank(db, account),
        "items": [{"id": row.id, "amount_minor": row.amount, "order_item_id": row.order_item_id,
                   "reason": row.reason, "event_key": row.event_key} for row in rows]}


@router.post("/admin/commerce/memberships/{account_id}/opening-adjustment")
async def opening_adjustment(account_id: int, payload: OpeningAdjustmentRequest,
    principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    await db.rollback()
    async with _refund_transaction(db):
        await enabled(db)
        account = await db.get(Account, account_id)
        if not account or account.role != "agent" or account.status != "active":
            raise HTTPException(404, "客户不存在或不可用")
        key = f"v3:opening-adjustment:{payload.event_id}"
        old = await db.scalar(select(CommerceEvent).where(CommerceEvent.event_key == key))
        if old:
            if old.account_id != account_id or old.payload.get("amount_minor") != payload.amount_minor or old.payload.get("reason") != payload.reason:
                raise HTTPException(409, "相同调整标识已用于其他请求")
            return {"success": True, "message": "期初核对已记录", "idempotent": True}
        member = await commerce_v3.member(db, account, create=False)
        if (member.version if member else 0) != payload.expected_version:
            raise HTTPException(409, "会员消费已变化，请重新核对")
        member = member or await commerce_v3.member(db, account)
        if int(member.qualified_amount) + payload.amount_minor < 0:
            raise HTTPException(422, "调整后净消费不能小于零")
        await commerce_v3.consumption(db, account_id, None, payload.amount_minor, key + ":ledger", "opening_adjustment")
        member.review_required = False
        await commerce_v3.event(db, account_id, key, "opening_adjusted", amount_minor=payload.amount_minor,
            reason=payload.reason, actor_id=principal.get("principal_id"))
    return {"success": True, "message": "期初核对已追加记录，钱包与历史订单未修改"}

@router.get("/agent/commerce/grants")
async def child_grants(principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    return {"success": True, "items": []}


@router.get("/agent/commerce/benefits")
async def benefits(before: int | None = Query(None, gt=0), page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200), principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    account_id = int(principal["principal_id"])
    query = select(CommerceBenefit, AgentOrderItem.order_id).join(
        AgentOrderItem, AgentOrderItem.id == CommerceBenefit.order_item_id).join(
        AgentOrder, AgentOrder.id == AgentOrderItem.order_id).where(or_(
        CommerceBenefit.beneficiary_id == account_id,
        (AgentOrder.agent_id == account_id) & (CommerceBenefit.beneficiary_id.is_(None)),
    ))
    if before:
        query = query.where(CommerceBenefit.id < before)
    total = int(await db.scalar(select(func.count()).select_from(query.subquery())))
    rows = (await db.execute(query.order_by(CommerceBenefit.id.desc()).offset(
        0 if before else (page - 1) * per_page).limit(per_page))).all()
    return {"success": True, "total": total, "page": page, "per_page": per_page,
        "next_cursor": rows[-1][0].id if len(rows) == per_page else None, "items": [{"id": row.id, "order_id": order_id,
        "type": row.benefit_type, "amount_minor": row.amount, "reversed_minor": row.reversed_amount,
        "net_minor": row.amount - row.reversed_amount, "state": row.state, "reason": row.reason,
        "ready_at": to_app_timezone_iso(row.ready_at)} for row, order_id in rows]}


@router.get("/admin/commerce/reconciliation")
async def reconciliation(principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    from app.services.commerce_reconciliation import reconcile_commerce
    return await reconcile_commerce(db)
