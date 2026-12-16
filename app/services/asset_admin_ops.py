"""管理员对成品库存的归档移除与合并导出。

移除不会硬删除交付、下载、修复或审计记录；成品会标记为 revoked 并从库存
列表隐藏。已预留（出库中）与已交付（已出库）默认受保护，必须显式 force。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CredentialAsset
from app.services.admin_asset_downloads import AdminAssetDownloadEvent
from app.services.asset_export import AssetExportError, build_sub2api_document, normalize_export_payload
from app.services.download_audit import DownloadResponse, client_metadata
from app.services.json_delivery import JsonDeliveryError, decrypt_payload, validate_payload
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)

# 这些状态的成品可以直接移除；出库中/已出库必须 force。
SAFE_DELETE_STATUSES = {"ready", "revoked", "expired", "quarantined"}
PROTECTED_DELETE_STATUSES = {"reserved", "delivered"}
STATUS_LABELS = {"ready": "在库", "reserved": "出库中", "delivered": "已出库",
                 "revoked": "已撤销", "expired": "已失效", "quarantined": "异常隔离"}


def _utc_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(email: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]", "_", (email or "").strip().lower())[:120] or "account"


async def delete_assets(db, asset_ids: list[int], *, force: bool = False) -> dict:
    """归档成品并从库存隐藏；返回移除与保护明细。"""
    ids = list(dict.fromkeys(int(value) for value in asset_ids))
    if not ids:
        raise ValueError("请选择至少一个成品")
    if len(ids) > 200:
        raise ValueError("一次最多删除 200 个成品")

    assets = {asset.id: asset for asset in (await db.scalars(
        select(CredentialAsset).where(CredentialAsset.id.in_(ids)))).all()}
    missing = [value for value in ids if value not in assets]
    if missing:
        raise ValueError("部分成品不存在或已被删除，请刷新后重试")

    blocked = [asset for asset in assets.values()
               if asset.status in PROTECTED_DELETE_STATUSES]
    if blocked and not force:
        names = "、".join(f"{asset.email_normalized}({STATUS_LABELS.get(asset.status, asset.status)})"
                          for asset in blocked[:5])
        raise ValueError(f"已出库/出库中的成品需再次确认后才能删除：{names}")

    from app.utils.time_utils import get_now
    now = get_now()
    for asset in assets.values():
        # Archive instead of deleting delivery/download/repair evidence. Revoked
        # status prevents new sales while the full audit trail remains available.
        asset.archived_at = now
        asset.status = "revoked"
        asset.reserved_code_id = None
        asset.reserved_order_id = None
        asset.reserved_at = None
        asset.reservation_expires_at = None

    await db.commit()
    return {"deleted": len(ids), "archived": len(ids), "forced": bool(blocked),
            "emails": [assets[value].email_normalized for value in ids]}


async def export_assets(db, asset_ids: list[int], *, format: str = "cpa") -> dict:
    """把选中的成品合并成一个 JSON 文件（cpa 或 sub2api 信封）。"""
    if format not in {"cpa", "sub2api"}:
        raise ValueError("请选择 CPA 或 Sub2API 格式")
    ids = list(dict.fromkeys(int(value) for value in asset_ids))
    if not ids:
        raise ValueError("请选择至少一个成品")
    if len(ids) > 500:
        raise ValueError("一次最多导出 500 个成品")

    assets = {asset.id: asset for asset in (await db.scalars(
        select(CredentialAsset).where(CredentialAsset.id.in_(ids)))).all()}
    payloads, skipped = [], []
    for value in ids:
        asset = assets.get(value)
        if asset is None:
            skipped.append({"id": value, "reason": "成品不存在"})
            continue
        try:
            payload = decrypt_payload(asset.payload_encrypted)
            validate_payload(payload)
            normalize_export_payload(payload)
        except (JsonDeliveryError, AssetExportError, ValueError, TypeError) as exc:
            skipped.append({"id": value, "email": asset.email_normalized, "reason": str(exc)[:120]})
            continue
        payloads.append(payload)
    if not payloads:
        raise ValueError("所选成品均无法导出，请先修复凭据后重试")

    document = build_sub2api_document(payloads)
    if format == "cpa":
        document = {"exported_at": _utc_z(datetime.now(timezone.utc)), "proxies": [],
                    "accounts": document["accounts"]}
    body = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    name = (f"cpa-bulk-{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.json" if format == "cpa"
            else f"sub2api-bulk-{datetime.now(timezone.utc):%Y%m%d_%H%M%S}.json")
    return {"content": body, "filename": name, "digest": digest,
            "exported": len(payloads), "skipped": skipped,
            "asset_ids": [asset.id for asset in [assets[value] for value in ids] if value in assets]}


class BulkDownloadResponse(DownloadResponse):
    """把一次合并导出记到每个成品的管理员下载审计上。"""

    def __init__(self, *, bind, event_ids, digest, count, **kwargs):
        super().__init__(bind=bind, **kwargs)
        self.event_ids, self.digest, self.count = event_ids, digest, count

    async def _finish(self, outcome):
        try:
            async with AsyncSession(bind=self.bind, expire_on_commit=False) as db:
                await db.execute(update(AdminAssetDownloadEvent)
                    .where(AdminAssetDownloadEvent.id.in_(self.event_ids),
                           AdminAssetDownloadEvent.outcome == "prepared")
                    .values(outcome=outcome, http_status=200 if outcome == "sent" else 499,
                            completed_at=get_now(), bytes_returned=len(self.body) if outcome == "sent" else 0,
                            content_sha256=self.digest if outcome == "sent" else None,
                            message=None if outcome == "sent" else "响应发送中断"))
                await db.commit()
        except Exception:
            logger.error("bulk export audit completion unconfirmed count=%s", self.count)


async def prepare_bulk_export(db, asset_ids, principal_id, request, format="cpa"):
    """构建合并文件并在发送前落盘审计事件。"""
    result = await export_assets(db, asset_ids, format=format)
    events = []
    for asset_id in result["asset_ids"]:
        event = AdminAssetDownloadEvent(asset_id=asset_id, principal_id=principal_id, source="admin",
            action="bulk_export", outcome="prepared", http_status=200,
            bytes_returned=0, message=f"合并导出 {result['exported']} 个成品"[:255], **client_metadata(request))
        db.add(event)
        events.append(event)
    await db.commit()
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", result["filename"])[:180]
    return BulkDownloadResponse(bind=db.bind, event_ids=[event.id for event in events],
        digest=result["digest"], count=result["exported"], content=result["content"],
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(result["filename"])}',
                 "Cache-Control": "no-store, no-cache, must-revalidate, private", "Pragma": "no-cache",
                 "X-Content-Type-Options": "nosniff"}), result
