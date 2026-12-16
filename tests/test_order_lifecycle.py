from datetime import timedelta
from types import SimpleNamespace

from app.utils.order_lifecycle import allocation_lifecycle
from app.utils.time_utils import get_now


def test_redeem_timed_card_uses_actual_redemption_as_timer_start():
    now = get_now()
    code = SimpleNamespace(
        used_at=now,
        available_at=None,
        absolute_expires_at=None,
        valid_until_at=None,
        status="used",
    )
    allocation = SimpleNamespace(status="redeemed", redemption_code=code)

    lifecycle = allocation_lifecycle(allocation, now=now)

    assert lifecycle["used"] is True
    assert lifecycle["timer_start_at"] == now
    assert lifecycle["delivery_status"] == "redeemed"


def test_restored_unused_card_does_not_remain_redeemed_from_stale_allocation():
    now = get_now()
    code = SimpleNamespace(
        used_at=None,
        available_at=None,
        absolute_expires_at=None,
        valid_until_at=None,
        status="unused",
    )
    allocation = SimpleNamespace(status="redeemed", redemption_code=code)

    lifecycle = allocation_lifecycle(allocation, now=now)

    assert lifecycle["used"] is False
    assert lifecycle["delivery_status"] == "delivered_unredeemed"
    assert lifecycle["delivery_label"] == "已交付未兑换"


def test_destroyed_expired_card_keeps_expired_redeemed_lifecycle():
    now = get_now()
    expired_at = now - timedelta(minutes=1)
    code = SimpleNamespace(
        used_at=now - timedelta(hours=2),
        available_at=None,
        absolute_expires_at=None,
        valid_until_at=expired_at,
        status="destroyed",
    )
    allocation = SimpleNamespace(status="expired_redeemed", redemption_code=code)

    lifecycle = allocation_lifecycle(allocation, now=now)

    assert lifecycle["used"] is True
    assert lifecycle["delivery_status"] == "expired_redeemed"
    assert lifecycle["delivery_label"] == "已完成"


def test_restored_code_keeps_historical_redemption_and_finishes_timer():
    now = get_now()
    redeemed_at = now - timedelta(hours=13)
    code = SimpleNamespace(
        used_at=None,
        available_at=None,
        absolute_expires_at=None,
        valid_until_at=None,
        valid_hours_after_redeem=12,
        status="unused",
    )
    allocation = SimpleNamespace(
        status="redeemed",
        redeemed_at=redeemed_at,
        redemption_code=code,
    )

    lifecycle = allocation_lifecycle(allocation, now=now)

    assert lifecycle["used"] is True
    assert lifecycle["timer_start_at"] == redeemed_at
    assert lifecycle["release_at"] == redeemed_at + timedelta(hours=12)
    assert lifecycle["timer_status"] == "finished"
    assert lifecycle["delivery_status"] == "expired_redeemed"
    assert lifecycle["delivery_label"] == "已完成"
