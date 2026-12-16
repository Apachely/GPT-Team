"""Presentation helpers for agent-card delivery and fixed seat timing."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable


async def card_warranty_projection(db: Any, code: Any, *, ordinary_usage=None) -> dict[str, Any]:
    """Expose the issued card's immutable rules and current use, never live SKU rules."""
    if getattr(code, "redemption_policy", "standard") != "multi_account":
        if code is None:
            return {"redemption_policy": "standard"}
        if ordinary_usage is None:
            from app.utils.card_usage import ordinary_card_usage
            ordinary_usage = await ordinary_card_usage(db, [code])
        return ordinary_usage.get(code.id, {"redemption_policy": "standard"})
    from app.services.multi_account_warranty import multi_account_warranty_service
    warranty = await multi_account_warranty_service.snapshot(db, code)
    return {**warranty, "warranty": warranty}


def _warranty_lifecycle(allocation: Any, code: Any, now: datetime) -> dict[str, Any]:
    state = getattr(code, "warranty_state", None)
    allocation_status = getattr(allocation, "status", None)
    started = getattr(code, "warranty_started_at", None)
    deadline = getattr(code, "warranty_deadline", None)
    activation = getattr(code, "activation_deadline", None) if started is None else None
    used = bool(getattr(code, "used_redemptions", 0) or allocation_status in {"redeemed", "expired_redeemed"})
    expired = bool((deadline and deadline <= now) or (activation and activation <= now))
    if allocation_status == "voided":
        delivery, label, timer, timer_label = "voided", "已作废", "stopped", "已停止"
    elif state == "migration_required":
        delivery, label, timer, timer_label = "migration_required", "质保规则待核查", "suspended", "管理员核查后才能继续兑换"
    elif state == "destroyed":
        delivery = "expired_redeemed" if used else "expired_unredeemed"
        label = "已完成" if used else "已关闭未兑换"
        timer, timer_label = "finished", "质保已结束，清退已完成"
    elif state == "closing" or expired or getattr(code, "status", None) in {"expired", "destroyed"}:
        delivery, label, timer, timer_label = "closing", "已失效 · 清退中", "closing", "质保已结束，等待清退确认"
    else:
        delivery, label = ("redeemed", "已兑换 · 质保中") if used else ("delivered_unredeemed", "已交付未兑换")
        timer, timer_label = ("running", "质保计时中") if started else ("on_redeem", "首次成功兑换后开始计时")
    return {"delivery_status": delivery, "delivery_label": label, "timer_status": timer,
            "timer_label": timer_label, "timer_start_at": started, "release_at": deadline,
            "activation_deadline": activation, "used": used}


