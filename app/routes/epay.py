"""代理在线充值和易支付回调入口。"""
from __future__ import annotations

import html
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import require_agent
from app.models import EpayRechargeOrder
from app.services.audit import audit_business_event
from app.services.epay import (
    fee_rate_percent,
    epay_service,
    format_money,
    money_to_minor,
)
from app.services.settings import settings_service
from app.services.epay_config import config, payment_context, payment_types
from app.utils.time_utils import to_app_timezone_iso

agent_router = APIRouter(prefix="/agent", tags=["agent-epay"], dependencies=[Depends(payment_context)])
public_router = APIRouter(prefix="/pay/epay", tags=["epay-callback"], dependencies=[Depends(payment_context)])
admin_router = APIRouter(prefix="/admin/epay-recharge-orders", tags=["admin-epay"], dependencies=[Depends(payment_context)])


from app.dependencies.auth import require_super_admin_session


@admin_router.post("/{order_no}/reconcile")
async def reconcile_payment(order_no: str, principal=Depends(require_super_admin_session),
                            db: AsyncSession = Depends(get_db)):
    try:
        result = await epay_service.reconcile_order(db, order_no)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    audit_business_event("system.payment.reconcile", "wallet", target_type="epay_recharge_order",
                         target_id=order_no, message="管理员向网关核验到账",
                         details={"accepted": result.get("accepted"), "reason": result.get("reason")})
    if not result.get("accepted"):
        reasons = {"gateway_order_not_found": "网关未找到订单，请确认已进入收银台",
                   "gateway_unpaid": "网关显示尚未支付",
                   "gateway_order_mismatch": "网关订单号不匹配，未入账"}
        raise HTTPException(409, detail=reasons.get(result.get("reason"), "订单信息校验未通过，未入账"))
    return {"success": True, "message": "到账已确认；不会重复增加积分"}


class OnlineRechargeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    amount_points: Decimal = Field(
        ...,
        alias="amount_yuan",
        gt=0,
        max_digits=10,
        decimal_places=2,
    )
    payment_type: Literal["alipay", "wxpay"] = "alipay"
    request_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{16,64}$")


def _order_projection(order: EpayRechargeOrder, *, client_ip: str = "127.0.0.1") -> dict[str, Any]:
    return {
        "id": int(order.id),
        "order_no": order.order_no,
        "amount_minor": int(order.amount_minor),
        "amount": format_money(order.amount_minor),
        "credited_amount_minor": int(order.amount_minor) - int(order.debt_offset_minor or 0),
        "credited_amount": format_money(int(order.amount_minor) - int(order.debt_offset_minor or 0)),
        "debt_offset_minor": int(order.debt_offset_minor or 0),
        "debt_offset": format_money(order.debt_offset_minor or 0),
        "fee_rate_bps": int(getattr(order, "fee_rate_bps", 0) or 0),
        "fee_rate_percent": fee_rate_percent(getattr(order, "fee_rate_bps", 0) or 0),
        "fee_amount_minor": int(getattr(order, "fee_amount_minor", 0) or 0),
        "fee_amount": format_money(getattr(order, "fee_amount_minor", 0) or 0),
        "payment_amount_minor": int(
            getattr(order, "payment_amount_minor", 0) or order.amount_minor
        ),
        "payment_amount": format_money(
            getattr(order, "payment_amount_minor", 0) or order.amount_minor
        ),
        "payment_type": order.payment_type,
        "status": order.status,
        "status_label": {
            "pending": "待支付",
            "paid": "已到账",
            "failed": "支付失败",
            "expired": "已过期",
            "reconciling": "待核对",
        }.get(order.status, order.status),
        "expires_at": to_app_timezone_iso(epay_service.deadline(order)) if order.created_at else None,
        "can_pay": order.status == "pending" and epay_service.enabled() and order.payment_type in payment_types() and not epay_service.is_expired(order),
        "callback_count": int(order.callback_count or 0),
        "created_at": to_app_timezone_iso(order.created_at),
        "paid_at": to_app_timezone_iso(order.paid_at) if order.paid_at else None,
        "redirect_url": f"/agent/recharge/online/{order.order_no}/redirect",
    }


def _require_epay_enabled() -> None:
    if not epay_service.enabled():
        raise HTTPException(status_code=503, detail="在线充值暂未配置")


