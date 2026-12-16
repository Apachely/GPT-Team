from datetime import datetime
from typing import Optional

import pytz

from app.config import settings


def get_now() -> datetime:
    """获取当前时区的当前时间 (返回 naive datetime 以保持数据库兼容性)。"""
    tz = pytz.timezone(settings.timezone)
    return datetime.now(tz).replace(tzinfo=None)


def to_app_timezone(value: Optional[datetime]) -> Optional[datetime]:
    """把数据库时间解释为应用时区并返回 aware datetime。"""
    if value is None:
        return None
    timezone = pytz.timezone(settings.timezone)
    return timezone.localize(value) if value.tzinfo is None else value.astimezone(timezone)


def to_app_timezone_iso(value: Optional[datetime]) -> Optional[str]:
    """输出带 UTC 偏移的 ISO 8601，供 API 与倒计时使用。"""
    aware = to_app_timezone(value)
    return aware.isoformat() if aware else None


def format_app_datetime(value: Optional[datetime], *, seconds: bool = True) -> str:
    """以应用时区输出统一后台展示时间。"""
    aware = to_app_timezone(value)
    if aware is None:
        return ""
    return aware.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")
