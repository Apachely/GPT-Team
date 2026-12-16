"""Owner-scoped, append-only support conversations with optimistic concurrency."""
from datetime import timedelta
from functools import wraps

from fastapi import HTTPException
from sqlalchemy import func, or_, select, text, update

from app.models import Account, AgentOrderItem, CardProduct, RedemptionCode, WarrantyTicket, WarrantyTicketMessage
from app.services import support_images
from app.utils.time_utils import get_now, to_app_timezone_iso

STATES = {"pending": "待处理", "reviewing": "处理中", "waiting_user": "待您回复",
          "replaced": "已替换", "rejected": "已驳回", "closed": "已关闭"}
OPEN = ("pending", "reviewing", "waiting_user")


def migrate_legacy_messages(cursor):
    # Old concatenated text has no reliable per-reply timestamps. Preserve it
    # verbatim as a labelled snapshot instead of inventing conversation events.
    rows = cursor.execute("""SELECT id,requester_type,requester_id,reason,resolution,
        handled_by,created_at,handled_at,updated_at,status FROM warranty_tickets t
        WHERE NOT EXISTS(SELECT 1 FROM warranty_ticket_messages m WHERE m.ticket_id=t.id)""").fetchall()
    for row in rows:
        tid, role, sender, reason, resolution, handler, created, handled, updated, status = row
        values = [(tid, "agent" if role == "agent" else "user", str(sender or ""), reason, "legacy", None, created)]
        if resolution:
            values.append((tid, "admin", str(handler or ""), resolution, "legacy", status, handled or updated))
        cursor.executemany("""INSERT INTO warranty_ticket_messages
            (ticket_id,sender_type,sender_id,body,kind,status_after,created_at) VALUES(?,?,?,?,?,?,?)""", values)
    # Earlier candidates created snapshots before the legacy write routes were
    # retired. Preserve any later legacy edits as snapshots, never as fake chats.
    rows = cursor.execute("""SELECT id,requester_type,requester_id,reason,resolution,handled_by,
        updated_at,status FROM warranty_tickets t WHERE EXISTS(
        SELECT 1 FROM warranty_ticket_messages m WHERE m.ticket_id=t.id)
        AND NOT EXISTS(SELECT 1 FROM warranty_ticket_messages m
        WHERE m.ticket_id=t.id AND m.kind!='legacy')""").fetchall()
    for tid, role, sender, reason, resolution, handler, updated, status in rows:
        for sender_type, sender_id, body in (
            ("agent" if role == "agent" else "user", str(sender or ""), reason),
            ("admin", str(handler or ""), resolution),
        ):
            if body and not cursor.execute("""SELECT 1 FROM warranty_ticket_messages
                WHERE ticket_id=? AND sender_type=? AND body=? LIMIT 1""", (tid, sender_type, body)).fetchone():
                cursor.execute("""INSERT INTO warranty_ticket_messages
                    (ticket_id,sender_type,sender_id,body,kind,status_after,created_at)
                    VALUES(?,?,?,?,'legacy',?,?)""", (tid, sender_type, sender_id, body, status, updated))


def scope(agent_id=None):
    return [] if agent_id is None else [WarrantyTicket.requester_type == "agent", WarrantyTicket.requester_id == str(agent_id)]


async def owned_ticket(db, ticket_id, agent_id=None, *, lock=False):
    query = select(WarrantyTicket).where(WarrantyTicket.id == ticket_id, *scope(agent_id))
    ticket = await db.scalar(query.with_for_update() if lock else query)
    if ticket is None:
        raise HTTPException(404, "工单不存在")
    return ticket


def ticket_data(ticket):
    return {"id": ticket.id, "order_id": ticket.order_id, "reason": ticket.reason,
            "status": ticket.status, "status_label": STATES.get(ticket.status, ticket.status), "can_reply": ticket.status in OPEN,
            "revision": ticket.updated_at.isoformat(), "created_at": to_app_timezone_iso(ticket.created_at),
            "updated_at": to_app_timezone_iso(ticket.updated_at)}


def message_data(message):
    return {"id": message.id, "sender_type": message.sender_type, "body": message.body,
            "kind": message.kind, "status_after": message.status_after,
            "created_at": to_app_timezone_iso(message.created_at)}


