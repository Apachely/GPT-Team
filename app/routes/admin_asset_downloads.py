"""Direct administrator downloads are independent of the customer's entry."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.services import admin_asset_downloads

router = APIRouter(prefix="/json-assets/inventory", tags=["admin-asset-downloads"])


@router.post("/{asset_id}/download")
async def download(asset_id: int, request: Request, db: AsyncSession = Depends(get_db),
                   principal: dict = Depends(require_super_admin_session),
                   format: Literal["cpa", "sub2api"] = Query("cpa")):
    try:
        result = await admin_asset_downloads.prepare_download(db, asset_id, principal["principal_id"], request, format)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="credential_asset", target_id=asset_id,
        message="管理员直接下载成品 JSON", details={"asset_id": asset_id, "download_event_id": result.event_id, "source": "admin", "format": format})
    return result


@router.get("/{asset_id}/admin-downloads")
async def history(asset_id: int, page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                  db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    try:
        value = await admin_asset_downloads.history(db, asset_id, page, page_size)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return JSONResponse(value, headers={"Cache-Control": "no-store, private"})
