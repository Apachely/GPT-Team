"""Refund presentation is derived from financial evidence, not card disablement."""
from sqlalchemy import String, and_, cast, or_, select

from app.models import AgentCodeAllocation, AgentOrder, AgentOrderItem, WalletLedger


def refunded_allocations_query():
    single_key = ("order:" + cast(AgentOrder.id, String) + ":allocation:"
                  + cast(AgentCodeAllocation.id, String) + ":refund")
    order_key = "order:" + cast(AgentOrder.id, String) + ":refund"
    evidence = select(WalletLedger.id).where(
        WalletLedger.agent_id == AgentOrder.agent_id,
        WalletLedger.ledger_type == "refund",
        WalletLedger.reference_type == "agent_order",
        WalletLedger.reference_id == AgentOrder.id,
        or_(
            and_(WalletLedger.idempotency_key == single_key,
                 WalletLedger.amount == AgentOrderItem.unit_price),
            and_(WalletLedger.idempotency_key == order_key,
                 AgentOrder.status == "refunded",
                 AgentOrder.refunded_amount == AgentOrder.total_amount),
        ),
    ).correlate(AgentOrder, AgentOrderItem, AgentCodeAllocation).exists()
    return select(AgentCodeAllocation.id, AgentCodeAllocation.redemption_code_id).join(
        AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id
    ).join(AgentOrder, AgentOrder.id == AgentOrderItem.order_id).where(
        AgentCodeAllocation.status == "voided", evidence)


async def refunded_order_allocations(db, order_id):
    return set((await db.scalars(
        refunded_allocations_query().with_only_columns(AgentCodeAllocation.id)
        .where(AgentOrder.id == order_id)
    )).all())


def mark_refunded(lifecycle):
    return {**lifecycle, "delivery_status": "refunded", "delivery_label": "已退款",
            "timer_status": "stopped", "timer_label": "已停止"}
