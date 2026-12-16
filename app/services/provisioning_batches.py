"""Immutable batch settings, dispatch gates and conservative SMS budget holds."""
import asyncio
import hashlib
import json
import secrets
from decimal import Decimal, ROUND_CEILING
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update, func, or_
from app.database import AsyncSessionLocal
from app.models import ProvisioningBatch, ProvisioningJob, ProvisioningMailbox, ProvisioningSmsCharge
from app.services.encryption import encryption_service
from app.services.production_config import ProductionConfig, load_config
from app.utils.time_utils import get_now


class BatchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: int = Field(ge=1,le=500)
    batch_id: str = Field(default="",max_length=64)
    goal: Literal["register","authorize","deliver"] = "authorize"
    seat_type: Literal["standard","premium"] = "standard"
    mode: Literal["serial","parallel"] = "serial"
    concurrency: int = Field(default=1,ge=1,le=20)
    start_interval: int = Field(default=0,ge=0,le=3600)
    proxy_mode: Literal["inherit","direct","static","dynamic"] = "inherit"
    sms_platform: Literal["inherit","disabled","smsbower","herosms"] = "inherit"
    sms_max_price: float | None = Field(default=None,gt=0,le=1000,allow_inf_nan=False)
    sms_budget: float | None = Field(default=None,gt=0,le=100000,allow_inf_nan=False)
    max_attempts: int = Field(default=3,ge=1,le=10)
    retry_delay: int = Field(default=30,ge=5,le=3600)
    pause_on_manual: bool = True


def units(value):
    return int((Decimal(str(value))*10000).to_integral_value(rounding=ROUND_CEILING))


async def create_batch(db, payload, request_key):
    from app.services.json_delivery import JsonDeliveryService, JsonDeliveryError
    options = BatchOptions.model_validate(payload)
    fingerprint = hashlib.sha256(options.model_dump_json().encode()).hexdigest()
    if not request_key or len(request_key)>128:
        raise ValueError("请求标识不正确")
    existing = await db.scalar(select(ProvisioningBatch).where(ProvisioningBatch.request_key==request_key))
    if existing:
        if existing.request_fingerprint != fingerprint:
            raise ValueError("同一请求标识不能创建不同批次")
        return existing
    config,_ = await load_config(db)
    if config.executor != "browser":
        raise ValueError("执行器尚未启用，请先在工作台运行配置中启用浏览器执行器")
    values = config.model_dump()
    values.update(concurrency=1 if options.mode=="serial" else options.concurrency,
                  max_attempts=options.max_attempts,retry_delay=options.retry_delay)
    if options.proxy_mode != "inherit":
        values["proxy_mode"] = options.proxy_mode
    if options.sms_platform != "inherit":
        if options.sms_platform not in {"disabled",config.sms_platform}:
            raise ValueError("该接码通道尚未保存配置，请先保存后再选择")
        values["sms_platform"] = options.sms_platform
    for name in ("sms_max_price","sms_budget"):
        if getattr(options,name) is not None:
            values[name] = getattr(options,name)
    if values["sms_platform"] != "disabled" and not values["sms_budget"]:
        values["sms_budget"] = units(values["sms_max_price"]) * options.quantity * options.max_attempts / 10000
    config = ProductionConfig.model_validate(values)
    if config.sms_platform == "custom":
        raise ValueError("当前执行器尚不支持自定义接码通道，请使用已支持通道")
    # Production can queue while seats are full. The join stage checks live official
    # capacity and resumes automatically; historical WorkspacePool counters are not
    # an admission gate and never fabricate or reserve provider capacity.
    batch = ProvisioningBatch(public_id=secrets.token_hex(16),request_key=request_key,request_fingerprint=fingerprint,
        quantity=options.quantity,goal=options.goal,seat_type=options.seat_type if options.goal=="deliver" else None,
        mode=options.mode,concurrency=config.concurrency,start_interval=options.start_interval,state="active",pause_on_manual=options.pause_on_manual,
        sms_budget_units=units(config.sms_budget) if config.sms_platform!="disabled" else 0,sms_allocated_units=0)
    db.add(batch)
    from sqlalchemy.exc import IntegrityError
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        existing=await db.scalar(select(ProvisioningBatch).where(ProvisioningBatch.request_key==request_key))
        if existing and existing.request_fingerprint==fingerprint:
            return existing
        raise ValueError("批次创建状态已变化，请刷新后重试")
    await JsonDeliveryService().create_jobs(db,quantity=options.quantity,batch_id=options.batch_id or None,
        execution_batch_id=batch.id,snapshot=(encryption_service.encrypt_token(config.model_dump_json()),config.max_attempts))
    await db.commit()
    return batch


