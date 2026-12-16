"""Card-authorized refresh of the exact delivered account; no inventory reassignment."""
import secrets

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models import AgentCodeAllocation, AgentOrder, AgentOrderItem, CardProduct, CredentialAsset, CredentialDeliveryRecord, CustomerActionReceipt, RedemptionCode
from app.register.models import RefreshJob
from app.services import customer_confirmation as confirmation
from app.services.lifecycle_lock import lock_code_lifecycle
from app.utils.redaction import fingerprint
from app.utils.time_utils import get_now


def normalize_code(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 128:
        raise HTTPException(422, "请输入完整卡密")
    return value.strip()


async def resolve_delivery(db, record_id, *, asset_id=None):
    record = await db.get(CredentialDeliveryRecord, record_id, populate_existing=True)
    if not record or record.status != "delivered" or not record.delivered_at or record.revoked_at:
        raise HTTPException(409, "该卡密尚未完成 JSON 交付，或交付已撤销")
    code = await db.get(RedemptionCode, record.redemption_code_id, populate_existing=True)
    if not code or code.delivery_mode_snapshot != "json" or code.status not in {"used", "warranty_active"}:
        raise HTTPException(409, "卡密权益已失效或不属于已交付的 JSON 订单")
    deadline = code.absolute_expires_at or code.valid_until_at
    if deadline and deadline <= get_now():
        raise HTTPException(409, "该卡密订单已到期，不能刷新 JSON")
    asset = await db.get(CredentialAsset, record.asset_id, populate_existing=True)
    if not asset or asset.status != "delivered" or (asset_id is not None and asset.id != asset_id):
        raise HTTPException(409, "订单交付账号已变化或暂不可用，请联系售后")
    allocation = await db.scalar(select(AgentCodeAllocation).where(AgentCodeAllocation.redemption_code_id == code.id))
    if allocation and allocation.status not in {"allocated", "redeemed"}:
        raise HTTPException(409, "该订单卡密已退款或结束，不能刷新 JSON")
    order_id = record.order_id
    if allocation:
        item = await db.get(AgentOrderItem, allocation.order_item_id)
        if not item or (order_id is not None and order_id != item.order_id):
            raise HTTPException(409, "订单关联信息异常，请联系售后")
        order_id = item.order_id
    if order_id:
        order = await db.get(AgentOrder, order_id, populate_existing=True)
        if not order or order.status not in {"paid", "completed"}:
            raise HTTPException(409, "订单已退款、取消或尚未支付，不能刷新 JSON")
        if order.refunded_amount and order.refunded_amount >= order.total_amount:
            raise HTTPException(409, "订单已全额退款，不能刷新 JSON")
    return record, code, asset, order_id


async def lookup(db, raw_code, *, request=None, download_token=None):
    value = normalize_code(raw_code)
    code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == value).execution_options(populate_existing=True))
    if not code:
        raise HTTPException(404, "卡密无效或没有可核对的 JSON 订单")
    if code.delivery_mode_snapshot != "json":
        raise HTTPException(409, "这张卡密是邮箱邀请套餐，请前往质保查询处理，不提供 JSON 提取")
    # Ignore historical revoked/failed rows and resolve the latest completed
    # delivery for this card, otherwise a valid card may appear unavailable.
    record = await db.scalar(
        select(CredentialDeliveryRecord)
        .where(
            CredentialDeliveryRecord.redemption_code_id == code.id,
            CredentialDeliveryRecord.status == "delivered",
            CredentialDeliveryRecord.delivered_at.is_not(None),
            CredentialDeliveryRecord.revoked_at.is_(None),
        )
        .order_by(CredentialDeliveryRecord.delivered_at.desc(), CredentialDeliveryRecord.id.desc())
        .limit(1)
    )
    if record is None:
        raise HTTPException(409, "该卡密尚未交付 JSON，请先完成兑换和下载")
    record, code, asset, order_id = await resolve_delivery(db, record.id)
    from app.services.json_redownload import require_delivery_owner
    await require_delivery_owner(db, record, code, request, download_token)
    product = await db.get(CardProduct, code.product_id) if code.product_id else None
    return {"action":"repair_json", "redemption_code_id":code.id, "delivery_id":record.id, "asset_id":asset.id,
        "email":asset.email_normalized, "product_id":code.product_id,
        "product_name":product.name if product else "Team JSON", "order_no":f"ORD-{order_id:08d}" if order_id else "卡密直接交付",
        "order_id":order_id, "code_hint":"****" + code.code[-4:], "code_fingerprint":fingerprint(value, purpose="repair-card"),
        "delivered_at":record.delivered_at.isoformat(), "valid_until":str(code.absolute_expires_at or code.valid_until_at or ""),
        "seat_type":asset.seat_type or code.seat_type}


