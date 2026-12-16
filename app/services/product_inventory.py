"""Shared product inventory and workspace-policy helpers."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentCodeAllocation, AgentOrder, AgentOrderItem, CardProduct, ManualInventoryItem


SELLABLE_INVENTORY_MODES = {"auto", "manual"}


def normalize_workspace_policy(value: Any) -> dict[str, Any]:
    """Normalize the public product workspace policy.

    Empty or missing ``team_ids`` means all normal Teams. Keeping the payload
    small and deterministic also makes it safe to snapshot onto a card.
    """
    if value in (None, "", {}):
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("工作区分配规则必须是 JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("工作区分配规则必须是对象")
    raw_ids = value.get("team_ids", [])
    if raw_ids in (None, ""):
        return {}
    if not isinstance(raw_ids, (list, tuple, set)):
        raise ValueError("可用母号空间必须是 Team ID 数组")
    team_ids: set[int] = set()
    for raw_id in raw_ids:
        if isinstance(raw_id, bool):
            raise ValueError("Team ID 必须是正整数")
        try:
            team_id = int(str(raw_id).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Team ID 必须是正整数") from exc
        if team_id <= 0:
            raise ValueError("Team ID 必须是正整数")
        team_ids.add(team_id)
    policy = {key: item for key, item in value.items() if key != "team_ids"}
    if team_ids:
        policy["team_ids"] = sorted(team_ids)
    return policy


def workspace_policy_from_product(product: CardProduct | None) -> dict[str, Any]:
    if product is None:
        return {}
    try:
        return normalize_workspace_policy(getattr(product, "workspace_policy_json", None))
    except ValueError:
        return {"team_ids": []}


def workspace_policy_from_code(code: Any) -> dict[str, Any]:
    try:
        return normalize_workspace_policy(getattr(code, "workspace_policy_json", None))
    except ValueError:
        return {"team_ids": []}


def allowed_team_ids(policy: dict[str, Any] | None) -> list[int] | None:
    return list(policy["team_ids"]) if policy is not None and "team_ids" in policy else None


async def issued_card_count(session: AsyncSession, product_id: int) -> int:
    """Count issued, non-refunded cards for a product."""
    return int((await session.scalar(
        select(func.count(AgentCodeAllocation.id))
        .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
        .where(
            AgentOrderItem.product_id == int(product_id),
            AgentCodeAllocation.status != "voided",
        )
    )) or 0)


async def pending_reservation_count(session: AsyncSession, product_id: int) -> int:
    """Count reservation units not yet turned into issued allocations."""
    allocation_exists = select(AgentCodeAllocation.id).where(
        AgentCodeAllocation.order_item_id == AgentOrderItem.id,
    ).exists()
    value = await session.scalar(
        select(func.coalesce(func.sum(AgentOrderItem.quantity), 0))
        .join(AgentOrder, AgentOrder.id == AgentOrderItem.order_id)
        .where(
            AgentOrderItem.product_id == int(product_id),
            AgentOrder.order_type == "reservation",
            AgentOrder.status == "paid",
            AgentOrder.fulfillment_status.in_(("queued", "fulfilling", "manual_review")),
            ~allocation_exists,
        )
    )
    return int(value or 0)


async def manual_inventory_remaining(
    session: AsyncSession,
    product: CardProduct,
    *,
    include_pending: bool = True,
) -> int | None:
    limit = getattr(product, "sellable_inventory_limit", None)
    if limit is None:
        return None
    used = await issued_card_count(session, int(product.id))
    if product.product_type == "manual":
        used += int(await session.scalar(select(func.count(ManualInventoryItem.id)).where(
            ManualInventoryItem.product_id == product.id,
            ManualInventoryItem.status.in_(("reserved", "delivered")),
        )) or 0)
    if include_pending:
        used += await pending_reservation_count(session, int(product.id))
    return max(0, int(limit) - used)


def product_inventory_mode(product: CardProduct | None) -> str:
    mode = str(getattr(product, "sellable_inventory_mode", "auto") or "auto").lower()
    return mode if mode in SELLABLE_INVENTORY_MODES else "auto"


def serialize_workspace_policy(policy: dict[str, Any] | None) -> str | None:
    normalized = normalize_workspace_policy(policy)
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":")) if normalized else None


async def product_sellable_inventory(session, product, *, overview_cache=None, json_cache=None, physical=False):
    """Share the catalog projection; manual limits do not create physical stock."""
    from app.models import CredentialAsset
    from app.services.json_delivery import available_asset_conditions
    from app.services.seat_inventory import seat_inventory_service
    from app.services.product_expiry import deadline_of
    from app.utils.time_utils import get_now

    if deadline_of(product) and deadline_of(product) <= get_now():
        return 0, "统一到期已结束"
    mode = product_inventory_mode(product)
    if mode == "manual" and not physical:
        remaining = await manual_inventory_remaining(session, product)
        return int(remaining or 0), "手动上限"
    if product.product_type == "manual":
        count = await session.scalar(select(func.count(ManualInventoryItem.id)).where(
            ManualInventoryItem.product_id == product.id,
            ManualInventoryItem.status == "in_stock",
            ManualInventoryItem.order_item_id.is_(None),
        ))
        return int(count or 0), "自动读取"
    if product.delivery_mode == "json":
        cache = json_cache if json_cache is not None else {}
        seat_type = product.seat_type or "standard"
        key = (seat_type, "fixed") if deadline_of(product) else seat_type
        if key not in cache:
            cache[key] = int(await session.scalar(select(func.count(CredentialAsset.id)).where(
                *available_asset_conditions(seat_type, fixed_expiry=bool(deadline_of(product))),
            )) or 0)
        return cache[key], "自动读取"
    ids = allowed_team_ids(workspace_policy_from_product(product))
    key = tuple(ids) if ids is not None else None
    cache = overview_cache if overview_cache is not None else {}
    if key not in cache:
        cache[key] = await seat_inventory_service.overview(session, team_ids=ids)
    bucket = ("premium_warranty" if product.has_warranty else "premium") if product.seat_type == "premium" else (
        "warranty" if product.has_warranty else "normal")
    return int(cache[key].get("summary", {}).get(bucket, {}).get("sellable", 0)), "自动读取"
