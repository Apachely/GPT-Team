"""Unified transaction views; existing delivery and refund handlers stay in place."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import case, func, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (
    AgentCodeAllocation, AgentOrderItem, CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent,
    RedemptionCode, RedemptionRecord, WarrantyTicket,
)
from app.routes.admin_json_assets import _payload, _status_label
from app.services.audit import enrich_audit_context
from app.utils.time_utils import get_now

router = APIRouter(tags=["admin-transactions"])
from app.routes.support_conversations import admin_router as support_conversation_router
from app.services import support_tickets
router.include_router(support_conversation_router)
SUPPORT_STATES = {"pending": "待处理", "reviewing": "处理中", "waiting_user": "待补充", "replaced": "已替换", "rejected": "已驳回", "closed": "已关闭"}


def delivery_query():
    invitations = (
        select(
            literal("invite").label("mode"), RedemptionRecord.id.label("id"),
            RedemptionRecord.email.label("email"), RedemptionRecord.code.label("code"),
            AgentOrderItem.order_id.label("order_id"),
            case((RedemptionRecord.status == "active", "delivered"), else_=RedemptionRecord.status).label("status"),
            RedemptionRecord.redeemed_at.label("created_at"),
        )
        .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
        .outerjoin(AgentCodeAllocation, AgentCodeAllocation.redemption_code_id == RedemptionCode.id)
        .outerjoin(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
    )
    credentials = (
        select(
            literal("json").label("mode"), CredentialDeliveryRecord.id.label("id"),
            CredentialAsset.email_normalized.label("email"), RedemptionCode.code.label("code"),
            CredentialDeliveryRecord.order_id.label("order_id"), CredentialDeliveryRecord.status.label("status"),
            CredentialDeliveryRecord.created_at.label("created_at"),
        )
        .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
        .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
    )
    return union_all(invitations, credentials).subquery()


@router.get("/deliveries", response_class=HTMLResponse)
async def deliveries_page(request: Request, q: str = Query("", max_length=255), mode: str = "", page: int = Query(1, ge=1), db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    from app.main import templates
    from app.routes.admin import build_admin_base_context

    source = delivery_query()
    stmt = select(source)
    if q.strip():
        stmt = stmt.where(or_(source.c.email.contains(q.strip(), autoescape=True), source.c.code.contains(q.strip(), autoescape=True)))
    if mode in {"invite", "json"}:
        stmt = stmt.where(source.c.mode == mode)
    total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    pages = max(1, (total + 24) // 25)
    page = min(page, pages)
    rows = [dict(row) for row in (await db.execute(stmt.order_by(source.c.created_at.desc(), source.c.mode, source.c.id.desc()).offset((page - 1) * 25).limit(25))).mappings()]
    ids = [row["id"] for row in rows if row["mode"] == "json"]
    counts = dict((await db.execute(select(CredentialDownloadEvent.delivery_id, func.count()).where(
        CredentialDownloadEvent.delivery_id.in_(ids), CredentialDownloadEvent.outcome == "sent").group_by(CredentialDownloadEvent.delivery_id))).all()) if ids else {}
    latest_ids = select(func.max(CredentialDownloadEvent.id)).where(CredentialDownloadEvent.delivery_id.in_(ids),
        CredentialDownloadEvent.outcome == "sent").group_by(CredentialDownloadEvent.delivery_id)
    latest = {item.delivery_id:item for item in (await db.scalars(select(CredentialDownloadEvent).where(CredentialDownloadEvent.id.in_(latest_ids)))).all()} if ids else {}
    records = {item.id:item for item in (await db.scalars(select(CredentialDeliveryRecord).where(CredentialDeliveryRecord.id.in_(ids)))).all()} if ids else {}
    recorded=set((await db.scalars(select(CredentialDownloadEvent.delivery_id).where(CredentialDownloadEvent.delivery_id.in_(ids)).distinct())).all()) if ids else set()
    for row in rows:
        row["status_label"] = _status_label(row["status"])
        if row["mode"] == "json":
            last = latest.get(row["id"])
            legacy=bool(records[row["id"]].delivery_token_consumed_at and row["id"] not in recorded)
            row.update(download_count=None if legacy else counts.get(row["id"],0), last_download_at=last.completed_at if last else None,
                last_download_ip=last.ip_address if last else None, issued_ip=records[row["id"]].issued_ip,download_history_unknown=legacy)
            if row["status"] in {"pending","delivered"}:
                row["status_label"] = "已返回文件" if last else "历史领取记录" if legacy else "已分配，待领取" if row["status"]=="pending" else "返回情况待核对"
    context = await build_admin_base_context(request, db, principal, "records")
    context.update(rows=rows, q=q, mode=mode, total=total, page=page, pages=pages,
                   previous_url="/admin/deliveries?" + urlencode({"q": q, "mode": mode, "page": max(1, page - 1)}),
                   next_url="/admin/deliveries?" + urlencode({"q": q, "mode": mode, "page": min(pages, page + 1)}))
    return templates.TemplateResponse(request, "admin/transactions/deliveries.html", context, headers={"Cache-Control": "no-store"})


@router.get("/deliveries/{delivery_id}/downloads")
async def delivery_downloads(delivery_id: int, page: int = Query(1,ge=1,le=100000),
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    record = await db.get(CredentialDeliveryRecord, delivery_id)
    if record is None:
        raise HTTPException(status_code=404, detail="交付记录不存在")
    total = await db.scalar(select(func.count()).select_from(CredentialDownloadEvent).where(CredentialDownloadEvent.delivery_id == delivery_id))
    rows = (await db.scalars(select(CredentialDownloadEvent).where(CredentialDownloadEvent.delivery_id == delivery_id)
        .order_by(CredentialDownloadEvent.id.desc()).offset((page-1)*50).limit(50))).all()
    return JSONResponse({"delivery_id":delivery_id,"total":total,"page":page,"issued_ip":record.issued_ip,
        "historical_details_missing":bool(record.delivery_token_consumed_at and total==0),
        "issued_at":record.created_at.isoformat(), "rows":[{"id":row.id,"requested_at":row.requested_at.isoformat(),
            "completed_at":row.completed_at.isoformat() if row.completed_at else None, "ip":row.ip_address,
            "user_agent":row.user_agent,"outcome":row.outcome,"http_status":row.http_status,"source":row.source,"receipt_id":row.receipt_id,
            "bytes_returned":row.bytes_returned,"content_sha256":row.content_sha256,"message":row.message} for row in rows]}, headers={"Cache-Control":"no-store"})


@router.post("/deliveries/{delivery_id}/reissue")
async def reissue_delivery(delivery_id:int,request:Request,db:AsyncSession=Depends(get_db),principal:dict=Depends(require_super_admin_session)):
    import secrets
    from datetime import timedelta
    from app.services.json_delivery import _token_hash
    from app.services.lifecycle_lock import lock_code_lifecycle
    data=await _payload(request)
    reason=str(data.get("reason") or "").strip()
    if not 3<=len(reason)<=255:
        raise HTTPException(422,"请填写补发原因（3 至 255 字）")
    row=await db.get(CredentialDeliveryRecord,delivery_id)
    if row is None:
        raise HTTPException(404,"交付记录不存在")
    code=await db.get(RedemptionCode,row.redemption_code_id)
    async with lock_code_lifecycle(code.code):
        await db.refresh(row);await db.refresh(code)
        asset=await db.get(CredentialAsset,row.asset_id)
        expiry=code.valid_until_at or code.expires_at
        if row.status not in {"pending","delivered"} or not asset or asset.status!="delivered" or code.status in {"destroyed","expired"} or (expiry and expiry<=get_now()):
            raise HTTPException(409,"当前交付权益已失效，请处理售后，不可直接补发原文件")
        token=secrets.token_urlsafe(32)
        row.delivery_token_hash=_token_hash(token);row.delivery_token_expires_at=get_now()+timedelta(hours=24);row.delivery_token_consumed_at=None
        await db.commit()
        enrich_audit_context(target_type="credential_delivery",target_id=delivery_id,message="管理员重新签发 JSON 下载入口",details={"reason":reason})
    return JSONResponse({"success":True,"message":"已补发，旧链接失效，原下载记录保留","lines":[str(request.base_url).rstrip('/')+f'/redeem/delivery/{token}']},headers={"Cache-Control":"no-store"})


@router.get("/support", response_class=HTMLResponse)
async def support_page(request: Request, q: str = Query("", max_length=255), state: str = "", page: int = Query(1, ge=1), db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    from app.main import templates
    from app.routes.admin import build_admin_base_context

    stmt = select(WarrantyTicket, RedemptionCode.code).outerjoin(RedemptionCode, RedemptionCode.id == WarrantyTicket.redemption_code_id)
    if state in SUPPORT_STATES:
        stmt = stmt.where(WarrantyTicket.status == state)
    if q.strip():
        stmt = stmt.where(or_(RedemptionCode.code.contains(q.strip(), autoescape=True), WarrantyTicket.reason.contains(q.strip(), autoescape=True)))
    total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    pages = max(1, (total + 24) // 25)
    page = min(page, pages)
    rows = (await db.execute(stmt.order_by(WarrantyTicket.created_at.desc(), WarrantyTicket.id.desc()).offset((page - 1) * 25).limit(25))).all()
    context = await build_admin_base_context(request, db, principal, "records")
    context.update(tickets=rows, q=q, state=state, support_states=SUPPORT_STATES, total=total, page=page, pages=pages,
                   previous_url="/admin/support?" + urlencode({"q": q, "state": state, "page": max(1, page - 1)}),
                   next_url="/admin/support?" + urlencode({"q": q, "state": state, "page": min(pages, page + 1)}))
    return templates.TemplateResponse(request, "admin/transactions/support.html", context, headers={"Cache-Control": "no-store"})


@router.post("/support/{ticket_id}")
async def update_support(ticket_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    data = await _payload(request)
    state = str(data.get("status") or "")
    resolution = str(data.get("resolution") or "").strip()
    result = await support_tickets.append_reply(db, ticket_id, sender_id=principal["principal_id"],
        body=resolution, status=state, expected_status=data.get("expected_status"),
        revision=data.get("expected_updated_at"))
    enrich_audit_context(target_type="warranty_ticket", target_id=ticket_id, message="处理售后工单", details={"status": state})
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