async def available_job(db, subject):
    active = await db.scalar(select(RefreshJob).where(RefreshJob.asset_id == subject["asset_id"], RefreshJob.status.in_(("pending", "running"))))
    if active:
        if active.delivery_id != subject["delivery_id"]:
            raise HTTPException(409, "该账号已有后台处理任务，请稍后重新核对")
        return active
    completed = await db.scalar(select(RefreshJob).where(RefreshJob.asset_id == subject["asset_id"],
        RefreshJob.delivery_id == subject["delivery_id"], RefreshJob.status == "completed",
        RefreshJob.download_token_hash.is_not(None), RefreshJob.download_token_consumed_at.is_(None),
        RefreshJob.download_token_expires_at > get_now()).order_by(RefreshJob.id.desc()).limit(1))
    from app.register.refresh import has_current_download_token
    return completed if completed and has_current_download_token(completed) else None


def descriptor(job):
    from app.register.refresh import task_access_token
    return {"task_uuid":job.task_uuid,"asset_id":job.asset_id,"access_token":task_access_token(job),"status":job.status}


async def confirm(db, request, data):
    code = normalize_code(data.get("code"))
    async with lock_code_lifecycle(code):
        subject = await lookup(db, code, request=request, download_token=data.get("download_token"))
        claim = confirmation.validate(subject, data.get("confirmation_token"), data.get("accepted"))
        previous = await db.scalar(select(CustomerActionReceipt).where(CustomerActionReceipt.nonce == claim["nonce"]))
        if previous:
            if previous.action != "repair_json" or previous.subject_json != confirmation.canonical(subject) or not previous.repair_job_id:
                raise HTTPException(409, "本次确认已提交，请重新核对结果")
            job = await db.get(RefreshJob, previous.repair_job_id)
            if not job or job.delivery_id != subject["delivery_id"]:
                raise HTTPException(409, "任务关联已失效，请重新核对")
            return descriptor(job), subject, previous.id
        job = await available_job(db, subject)
        if job is None:
            job = RefreshJob(task_uuid=secrets.token_hex(16),asset_id=subject["asset_id"],delivery_id=subject["delivery_id"],
                email_masked=subject["email"],status="pending",ip_hash="card")
            db.add(job)
        try:
            receipt_id = await confirmation.accept(db,request,subject,data.get("confirmation_token"),data.get("accepted"),commit=False)
            receipt = await db.get(CustomerActionReceipt,receipt_id)
            await db.flush()
            receipt.repair_job_id = job.id
            if job.status == "completed":
                receipt.outcome,receipt.message,receipt.completed_at = "succeeded","取回已完成的刷新结果",get_now()
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409,"该账号已有任务提交，请重新核对后查看") from None
        return descriptor(job), subject, receipt_id


async def finish_receipts(db, job_id, success, message):
    await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.repair_job_id == job_id,
        CustomerActionReceipt.action == "repair_json",CustomerActionReceipt.outcome == "accepted").values(
            outcome="succeeded" if success else "failed",message=message[:255],completed_at=get_now()))