async def list_batches(db, limit=50, offset=0):
    rows=(await db.scalars(select(ProvisioningBatch).order_by(ProvisioningBatch.id.desc()).offset(offset).limit(limit))).all()
    counts={}
    if rows:
        for bid,state,count in (await db.execute(select(ProvisioningJob.execution_batch_id,ProvisioningJob.status,func.count())
            .where(ProvisioningJob.execution_batch_id.in_([row.id for row in rows])).group_by(ProvisioningJob.execution_batch_id,ProvisioningJob.status))).all():
            counts.setdefault(bid,{})[state]=count
    result=[]
    for row in rows:
        stats=counts.get(row.id,{})
        status=row.state
        if status=="active":
            status="running" if stats.get("processing") else "queued" if stats.get("queued") or stats.get("retryable_failed") else "completed" if stats.get("completed",0)==row.quantity else "manual_required"
        result.append({"id":row.id,"public_id":row.public_id,"quantity":row.quantity,"goal":row.goal,"mode":row.mode,
            "concurrency":row.concurrency,"start_interval":row.start_interval,"state":row.state,"status":status,
            "pause_reason":row.pause_reason,
            "completed":stats.get("completed",0),"processing":stats.get("processing",0),"counts":stats,
            "sms_budget":row.sms_budget_units/10000,"sms_allocated":row.sms_allocated_units/10000,
            "created_at":row.created_at.isoformat()})
    return result


async def control_batch(db, batch_id, action):
    if action not in {"pause","resume","cancel"}:
        raise ValueError("批次操作不正确")
    row=await db.get(ProvisioningBatch,batch_id)
    if row is None:
        raise ValueError("批次不存在")
    if action == "resume" and row.state == "cancelled":
        # 重新启动已取消批次：恢复派发，并把被取消的任务重新入队
        row.state = "active"
        row.pause_reason = None
        row.next_dispatch_at = get_now()
        cancelled_jobs = (await db.scalars(select(ProvisioningJob).where(
            ProvisioningJob.execution_batch_id == batch_id,
            or_(
                (ProvisioningJob.status == "paused") & (ProvisioningJob.error_code == "BATCH_CANCELLED"),
                (ProvisioningJob.status == "manual_required") & (ProvisioningJob.error_code == "INTERRUPTED"),
            )))).all()
        for job in cancelled_jobs:
            job.status = "queued"
            job.stage = "queued"
            job.error_code = None
            job.error_message = None
            job.finished_at = None
            job.attempt_count = 0
            job.action = "批次重新启动，等待派发"
            mailbox = await db.get(ProvisioningMailbox, job.mailbox_id)
            if mailbox and mailbox.status == "pending":
                mailbox.status = "queued"
        await db.commit()
        return
    if row.state == "cancelled":
        raise ValueError("批次不存在或已取消")
    row.state={"pause":"paused","resume":"active","cancel":"cancelled"}[action]
    row.pause_reason=None if action=="resume" else "管理员暂停派发" if action=="pause" else "管理员取消未开始任务"
    if action=="cancel":
        untouched=(await db.scalars(select(ProvisioningJob).where(ProvisioningJob.execution_batch_id==batch_id,
            ProvisioningJob.status=="queued",ProvisioningJob.attempt_count==0))).all()
        for job in untouched:
            job.status,job.error_code,job.action="paused","BATCH_CANCELLED","批次已取消，未执行"
            await db.execute(update(ProvisioningMailbox).where(ProvisioningMailbox.id==job.mailbox_id,
                ProvisioningMailbox.status=="queued").values(status="pending"))
        await db.execute(update(ProvisioningJob).where(ProvisioningJob.execution_batch_id==batch_id,
            ProvisioningJob.status.in_(("queued","retryable_failed"))).values(status="paused",error_code="BATCH_CANCELLED",action="批次已取消"))
    await db.commit()


