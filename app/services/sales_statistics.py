"""Order-grain sales reporting. All amounts remain integer minor units."""
from collections import defaultdict
from datetime import datetime, timedelta

import pytz
from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models import Account, AgentCdk, AgentOrder, AgentOrderItem
from app.utils.time_utils import get_now, to_app_timezone_iso


def sales_period(period="today", start=None, end=None):
    today = get_now().replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    def parse(value, end_date=False):
        try:
            result = datetime.fromisoformat(value)
            if result.tzinfo:
                result = result.astimezone(pytz.timezone(settings.timezone)).replace(tzinfo=None)
            return result + timedelta(days=1) if end_date and len(value) == 10 else result
        except (ValueError, TypeError):
            raise HTTPException(422, "日期格式无效")
    if start or end:
        begin = parse(start) if start else today
        finish = parse(end, True) if end else begin + timedelta(days=1)
    elif period == "yesterday":
        begin, finish = today - timedelta(days=1), today
    elif period in {"7d", "last7", "last_7_days", "30d", "90d"}:
        days = 30 if period == "30d" else 90 if period == "90d" else 7
        begin, finish = today - timedelta(days=days - 1), today + timedelta(days=1)
    elif period in {"month", "this_month"}:
        begin, finish = today.replace(day=1), today + timedelta(days=1)
    elif period in {"all", "all_time"}:
        begin, finish = datetime(2000, 1, 1), today + timedelta(days=1)
    elif period == "today":
        begin, finish = today, today + timedelta(days=1)
    else:
        raise HTTPException(422, "统计时间范围无效")
    if finish <= begin:
        raise HTTPException(422, "结束日期不能早于开始日期")
    return begin, finish


def _spread(amount, weights):
    """Allocate integer totals with a stable remainder, never losing a cent."""
    total = sum(weights)
    if not total:
        return [0] * len(weights)
    cumulative, previous, result = 0, 0, []
    for weight in weights:
        cumulative += weight
        current = amount * cumulative // total
        result.append(current - previous)
        previous = current
    return result


