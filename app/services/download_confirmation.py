import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select

from app.models import CardProduct, CredentialAsset, CredentialDeliveryRecord, RedemptionCode
from app.register.models import RefreshJob
from app.utils.time_utils import get_now


async def subject(db, token, *, repair=False):
    job = None
    if repair:
        from app.register.refresh import _hash, _public_delivery_allowed, has_current_download_token
        job = await db.scalar(select(RefreshJob).where(RefreshJob.download_token_hash==_hash(token)))
        if not job or job.status != "completed" or not has_current_download_token(job) or job.download_token_consumed_at or not job.download_token_expires_at or job.download_token_expires_at <= get_now():
            raise HTTPException(404, "下载链接无效、已使用或已过期")
        asset = await db.get(CredentialAsset, job.asset_id)
        if job.delivery_id:
            from app.services.card_repair import resolve_delivery
            record,_,_,_=await resolve_delivery(db,job.delivery_id,asset_id=job.asset_id)
        else:
            record = await db.scalar(select(CredentialDeliveryRecord).where(CredentialDeliveryRecord.asset_id==job.asset_id)
                .order_by(CredentialDeliveryRecord.id.desc()).limit(1))
        if asset is None or (not job.delivery_id and job.ip_hash != "admin" and not await _public_delivery_allowed(db,asset)):
            raise HTTPException(404, "文件已不可下载")
    else:
        from app.services.json_redownload import resolve_download
        record, _, asset = await resolve_download(db, token)
    if not asset or asset.status not in {"ready","reserved","delivered"}:
        raise HTTPException(404, "文件已不可下载")
    code = await db.get(RedemptionCode,record.redemption_code_id) if record else None
    product = await db.get(CardProduct,code.product_id) if code and code.product_id else None
    return {"action":"repair_download" if repair else "json_download", "email":asset.email_normalized,
        "asset_id":asset.id,"delivery_id":record.id if record else None,
        "redemption_code_id":code.id if code else None,"product_name":product.name if product else "Team JSON",
        "repair_job_id":job.id if job else None,"file_revision":hashlib.sha256(asset.payload_encrypted.encode()).hexdigest(),
        "token_fingerprint":hashlib.sha256(token.encode()).hexdigest()}


async def denied(db,token,request,http_status,*,repair=False,message=None):
    from app.models import CredentialDownloadEvent
    from app.services.download_audit import client_metadata
    if repair:
        from app.register.refresh import _hash
        job=await db.scalar(select(RefreshJob).where(RefreshJob.download_token_hash==_hash(token)))
        record=(await db.get(CredentialDeliveryRecord,job.delivery_id) if job.delivery_id else
            await db.scalar(select(CredentialDeliveryRecord).where(CredentialDeliveryRecord.asset_id==job.asset_id).order_by(CredentialDeliveryRecord.id.desc()).limit(1))) if job else None
    else:
        from app.services.json_redownload import token_record
        record=await token_record(db,token,allow_expired=True)
    if record:
        db.add(CredentialDownloadEvent(delivery_id=record.id,asset_id=record.asset_id,source="repair" if repair else "redemption",
            outcome="denied",http_status=http_status,message=(message or ("下载入口无效、已使用或已过期" if repair else "下载入口无效、已撤销或已过期"))[:255],completed_at=get_now(),**client_metadata(request)))
        await db.commit()


async def export_document(db, current, format_name):
    """Validate the exact confirmed revision before consuming any download proof."""
    from app.services.asset_export import (AssetExportError, build_cpa_document,
        build_sub2api_document, cpa_filename, sub2api_filename)
    from app.services.json_delivery import JsonDeliveryError, decrypt_payload
    fmt = str(format_name or "cpa").strip().lower()
    if fmt not in {"cpa", "sub2api"}:
        raise HTTPException(422, "请选择 CPA 或 Sub2API 格式")
    asset = await db.get(CredentialAsset, current["asset_id"], populate_existing=True)
    if not asset or hashlib.sha256(asset.payload_encrypted.encode()).hexdigest() != current["file_revision"]:
        raise HTTPException(409, "文件已更新，请重新确认后下载")
    try:
        payload = decrypt_payload(asset.payload_encrypted)
        doc = build_sub2api_document([payload]) if fmt == "sub2api" else build_cpa_document(payload)
        email = doc["accounts"][0]["credentials"]["email"]
        if str(email).strip().lower() != asset.email_normalized.strip().lower():
            raise AssetExportError("成品文件与账号归属不一致，请先核对")
        filename = sub2api_filename() if fmt == "sub2api" else cpa_filename(email)
        return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"), filename
    except (JsonDeliveryError, AssetExportError) as exc:
        raise HTTPException(409, str(exc)) from None