class SmsBudget:
    def __init__(self, job):
        self.job=job
        self.loop=asyncio.get_running_loop()

    def call(self, method, *args):
        from app.register.browser import BrowserError
        try:
            return asyncio.run_coroutine_threadsafe(method(*args),self.loop).result(timeout=30)
        except BrowserError:
            raise
        except Exception as exc:
            raise BrowserError("SMS_BUDGET","接码预算状态未确认，请核对后继续；未自动放行后续申请") from exc

    async def reserve(self, maximum):
        from app.register.browser import BrowserError
        async with AsyncSessionLocal() as db:
            conditions=[ProvisioningJob.id==self.job["job_id"],ProvisioningJob.execution_batch_id==self.job.get("execution_batch_id"),
                ProvisioningJob.status=="processing",ProvisioningJob.attempt_count==self.job["attempt_count"],ProvisioningJob.lease_expires_at>get_now()]
            if self.job.get("lease_owner"):
                conditions.append(ProvisioningJob.lease_owner==self.job["lease_owner"])
            if not await db.scalar(select(ProvisioningJob.id).where(*conditions)):
                raise BrowserError("SMS_BUDGET","当前任务已停止或执行权已变化，未申请号码")
            existing=await db.scalar(select(ProvisioningSmsCharge.id).where(ProvisioningSmsCharge.job_id==self.job["job_id"],
                ProvisioningSmsCharge.attempt==self.job["attempt_count"]))
            if existing:
                raise BrowserError("SMS_BUDGET","本次执行已有接码预算记录，需核对后再操作")
            amount=units(maximum)
            batch_id=self.job.get("execution_batch_id")
            result=await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==batch_id,
                ProvisioningBatch.sms_allocated_units+amount<=ProvisioningBatch.sms_budget_units)
                .values(sms_allocated_units=ProvisioningBatch.sms_allocated_units+amount))
            if amount<=0 or result.rowcount!=1:
                await db.rollback()
                raise BrowserError("SMS_BUDGET","本批接码预算不足或批次已取消，未申请号码")
            db.add(ProvisioningSmsCharge(batch_id=batch_id,job_id=self.job["job_id"],attempt=self.job["attempt_count"],amount_units=amount,status="held"))
            await db.commit()

    async def update(self, status, activation_id=None):
        async with AsyncSessionLocal() as db:
            row=await db.scalar(select(ProvisioningSmsCharge).where(ProvisioningSmsCharge.job_id==self.job["job_id"],
                ProvisioningSmsCharge.attempt==self.job["attempt_count"]))
            if row is None or row.status=="refunded":
                return
            values={"status":status}
            if activation_id:
                values["activation_encrypted"]=encryption_service.encrypt_token(str(activation_id))
            changed=await db.execute(update(ProvisioningSmsCharge).where(ProvisioningSmsCharge.id==row.id,
                ProvisioningSmsCharge.status!="refunded").values(**values))
            if changed.rowcount!=1:
                await db.rollback()
                return
            if status=="refunded":
                await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==row.batch_id)
                    .values(sms_allocated_units=ProvisioningBatch.sms_allocated_units-row.amount_units))
            await db.commit()
