"""Read-only asset inventory and complete, paginated ownership/audit history.

Asset IDs remain the identity across delivery and repair.  The projection never
changes a status, decrypts credentials, or infers missing historical events.
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import String, and_, case, cast, func, literal, or_, select, union_all

from app.models import (
    AssetReservation, CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent,
    CustomerActionReceipt, ProvisioningJob, ProvisioningJobEvent, RedemptionCode,
    Team, WarrantyTicket,
)
from app.register.models import AccountOperation, AccountQuotaSnapshot, RefreshJob
from app.services.account_quota import view as quota_view
from app.utils.time_utils import get_now, to_app_timezone_iso


INVENTORY_LABELS = {"in_stock": "在库", "outbound": "出库中", "delivered": "已出库"}
HEALTH_LABELS = {"normal": "正常", "pending": "待核验", "repairing": "修复中", "abnormal": "异常", "expired": "已失效"}
REPAIR_LABELS = {"pending": "排队中", "running": "修复中", "completed": "已完成", "failed": "失败"}
OUTCOME_LABELS = {"sent": "成功返回文件", "failed": "失败", "denied": "已拒绝", "prepared": "发送中", "accepted": "已确认", "succeeded": "已完成"}
ACTION_LABELS = {"redeem_json": "领取账号", "json_download": "领取下载", "repair_json": "凭据修复", "repair_download": "修复后下载", "redeem_invite": "领取邀请"}
HISTORY_KINDS = ["deliveries", "receipts", "downloads", "repairs", "timeline"]

def _mask_code(value):
    value = str(value or "").strip()
    if not value:
        return None
    return value if len(value) <= 8 else f"{value[:4]}-****-{value[-4:]}"


def _iso(value):
    return to_app_timezone_iso(value) if isinstance(value, datetime) else value


def _claim_email(code):
    """The legacy internal placeholder is not a customer-provided identity."""
    value = code.used_by_email if code else None
    if not value or str(value).strip().lower() == "json-delivery@system.local":
        return None
    return value


def _page(rows, total, page, page_size):
    return {"rows": rows, "total": int(total or 0), "page": page, "page_size": page_size,
            "pages": max(1, (int(total or 0) + page_size - 1) // page_size)}


def inventory_expression():
    # Pending delivery means the customer already owns the assigned account;
    # downloading is a separate event.  Historical delivery also remains visible
    # when the credential is subsequently quarantined, expired, or replaced.
    delivered = select(CredentialDeliveryRecord.id).where(
        CredentialDeliveryRecord.asset_id == CredentialAsset.id).correlate(CredentialAsset).exists()
    consumed = select(AssetReservation.id).where(AssetReservation.asset_id == CredentialAsset.id,
        AssetReservation.status == "consumed").correlate(CredentialAsset).exists()
    reserved = select(AssetReservation.id).where(AssetReservation.asset_id == CredentialAsset.id,
        AssetReservation.status == "reserved").correlate(CredentialAsset).exists()
    return case((or_(delivered, consumed, CredentialAsset.status == "delivered",
                      CredentialAsset.delivered_at.is_not(None)), "delivered"),
                (or_(reserved, CredentialAsset.status == "reserved"), "outbound"), else_="in_stock")


def health_expression():
    repairing = select(RefreshJob.id).where(RefreshJob.asset_id == CredentialAsset.id,
        RefreshJob.status.in_(("pending", "running"))).correlate(CredentialAsset).exists()
    waiting = and_(CredentialAsset.status == "quarantined", or_(
        CredentialAsset.validation_error.in_(("等待成品核验", "核验中")),
        CredentialAsset.validation_error.is_(None), CredentialAsset.validation_error == ""))
    return case((repairing, "repairing"),
        (or_(CredentialAsset.status.in_(("revoked", "expired")),
             CredentialAsset.credential_expires_at <= get_now()), "expired"),
        (waiting, "pending"),
        (or_(CredentialAsset.status == "quarantined",
             and_(CredentialAsset.validation_error.is_not(None), CredentialAsset.validation_error != "")), "abnormal"),
        (CredentialAsset.last_validated_at.is_(None), "pending"), else_="normal")


def _asset_query(q="", inventory_status="", health_status="", *, include_archived=False):
    inventory, health = inventory_expression(), health_expression()
    stmt = select(CredentialAsset, Team.team_name, inventory.label("inventory_status"), health.label("health_status"))\
        .outerjoin(Team, Team.id == CredentialAsset.team_id)
    if not include_archived:
        stmt = stmt.where(CredentialAsset.archived_at.is_(None))
    if q.strip():
        term = q.strip()
        delivery_code = select(CredentialDeliveryRecord.id).join(RedemptionCode,
            RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id).where(
            CredentialDeliveryRecord.asset_id == CredentialAsset.id,
            RedemptionCode.code.contains(term, autoescape=True)).correlate(CredentialAsset).exists()
        reserved_code = select(RedemptionCode.id).where(RedemptionCode.id == CredentialAsset.reserved_code_id,
            RedemptionCode.code.contains(term, autoescape=True)).correlate(CredentialAsset).exists()
        historical_code = select(AssetReservation.id).join(RedemptionCode,
            RedemptionCode.id == AssetReservation.redemption_code_id).where(
            AssetReservation.asset_id == CredentialAsset.id,
            RedemptionCode.code.contains(term, autoescape=True)).correlate(CredentialAsset).exists()
        job = select(ProvisioningJob.id).where(ProvisioningJob.id == CredentialAsset.source_job_id,
            ProvisioningJob.public_job_id.contains(term, autoescape=True)).correlate(CredentialAsset).exists()
        stmt = stmt.where(or_(CredentialAsset.email_normalized.contains(term, autoescape=True),
            CredentialAsset.asset_uuid.contains(term, autoescape=True), Team.team_name.contains(term, autoescape=True),
            delivery_code, reserved_code, historical_code, job))
    if inventory_status:
        stmt = stmt.where(inventory == inventory_status)
    if health_status:
        stmt = stmt.where(health == health_status)
    return stmt


async def _download_summary(db, asset_ids):
    if not asset_ids:
        return {}
    rows = await db.execute(select(CredentialDownloadEvent.asset_id, func.count(),
        func.sum(case((CredentialDownloadEvent.outcome == "sent", 1), else_=0)),
        func.max(case((CredentialDownloadEvent.outcome == "sent", CredentialDownloadEvent.completed_at), else_=None)))
        .where(CredentialDownloadEvent.asset_id.in_(asset_ids)).group_by(CredentialDownloadEvent.asset_id))
    result = {aid: {"download_event_count": count, "successful_download_count": int(sent or 0),
        "last_download_at": _iso(last)} for aid, count, sent, last in rows}
    # A consumed legacy token establishes a download attempt, not its outcome.
    # Mark partial history even when a newer delivery of the same asset has logs.
    has_event = select(CredentialDownloadEvent.id).where(
        CredentialDownloadEvent.delivery_id == CredentialDeliveryRecord.id).correlate(CredentialDeliveryRecord).exists()
    unknown_ids = set((await db.scalars(select(CredentialDeliveryRecord.asset_id).where(
        CredentialDeliveryRecord.asset_id.in_(asset_ids),
        or_(CredentialDeliveryRecord.delivery_token_consumed_at.is_not(None),
            CredentialDeliveryRecord.delivered_at.is_not(None), CredentialDeliveryRecord.status == "delivered"),
        ~has_event).distinct())).all())
    for aid in asset_ids:
        row = result.setdefault(aid, {"download_event_count": 0, "successful_download_count": 0, "last_download_at": None})
        row["download_history_unknown"] = aid in unknown_ids
        row["download_count"] = None if aid in unknown_ids else row["successful_download_count"]
    return result


async def _decorate_assets(db, records):
    ids = [asset.id for asset, *_ in records]
    downloads = await _download_summary(db, ids)
    code_map = {}
    if ids:
        for asset_id, code in (await db.execute(
            select(AssetReservation.asset_id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == AssetReservation.redemption_code_id)
            .where(AssetReservation.asset_id.in_(ids)).order_by(AssetReservation.id.desc())
        )).all():
            code_map.setdefault(asset_id, _mask_code(code))
        for asset_id, code in (await db.execute(
            select(CredentialDeliveryRecord.asset_id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
            .where(CredentialDeliveryRecord.asset_id.in_(ids)).order_by(CredentialDeliveryRecord.id.desc())
        )).all():
            code_map.setdefault(asset_id, _mask_code(code))
    deliveries = {aid: (count, last) for aid, count, last in (await db.execute(
        select(CredentialDeliveryRecord.asset_id, func.count(), func.max(CredentialDeliveryRecord.created_at))
        .where(CredentialDeliveryRecord.asset_id.in_(ids)).group_by(CredentialDeliveryRecord.asset_id))).all()} if ids else {}
    repairs = dict((await db.execute(select(RefreshJob.asset_id, func.count()).where(
        RefreshJob.asset_id.in_(ids)).group_by(RefreshJob.asset_id))).all()) if ids else {}
    snapshots = {item.subject_id: item for item in (await db.scalars(select(AccountQuotaSnapshot).where(
        AccountQuotaSnapshot.subject_type == "assets", AccountQuotaSnapshot.subject_id.in_(ids)))).all()} if ids else {}
    result = []
    for asset, team_name, inventory, health in records:
        count, last = deliveries.get(asset.id, (0, None))
        snapshot = snapshots.get(asset.id)
        try:
            quota = quota_view(snapshot)
        except (ValueError, TypeError, KeyError):
            quota = quota_view()
        # No credential decryption or upstream I/O on an inventory GET. A newer
        # asset revision makes this stored snapshot explicitly stale.
        if snapshot and (not snapshot.checked_at or (asset.updated_at and asset.updated_at > snapshot.checked_at)):
            quota.update(stale=True, plan_stale=True)
        row = {"id": asset.id, "asset_uuid": asset.asset_uuid, "email": asset.email_normalized,
            "provider": asset.provider, "team_id": asset.team_id, "team_name": team_name,
            "workspace_account_id": asset.workspace_account_id, "seat_type": asset.seat_type,
            "status": asset.status, "inventory_status": inventory, "inventory_status_label": INVENTORY_LABELS[inventory],
            "health_status": health, "health_status_label": HEALTH_LABELS[health], "validation_error": asset.validation_error,
            "card_code": code_map.get(asset.id),
            "source_job_id": asset.source_job_id, "delivery_count": count, "repair_count": repairs.get(asset.id, 0),
            "last_claim_at": _iso(last), "quota": quota,
            "account_plan": {"type": quota.get("plan_type"), "source": "upstream" if quota.get("plan_type") else "unknown",
                             "checked_at": quota.get("plan_checked_at"), "stale": quota.get("plan_stale", True)},
            **downloads[asset.id]}
        for field in ("created_at", "delivered_at", "last_validated_at", "credential_expires_at", "updated_at"):
            row[field] = _iso(getattr(asset, field))
        result.append(row)
    return result


async def list_inventory(db, *, q="", inventory_status="", health_status="", page=1, page_size=25):
    stmt = _asset_query(q, inventory_status, health_status)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.execute(stmt.order_by(CredentialAsset.created_at.desc(), CredentialAsset.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    result = _page(await _decorate_assets(db, records), total, page, page_size)
    source = _asset_query(q, health_status=health_status).subquery()
    counts = dict((await db.execute(select(source.c.inventory_status, func.count()).group_by(source.c.inventory_status))).all())
    result["counts"] = {"all": sum(counts.values()), **{key: counts.get(key, 0) for key in INVENTORY_LABELS}}
    return result


async def matching_asset_ids(db, *, q="", inventory_status="", health_status="", limit=501):
    """Resolve the current inventory filter for bounded bulk admin actions."""
    stmt = _asset_query(q, inventory_status, health_status).subquery()
    rows = await db.execute(select(stmt.c.id).order_by(stmt.c.created_at.desc(), stmt.c.id.desc()).limit(limit))
    return [int(value) for value in rows.scalars().all()]


async def asset_detail(db, asset_id):
    records = (await db.execute(_asset_query(include_archived=True).where(CredentialAsset.id == asset_id))).all()
    if not records:
        raise LookupError("成品账号不存在")
    row = (await _decorate_assets(db, records))[0]
    return {"asset": row, "summaries": {key: row[key] for key in (
        "delivery_count", "repair_count", "download_event_count", "download_count", "successful_download_count",
        "download_history_unknown", "last_claim_at", "last_download_at")}, "history_kinds": HISTORY_KINDS}


def _delivery_ids(asset_id):
    return select(CredentialDeliveryRecord.id).where(CredentialDeliveryRecord.asset_id == asset_id)


def _code_ids(asset_id):
    return union_all(select(CredentialDeliveryRecord.redemption_code_id).where(CredentialDeliveryRecord.asset_id == asset_id),
        select(AssetReservation.redemption_code_id).where(AssetReservation.asset_id == asset_id),
        select(CredentialAsset.reserved_code_id).where(CredentialAsset.id == asset_id))


def _receipt_condition(asset_id):
    # The first redemption confirmation predates asset allocation, so it may
    # only have a code FK. Preserve this link without rewriting old receipts.
    return or_(CustomerActionReceipt.asset_id == asset_id,
        CustomerActionReceipt.delivery_id.in_(_delivery_ids(asset_id)),
        CustomerActionReceipt.repair_job_id.in_(select(RefreshJob.id).where(RefreshJob.asset_id == asset_id)),
        and_(CustomerActionReceipt.asset_id.is_(None), CustomerActionReceipt.redemption_code_id.in_(_code_ids(asset_id))))


def _events(job):
    try:
        value = json.loads(job.events_json or "[]")
        return value if isinstance(value, list) else []
    except (ValueError, TypeError):
        return []


def _repair_source(job):
    return "admin" if job.ip_hash == "admin" else "card" if job.ip_hash == "card" else "upload"


async def _deliveries(db, asset_id, page, page_size):
    stmt = select(CredentialDeliveryRecord, RedemptionCode).outerjoin(RedemptionCode,
        RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id).where(CredentialDeliveryRecord.asset_id == asset_id)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.execute(stmt.order_by(CredentialDeliveryRecord.created_at.desc(), CredentialDeliveryRecord.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    ids = [item.id for item, _ in records]
    downloads = {did: (count, int(sent or 0)) for did, count, sent in (await db.execute(
        select(CredentialDownloadEvent.delivery_id, func.count(), func.sum(case((CredentialDownloadEvent.outcome == "sent", 1), else_=0)))
        .where(CredentialDownloadEvent.delivery_id.in_(ids)).group_by(CredentialDownloadEvent.delivery_id))).all()} if ids else {}
    rows = []
    for item, code in records:
        events, sent = downloads.get(item.id, (0, 0))
        unknown = bool(not events and (item.delivery_token_consumed_at or item.delivered_at or item.status == "delivered"))
        rows.append({"id": item.id, "kind": "delivery", "status": item.status,
            "status_label": {"pending": "已出库", "delivered": "已出库", "replaced": "已替换", "revoked": "已撤销"}.get(item.status, item.status),
            "redemption_code_id": item.redemption_code_id, "redemption_code": code.code if code else None,
            "order_id": item.order_id, "claimed_by_email": _claim_email(code),
            "issued_ip": item.issued_ip, "issued_user_agent": item.issued_user_agent,
            "created_at": _iso(item.created_at), "delivered_at": _iso(item.delivered_at), "revoked_at": _iso(item.revoked_at),
            "revoke_reason": item.revoke_reason, "replacement_of_id": item.replacement_of_id,
            "download_count": None if unknown else sent, "successful_download_count": sent,
            "download_history_unknown": unknown,
            "download_state": "已下载" if sent else "历史未记录" if unknown else "待下载"})
    return _page(rows, total, page, page_size)


async def _receipts(db, asset_id, page, page_size):
    stmt = select(CustomerActionReceipt).where(_receipt_condition(asset_id))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.scalars(stmt.order_by(CustomerActionReceipt.accepted_at.desc(), CustomerActionReceipt.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    return _page([{"id": item.id, "kind": "receipt", "action": item.action, "action_label": ACTION_LABELS.get(item.action, item.action),
        "email": item.email, "redemption_code_id": item.redemption_code_id, "delivery_id": item.delivery_id,
        "repair_job_id": item.repair_job_id, "ip": item.ip_address, "user_agent": item.user_agent, "outcome": item.outcome,
        "message": item.message, "accepted_at": _iso(item.accepted_at), "completed_at": _iso(item.completed_at),
        "bytes_returned": item.bytes_returned, "linked_by_code": item.asset_id is None and item.delivery_id is None} for item in records], total, page, page_size)


async def _downloads(db, asset_id, page, page_size):
    stmt = select(CredentialDownloadEvent).where(CredentialDownloadEvent.asset_id == asset_id)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.scalars(stmt.order_by(CredentialDownloadEvent.requested_at.desc(), CredentialDownloadEvent.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    return _page([{"id": item.id, "kind": "download", "delivery_id": item.delivery_id, "receipt_id": item.receipt_id,
        "source": item.source, "source_label": "修复后下载" if item.source == "repair" else "领取下载",
        "ip": item.ip_address, "user_agent": item.user_agent, "outcome": item.outcome,
        "outcome_label": OUTCOME_LABELS.get(item.outcome, item.outcome), "http_status": item.http_status,
        "bytes_returned": item.bytes_returned, "message": item.message,
        "requested_at": _iso(item.requested_at), "completed_at": _iso(item.completed_at)} for item in records], total, page, page_size)


async def _repairs(db, asset_id, page, page_size):
    stmt = select(RefreshJob).where(RefreshJob.asset_id == asset_id)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.scalars(stmt.order_by(RefreshJob.created_at.desc(), RefreshJob.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).all()
    rows = []
    for item in records:
        events = _events(item)
        source = _repair_source(item)
        rows.append({"id": item.id, "kind": "repair", "task_uuid": item.task_uuid, "delivery_id": item.delivery_id,
            "status": item.status, "status_label": REPAIR_LABELS.get(item.status, item.status),
            "source": source, "source_label": {"admin": "管理员", "card": "卡密修复", "upload": "上传文件修复"}[source],
            "error_code": item.error_code, "error_message": item.error_message, "created_at": _iso(item.created_at),
            "updated_at": _iso(item.updated_at), "log_count": len(events), "downloaded_at": _iso(item.download_token_consumed_at),
            "history_incomplete": bool(events and isinstance(events[0], dict) and isinstance(events[0].get("id"), int) and events[0]["id"] > 1)})
    return _page(rows, total, page, page_size)


def _timeline_source(asset_id):
    def event(kind, model, moment, state, message, related_id, ip=None, condition=None, task_key=None):
        return select(model.id.label("id"), literal(kind).label("kind"), moment.label("created_at"),
            state.label("status"), message.label("message"), related_id.label("related_id"),
            (ip if ip is not None else literal(None)).label("ip"),
            (task_key if task_key is not None else literal(None)).label("task_key")).where(condition if condition is not None else model.asset_id == asset_id)
    valid_payload = case((func.json_valid(AccountOperation.payload_json), AccountOperation.payload_json), else_="{}")
    operation_ids = func.json_each(valid_payload, "$.account_ids").table_valued("value")
    matches_asset = select(literal(1)).select_from(operation_ids).where(operation_ids.c.value == asset_id).correlate(AccountOperation).exists()
    return union_all(
        event("asset_created", CredentialAsset, CredentialAsset.created_at, literal("created"), literal("成品入库"),
              CredentialAsset.id, condition=CredentialAsset.id == asset_id),
        event("validation", CredentialAsset, CredentialAsset.last_validated_at, CredentialAsset.status,
              literal("最近一次成品核验（仅保存最近核验时间）"), CredentialAsset.id,
              condition=and_(CredentialAsset.id == asset_id, CredentialAsset.last_validated_at.is_not(None))),
        event("reservation", AssetReservation, AssetReservation.reserved_at, literal("reserved"), literal("订单分配成品"), AssetReservation.id),
        event("reservation_released", AssetReservation, AssetReservation.released_at, literal("released"),
              func.coalesce(AssetReservation.release_reason, literal("订单分配已释放")), AssetReservation.id,
              condition=and_(AssetReservation.asset_id == asset_id, AssetReservation.released_at.is_not(None))),
        event("delivery", CredentialDeliveryRecord, CredentialDeliveryRecord.created_at, CredentialDeliveryRecord.status,
              literal("领取账号，成品出库"), CredentialDeliveryRecord.id, CredentialDeliveryRecord.issued_ip),
        event("delivery_revoked", CredentialDeliveryRecord, CredentialDeliveryRecord.revoked_at, CredentialDeliveryRecord.status,
              func.coalesce(CredentialDeliveryRecord.revoke_reason, literal("交付已撤销或替换")), CredentialDeliveryRecord.id,
              condition=and_(CredentialDeliveryRecord.asset_id == asset_id, CredentialDeliveryRecord.revoked_at.is_not(None))),
        event("download", CredentialDownloadEvent, CredentialDownloadEvent.requested_at, CredentialDownloadEvent.outcome,
              case((CredentialDownloadEvent.source == "repair", "修复后下载"), else_="领取下载"),
              CredentialDownloadEvent.id, CredentialDownloadEvent.ip_address),
        event("receipt", CustomerActionReceipt, CustomerActionReceipt.accepted_at, CustomerActionReceipt.outcome,
              func.coalesce(CustomerActionReceipt.message, CustomerActionReceipt.action), CustomerActionReceipt.id,
              CustomerActionReceipt.ip_address, _receipt_condition(asset_id)),
        event("repair", RefreshJob, RefreshJob.created_at, RefreshJob.status,
              func.coalesce(RefreshJob.error_message, literal("凭据修复任务")), RefreshJob.id,
              task_key=literal("repair:") + RefreshJob.task_uuid),
        event("verification_task", AccountOperation, AccountOperation.created_at, AccountOperation.status,
              literal("成品核验任务"), AccountOperation.id,
              condition=and_(AccountOperation.operation == "verify_asset", matches_asset),
              task_key=literal("operation:") + AccountOperation.operation_uuid),
        event("warranty", WarrantyTicket, WarrantyTicket.created_at, WarrantyTicket.status, WarrantyTicket.reason,
              WarrantyTicket.id, condition=or_(WarrantyTicket.asset_id == asset_id, WarrantyTicket.replacement_asset_id == asset_id)),
        event("production", ProvisioningJobEvent, ProvisioningJobEvent.created_at, ProvisioningJobEvent.status,
              ProvisioningJobEvent.message, ProvisioningJobEvent.job_id,
              condition=ProvisioningJobEvent.job_id.in_(select(CredentialAsset.source_job_id).where(CredentialAsset.id == asset_id)),
              task_key=literal("job:") + cast(ProvisioningJobEvent.job_id, String)),
    ).subquery()


async def _timeline(db, asset_id, page, page_size):
    source = _timeline_source(asset_id)
    total = await db.scalar(select(func.count()).select_from(source))
    records = (await db.execute(select(source).order_by(source.c.created_at.desc(), source.c.kind, source.c.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).mappings().all()
    return _page([{**dict(item), "created_at": _iso(item["created_at"])} for item in records], total, page, page_size)


async def asset_history(db, asset_id, *, kind="timeline", page=1, page_size=25):
    if not await db.scalar(select(CredentialAsset.id).where(CredentialAsset.id == asset_id)):
        raise LookupError("成品账号不存在")
    handlers = {"deliveries": _deliveries, "receipts": _receipts, "downloads": _downloads, "repairs": _repairs, "timeline": _timeline}
    if kind not in handlers:
        raise ValueError("历史类型无效")
    return {"asset_id": asset_id, "kind": kind, **await handlers[kind](db, asset_id, page, page_size)}


async def repair_logs(db, asset_id, job_id, *, page=1, page_size=100):
    job = await db.scalar(select(RefreshJob).where(RefreshJob.id == job_id, RefreshJob.asset_id == asset_id))
    if not job:
        raise LookupError("该成品的修复任务不存在")
    events = _events(job)
    rows = []
    for index, value in enumerate(events[(page - 1) * page_size:page * page_size], start=(page - 1) * page_size + 1):
        item = value if isinstance(value, dict) else {"message": str(value)}
        rows.append({"id": item.get("id", index), "time": item.get("time"), "level": item.get("level", "info"),
                     "message": item.get("message", "")})
    incomplete = bool(events and isinstance(events[0], dict) and isinstance(events[0].get("id"), int) and events[0]["id"] > 1)
    return {"asset_id": asset_id, "job_id": job_id, "status": job.status, "history_incomplete": incomplete,
            **_page(rows, len(events), page, page_size)}