def allocation_lifecycle(allocation: Any, *, now: datetime) -> dict[str, Any]:
    """Resolve one allocation into a user-facing delivery/timer lifecycle.

    ``available_at`` is the configured timer start, not a delivery gate.  A
    generated card is delivered immediately; order-reserved seats are released
    at the fixed ``absolute_expires_at`` whether or not the card was redeemed.
    """
    code = getattr(allocation, "redemption_code", None)
    if getattr(code, "redemption_policy", "standard") == "multi_account":
        return _warranty_lifecycle(allocation, code, now)
    allocation_status = str(getattr(allocation, "status", "allocated") or "allocated").lower()
    code_status = str(getattr(code, "status", "") or "").lower()
    code_used_at = getattr(code, "used_at", None)
    allocation_redeemed_at = getattr(allocation, "redeemed_at", None)
    restored_unredeemed = bool(
        code is not None
        and code_status == "unused"
        and code_used_at is None
        and allocation_redeemed_at is None
    )
    used = False if restored_unredeemed else bool(
        code_used_at
        or allocation_redeemed_at
        or allocation_status in {"redeemed", "expired_redeemed"}
    )
    timer_start_at = getattr(code, "available_at", None) if code is not None else None
    if timer_start_at is None and used:
        timer_start_at = code_used_at or allocation_redeemed_at
    release_at = None
    if code is not None:
        release_at = (
            getattr(code, "absolute_expires_at", None)
            or getattr(code, "valid_until_at", None)
        )
        # Compatibility for zero-delay orders created before available_at was
        # always persisted: reconstruct the start from the fixed end time.
        if timer_start_at is None and getattr(code, "absolute_expires_at", None):
            valid_hours = getattr(code, "valid_hours_after_redeem", None)
            if valid_hours:
                timer_start_at = release_at - timedelta(hours=int(valid_hours))
        if release_at is None and timer_start_at is not None:
            valid_hours = getattr(code, "valid_hours_after_redeem", None)
            if valid_hours:
                release_at = timer_start_at + timedelta(hours=int(valid_hours))

    expired = bool(release_at is not None and release_at <= now)
    if allocation_status == "voided":
        delivery_status, delivery_label = "voided", "已作废"
    elif allocation_status == "expired_unredeemed" or (expired and not used):
        delivery_status, delivery_label = "expired_unredeemed", "超期未兑换 · 已交付"
    elif allocation_status == "expired_redeemed" or (expired and used):
        delivery_status, delivery_label = "expired_redeemed", "已完成"
    elif code_status == "destroyed":
        delivery_status, delivery_label = "voided", "已作废"
    elif used:
        delivery_status, delivery_label = "redeemed", "已兑换 · 使用中"
    elif code is not None:
        delivery_status, delivery_label = "delivered_unredeemed", "已交付未兑换"
    else:
        delivery_status, delivery_label = "pending", "待交付"

    if delivery_status == "voided":
        timer_status, timer_label = "stopped", "已停止"
    elif delivery_status == "expired_redeemed" or expired:
        timer_status, timer_label = "finished", "计时已结束"
    elif timer_start_at is not None and timer_start_at > now:
        timer_status, timer_label = "buffering", "缓冲期内 · 尚未开始计时"
    elif release_at is not None:
        timer_status, timer_label = "running", "统一到期" if getattr(code, "fixed_expires_at", None) else "计时中"
    else:
        timer_status, timer_label = "on_redeem", "兑换成功后开始计时"

    return {
        "delivery_status": delivery_status,
        "delivery_label": delivery_label,
        "timer_status": timer_status,
        "timer_label": timer_label,
        "timer_start_at": timer_start_at,
        "release_at": release_at,
        "used": used,
    }


def summarize_order_delivery(
    order_status: str | None,
    lifecycles: Iterable[dict[str, Any]],
) -> tuple[str, str]:
    """Return the business lifecycle shown instead of the payment-only state."""
    normalized_order = str(order_status or "").lower()
    rows = list(lifecycles)
    if normalized_order == "refunded":
        return "refunded", "已退款"
    if normalized_order == "cancelled":
        return "cancelled", "已取消"
    if not rows:
        return "pending", "待交付"

    states = [str(row.get("delivery_status") or "pending") for row in rows]
    timers = [str(row.get("timer_status") or "") for row in rows]
    if "closing" in states:
        return "closing", "卡密清退中"
    if "migration_required" in states:
        return "migration_required", "质保规则待核查"
    if "refunded" in states:
        return ("refunded", "已退款") if all(state == "refunded" for state in states) else ("partially_refunded", "部分退款")
    if all(state == "expired_unredeemed" for state in states):
        return "expired_unredeemed", "超期未兑换 · 已交付"
    if all(state == "expired_redeemed" for state in states):
        return "expired_redeemed", "已完成"
    if any(state == "expired_unredeemed" for state in states):
        return "expired_unredeemed", "部分卡密超期未兑换"
    if all(state == "voided" for state in states):
        return "voided", "已作废"
    if any(state == "redeemed" for state in states):
        if all(state == "redeemed" for state in states):
            return "redeemed", "已兑换 · 使用中"
        return "redeemed", "部分已兑换"
    if any(state == "delivered_unredeemed" for state in states):
        if any(timer == "buffering" for timer in timers):
            return "buffering", "已交付未兑换 · 缓冲期"
        return "delivered_unredeemed", "已交付未兑换"
    return "pending", "待交付"