@agent_router.get("/recharge/online")
async def online_recharge_list(
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    agent_id = int(principal["principal_id"])
    rows = list(
        (
            await db.scalars(
                select(EpayRechargeOrder)
                .where(EpayRechargeOrder.agent_id == agent_id)
                .order_by(EpayRechargeOrder.id.desc())
                .limit(20)
            )
        ).all()
    )
    changed = False
    for row in rows:
        changed = await epay_service.expire_pending(db, row) or changed
    if changed:
        rows = list(
            (
                await db.scalars(
                    select(EpayRechargeOrder)
                    .where(EpayRechargeOrder.agent_id == agent_id)
                    .order_by(EpayRechargeOrder.id.desc())
                    .limit(20)
                )
            ).all()
        )
    current_fee_bps = await settings_service.get_epay_recharge_fee_bps(db)
    return JSONResponse(
        {
            "success": True,
            "enabled": epay_service.enabled(),
            "min_amount_minor": int(config().epay_min_amount_minor),
            "max_amount_minor": int(config().epay_max_amount_minor),
            "payment_types": payment_types() if epay_service.enabled() else [],
            "fee_rate_bps": current_fee_bps,
            "fee_rate_percent": fee_rate_percent(current_fee_bps),
            "items": [_order_projection(row) for row in rows],
        },
        headers={"Cache-Control": "no-store"},
    )


@agent_router.post("/recharge/online")
async def create_online_recharge(
    payload: OnlineRechargeRequest,
    request: Request,
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    _require_epay_enabled()
    try:
        amount_minor = money_to_minor(payload.amount_points)
        await db.rollback()
        order = await epay_service.create_order(
            db,
            agent_id=int(principal["principal_id"]),
            amount_minor=amount_minor,
            payment_type=payload.payment_type,
            client_ip=request.client.host if request.client else "127.0.0.1",
            request_key=payload.request_key,
        )
        audit_business_event(
            "agent.recharge.online.create",
            "wallet",
            target_type="epay_recharge_order",
            target_id=order.id,
            message="在线充值订单已创建",
            details={
                "credited_amount_minor": int(order.amount_minor),
                "fee_amount_minor": int(order.fee_amount_minor),
                "payment_amount_minor": int(order.payment_amount_minor),
                "payment_type": payload.payment_type,
            },
        )
        return JSONResponse(
            {
                "success": True,
                "message": "充值订单已创建，请完成支付",
                "order": _order_projection(order),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@agent_router.get("/recharge/online/{order_no}")
async def online_recharge_detail(
    order_no: str,
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(
        select(EpayRechargeOrder).where(
            EpayRechargeOrder.order_no == order_no,
            EpayRechargeOrder.agent_id == int(principal["principal_id"]),
        )
    )
    if order is None:
        raise HTTPException(status_code=404, detail="充值订单不存在")
    await epay_service.expire_pending(db, order)
    return JSONResponse(
        {"success": True, "order": _order_projection(order)},
        headers={"Cache-Control": "no-store"},
    )


@agent_router.get("/recharge/online/{order_no}/redirect", response_class=HTMLResponse)
async def online_recharge_redirect(
    order_no: str,
    request: Request,
    principal: dict[str, Any] = Depends(require_agent),
    db: AsyncSession = Depends(get_db),
):
    _require_epay_enabled()
    order = await db.scalar(
        select(EpayRechargeOrder).where(
            EpayRechargeOrder.order_no == order_no,
            EpayRechargeOrder.agent_id == int(principal["principal_id"]),
        )
    )
    if order is None:
        raise HTTPException(status_code=404, detail="充值订单不存在")
    await epay_service.expire_pending(db, order)
    if order.status != "pending":
        return RedirectResponse(f"/agent-v2/recharge?{urlencode({'recharge_order': order.order_no})}", status_code=303)
    if order.payment_type not in payment_types():
        raise HTTPException(409, detail="此支付方式已关闭，请选择其他支付方式")
    fields = epay_service.payment_fields(
        order,
        client_ip=request.client.host if request.client else "127.0.0.1",
    )
    action = epay_service.payment_url(order, client_ip=request.client.host if request.client else "127.0.0.1").split("?", 1)[0]
    inputs = "".join(
        f'<input type="hidden" name="{html.escape(key, quote=True)}" value="{html.escape(value, quote=True)}">'
        for key, value in fields.items()
    )
    page = (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
        "<title>跳转支付</title><body><p>正在跳转到支付页面...</p>"
        f"<form id='epay-form' method='post' action='{html.escape(action, quote=True)}'>{inputs}</form>"
        "<script>document.getElementById('epay-form').submit()</script></body></html>"
    )
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


async def _callback_values(request: Request) -> dict[str, str]:
    if len(request.scope.get("query_string", b"")) > 8192:
        raise ValueError("callback_too_large")
    pairs = list(request.query_params.multi_items())
    if request.method == "POST":
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            raise ValueError("invalid_content_type")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 8192:
                raise ValueError("callback_too_large")
        pairs.extend(parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=32))
    values = {}
    for key, value in pairs:
        if key in values or len(key) > 64 or len(value) > 1024 or len(values) >= 32:
            raise ValueError("ambiguous_callback")
        values[key] = value
    return values


async def _handle_callback(request: Request, db: AsyncSession) -> PlainTextResponse:
    try:
        values = await _callback_values(request)
    except ValueError:
        return PlainTextResponse("fail", status_code=400)
    await db.rollback()
    try:
        result = await epay_service.settle_callback(db, values)
    except ValueError:
        return PlainTextResponse("fail", status_code=503)
    order = result.get("order")
    if result.get("accepted"):
        audit_business_event(
            "agent.recharge.online.notify",
            "wallet",
            target_type="epay_recharge_order",
            target_id=getattr(order, "id", None),
            message="易支付异步回调已确认到账" if not result.get("duplicate") else "易支付重复回调已幂等确认",
            details={
                "duplicate": bool(result.get("duplicate")),
                "amount_minor": int(getattr(order, "amount_minor", 0) or 0),
                "callback_count": int(getattr(order, "callback_count", 0) or 0),
            },
        )
        return PlainTextResponse("success")
    audit_business_event(
        "agent.recharge.online.notify",
        "wallet",
        target_type="epay_recharge_order",
        target_id=getattr(order, "id", None),
        result="failure",
        message="易支付回调校验失败",
        details={"reason": result.get("reason", "invalid_callback")},
    )
    return PlainTextResponse("fail", status_code=400)


@public_router.api_route("/notify", methods=["GET", "POST"])
async def epay_notify(request: Request, db: AsyncSession = Depends(get_db)):
    return await _handle_callback(request, db)


@public_router.get("/return")
async def epay_return(request: Request):
    try:
        values = await _callback_values(request)
    except ValueError:
        values = {}
    order_no = str(values.get("out_trade_no") or "").strip()
    # Return navigation carries no settlement assertion; the authenticated page reads the database.
    query = urlencode({"recharge_order": order_no}) if order_no and len(order_no) <= 64 else ""
    return RedirectResponse(f"/agent-v2/recharge{('?' + query) if query else ''}", status_code=303)
