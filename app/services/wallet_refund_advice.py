"""Conservative, read-only refund advice. Never posts a wallet adjustment."""
from sqlalchemy import select

from app.models import AgentWallet, EpayRechargeOrder, WalletLedger
from app.utils.time_utils import to_app_timezone_iso, get_now

EARNINGS = {"commission", "referral_reward"}
MAX_LEDGER_ROWS = 50000


UNVERIFIED_SOURCE_META = {
    "cdk": {
        "label": "CDK / 卡密入账",
        "reason": "属于卡密结算、冻结退回或卡密兑换形成的余额，不是可核验的在线现金支付凭证。",
    },
    "manual": {
        "label": "人工调账",
        "reason": "由管理员直接调整产生，缺少对应的在线支付订单，不能按充值本金原路退款。",
    },
    "imported": {
        "label": "导入余额",
        "reason": "来自外部卡密或历史导入记录，无法证明本平台收到对应现金支付。",
    },
    "other": {
        "label": "无法匹配的历史入账",
        "reason": "流水无法与已支付的在线充值订单一一对应，暂不能确认退款来源。",
    },
}


def _unverified_source(ledger_type, reference_type):
    if ledger_type in {"cdk_redeem", "cdk_refund", "cdk_expire"}:
        return "cdk"
    if ledger_type == "recharge" and reference_type == "recharge_card":
        return "cdk"
    if ledger_type == "external_cdk_credit" or reference_type == "imported_cdk":
        return "imported"
    if ledger_type == "admin_adjust" or reference_type == "admin_adjust":
        return "manual"
    return "other"


def _empty_unverified_sources():
    return {key: 0 for key in UNVERIFIED_SOURCE_META}


def _consume_unverified(sources, amount):
    allocation = _empty_unverified_sources()
    remaining = max(0, int(amount))
    for key in sources:
        taken = min(int(sources[key]), remaining)
        sources[key] -= taken
        allocation[key] = taken
        remaining -= taken
        if not remaining:
            break
    return allocation, remaining


def _restore_unverified(sources, allocation, amount):
    remaining = max(0, int(amount))
    for key in sources:
        restored = min(int(allocation.get(key, 0)), remaining)
        sources[key] += restored
        remaining -= restored
        if not remaining:
            break
    if remaining:
        sources["other"] += remaining


