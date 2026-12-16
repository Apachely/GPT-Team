"""Encrypted non-Team stock and order delivery; caller owns the transaction."""
from sqlalchemy import select, update

from app.models import AgentOrderItem, ManualInventoryItem
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now, to_app_timezone_iso


async def deliver_inventory(db, order, item, *, content=None, admin_id=None):
    from app.services.agent_commerce import CommerceError
    quantity = int(item.quantity)
    now = get_now()
    if content is not None:
        if await db.scalar(select(ManualInventoryItem.id).where(
                ManualInventoryItem.order_item_id == item.id).limit(1)):
            raise CommerceError("INVENTORY_CONFLICT", "订单已有库存分配，请使用库存发货")
        if (not isinstance(content, list) or len(content) != quantity
                or any(not isinstance(x, str) or not x.strip() or len(x) > 20000 for x in content)):
            raise CommerceError("INVALID_DELIVERY", f"请填写 {quantity} 份交付内容")
        # New content is attached directly to this order, never exposed as saleable stock.
        rows = [ManualInventoryItem(product_id=item.product_id, order_item_id=item.id,
                    payload_encrypted=encryption_service.encrypt_token(x.strip()), status="delivered",
                    payload_kind="text", created_by_admin_id=admin_id, reserved_at=now, delivered_at=now)
                for x in content]
        db.add_all(rows)
    else:
        # Honor previously reserved rows from earlier releases before taking FIFO stock.
        rows = list((await db.scalars(select(ManualInventoryItem).where(
            ManualInventoryItem.order_item_id == item.id, ManualInventoryItem.status == "reserved"
        ).order_by(ManualInventoryItem.id).with_for_update())).all())
        if len(rows) > quantity:
            raise CommerceError("INVENTORY_CONFLICT", "该订单预留库存数量异常，请核对")
        free = list((await db.scalars(select(ManualInventoryItem).where(
            ManualInventoryItem.product_id == item.product_id, ManualInventoryItem.status == "in_stock",
            ManualInventoryItem.order_item_id.is_(None)
        ).order_by(ManualInventoryItem.id).limit(quantity - len(rows)).with_for_update())).all()) if len(rows) < quantity else []
        if len(rows) + len(free) != quantity:
            raise CommerceError("INVENTORY_UNAVAILABLE", f"库存不足，需要 {quantity} 份，预约继续等待补货")
        for row in rows + free:
            result = await db.execute(update(ManualInventoryItem).where(
                ManualInventoryItem.id == row.id, ManualInventoryItem.status == row.status
            ).values(status="delivered", order_item_id=item.id, reserved_at=row.reserved_at or now, delivered_at=now))
            if result.rowcount != 1:
                raise CommerceError("INVENTORY_CONFLICT", "库存已被占用，请刷新后重试")
    await db.flush()


async def manual_delivery_projection(db, order, *, include_content=False):
    ids = [item.id for item in order.items]
    rows = (await db.scalars(select(ManualInventoryItem).where(
        ManualInventoryItem.order_item_id.in_(ids)
    ).order_by(ManualInventoryItem.id))).all() if ids else []
    result = []
    for row in rows:
        data = {"id": row.id, "product_id": row.product_id, "status": row.status,
                "delivered_at": to_app_timezone_iso(row.delivered_at)}
        if include_content and row.status == "delivered" and order.status == "paid":
            data["content"] = encryption_service.decrypt_token(row.payload_encrypted)
        result.append(data)
    return result


async def release_manual_inventory(db, order, *, refund=False):
    ids = [item.id for item in order.items]
    if not ids:
        return
    await db.execute(update(ManualInventoryItem).where(
        ManualInventoryItem.order_item_id.in_(ids), ManualInventoryItem.status == "reserved"
    ).values(status="in_stock", order_item_id=None, reserved_at=None))
    if refund:
        # Delivered credentials must never return to the saleable pool after a refund.
        await db.execute(update(ManualInventoryItem).where(
            ManualInventoryItem.order_item_id.in_(ids), ManualInventoryItem.status == "delivered"
        ).values(status="voided"))