async def sales_report(db, *, period="today", start=None, end=None, agent_id=None,
                       user=None, status=None, product_id=None, fulfillment=None):
    begin, finish = sales_period(period, start, end)
    query = select(AgentOrder).where(
        AgentOrder.created_at >= begin, AgentOrder.created_at < finish,
        AgentOrder.status.in_(("paid", "refunded", "partially_refunded", "cancelled")),
    ).options(selectinload(AgentOrder.agent), selectinload(AgentOrder.commission_ledgers),
              selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
              selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations))
    cquery = select(AgentCdk).where(AgentCdk.status == "redeemed",
                                   AgentCdk.redeemed_at >= begin, AgentCdk.redeemed_at < finish)
    if agent_id is not None:
        query = query.where(AgentOrder.agent_id == agent_id)
        cquery = cquery.where(AgentCdk.generated_by_agent_id == agent_id)
    if user and user.strip():
        value = f"%{user.strip()}%"
        owners = select(Account.id).where(or_(Account.username.ilike(value), Account.email.ilike(value),
                                               Account.display_name.ilike(value), Account.agent_no.ilike(value)))
        query = query.where(AgentOrder.agent_id.in_(owners))
        cquery = cquery.where(AgentCdk.generated_by_agent_id.in_(owners))
    if status == "partially_refunded":
        query = query.where(AgentOrder.refunded_amount > 0, AgentOrder.refunded_amount < AgentOrder.total_amount)
    elif status == "paid":
        query = query.where(AgentOrder.status == "paid", AgentOrder.refunded_amount == 0)
    elif status:
        if status not in {"refunded", "cancelled"}:
            raise HTTPException(422, "订单状态无效")
        query = query.where(AgentOrder.status == status)
    if product_id is not None:
        query = query.where(AgentOrder.items.any(AgentOrderItem.product_id == product_id))
    orders = (await db.scalars(query.order_by(AgentOrder.id))).unique().all()
    cdks = (await db.scalars(cquery)).unique().all()
    rows, products, agents, daily = [], {}, {}, {}
    metrics = defaultdict(int)
    for o in orders:
        gross, refund = int(o.total_amount or 0), int(o.refunded_amount or 0)
        net = max(0, gross - refund)
        pending = o.order_type == "reservation" and o.fulfillment_status in {"queued", "manual_review", "fulfilling"}
        delivered = o.fulfillment_status == "fulfilled" or o.order_type != "reservation"
        if fulfillment == "pending" and not (pending and net > 0):
            continue
        if fulfillment == "fulfilled" and not delivered:
            continue
        if fulfillment not in {None, "", "pending", "fulfilled"}:
            raise HTTPException(422, "履约筛选无效")
        commission_gross = sum(int(c.amount) for c in o.commission_ledgers if c.commission_type == "commission")
        commission_returned = -sum(int(c.amount) for c in o.commission_ledgers if c.commission_type == "commission_reversal")
        commission_net = commission_gross - commission_returned
        platform_net = net - commission_net if delivered else 0
        fulfilled = delivered and net > 0
        quantity = sum(int(i.quantity) for i in o.items)
        delivered_quantity = sum(
            len({a.redemption_code_id for a in i.allocations if a.status not in {"voided", "refunded"}})
            if i.allocations else int(i.quantity) for i in o.items
        ) if fulfilled else 0
        day = o.created_at.strftime("%Y-%m-%d")
        owner = o.agent
        row = dict(id=o.id, order_id=o.id, order_no=f"ORD-{o.id:08d}", agent_id=o.agent_id,
                   agent_name=(owner.display_name or owner.username) if owner else f"#{o.agent_id}",
                   agent_no=owner.agent_no if owner else None, time=to_app_timezone_iso(o.created_at),
                   product=" / ".join(i.product.name if i.product else f"#{i.product_id}" for i in o.items),
                   quantity=quantity, delivered_quantity=delivered_quantity, gross_minor=gross,
                   refund_minor=refund, amount_minor=net, amount=f"{net / 100:.2f}",
                   platform_minor=platform_net, markup_minor=commission_net if delivered else 0,
                   status="partially_refunded" if 0 < refund < gross else o.status,
                   fulfillment_status=("pending" if pending and net else "fulfilled" if delivered else "cancelled"))
        rows.append(row)
        metrics["paid_order_count"] += 1
        metrics["order_count"] += int(fulfilled)
        metrics["quantity"] += delivered_quantity
        metrics["gross_amount_minor"] += gross if delivered else 0
        metrics["refund_amount_minor"] += refund if delivered else 0
        metrics["refund_order_count"] += int(delivered and refund > 0)
        metrics["sales_amount_minor"] += platform_net
        metrics["customer_net_minor"] += net if delivered else 0
        metrics["markup_gross_minor"] += commission_gross if delivered else 0
        metrics["markup_refund_minor"] += commission_returned if delivered else 0
        metrics["markup_net_minor"] += commission_net if delivered else 0
        metrics["reservation_receipts_minor"] += gross if o.order_type == "reservation" else 0
        metrics["reservation_refunds_minor"] += refund if o.order_type == "reservation" else 0
        metrics["pending_amount_minor"] += net if pending else 0
        metrics["pending_order_count"] += int(pending and net > 0)
        d = daily.setdefault(day, dict(date=day, sales_amount_minor=0, order_count=0, quantity=0))
        d["sales_amount_minor"] += platform_net
        d["order_count"] += int(fulfilled)
        d["quantity"] += delivered_quantity
        a = agents.setdefault(o.agent_id, dict(id=o.agent_id, name=row["agent_name"], agent_no=row["agent_no"], order_count=0, sales_amount_minor=0))
        a["order_count"] += int(fulfilled)
        a["sales_amount_minor"] += platform_net
        # Refunded allocations identify the affected product before distributing cents.
        weights = [sum(i.unit_price for x in i.allocations if x.status in {"voided", "refunded"}) for i in o.items]
        item_refunds = _spread(refund, weights if sum(weights) else [i.line_total for i in o.items])
        item_commissions = _spread(commission_net, [max(0, i.line_total - r) for i, r in zip(o.items, item_refunds)])
        for item, ir, ic in zip(o.items, item_refunds, item_commissions):
            p = products.setdefault(item.product_id, dict(id=item.product_id, name=item.product.name if item.product else f"#{item.product_id}", order_ids=set(), quantity=0, sales_amount_minor=0))
            if delivered and item.line_total > ir:
                p["order_ids"].add(o.id)
                p["quantity"] += len({x.redemption_code_id for x in item.allocations if x.status not in {"voided", "refunded"}}) if item.allocations else item.quantity
            if delivered:
                p["sales_amount_minor"] += item.line_total - ir - ic
    for p in products.values():
        p["order_count"] = len(p.pop("order_ids"))
    # Empty days remain visible for bounded ranges. An all-time report only emits observed days.
    if (finish - begin).days <= 366:
        cursor = begin
        while cursor < finish:
            key = cursor.strftime("%Y-%m-%d")
            daily.setdefault(key, dict(date=key, sales_amount_minor=0, order_count=0, quantity=0))
            cursor += timedelta(days=1)
    metrics["cdk_recharge_amount_minor"] = sum(int(c.face_value or 0) for c in cdks)
    metrics["cdk_redeemed_count"] = len(cdks)
    # Explicit zero values keep empty periods equivalent to populated reports.
    for key in ("sales_amount_minor", "order_count", "quantity", "gross_amount_minor", "refund_amount_minor",
                "refund_order_count", "markup_net_minor", "pending_order_count", "pending_amount_minor",
                "markup_gross_minor", "markup_refund_minor", "customer_net_minor", "reservation_receipts_minor", "reservation_refunds_minor", "paid_order_count"):
        metrics[key] += 0
    return {"success": True, "period": {"start": begin.isoformat(), "end": finish.isoformat(), "timezone": settings.timezone},
            **metrics, "sales_amount": f"{metrics['sales_amount_minor'] / 100:.2f}",
            "cdk_recharge_amount": f"{metrics['cdk_recharge_amount_minor'] / 100:.2f}",
            "items": rows, "cdks": [{"id": c.id, "agent_id": c.generated_by_agent_id,
                "recipient": c.redeemed_account_id, "amount_minor": c.face_value, "debit_minor": c.debit_amount,
                "time": to_app_timezone_iso(c.redeemed_at), "status": c.status} for c in cdks],
            "daily": sorted(daily.values(), key=lambda d: d["date"]),
            "products": sorted(products.values(), key=lambda p: (-p["sales_amount_minor"], p["id"])),
            "agents": sorted(agents.values(), key=lambda a: (-a["sales_amount_minor"], a["id"]))}


def sales_page(report, *, page=1, page_size=20, sort="time", order="desc"):
    if page < 1 or not 1 <= page_size <= 100:
        raise HTTPException(422, "分页参数无效")
    key = {"time": "time", "id": "id", "amount": "amount_minor", "platform": "platform_minor", "quantity": "delivered_quantity"}.get(sort)
    if not key or order not in {"asc", "desc"}:
        raise HTTPException(422, "排序参数无效")
    rows = sorted(report["items"], key=lambda r: (r[key], r["id"]), reverse=order == "desc")
    return {"success": True, "items": rows[(page - 1) * page_size:page * page_size],
            "page": page, "page_size": page_size, "total": len(rows), "period": report["period"]}
