"""Conversation endpoints share the existing member and administrator sessions."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.dependencies.auth import require_agent, require_super_admin_session
from app.services import support_images, support_tickets
from app.services.audit import enrich_audit_context
from app.models import AgentOrder, AgentOrderItem, CardProduct, WarrantyTicketAttachment, WarrantyTicketMessage
from app.utils.time_utils import to_app_timezone_iso

agent_router = APIRouter(prefix="/support")
admin_router = APIRouter(prefix="/support")
NO_STORE = {"Cache-Control": "no-store, private"}


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(default="", max_length=4000)
    images: list[support_images.ImageInput] = Field(default_factory=list, max_length=3)
    revision: str = Field(min_length=1, max_length=64)
    client_key: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    status: str | None = None
    close: bool = False


async def private_image(db, ticket_id, image_id, agent_id=None):
    await support_tickets.owned_ticket(db, ticket_id, agent_id)
    image = await db.scalar(select(WarrantyTicketAttachment).join(WarrantyTicketMessage).where(
        WarrantyTicketAttachment.id == image_id, WarrantyTicketMessage.ticket_id == ticket_id))
    if image is None:
        raise HTTPException(404, "图片不存在")
    return Response(image.content, media_type=image.content_type, headers={
        **NO_STORE, "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-origin",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": f'inline; filename="support-{image.id}.{"png" if image.content_type == "image/png" else "jpg"}"',
    })


@agent_router.get("/{ticket_id}/images/{image_id}")
async def agent_image(ticket_id: int, image_id: int, principal=Depends(require_agent), db=Depends(get_db)):
    return await private_image(db, ticket_id, image_id, int(principal["principal_id"]))


@admin_router.get("/{ticket_id}/images/{image_id}")
async def admin_image(ticket_id: int, image_id: int, principal=Depends(require_super_admin_session), db=Depends(get_db)):
    return await private_image(db, ticket_id, image_id)


@agent_router.get("/order-options")
async def own_order_options(q: str = Query("", max_length=200),
                            before_id: int | None = Query(None, gt=0),
                            principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    clauses = [AgentOrder.agent_id == int(principal["principal_id"])]
    if before_id is not None:
        clauses.append(AgentOrder.id < before_id)
    if q.strip():
        needle = q.strip()
        products = select(AgentOrderItem.order_id).join(CardProduct).where(
            CardProduct.name.icontains(needle, autoescape=True))
        clauses.append(or_(func.printf("AG-%08d", AgentOrder.id).icontains(needle, autoescape=True),
                           AgentOrder.id.in_(products)))
    rows = list((await db.scalars(select(AgentOrder).where(*clauses).options(
        selectinload(AgentOrder.items).selectinload(AgentOrderItem.product)
    ).order_by(AgentOrder.id.desc()).limit(21))).all())
    return JSONResponse({
        "items": [{"id": row.id, "order_no": f"AG-{row.id:08d}", "status": row.status,
                   "product_names": " / ".join(item.product.name for item in row.items if item.product),
                   "quantity": sum(item.quantity for item in row.items), "total_amount": row.total_amount,
                   "created_at": to_app_timezone_iso(row.created_at)} for row in rows[:20]],
        "next_before_id": rows[19].id if len(rows) > 20 else None,
    }, headers=NO_STORE)


@agent_router.get("/inbox")
async def agent_inbox(state: str = "", q: str = Query("", max_length=255),
                      page: int = Query(1, ge=1, le=100000),
                      principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    return JSONResponse(await support_tickets.inbox(db, int(principal["principal_id"]), state=state, q=q, page=page),
                        headers=NO_STORE)


@admin_router.get("/inbox")
async def admin_inbox(state: str = "", q: str = Query("", max_length=255),
                      page: int = Query(1, ge=1, le=100000),
                      principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    return JSONResponse(await support_tickets.inbox(db, state=state, q=q, page=page), headers=NO_STORE)


@agent_router.get("/{ticket_id}/conversation")
async def agent_conversation(ticket_id: int, before_id: int | None = Query(None, gt=0),
                              principal=Depends(require_agent), db: AsyncSession = Depends(get_db)):
    return JSONResponse(await support_tickets.conversation(db, ticket_id, int(principal["principal_id"]), before_id),
                        headers=NO_STORE)


@admin_router.get("/{ticket_id}/conversation")
async def admin_conversation(ticket_id: int, before_id: int | None = Query(None, gt=0),
                              principal=Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    return JSONResponse(await support_tickets.conversation(db, ticket_id, before_id=before_id), headers=NO_STORE)


@agent_router.post("/{ticket_id}/messages")
async def agent_message(ticket_id: int, request: Request, principal=Depends(require_agent),
                        db: AsyncSession = Depends(get_db)):
    await support_tickets.owned_ticket(db, ticket_id, int(principal["principal_id"]))
    payload = await support_images.read_payload(request, Reply)
    images = await support_images.prepare_images(payload.images)
    result = await support_tickets.append_reply(
        db, ticket_id, agent_id=int(principal["principal_id"]), sender_id=principal["principal_id"],
        body=payload.body, revision=payload.revision, client_key=payload.client_key, close=payload.close, images=images)
    enrich_audit_context(target_type="warranty_ticket", target_id=ticket_id, message="会员回复售后工单")
    return JSONResponse(result, headers=NO_STORE)


@admin_router.post("/{ticket_id}/messages")
async def admin_message(ticket_id: int, request: Request, principal=Depends(require_super_admin_session),
                        db: AsyncSession = Depends(get_db)):
    await support_tickets.owned_ticket(db, ticket_id)
    payload = await support_images.read_payload(request, Reply)
    images = await support_images.prepare_images(payload.images)
    result = await support_tickets.append_reply(
        db, ticket_id, sender_id=principal["principal_id"], body=payload.body,
        revision=payload.revision, client_key=payload.client_key,
        status=payload.status, close=payload.close, images=images)
    enrich_audit_context(target_type="warranty_ticket", target_id=ticket_id, message="管理员回复售后工单")
    return JSONResponse(result, headers=NO_STORE)
