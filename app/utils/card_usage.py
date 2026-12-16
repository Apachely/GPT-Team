"""Read-only usage summaries for issued ordinary cards, shared across pages."""
from sqlalchemy import case, func, select

from app.models import RedemptionRecord
from app.utils.time_utils import get_now, to_app_timezone_iso


async def ordinary_card_usage(db, codes):
    cards = [code for code in codes if code is not None
             and getattr(code, "redemption_policy", "standard") != "multi_account"]
    if not cards:
        return {}
    rows = (await db.execute(
        select(RedemptionRecord.code, func.count(RedemptionRecord.id),
               func.count(func.distinct(case(
                   (func.coalesce(RedemptionRecord.status, "active") == "active",
                    func.nullif(func.lower(func.trim(RedemptionRecord.email)), "")),
                   else_=None))))
        .where(RedemptionRecord.code.in_([code.code for code in cards]))
        .group_by(RedemptionRecord.code)
    )).all()
    counts = {code: (int(total), int(active)) for code, total, active in rows}
    now = get_now()
    result = {}
    for code in cards:
        total, active = counts.get(code.code, (0, 0))
        delivery = getattr(code, "delivery_mode_snapshot", None) or "invite"
        used = bool(code.used_at or code.status in {"used", "warranty_active"})
        deadline = (getattr(code, "absolute_expires_at", None)
                    or getattr(code, "valid_until_at", None))
        expired = bool(deadline and deadline <= now) or bool(
            not used and code.expires_at and code.expires_at <= now)
        closed = code.status in {"expired", "destroyed"} or expired
        if closed:
            summary = "已失效"
        elif used:
            warranty_deadline = getattr(code, "warranty_expires_at", None)
            aftersales = code.has_warranty and (not warranty_deadline or warranty_deadline > now)
            summary = "首次已用 · 原邮箱售后" if aftersales else "可用 0 次"
        elif code.status == "unused":
            summary = "可用 1 次"
        else:
            summary = "待核查"
        result[code.id] = {
            "redemption_policy": "standard",
            "redemption_code_id": code.id,
            "delivery_mode": delivery,
            "has_warranty": bool(code.has_warranty),
            "fixed_expires_at": to_app_timezone_iso(code.fixed_expires_at),
            "binding_count": active if delivery == "invite" else None,
            "max_bindings": 1 if delivery == "invite" else None,
            "binding_summary": f"{active}/1" if delivery == "invite" else "不适用",
            "redemption_summary": summary,
            "redemption_record_count": total,
        }
    return result
