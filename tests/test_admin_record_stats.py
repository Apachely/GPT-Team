from datetime import datetime

from app.routes.admin import _record_usage_stats


def test_record_usage_stats_normalize_offsets_and_ignore_future_records():
    records = [
        {"redeemed_at": "2026-09-02T10:30:00+08:00"},
        {"redeemed_at": "2026-09-01T17:30:00Z"},
        {"redeemed_at": "2026-08-31T23:30:00+08:00"},
        {"redeemed_at": "2026-08-15T09:00:00+08:00"},
        {"redeemed_at": "2026-09-03T09:00:00+08:00"},
        {"redeemed_at": "not-a-date"},
    ]

    stats = _record_usage_stats(records, now=datetime(2026, 9, 2, 12, 0, 0))

    assert stats == {
        "total": 6,
        "today": 2,
        "this_week": 3,
        "this_month": 2,
    }


def test_record_usage_stats_accept_naive_app_timezone_values():
    records = [
        {"redeemed_at": datetime(2026, 9, 2, 8, 0, 0)},
        {"redeemed_at": "2026-09-01T09:00:00"},
    ]

    stats = _record_usage_stats(records, now=datetime(2026, 9, 2, 12, 0, 0))

    assert stats["total"] == 2
    assert stats["today"] == 1
    assert stats["this_week"] == 2
    assert stats["this_month"] == 2