def project_refund_sources(rows, paid_topups, *, balance, debt=0, review_required=False):
    # Principal is consumed first. Refunds restore non-principal first, so partial
    # refunds cannot convert a commission-funded purchase into cash principal.
    buckets = {"principal": 0, "earnings": 0, "unverified": 0}
    unverified_sources = _empty_unverified_sources()
    purchases = {}
    seen_topups = set()
    continuous = True
    current = 0
    if rows:
        current = max(0, int(rows[0].balance_before))
        buckets["unverified"] = current
        unverified_sources["other"] = current
    for row in rows:
        amount = int(row.amount)
        if int(row.balance_before) != current or int(row.balance_after) != current + amount:
            continuous = False
            break
        if amount < 0:
            remaining = -amount
            allocation = {}
            for key in ("principal", "earnings", "unverified"):
                taken = min(buckets[key], remaining)
                buckets[key] -= taken
                allocation[key] = taken
                remaining -= taken
                if key == "unverified":
                    source_allocation, source_remaining = _consume_unverified(unverified_sources, taken)
                    allocation["unverified_sources"] = source_allocation
                    if source_remaining:
                        continuous = False
                        break
            if remaining:
                continuous = False
                break
            if row.ledger_type == "purchase" and row.reference_type == "agent_order" and row.reference_id:
                target = purchases.setdefault(str(row.reference_id), {
                    **dict.fromkeys(buckets, 0),
                    "unverified_sources": _empty_unverified_sources(),
                })
                for key, value in allocation.items():
                    if key == "unverified_sources":
                        for source, source_amount in value.items():
                            target[key][source] += source_amount
                    else:
                        target[key] += value
        elif amount > 0:
            topup = paid_topups.get(str(row.reference_id))
            if (row.ledger_type == "recharge" and row.reference_type == "epay_recharge"
                    and topup and amount == topup["amount"]
                    and row.idempotency_key == f"epay:{row.reference_id}"
                    and str(row.reference_id) not in seen_topups):
                buckets["principal"] += amount
                seen_topups.add(str(row.reference_id))
            elif row.ledger_type in EARNINGS:
                buckets["earnings"] += amount
            elif row.ledger_type == "refund" and row.reference_type == "agent_order":
                source = purchases.get(str(row.reference_id), {})
                remaining = amount
                for key in ("earnings", "unverified", "principal"):
                    restored = min(int(source.get(key, 0)), remaining)
                    buckets[key] += restored
                    source[key] = int(source.get(key, 0)) - restored
                    if key == "unverified":
                        source_allocation = source.setdefault(
                            "unverified_sources",
                            _empty_unverified_sources(),
                        )
                        _restore_unverified(
                            unverified_sources,
                            source_allocation,
                            restored,
                        )
                        _consume_unverified(source_allocation, restored)
                    remaining -= restored
                    if not remaining:
                        break
                buckets["unverified"] += remaining
                if remaining:
                    unverified_sources["other"] += remaining
            else:
                # CDKs, imported opening funds, supply income and manual credits
                # are not evidence of an external payment by this account.
                buckets["unverified"] += amount
                unverified_sources[_unverified_source(row.ledger_type, row.reference_type)] += amount
        current = int(row.balance_after)
    continuous = continuous and current == int(balance)
    if not continuous:
        buckets = {"principal": 0, "earnings": 0, "unverified": int(balance)}
        unverified_sources = _empty_unverified_sources()
        unverified_sources["other"] = int(balance)
    blocked = bool(review_required or not continuous)
    unverified_breakdown = [
        {
            "key": key,
            **meta,
            "amount_minor": int(unverified_sources[key]),
            "included": False,
        }
        for key, meta in UNVERIFIED_SOURCE_META.items()
        if unverified_sources[key]
    ]
    return {
        "balance_minor": int(balance),
        "principal_minor": buckets["principal"],
        "earnings_minor": buckets["earnings"],
        "unverified_minor": buckets["unverified"],
        "unverified_breakdown": unverified_breakdown,
        "debt_minor": max(0, int(debt)),
        "suggested_minor": None if blocked else max(0, buckets["principal"] - max(0, int(debt))),
        "status": "review_required" if blocked else "partial" if buckets["unverified"] else "ready",
        "reason": ("资金流水不连续或钱包待核对，暂不提供退款建议" if blocked else
                   "仅计可追溯的在线充值剩余本金；返佣与加价收益不可退，来源未确认的入账不计入建议"),
        "method": "principal_first_v1",
        "last_ledger_id": rows[-1].id if rows else None,
    }


async def wallet_refund_advice(db, agent_id):
    wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == agent_id)
                             .execution_options(populate_existing=True))
    rows = list((await db.scalars(select(WalletLedger).where(WalletLedger.agent_id == agent_id)
        .order_by(WalletLedger.id).limit(MAX_LEDGER_ROWS + 1))).all())
    paid = {str(row.id): {"amount": int(row.amount_minor)} for row in (await db.scalars(
        select(EpayRechargeOrder).where(EpayRechargeOrder.agent_id == agent_id,
            EpayRechargeOrder.status == "paid"))).all()}
    result = project_refund_sources(rows[:MAX_LEDGER_ROWS], paid,
        balance=int(wallet.balance or 0) if wallet else 0,
        debt=max(0, int(wallet.frozen_amount or 0) - int(wallet.cdk_reserved_amount or 0)) if wallet else 0,
        review_required=bool(wallet and wallet.funds_review_required) or len(rows) > MAX_LEDGER_ROWS)
    result["checked_at"] = to_app_timezone_iso(get_now())
    result["wallet_version"] = int(wallet.version or 0) if wallet else 0
    return result
