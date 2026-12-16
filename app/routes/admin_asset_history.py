"""Authenticated read-only inventory and per-asset history for the admin drawer."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.services import asset_history
from app.services.audit import enrich_audit_context

router = APIRouter(prefix="/json-assets/inventory", tags=["admin-asset-history"])


def response(value):
    return JSONResponse(jsonable_encoder(value), headers={"Cache-Control": "no-store"})


async def _payload(request: Request) -> dict:
    content_type = request.headers.get("content-type", "").lower()
    value = await request.json() if "application/json" in content_type else dict(await request.form())
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="请求参数无效")
    return {key: item for key, item in value.items() if key not in {"csrf_token", "_csrf"}}


def _asset_ids(raw) -> list[int]:
    if not isinstance(raw, list):
        return []
    ids = []
    for value in raw:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            ids.append(number)
    return ids


async def _resolve_asset_ids(db, data: dict, *, maximum: int) -> list[int]:
    if str(data.get("scope") or "").strip().lower() != "all":
        ids = _asset_ids(data.get("asset_ids"))
    else:
        ids = await asset_history.matching_asset_ids(
            db, q=str(data.get("q") or "")[:255],
            inventory_status=str(data.get("inventory_status") or ""),
            health_status=str(data.get("health_status") or ""),
            limit=maximum + 1)
        if len(ids) > maximum:
            raise HTTPException(status_code=422, detail=f"当前筛选结果超过 {maximum} 个，请缩小范围后再操作")
    if not ids:
        raise HTTPException(status_code=422, detail="当前筛选条件下没有成品")
    return ids


@router.get("")
async def inventory(q: str = Query("", max_length=255),
    inventory_status: str = Query("", pattern="^(|in_stock|outbound|delivered)$"),
    health_status: str = Query("", pattern="^(|normal|pending|repairing|abnormal|expired)$"),
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    return response(await asset_history.list_inventory(db, q=q, inventory_status=inventory_status,
        health_status=health_status, page=page, page_size=page_size))


@router.post("/assets/bulk-delete")
async def bulk_delete_assets(request: Request, db: AsyncSession = Depends(get_db),
                             principal: dict = Depends(require_super_admin_session)):
    """把成品移出库存；历史交付、下载和修复记录保留。"""
    from app.services import asset_admin_ops
    data = await _payload(request)
    ids = await _resolve_asset_ids(db, data, maximum=200)
    try:
        result = await asset_admin_ops.delete_assets(db, ids, force=bool(data.get("force")))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="credential_asset", target_id=",".join(str(v) for v in ids[:20]),
        message="批量删除成品", details={"deleted": result["deleted"], "forced": result.get("forced")})
    return JSONResponse({"success": True, "message": f"已从库存移除 {result['deleted']} 个成品（历史记录保留）", "reload": True, **result})


@router.post("/assets/{asset_id}/delete")
async def delete_asset(asset_id: int, request: Request, db: AsyncSession = Depends(get_db),
                       principal: dict = Depends(require_super_admin_session)):
    from app.services import asset_admin_ops
    data = await _payload(request)
    try:
        result = await asset_admin_ops.delete_assets(db, [asset_id], force=bool(data.get("force")))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="credential_asset", target_id=asset_id, message="删除成品")
    return JSONResponse({"success": True, "message": "成品已从库存移除，历史记录保留", "reload": True, **result})


@router.post("/assets/bulk-export")
async def bulk_export_assets(request: Request, db: AsyncSession = Depends(get_db),
                             principal: dict = Depends(require_super_admin_session)):
    """把选中的成品合并导出为一个 JSON；也可用 GET 触发（前端下载用）。"""
    from app.services import asset_admin_ops
    data = await _payload(request)
    ids = await _resolve_asset_ids(db, data, maximum=500)
    fmt = "sub2api" if str(data.get("format") or "").lower() == "sub2api" else "cpa"
    try:
        download, result = await asset_admin_ops.prepare_bulk_export(
            db, ids, principal["principal_id"], request, format=fmt)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="credential_asset", target_id=",".join(str(v) for v in ids[:20]),
        message="合并导出成品 JSON",
        details={"exported": result["exported"], "skipped": len(result["skipped"]), "format": fmt})
    return download


@router.get("/assets/bulk-export")
async def bulk_export_assets_get(request: Request, asset_ids: str = Query("", max_length=4000),
                                 format: str = Query("cpa", pattern="^(cpa|sub2api)$"),
                                 db: AsyncSession = Depends(get_db),
                                 principal: dict = Depends(require_super_admin_session)):
    from app.services import asset_admin_ops
    ids = _asset_ids([value for value in asset_ids.split(",") if value.strip()])
    try:
        download, result = await asset_admin_ops.prepare_bulk_export(
            db, ids, principal["principal_id"], request, format=format)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="credential_asset", target_id=",".join(str(v) for v in ids[:20]),
        message="合并导出成品 JSON",
        details={"exported": result["exported"], "skipped": len(result["skipped"]), "format": format})
    return download


@router.get("/{asset_id}")
async def detail(asset_id: int, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    try:
        return response(await asset_history.asset_detail(db, asset_id))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/{asset_id}/history")
async def history(asset_id: int, kind: str = Query("timeline", pattern="^(deliveries|receipts|downloads|repairs|timeline)$"),
    page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    try:
        return response(await asset_history.asset_history(db, asset_id, kind=kind, page=page, page_size=page_size))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/{asset_id}/repairs/{job_id}/logs")
async def logs(asset_id: int, job_id: int, page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    try:
        return response(await asset_history.repair_logs(db, asset_id, job_id, page=page, page_size=page_size))
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
