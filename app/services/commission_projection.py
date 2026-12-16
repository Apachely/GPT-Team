"""Read-only projections for order-level commission summaries.

Commission amounts are stored in the immutable commission ledger.  Keeping
the aggregation here gives both order consoles the same accounting basis and
lets list endpoints load all visible orders with one grouped query.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentCommissionLedger


def empty_commission_projection() -> dict[str, int]:
    return {
        "commission_gross_amount": 0,
        "commission_reversed_amount": 0,
        "commission_net_amount": 0,
        "markup_commission_gross_amount": 0,
        "markup_commission_reversed_amount": 0,
        "markup_commission_net_amount": 0,
        "referral_reward_gross_amount": 0,
        "referral_reward_reversed_amount": 0,
        "referral_reward_net_amount": 0,
    }


async def commission_totals_by_order(
    db: AsyncSession,
    order_ids: Iterable[int],
    *,
    beneficiary_id: int | None = None,
) -> dict[int, dict[str, int]]:
    """Return gross, reversed and net commission totals keyed by order ID.

    ``beneficiary_id`` scopes the result to one agent for the agent portal.
    Negative ledger rows are refund reversals, so their absolute value is
    exposed separately while the net value remains the signed ledger sum.
    """
    ids = [int(order_id) for order_id in order_ids]
    if not ids:
        return {}

    filters = [AgentCommissionLedger.order_id.in_(ids)]
    if beneficiary_id is not None:
        filters.append(AgentCommissionLedger.to_agent_id == int(beneficiary_id))

    gross = func.coalesce(func.sum(case(
        (AgentCommissionLedger.amount > 0, AgentCommissionLedger.amount),
        else_=0,
    )), 0)
    reversed_amount = func.coalesce(func.sum(case(
        (AgentCommissionLedger.amount < 0, -AgentCommissionLedger.amount),
        else_=0,
    )), 0)
    net = func.coalesce(func.sum(AgentCommissionLedger.amount), 0)
    rows = (await db.execute(
        select(AgentCommissionLedger)
        .where(*filters)
        .order_by(AgentCommissionLedger.order_id, AgentCommissionLedger.id)
    )).scalars().all()

    result: dict[int, dict[str, int]] = {}
    positive_rows: dict[int, list[AgentCommissionLedger]] = {}
    for row in rows:
        projection = result.setdefault(int(row.order_id), empty_commission_projection())
        amount = int(row.amount or 0)
        if amount > 0:
            projection["commission_gross_amount"] += amount
            if row.commission_type == "commission":
                projection["markup_commission_gross_amount"] += amount
                positive_rows.setdefault(int(row.order_id), []).append(row)
            elif row.commission_type == "referral_reward":
                projection["referral_reward_gross_amount"] += amount
                positive_rows.setdefault(int(row.order_id), []).append(row)
        elif amount < 0:
            projection["commission_reversed_amount"] += -amount

    def reversal_category(
        row: AgentCommissionLedger,
        candidates: list[AgentCommissionLedger],
    ) -> str | None:
        # Legacy and ordinary refund reversals include the original ledger
        # idempotency key as a prefix. V3 benefit reversals use the same
        # order-item and beneficiary tuple, which is sufficient because one
        # recipient cannot receive both benefit kinds for the same item.
        prefix_matches = [
            original for original in candidates
            if str(row.idempotency_key or "").startswith(
                f"{original.idempotency_key}:"
            )
        ]
        if len(prefix_matches) == 1:
            return prefix_matches[0].commission_type
        tuple_matches = [
            original for original in candidates
            if original.order_item_id == row.order_item_id
            and original.from_agent_id == row.from_agent_id
            and original.to_agent_id == row.to_agent_id
        ]
        categories = {original.commission_type for original in tuple_matches}
        if len(categories) == 1:
            return categories.pop()
        categories = {original.commission_type for original in candidates}
        return categories.pop() if len(categories) == 1 else None

    for row in rows:
        amount = int(row.amount or 0)
        if amount >= 0 or row.commission_type != "commission_reversal":
            continue
        category = reversal_category(row, positive_rows.get(int(row.order_id), []))
        if category == "commission":
            result[int(row.order_id)]["markup_commission_reversed_amount"] += -amount
        elif category == "referral_reward":
            result[int(row.order_id)]["referral_reward_reversed_amount"] += -amount

    for projection in result.values():
        projection["commission_net_amount"] = (
            projection["commission_gross_amount"]
            - projection["commission_reversed_amount"]
        )
        projection["markup_commission_net_amount"] = (
            projection["markup_commission_gross_amount"]
            - projection["markup_commission_reversed_amount"]
        )
        projection["referral_reward_net_amount"] = (
            projection["referral_reward_gross_amount"]
            - projection["referral_reward_reversed_amount"]
        )
    return result


async def commission_entries_for_order(
    db: AsyncSession,
    order_id: int,
    *,
    beneficiary_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return auditable ledger rows for an order detail view."""
    filters = [AgentCommissionLedger.order_id == int(order_id)]
    if beneficiary_id is not None:
        filters.append(AgentCommissionLedger.to_agent_id == int(beneficiary_id))
    rows = (await db.execute(
        select(AgentCommissionLedger)
        .where(*filters)
        .order_by(AgentCommissionLedger.id.asc())
    )).scalars().all()
    return [{
        "id": row.id,
        "order_id": row.order_id,
        "order_item_id": row.order_item_id,
        "from_agent_id": row.from_agent_id,
        "to_agent_id": row.to_agent_id,
        "amount": int(row.amount or 0),
        "commission_type": row.commission_type,
        "idempotency_key": row.idempotency_key,
        "created_at": row.created_at,
    } for row in rows]