async def inbox(db, agent_id=None, *, state="", q="", page=1):
    conditions = scope(agent_id)
    counts = dict((await db.execute(select(WarrantyTicket.status, func.count()).where(*conditions)
                                   .group_by(WarrantyTicket.status))).all())
    if state == "open":
        conditions.append(WarrantyTicket.status.in_(OPEN))
    elif state in STATES:
        conditions.append(WarrantyTicket.status == state)
    elif state:
        raise HTTPException(422, "工单状态无效")
    if q.strip():
        text = q.strip()
        filters = [WarrantyTicket.reason.contains(text, autoescape=True),
                   select(WarrantyTicketMessage.id).where(WarrantyTicketMessage.ticket_id == WarrantyTicket.id,
                       WarrantyTicketMessage.body.contains(text, autoescape=True)).exists(),
                   select(RedemptionCode.id).where(RedemptionCode.id == WarrantyTicket.redemption_code_id,
                       RedemptionCode.code.contains(text, autoescape=True)).exists()]
        if text.isascii() and text.isdigit() and len(text) < 15:
            filters += [WarrantyTicket.id == int(text), WarrantyTicket.order_id == int(text)]
        conditions.append(or_(*filters))
    total = int(await db.scalar(select(func.count()).select_from(WarrantyTicket).where(*conditions)) or 0)
    page = min(page, max(1, (total + 19) // 20))
    tickets = (await db.scalars(select(WarrantyTicket).where(*conditions)
                              .order_by(WarrantyTicket.updated_at.desc(), WarrantyTicket.id.desc())
                              .offset((page - 1) * 20).limit(20))).all()
    ids = [t.id for t in tickets]
    latest = select(func.max(WarrantyTicketMessage.id)).where(WarrantyTicketMessage.ticket_id.in_(ids)).group_by(WarrantyTicketMessage.ticket_id)
    messages = {m.ticket_id: m for m in (await db.scalars(select(WarrantyTicketMessage).where(WarrantyTicketMessage.id.in_(latest)))).all()}
    items = []
    for ticket in tickets:
        item = ticket_data(ticket)
        last = messages.get(ticket.id)
        item.update(preview=(last.body or "[图片]" if last else ticket.resolution or ticket.reason)[:160],
                    last_sender=last.sender_type if last else None)
        items.append(item)
    return {"success": True, "items": items, "total": total, "page": page, "counts": counts}


async def conversation(db, ticket_id, agent_id=None, before_id=None):
    ticket = await owned_ticket(db, ticket_id, agent_id)
    stmt = select(WarrantyTicketMessage).where(WarrantyTicketMessage.ticket_id == ticket_id)
    if before_id is not None:
        stmt = stmt.where(WarrantyTicketMessage.id < before_id)
    rows = list((await db.scalars(stmt.order_by(WarrantyTicketMessage.id.desc()).limit(51))).all())
    has_more = len(rows) > 50
    messages = [message_data(m) for m in reversed(rows[:50])]
    images = await support_images.image_metadata(db, [m.id for m in rows[:50]])
    for message in messages:
        message["images"] = images.get(message["id"], [])
    if not rows and before_id is None:
        messages = [{"id": 0, "sender_type": "agent" if ticket.requester_type == "agent" else "user",
                     "body": ticket.reason, "kind": "legacy", "status_after": None,
                     "created_at": to_app_timezone_iso(ticket.created_at)}]
        if ticket.resolution:
            messages.append({"id": -1, "sender_type": "admin", "body": ticket.resolution, "kind": "legacy",
                             "status_after": ticket.status, "created_at": to_app_timezone_iso(ticket.handled_at or ticket.updated_at)})
    result = ticket_data(ticket)
    result["code"] = await db.scalar(select(RedemptionCode.code).where(RedemptionCode.id == ticket.redemption_code_id)) if ticket.redemption_code_id else None
    if agent_id is None:
        requester = await db.get(Account, int(ticket.requester_id)) if ticket.requester_type == "agent" and (ticket.requester_id or "").isdigit() else None
        result["requester"] = (requester.display_name or requester.username) if requester else "用户"
    initial = await db.scalar(select(WarrantyTicketMessage).where(
        WarrantyTicketMessage.ticket_id == ticket_id,
        WarrantyTicketMessage.sender_type != "admin").order_by(WarrantyTicketMessage.id).limit(1))
    initial_images = await support_images.image_metadata(db, [initial.id]) if initial else {}
    result["intake"] = {
        "message_id": initial.id if initial else 0,
        "body": initial.body if initial else ticket.reason,
        "images": initial_images.get(initial.id, []) if initial else [],
        "created_at": to_app_timezone_iso(initial.created_at if initial else ticket.created_at),
        "order_no": f"AG-{ticket.order_id:08d}" if ticket.order_id else None,
        "products": " / ".join((await db.scalars(select(CardProduct.name).join(AgentOrderItem)
            .where(AgentOrderItem.order_id == ticket.order_id))).all()) if ticket.order_id else "",
    }
    return {"success": True, "ticket": result, "messages": messages, "has_more": has_more}


async def ensure_history(db, ticket):
    if await db.scalar(select(WarrantyTicketMessage.id).where(WarrantyTicketMessage.ticket_id == ticket.id).limit(1)):
        return
    db.add(WarrantyTicketMessage(ticket_id=ticket.id, sender_type="agent" if ticket.requester_type == "agent" else "user",
                                sender_id=ticket.requester_id or "", body=ticket.reason, kind="legacy", created_at=ticket.created_at))
    if ticket.resolution:
        db.add(WarrantyTicketMessage(ticket_id=ticket.id, sender_type="admin", sender_id=str(ticket.handled_by or ""),
                                    body=ticket.resolution, kind="legacy", status_after=ticket.status,
                                    created_at=ticket.handled_at or ticket.updated_at))
    await db.flush()


def rollback_on_error(command):
    @wraps(command)
    async def wrapped(db, *args, **kwargs):
        try:
            return await command(db, *args, **kwargs)
        except Exception:
            await db.rollback()
            raise
    return wrapped


@rollback_on_error
async def append_reply(db, ticket_id, *, sender_id, body, agent_id=None, status=None,
                       expected_status=None, revision=None, client_key=None, close=False, images=None):
    body = body.strip()
    images = images or []
    if len(body) > 4000 or (not body and not images):
        raise HTTPException(422, "请填写回复内容或选择图片（最多 4000 字）")
    if client_key is not None and (not isinstance(client_key, str) or not 8 <= len(client_key) <= 80):
        raise HTTPException(422, "消息编号无效，请刷新重试")
    # This command owns its transaction; authentication may have opened a read
    # transaction. Serialize SQLite writers before the idempotency lookup.
    await db.rollback()
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))
    ticket = await owned_ticket(db, ticket_id, agent_id, lock=True)
    sender_type = "agent" if agent_id is not None else "admin"
    target_status = "closed" if close else ("pending" if agent_id is not None else status)
    if agent_id is None and target_status not in {"reviewing", "waiting_user", "rejected", "closed"}:
        raise HTTPException(422, "请选择处理状态")
    if client_key:
        previous = await db.scalar(select(WarrantyTicketMessage).where(WarrantyTicketMessage.ticket_id == ticket_id,
            WarrantyTicketMessage.sender_type == sender_type, WarrantyTicketMessage.sender_id == str(sender_id),
            WarrantyTicketMessage.client_key == client_key))
        if previous:
            if (previous.body != body or previous.status_after != target_status or
                    await support_images.image_hashes(db, previous.id) != [image["sha256"] for image in images]):
                raise HTTPException(409, "该消息编号已用于其他内容，请刷新后重试")
            message_id = previous.id
            await db.rollback()
            return {"success": True, "message": "消息已发送", "message_id": message_id, "idempotent": True}
    if ticket.status not in OPEN:
        raise HTTPException(409, "工单已结束，不能继续回复；如仍有问题，请新建工单")
    if (expected_status and expected_status != ticket.status) or (revision and revision != ticket.updated_at.isoformat()):
        raise HTTPException(409, "工单有新回复或状态变化，请刷新后再发送，草稿已保留")
    updated_at = max(get_now(), ticket.updated_at + timedelta(microseconds=1))
    values = {"status": target_status, "updated_at": updated_at}
    if agent_id is None:
        values.update(resolution=body, handled_by=sender_id, handled_at=updated_at)
    result = await db.execute(update(WarrantyTicket).where(WarrantyTicket.id == ticket_id,
        WarrantyTicket.status == ticket.status, WarrantyTicket.updated_at == ticket.updated_at).values(**values)
        .execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, "工单有新消息，请刷新后再发送")
    await ensure_history(db, ticket)
    message = WarrantyTicketMessage(ticket_id=ticket_id, sender_type=sender_type, sender_id=str(sender_id), body=body,
        status_after=target_status, client_key=client_key, kind="status" if close else "message", created_at=updated_at)
    db.add(message)
    await support_images.attach_images(db, message, images)
    await db.commit()
    return {"success": True, "message": "工单已关闭" if close else "回复已发送", "message_id": message.id, "reload": True}
