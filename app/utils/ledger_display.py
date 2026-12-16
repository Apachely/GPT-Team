"""Business-facing labels and formatting for wallet ledger projections."""
from __future__ import annotations

from decimal import Decimal
from typing import Any


LEDGER_TYPE_LABELS: dict[str, str] = {
    "recharge": "充值入账",
    "purchase": "采购扣款",
    "commission": "推广佣金",
    "referral_reward": "邀请返现",
    "refund": "订单退款",
    "commission_reversal": "佣金撤回",
    "commission_debt": "佣金欠款",
    "commission_debt_repayment": "佣金欠款偿还",
    "admin_adjust": "管理员调账",
    "external_cdk_debit": "外部卡密兑换扣款",
    "external_cdk_credit": "外部卡密兑换入账",
    "cdk_issue": "CDK 面值冻结",
    "cdk_redeem": "CDK 兑换结算",
    "cdk_refund": "CDK 冻结退回",
    "cdk_expire": "过期 CDK 退回",
}

REFERENCE_TYPE_LABELS: dict[str, str] = {
    "agent_order": "会员订单",
    "epay_recharge": "在线充值",
    "recharge_card": "充值卡",
    "admin_adjust": "管理员调账",
    "super_admin": "超级管理员",
    "agent_cdk": "会员 CDK",
    "imported_cdk": "外部卡密",
}


def recharge_source(ledger_type: Any, reference_type: Any) -> str | None:
    """Classify recorded provenance, never infer a payment source from its text."""
    if ledger_type == "recharge":
        return {"epay_recharge": "online", "recharge_card": "cdk"}.get(reference_type, "other")
    if (ledger_type, reference_type) in {
        ("cdk_redeem", "agent_cdk"), ("external_cdk_credit", "imported_cdk"),
    }:
        return "cdk"
    return None


def ledger_type_label(value: Any) -> str:
    key = str(value or "").strip()
    return LEDGER_TYPE_LABELS.get(key, "其他余额变动" if key else "余额变动")


def reference_type_label(value: Any) -> str:
    key = str(value or "").strip()
    return REFERENCE_TYPE_LABELS.get(key, "其他业务" if key else "")


def reference_display(reference_type: Any, reference_id: Any) -> str:
    label = reference_type_label(reference_type)
    identifier = str(reference_id or "").strip()
    if label and identifier:
        return f"{label} #{identifier}"
    return label or (f"业务记录 #{identifier}" if identifier else "—")


def minor_to_yuan_display(value: Any, *, signed: bool = False) -> str:
    """Format integer minor units as exact yuan without using binary floats."""
    try:
        minor = int(value or 0)
    except (TypeError, ValueError):
        minor = 0
    yuan = Decimal(minor) / Decimal(100)
    if signed and minor > 0:
        return f"+{yuan:,.2f}"
    return f"{yuan:,.2f}"
