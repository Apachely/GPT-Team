"""Validated list parameters shared by authenticated business queries."""
from datetime import date, datetime, time, timedelta

from fastapi import HTTPException


def date_bounds(start=None, end=None):
    try:
        begin = datetime.combine(date.fromisoformat(start), time.min) if start else None
        finish = datetime.combine(date.fromisoformat(end), time.min) + timedelta(days=1) if end else None
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
    if begin and finish and begin >= finish:
        raise HTTPException(422, "开始日期不能晚于结束日期")
    return begin, finish


def date_filters(column, start=None, end=None):
    begin, finish = date_bounds(start, end)
    return ([column >= begin] if begin else []) + ([column < finish] if finish else [])


def optional_id(value, label="内部 ID"):
    if value is None or str(value).strip() == "":
        return None
    try:
        text = str(value).strip()
        number = int(text)
        if not text.isdecimal() or not 0 < number <= 2**63 - 1:
            raise ValueError
        return number
    except (ValueError, TypeError):
        raise HTTPException(422, f"{label}必须是正整数")


def ordered(statement, columns, sort=None, order="desc", *, default="created_at", primary="id"):
    key = sort or default
    if key not in columns or order not in {"asc", "desc"}:
        raise HTTPException(422, "不支持的排序字段或方向")
    expression = columns[key]
    clauses = [expression.asc() if order == "asc" else expression.desc()]
    if key != primary:
        clauses.append(columns[primary].asc() if order == "asc" else columns[primary].desc())
    return statement.order_by(None).order_by(*clauses)
