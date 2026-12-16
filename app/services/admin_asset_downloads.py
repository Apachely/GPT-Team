"""Administrator exports have their own audit facts, never customer ownership.

The additive table supports imported in-stock assets with no delivery ID.  No
customer confirmation, delivery token, receipt, or sale status is fabricated.
"""
import hashlib
import json
import logging
import re
from urllib.parse import quote

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import Base
from app.models import Account, CredentialAsset
from app.register.models import RefreshJob
from app.services.asset_export import build_cpa_document, build_sub2api_document, cpa_filename, sub2api_filename
from app.services.download_audit import DownloadResponse, client_metadata
from app.services.json_delivery import JsonDeliveryError, decrypt_payload, validate_payload
from app.utils.time_utils import get_now, to_app_timezone_iso

logger = logging.getLogger(__name__)


class AdminAssetDownloadEvent(Base):
    __tablename__ = "admin_asset_download_events"
    id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="RESTRICT"), nullable=False)
    principal_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    source = Column(String(24), nullable=False, default="admin")
    action = Column(String(32), nullable=False, default="asset_download")
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    outcome = Column(String(24), nullable=False)
    http_status = Column(Integer, nullable=False)
    bytes_returned = Column(Integer, nullable=False, default=0)
    content_sha256 = Column(String(64), nullable=True)
    message = Column(String(255), nullable=True)
    requested_at = Column(DateTime, nullable=False, default=get_now)
    completed_at = Column(DateTime, nullable=True)
    __table_args__ = (Index("idx_admin_download_asset_time", "asset_id", "requested_at"),)


class AdminDownloadResponse(DownloadResponse):
    """Reuse response-send finalization without touching customer event tables."""
    async def _finish(self, outcome):
        try:
            async with AsyncSession(bind=self.bind, expire_on_commit=False) as db:
                await db.execute(update(AdminAssetDownloadEvent).where(
                    AdminAssetDownloadEvent.id == self.event_id, AdminAssetDownloadEvent.outcome == "prepared")
                    .values(outcome=outcome, http_status=200 if outcome == "sent" else 499,
                        completed_at=get_now(), bytes_returned=len(self.body) if outcome == "sent" else 0,
                        content_sha256=hashlib.sha256(self.body).hexdigest() if outcome == "sent" else None,
                        message=None if outcome == "sent" else "响应发送中断"))
                await db.commit()
        except Exception:
            logger.error("admin download audit completion unconfirmed event_id=%s", self.event_id)


async def prepare_download(db, asset_id, principal_id, request, format="cpa"):
    """Validate the current asset and commit an audit event before sending bytes."""
    if format not in {"cpa", "sub2api"}:
        raise ValueError("请选择 CPA 或 Sub2API 格式")
    asset = await db.scalar(select(CredentialAsset).where(CredentialAsset.id == asset_id)
        .with_for_update().execution_options(populate_existing=True))
    if asset is None:
        raise LookupError("成品账号不存在")
    event = AdminAssetDownloadEvent(asset_id=asset.id, principal_id=principal_id,
        source="admin", action="asset_download", outcome="prepared", http_status=200,
        **client_metadata(request))
    # SQLite ignores FOR UPDATE; flushing the audit insert acquires its writer
    # lock. Re-read under that lock before validating or selecting file bytes.
    db.add(event)
    await db.flush()
    await db.refresh(asset)
    try:
        if asset.status not in {"ready", "reserved", "delivered"}:
            raise ValueError("当前成品已失效或尚未通过核验，请处理后再下载")
        if asset.credential_expires_at and asset.credential_expires_at <= get_now():
            raise ValueError("当前成品凭据已过期，请修复后再下载")
        if await db.scalar(select(RefreshJob.id).where(RefreshJob.asset_id == asset.id,
                RefreshJob.status.in_(("pending", "running"))).limit(1)):
            raise ValueError("此账号正在修复，完成后可下载更新后的 JSON")
        payload = decrypt_payload(asset.payload_encrypted)
        try:
            validate_payload(payload)
        except (ValueError, TypeError) as exc:
            raise ValueError("成品 JSON 结构无效，请先核对") from exc
        email = str(payload.get("email") or "").strip().lower()
        if email and email != asset.email_normalized.strip().lower():
            raise ValueError("成品文件与账号归属不一致，请先核对")
        document = build_sub2api_document([payload]) if format == "sub2api" else build_cpa_document(payload)
        filename = sub2api_filename() if format == "sub2api" else cpa_filename(asset.email_normalized)
        body = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
    except (JsonDeliveryError, ValueError, TypeError) as exc:
        message = str(exc) if isinstance(exc, (JsonDeliveryError, ValueError)) else "成品文件无效，请先核对"
        event.outcome, event.http_status, event.message, event.completed_at = "denied", 409, message[:255], get_now()
        db.add(event)
        await db.commit()
        raise ValueError(message) from None
    db.add(event)
    await db.commit()
    ascii_filename = re.sub(r"[^A-Za-z0-9@._-]", "_", filename)[:180]
    return AdminDownloadResponse(bind=db.bind, event_id=event.id, content=body, media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quote(filename)}',
                 "Cache-Control": "no-store, no-cache, must-revalidate, private", "Pragma": "no-cache",
                 "X-Content-Type-Options": "nosniff"})


async def history(db, asset_id, page=1, page_size=25):
    if not await db.scalar(select(CredentialAsset.id).where(CredentialAsset.id == asset_id)):
        raise LookupError("成品账号不存在")
    condition = AdminAssetDownloadEvent.asset_id == asset_id
    total = int(await db.scalar(select(func.count()).select_from(AdminAssetDownloadEvent).where(condition)) or 0)
    successes = int(await db.scalar(select(func.count()).select_from(AdminAssetDownloadEvent).where(
        condition, AdminAssetDownloadEvent.outcome == "sent")) or 0)
    records = (await db.execute(select(AdminAssetDownloadEvent, Account.username).outerjoin(Account,
        Account.id == AdminAssetDownloadEvent.principal_id).where(condition)
        .order_by(AdminAssetDownloadEvent.id.desc()).offset((page - 1) * page_size).limit(page_size))).all()
    labels = {"sent": "成功返回文件", "denied": "已拒绝", "failed": "发送失败", "prepared": "发送中"}
    return {"asset_id": asset_id, "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size), "successful_download_count": successes,
        "rows": [{"id": row.id, "kind": "admin_download", "source": "admin", "source_label": "管理员下载",
            "action": row.action, "principal_id": row.principal_id, "actor_name": name or "未记录",
            "ip": row.ip_address, "user_agent": row.user_agent, "outcome": row.outcome,
            "outcome_label": labels.get(row.outcome, row.outcome), "http_status": row.http_status,
            "bytes_returned": row.bytes_returned, "content_sha256": row.content_sha256, "message": row.message,
            "requested_at": to_app_timezone_iso(row.requested_at), "completed_at": to_app_timezone_iso(row.completed_at)}
            for row, name in records]}
