"""质保时长的小时级计算与旧天数字段兼容。"""
from __future__ import annotations

import math
from typing import Any

DEFAULT_WARRANTY_DAYS = 30
MIN_WARRANTY_HOURS = 1
MAX_WARRANTY_HOURS = 3650 * 24


def normalize_warranty_hours(value: Any) -> int | None:
    """规范化可选质保小时数；未提供时返回 None。"""
    if value is None or value == "":
        return None
    try:
        hours = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("质保时长必须是整数小时") from exc
    if hours < MIN_WARRANTY_HOURS or hours > MAX_WARRANTY_HOURS:
        raise ValueError(
            f"质保时长必须在 {MIN_WARRANTY_HOURS}-{MAX_WARRANTY_HOURS} 小时之间"
        )
    return hours


def normalize_warranty_days(value: Any, *, default: int = DEFAULT_WARRANTY_DAYS) -> int:
    """规范化旧版天数输入。"""
    try:
        days = int(value if value is not None else default)
    except (TypeError, ValueError) as exc:
        raise ValueError("质保时长必须是整数天") from exc
    if days < 1 or days > 3650:
        raise ValueError("质保时长必须在 1-3650 天之间")
    return days


def compatible_warranty_days(hours: int) -> int:
    """把精确小时数换算为供旧客户端读取的向上取整天数。"""
    return max(1, math.ceil(int(hours) / 24))


def base_warranty_hours(redemption_code: Any) -> int:
    """读取基础质保小时；新字段优先，NULL 时按旧 warranty_days 计算。"""
    raw_hours = getattr(redemption_code, "warranty_hours", None)
    try:
        hours = int(raw_hours) if raw_hours is not None else 0
    except (TypeError, ValueError):
        hours = 0
    if hours > 0:
        return hours

    try:
        days = int(getattr(redemption_code, "warranty_days", None) or DEFAULT_WARRANTY_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_WARRANTY_DAYS
    return max(days, 1) * 24


def total_warranty_hours(redemption_code: Any) -> int:
    """返回基础质保小时加人工延长天数折算后的总小时数。"""
    try:
        extension_days = int(getattr(redemption_code, "extension_days", 0) or 0)
    except (TypeError, ValueError):
        extension_days = 0
    return base_warranty_hours(redemption_code) + max(extension_days, 0) * 24


def warranty_duration_view(redemption_code: Any) -> dict[str, Any]:
    """返回后台展示和编辑所需的兼容时长信息。"""
    raw_hours = getattr(redemption_code, "warranty_hours", None)
    try:
        explicit_hours = int(raw_hours) if raw_hours is not None else 0
    except (TypeError, ValueError):
        explicit_hours = 0
    if explicit_hours > 0:
        return {
            "value": explicit_hours,
            "unit": "hours",
            "label": f"{explicit_hours} 小时",
            "hours": explicit_hours,
        }

    try:
        days = int(getattr(redemption_code, "warranty_days", None) or DEFAULT_WARRANTY_DAYS)
    except (TypeError, ValueError):
        days = DEFAULT_WARRANTY_DAYS
    days = max(days, 1)
    return {
        "value": days,
        "unit": "days",
        "label": f"{days} 天",
        "hours": days * 24,
    }
