"""Budget validation shared by quotes, deferred settlement and legacy posting."""
from sqlalchemy import func, select, update

from app.models import AgentOrder, WalletLedger


def require_budget(total, payouts, fees=()):
    from app.services.agent_commerce import CommerceError
    values = [total, *payouts, *fees]
    if any(type(value) is not int or value < 0 for value in values):
        raise CommerceError("INVALID_COMMISSION_BUDGET", "返佣结算金额无效，请检查价格配置")
    if sum(values[1:]) > total:
        raise CommerceError("COMMISSION_BUDGET_EXCEEDED", "返佣与分销收益合计超过实付金额，请调整价格或返佣比例")


def require_snapshot_budget(snapshot, item=None):
    from app.services.agent_commerce import CommerceError
    try:
        total = snapshot["total"]
        edges = snapshot["edges"]
        referral = snapshot.get("referral")
        require_budget(total, [edge["amount"] for edge in edges] +
                       ([referral["amount"]] if referral else []), [edge["fee"] for edge in edges])
        if any(edge["gross"] != edge["amount"] + edge["fee"] for edge in edges):
            raise ValueError()
        if item is not None and (total != int(item.line_total) or
                snapshot["quantity"] != int(item.quantity) or
                snapshot["unit_price"] != int(item.unit_price)):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise CommerceError("INVALID_COMMISSION_BUDGET", "订单价格快照与结算金额不一致") from None


async def require_posting_budget(db, order_id, amount):
    from app.services.agent_commerce import CommerceError
    try:
        order_id = int(order_id)
    except (TypeError, ValueError):
        raise CommerceError("INVALID_COMMISSION_BUDGET", "佣金缺少关联订单") from None
    # Serialize all beneficiaries of one order, including different wallets.
    locked = await db.execute(update(AgentOrder).where(AgentOrder.id == order_id)
        .values(total_amount=AgentOrder.total_amount, updated_at=AgentOrder.updated_at))
    if locked.rowcount != 1:
        raise CommerceError("INVALID_COMMISSION_BUDGET", "佣金关联订单不存在")
    total = int(await db.scalar(select(AgentOrder.total_amount).where(AgentOrder.id == order_id)))
    paid = int(await db.scalar(select(func.coalesce(func.sum(WalletLedger.amount), 0)).where(
        WalletLedger.reference_type == "agent_order", WalletLedger.reference_id == str(order_id),
        WalletLedger.ledger_type.in_(("commission", "referral_reward")), WalletLedger.amount > 0)))
    require_budget(total, [paid, amount])
