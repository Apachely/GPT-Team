"""Normalize provider usage-limit windows without affecting business decisions."""
from __future__ import annotations

from datetime import timedelta
import math
from typing import Any, Dict, List, Optional


def _positive_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _window_seconds(value: Dict[str, Any]) -> Optional[int]:
    for key in ("limit_window_seconds", "window_seconds", "window_size_seconds"):
        number = _positive_number(value.get(key))
        if number is not None:
            return int(number)
    for key in ("limit_window_minutes", "window_minutes", "window_size_minutes"):
        number = _positive_number(value.get(key))
        if number is not None:
            return int(number * 60)
    for key in ("limit_window_hours", "window_hours", "window_size_hours"):
        number = _positive_number(value.get(key))
        if number is not None:
            return int(number * 3600)
    return None


def _kind_from_window(seconds: Optional[int], path: str) -> tuple[str, str]:
    normalized_path = path.lower()
    if "month" in normalized_path or (seconds and seconds >= int(timedelta(days=27).total_seconds())):
        return "monthly", "月限制"
    if "week" in normalized_path or (seconds and int(timedelta(days=6).total_seconds()) <= seconds < int(timedelta(days=27).total_seconds())):
        return "weekly", "周限制"
    if "5_hour" in normalized_path or "five_hour" in normalized_path or (seconds and 4 * 3600 <= seconds <= 6 * 3600):
        return "five_hour", "5小时限制"
    if seconds:
        hours = seconds / 3600
        label = f"{int(hours) if hours.is_integer() else hours:g}小时限制"
        return f"window_{seconds}", label
    return "unknown", "其他限制"


def extract_usage_limit_windows(data: Any, max_depth: int = 10) -> List[Dict[str, Any]]:
    """Extract 5-hour, weekly, monthly, and other rate-limit windows."""
    windows: List[Dict[str, Any]] = []
    seen: set[tuple[str, Optional[int]]] = set()

    def walk(value: Any, depth: int, path: tuple[str, ...]) -> None:
        if value is None or depth > max_depth:
            return
        if isinstance(value, dict):
            path_text = ".".join(path)
            seconds = _window_seconds(value)
            has_window_signal = seconds is not None or any(
                marker in path_text.lower()
                for marker in ("primary_window", "secondary_window", "weekly", "monthly", "five_hour", "5_hour")
            )
            if has_window_signal and any(
                key in value
                for key in ("used_percent", "limit_reached", "reset_at", "reset_after_seconds", "allowed", "limit_window_seconds", "window_seconds", "window_minutes")
            ):
                kind, label = _kind_from_window(seconds, path_text)
                signature = (kind, seconds)
                if signature not in seen:
                    seen.add(signature)
                    item: Dict[str, Any] = {"kind": kind, "label": label}
                    if seconds is not None:
                        item["window_seconds"] = seconds
                    for key in ("used_percent", "limit_reached", "reset_at", "reset_after_seconds", "allowed"):
                        if key in value and value[key] is not None:
                            item[key] = value[key]
                    windows.append(item)
            for key, nested in value.items():
                walk(nested, depth + 1, path + (str(key),))
        elif isinstance(value, (list, tuple)):
            for index, nested in enumerate(value):
                walk(nested, depth + 1, path + (str(index),))

    walk(data, 0, ())
    order = {"five_hour": 0, "weekly": 1, "monthly": 2}
    return sorted(windows, key=lambda item: (order.get(str(item.get("kind")), 99), str(item.get("label"))))


def usage_limit_summary(windows: Any) -> str:
    if not isinstance(windows, list):
        return ""
    has_five_hour = any(
        isinstance(item, dict) and item.get("kind") == "five_hour"
        for item in windows
    )
    labels = [
        str(item.get("label"))
        for item in windows
        if isinstance(item, dict)
        and item.get("label")
        and not (has_five_hour and item.get("kind") == "weekly")
    ]
    return " / ".join(dict.fromkeys(labels))
