"""Shared reservation status and actions for admin and agent order views."""

from app.utils.order_lifecycle import summarize_order_delivery


def order_fulfillment_projection(order, lifecycles):
    rows = list(lifecycles)
    delivery_status, label = summarize_order_delivery(order.status, rows)
    order_type = getattr(order, "order_type", None) or "instant"
    state = getattr(order, "fulfillment_status", None) or "fulfilled"
    pending = (order.status == "paid" and order_type == "reservation"
               and state in {"queued", "manual_review", "fulfilling"} and not rows)
    items = list(order.items or [])
    product = items[0].product if len(items) == 1 else None
    supported = (product is not None and (product.product_type or "team") == "team"
                 and (product.delivery_mode or "invite") == "invite"
                 and (product.delivery_type or "cdk") == "cdk")
    manual_product = product is not None and product.product_type == "manual"
    supported = supported or manual_product
    if manual_product and state == "fulfilled" and order.status == "paid":
        delivery_status, label = "delivered", "已发货"
    note = ""
    if pending:
        delivery_status = state
        manual = product is not None and (
            product.fulfillment_mode == "manual" or product.fulfillment_trigger == "admin_release")
        label = "发货处理中" if state == "fulfilling" else "待人工发货" if manual else "预约待发货"
        note = ("该订单已支付，等待管理员发货；发货前可取消预约并退款。" if manual else
                "该订单已支付，资源补齐后自动发货；也可人工发货或取消预约并退款。")
    return {
        "product_type": "manual" if manual_product else "team",
        "delivery_type": "manual_text" if manual_product else "cdk",
        "order_type": order_type,
        "fulfillment_status": state,
        "queue_seq": getattr(order, "queue_seq", None),
        "fulfilled_at": getattr(order, "fulfilled_at", None),
        "delivery_status": delivery_status,
        "status_label": label,
        "delivery_status_label": label,
        "can_cancel": pending,
        "can_manual_fulfill": pending and state != "fulfilling" and supported,
        "fulfillment_note": note,
    }
