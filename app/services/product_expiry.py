"""Product deadlines are copied at purchase, never looked up from a used card."""
from datetime import datetime

from app.utils.time_utils import get_now, to_app_timezone, to_app_timezone_iso


def parse_deadline(value):
    if value in (None, ""):
        return None
    if not isinstance(value, (str, datetime)):
        raise ValueError("统一到期时间格式不正确")
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        return to_app_timezone(date).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("统一到期时间格式不正确") from None


def deadline_of(product):
    return parse_deadline(getattr(product, "fixed_expires_at", None))


def require_sale_open(product, now=None):
    deadline = deadline_of(product)
    if deadline and deadline <= (now or get_now()):
        raise ValueError("商品已到统一到期时间，不能再购买或发行卡密")
    return deadline


def expiry_snapshot(product):
    return {"fixed_expires_at": to_app_timezone_iso(deadline_of(product))}


def apply_card_deadline(card, deadline):
    if deadline is None:
        return
    card.fixed_expires_at = deadline
    card.absolute_expires_at = card.valid_until_at = card.expires_at = deadline
    card.valid_hours_after_redeem = card.warranty_hours = None
    card.warranty_days = 0
    if card.has_warranty:
        card.warranty_expires_at = deadline


def apply_product_expiry(product, data):
    previous = deadline_of(product)
    mode = data.get("expiry_mode", "fixed" if data.get("fixed_expires_at", previous) else "duration")
    if mode not in ("fixed", "duration"):
        raise ValueError("有效期模式不正确")
    deadline = parse_deadline(data.get("fixed_expires_at", previous)) if mode == "fixed" else None
    if mode == "fixed":
        if product.product_type == "manual":
            raise ValueError("统一到期仅支持 Team 卡密商品")
        if deadline is None:
            raise ValueError("请设置统一到期时间（北京时间）")
        # Expired listings may still be renamed/disabled, but cannot receive a past new deadline.
        if (deadline != previous or product.id is None) and deadline <= get_now():
            raise ValueError("统一到期时间必须晚于当前时间")
        product.valid_hours_after_redeem = product.warranty_hours = None
        product.first_redeem_days = product.validity_days = None
        product.delivery_delay_minutes = 0
        if product.redemption_policy == "multi_account":
            product.warranty_start_mode = "fixed"
            product.warranty_duration_hours = product.activation_window_hours = None
    product.fixed_expires_at = deadline


async def expire_unused_cards(db, *, limit=500):
    """Close unbound fixed-date cards without refunding or deleting their history."""
    from sqlalchemy import select
    from app.models import AgentCodeAllocation, RedemptionCode, RedemptionRecord, SeatReservation, AssetReservation
    from app.services.lifecycle_lock import lock_code_lifecycle, redemption_claim_is_active

    candidates = list((await db.scalars(select(RedemptionCode.code).where(
        RedemptionCode.fixed_expires_at <= get_now(),
        RedemptionCode.redemption_policy == "standard",
        RedemptionCode.status == "unused", RedemptionCode.used_at.is_(None),
    ).order_by(RedemptionCode.fixed_expires_at, RedemptionCode.id).limit(limit))).all())
    await db.rollback()
    count = 0
    for value in candidates:
        async with lock_code_lifecycle(value):
            await db.rollback()
            card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == value)
                                   .execution_options(populate_existing=True))
            if (not card or card.status != "unused" or card.used_at or not card.fixed_expires_at
                    or card.fixed_expires_at > get_now() or redemption_claim_is_active(card)):
                continue
            if await db.scalar(select(RedemptionRecord.id).where(
                    RedemptionRecord.code == value, RedemptionRecord.status == "active").limit(1)):
                continue
            # Reservation workers own resource release; do not skip their retry by closing early.
            if await db.scalar(select(SeatReservation.id).where(
                    SeatReservation.redemption_code_id == card.id, SeatReservation.status == "reserved")):
                continue
            if await db.scalar(select(AssetReservation.id).where(
                    AssetReservation.redemption_code_id == card.id, AssetReservation.status == "reserved")):
                continue
            card.status = "expired"
            allocation = await db.scalar(select(AgentCodeAllocation).where(
                AgentCodeAllocation.redemption_code_id == card.id))
            if allocation and allocation.status == "allocated":
                allocation.status = "expired_unredeemed"
            await db.commit()
            count += 1
    return count
