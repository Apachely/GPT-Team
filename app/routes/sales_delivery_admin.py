"""Administrator sales and non-Team inventory endpoints."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.models import AgentOrderItem, CardProduct, ManualInventoryItem
from app.services.audit import enrich_audit_context
from app.services.encryption import encryption_service
from app.services.sales_statistics import sales_report, sales_page
from app.utils.list_query import date_filters, ordered

router = APIRouter()


def response(data, status=200):
    return JSONResponse(jsonable_encoder(data), status_code=status, headers={"Cache-Control": "no-store"})


@router.get("/sales-stats")
async def sales_stats(period: str = "today", start_date: str | None = None, end_date: str | None = None,
                      start: str | None = None, end: str | None = None, user: str | None = None,
                      agent_id: int | None = None, product_id: int | None = None, status: str | None = None,
                      fulfillment: str | None = None, details: str = "orders", page: int = Query(1, ge=1),
                      page_size: int = Query(25, ge=1, le=100), sort: str = "time", order: str = "desc",
                      db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    report = await sales_report(db, period=period, start=start_date or start, end=end_date or end,
        agent_id=agent_id, user=user, product_id=product_id, status=status, fulfillment=fulfillment)
    if details not in {"orders", "cdks"}:
        raise HTTPException(422, "明细类型无效")
    detail = sales_page({**report, "items": report["cdks"]} if details == "cdks" else report,
                       page=page, page_size=page_size, sort=sort, order=order)
    report.pop("cdks")
    report.update(detail)
    return response(report)


@router.get("/manual-inventory")
async def inventory_list(product_id: int | None = None, status: str | None = None, q: str | None = None,
                         start_date: str | None = None, end_date: str | None = None,
                         page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                         sort: str = "id", order: str = "desc", db: AsyncSession = Depends(get_db),
                         principal: dict = Depends(require_super_admin_session)):
    filters = date_filters(ManualInventoryItem.created_at, start_date, end_date)
    if product_id is not None:
        filters.append(ManualInventoryItem.product_id == product_id)
    if status:
        if status not in {"in_stock", "reserved", "delivered", "voided"}:
            raise HTTPException(422, "库存状态无效")
        filters.append(ManualInventoryItem.status == status)
    if q and q.strip():
        like = f"%{q.strip()}%"
        filters.append(or_(CardProduct.name.ilike(like), CardProduct.sku.ilike(like), ManualInventoryItem.note.ilike(like)))
    query = (select(ManualInventoryItem, CardProduct.name, AgentOrderItem.order_id)
             .select_from(ManualInventoryItem)
             .join(CardProduct, ManualInventoryItem.product_id == CardProduct.id)
             .outerjoin(AgentOrderItem, AgentOrderItem.id == ManualInventoryItem.order_item_id)
             .where(*filters))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    query = ordered(query, {k: getattr(ManualInventoryItem, k) for k in ("id", "created_at", "delivered_at", "product_id")}, sort, order, default="id")
    rows = (await db.execute(query.offset((page - 1) * page_size).limit(page_size))).all()
    return response({"items": [{"id": r.id, "product_id": r.product_id, "product_name": name,
        "order_id": oid, "status": r.status, "note": r.note, "created_at": r.created_at,
        "delivered_at": r.delivered_at} for r, name, oid in rows], "total": total, "page": page, "page_size": page_size})


@router.post("/manual-inventory")
async def inventory_add(request: Request, db: AsyncSession = Depends(get_db),
                        principal: dict = Depends(require_super_admin_session)):
    from app.routes.agent_admin import _payload, _integer, _text
    data = await _payload(request)
    product = await db.get(CardProduct, _integer(data, "product_id", required=True, minimum=1))
    if product is None or product.product_type != "manual":
        raise HTTPException(422, "请选择非 Team 商品")
    content = data.get("items", data.get("content"))
    if isinstance(content, str):
        content = [x.strip() for x in content.splitlines() if x.strip()]
    if (not isinstance(content, list) or not 1 <= len(content) <= 1000
            or any(not isinstance(x, str) or not x.strip() or len(x) > 20000 for x in content)):
        raise HTTPException(422, "请录入 1 至 1000 份库存，每份不超过 20000 字")
    note = _text(data, "note", max_length=512)
    db.add_all([ManualInventoryItem(product_id=product.id, payload_encrypted=encryption_service.encrypt_token(x.strip()),
        payload_kind="text", status="in_stock", note=note, created_by_admin_id=principal.get("id") or principal.get("account_id")) for x in content])
    await db.commit()
    enrich_audit_context(target_type="manual_inventory", target_id=product.id, message="录入商品库存", details={"count": len(content)})
    return response({"success": True, "message": f"已入库 {len(content)} 份", "count": len(content), "reload": True}, 201)


@router.get("/manual-inventory/{item_id}")
async def inventory_detail(item_id: int, db: AsyncSession = Depends(get_db),
                           principal: dict = Depends(require_super_admin_session)):
    row = await db.get(ManualInventoryItem, item_id)
    if row is None:
        raise HTTPException(404, "库存不存在")
    oid = await db.scalar(select(AgentOrderItem.order_id).where(AgentOrderItem.id == row.order_item_id)) if row.order_item_id else None
    enrich_audit_context(target_type="manual_inventory", target_id=item_id, message="查看库存内容")
    return response({"id": row.id, "product_id": row.product_id, "order_id": oid, "status": row.status,
                     "content": encryption_service.decrypt_token(row.payload_encrypted), "note": row.note})


@router.post("/manual-inventory/{item_id}/void")
async def inventory_void(item_id: int, db: AsyncSession = Depends(get_db),
                         principal: dict = Depends(require_super_admin_session)):
    result = await db.execute(update(ManualInventoryItem).where(
        ManualInventoryItem.id == item_id, ManualInventoryItem.status == "in_stock",
        ManualInventoryItem.order_item_id.is_(None)).values(status="voided"))
    if result.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, "该库存不存在或已被占用")
    await db.commit()
    enrich_audit_context(target_type="manual_inventory", target_id=item_id, message="作废在库库存")
    return response({"success": True, "message": "已作废", "reload": True})

