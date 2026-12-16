"""Stable, human-readable diagnostics for redemption routing and task history."""
from __future__ import annotations

from typing import Any, Optional


_RULES = (
    (
        "TEAM_NOT_FOUND",
        "目标 Team 不存在",
        "目标 Team 已被删除或无法在本地找到",
        False,
        ("目标 Team 不存在", "Team 不存在"),
    ),
    (
        "TEAM_NOT_ELIGIBLE",
        "目标 Team 不可分配",
        "目标 Team 不属于当前兑换池或当前状态不允许派发",
        False,
        ("不属于当前兑换池", "不可用", "不可分配"),
    ),
    (
        "TEAM_WARRANTY_MISMATCH",
        "质保类型不匹配",
        "该兑换码只能进入匹配质保规则的 Team",
        False,
        ("质保类型", "质保的 Team"),
    ),
    (
        "UPSTREAM_RATE_LIMITED",
        "上游接口限流",
        "上游接口返回 429，本次兑换已回滚，目标 Team 已暂停自动派发",
        True,
        ("429", "rate limit", "rate_limit", "限流"),
    ),
    (
        "TEAM_REDEMPTION_DISABLED",
        "兑换已关闭",
        "管理员已关闭该 Team 的前台兑换，不会继续派发新成员",
        False,
        ("已关闭兑换", "兑换已关闭", "管理员已关闭"),
    ),
    (
        "TEAM_EXPIRED",
        "Team 已过期",
        "目标 Team 订阅已到期，不会继续派发新成员",
        False,
        ("工作区已过期", "目标 Team 已过期", "订阅已到期"),
    ),
    (
        "TEAM_IDENTITY_INVALID",
        "Team 身份无效",
        "目标 Team 身份核验失败，需先恢复母号状态",
        False,
        ("身份无效", "identity", "登录状态已失效"),
    ),
    (
        "PREMIUM_MANUAL_LIMIT_REACHED",
        "高级席位手动上限已用尽",
        "本地配置的高级席位销售上限已达到",
        False,
        ("高级席位手动限额已用尽", "高级席位库存不足或尚未启用"),
    ),
    (
        "PREMIUM_PROVIDER_FULL",
        "高级席位官方库存不足",
        "官方实时高级席位没有可安全分配的空位",
        True,
        ("高级席位实时可用数为 0", "没有可用的高级席位", "高级席位已满", "高级席位库存不足"),
    ),
    (
        "STANDARD_PROVIDER_FULL",
        "标准席位官方库存不足",
        "官方实时标准席位没有可安全分配的空位",
        True,
        ("Team 实时席位已满", "工作区对应席位已满", "标准席位库存不足", "标准席位已满"),
    ),
    (
        "TEAM_SNAPSHOT_STALE",
        "Team 席位快照不可用",
        "本地席位快照过期或无法核验，系统已停止盲目派发",
        True,
        ("无法验证 Team 实时席位", "实时校验失败", "尚未核验席位", "快照"),
    ),
    (
        "INVITE_NOT_CONFIRMED",
        "邀请结果待核对",
        "上游响应未确认，系统保留任务并禁止重复邀请",
        True,
        ("邀请结果尚未确认", "执行中断", "请核对任务结果", "不会重复发送"),
    ),
    (
        "EMAIL_ALREADY_MEMBER",
        "邮箱已在目标 Team",
        "该邮箱已经加入目标 Team，本次卡密不应被消耗",
        False,
        ("已在 Team", "已在 team", "already in workspace", "already a member"),
    ),
    (
        "NO_ELIGIBLE_TEAM",
        "没有可兑换的 Team",
        "当前没有同时满足席位、开关、身份和有效期条件的 Team",
        True,
        ("没有可用的 Team", "没有可用的高级席位", "没有新的可用"),
    ),
)


def diagnose(message: Any, explicit_code: Optional[str] = None) -> dict[str, Any]:
    """Return stable fields while keeping the original message for compatibility."""
    text = str(message or "").strip()
    lower = text.casefold()
    if explicit_code:
        for code, label, explanation, retryable, _ in _RULES:
            if code == explicit_code:
                return {
                    "error_code": code,
                    "reason_code": code,
                    "reason_label": label,
                    "reason": explanation,
                    "retryable": retryable,
                    "message": text,
                }
        return {
            "error_code": explicit_code,
            "reason_code": explicit_code,
            "reason_label": "兑换未完成",
            "reason": text or "系统未提供具体原因",
            "retryable": False,
            "message": text,
        }

    for code, label, explanation, retryable, needles in _RULES:
        if any(str(needle).casefold() in lower for needle in needles):
            # "标准席位" appears in many normal messages; only classify it
            # as a full condition when the message also says full/unavailable.
            if code == "STANDARD_PROVIDER_FULL" and not any(
                marker in lower for marker in (
                    "已满", "不可分配", "没有", "不足", "无可用", "不可用",
                )
            ):
                continue
            return {
                "error_code": code,
                "reason_code": code,
                "reason_label": label,
                "reason": explanation,
                "retryable": retryable,
                "message": text,
            }

    return {
        "error_code": "REDEMPTION_FAILED",
        "reason_code": "REDEMPTION_FAILED",
        "reason_label": "兑换未完成",
        "reason": text or "系统未提供具体原因",
        "retryable": False,
        "message": text,
    }


def failure(
    message: Any,
    *,
    error_code: Optional[str] = None,
    team_id: Optional[int] = None,
    stage: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build a backward-compatible failure payload with structured diagnostics."""
    diagnostic = diagnose(message, explicit_code=error_code)
    payload: dict[str, Any] = {
        "success": False,
        "error": diagnostic["message"],
        "message": diagnostic["message"],
        "error_code": diagnostic["error_code"],
        "reason_code": diagnostic["reason_code"],
        "reason_label": diagnostic["reason_label"],
        "reason": diagnostic["reason"],
        "retryable": diagnostic["retryable"],
    }
    if team_id is not None:
        payload["team_id"] = int(team_id)
    if stage:
        payload["stage"] = stage
    if details:
        payload["details"] = details
    return payload
