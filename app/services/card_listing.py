"""Read-only card projections; redemption still validates durable state."""
from sqlalchemy import and_, case, func, or_, select

from app.models import RedemptionCode, WarrantyBinding
from app.utils.time_utils import get_now, to_app_timezone_iso


def effective_status(now=None):
    """SQLite projection matching RedemptionService._sync_code_status_fields."""
    now = now or get_now()
    code = RedemptionCode
    hourly_expired = case(
        (code.absolute_expires_at.is_not(None), code.absolute_expires_at <= now),
        else_=(func.julianday(now) - func.julianday(code.used_at)) * 24 >= code.valid_hours_after_redeem,
    )
    used_status = case(
        (code.absolute_expires_at.is_not(None), case((code.absolute_expires_at <= now, "expired"), else_="used")),
        (code.valid_hours_after_redeem > 0, case((hourly_expired, "expired"), else_="used")),
        (and_(code.has_warranty.is_(True), code.warranty_expires_at < now), "expired"),
        else_="used",
    )
    unused_status = case(
        (or_(code.absolute_expires_at <= now, code.expires_at <= now), "expired"),
        (or_(code.absolute_expires_at.is_not(None), code.expires_at.is_not(None)), "unused"),
        (code.status.in_(("unused", "used")), code.status),
        else_="unused",
    )
    return case(
        (code.redemption_policy == "multi_account", code.status),
        (code.status == "destroyed", code.status),
        (code.pool_type == "welfare", "expired"),
        (code.used_at.is_not(None), used_status),
        else_=unused_status,
    )


async def warranty_summaries(db, codes):
    cards = [code for code in codes if code.redemption_policy == "multi_account"]
    if not cards:
        return {}
    counts = dict((await db.execute(
        select(WarrantyBinding.card_id, func.count(WarrantyBinding.id))
        .where(WarrantyBinding.card_id.in_([code.id for code in cards]), WarrantyBinding.state != "removed")
        .group_by(WarrantyBinding.card_id)
    )).all())
    result = {}
    for code in cards:
        result[code.id] = {
            "summary_only": True, "redemption_policy": code.redemption_policy,
            "warranty_state": code.warranty_state, "seat_type": code.seat_type,
            "max_redemptions": code.max_redemptions, "max_bindings": code.max_bindings,
            "used_redemptions": code.used_redemptions, "reserved_redemptions": code.reserved_redemptions,
            "binding_count": counts.get(code.id, 0), "warranty_start_mode": code.warranty_start_mode,
            "warranty_duration_hours": code.warranty_duration_hours,
            "fixed_expires_at": to_app_timezone_iso(code.fixed_expires_at),
            "warranty_started_at": to_app_timezone_iso(code.warranty_started_at),
            "warranty_deadline": to_app_timezone_iso(code.warranty_deadline),
            "activation_deadline": to_app_timezone_iso(code.activation_deadline),
            "server_now": to_app_timezone_iso(get_now()),
        }
    return result
