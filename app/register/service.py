"""注册引擎数据访问层：任务/邮箱/事件/账号库（复用平台模型，新增表见 models.py）。"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models import ProvisioningJob, ProvisioningMailbox, ProvisioningJobEvent, ProvisioningBatch
from app.services.encryption import encryption_service
from app.register.models import RegisteredAccount

logger = logging.getLogger(__name__)

LEASE_MINUTES = 30
HEARTBEAT_SECONDS = 30


def _clean_message(message, limit: int = 300) -> str:
    """事件消息清洗：单行化、压缩空白、截掉堆栈/调用日志，保证终端日志整洁。"""
    text = str(message or "").strip()
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    for marker in ("Traceback", "Call log:", "  - "):
        idx = text.find(marker)
        if idx > 0:
            text = text[:idx].rstrip()
            break
    return text[:limit]


class EngineDb:
    """每个操作使用独立会话，避免长事务。"""

    def __init__(self, owner: str | None = None):
        self.owner = owner

    def _owned(self, job_id):
        conditions = [ProvisioningJob.id == job_id, ProvisioningJob.status == "processing"]
        if self.owner:
            conditions.append(ProvisioningJob.lease_owner == self.owner)
        return conditions

    async def heartbeat(self, job_id: int) -> bool:
        async with AsyncSessionLocal() as db:
            result = await db.execute(update(ProvisioningJob).where(*self._owned(job_id))
                .values(heartbeat_at=get_now(), lease_expires_at=get_now() + timedelta(minutes=LEASE_MINUTES)))
            await db.commit()
            return result.rowcount == 1

    async def _session(self):
        return AsyncSessionLocal()

    async def record_email_otp(self, job_id: int, code: str):
        if not re.fullmatch(r"[0-9]{4,10}", str(code)):
            return
        async with AsyncSessionLocal() as db:
            await db.execute(update(ProvisioningJob).where(*self._owned(job_id)).values(
                email_otp_encrypted=encryption_service.encrypt_token(str(code)), email_otp_received_at=get_now(),
                email_otp_expires_at=get_now()+timedelta(minutes=5)))
            await db.commit()

    async def clear_expired_otp(self):
        async with AsyncSessionLocal() as db:
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.email_otp_encrypted.is_not(None),
                ProvisioningJob.email_otp_expires_at <= get_now()).values(email_otp_encrypted=None,
                updated_at=ProvisioningJob.updated_at))
            await db.commit()

    # ---------- 任务拾取与租约 ----------

    async def pick_queued_jobs(self, limit: int = 5) -> list[dict]:
        """拾取待执行或到期重试任务；中断任务转人工核对，避免重复注册。"""
        now = get_now()
        out = []
        from sqlalchemy import func
        from sqlalchemy.orm import aliased
        running_job=aliased(ProvisioningJob)
        batch_running=select(func.count(running_job.id)).where(running_job.execution_batch_id==ProvisioningBatch.id,
            running_job.status=="processing").correlate(ProvisioningBatch).scalar_subquery()
        async with AsyncSessionLocal() as db:
            interrupted = select(ProvisioningJob.mailbox_id).where(ProvisioningJob.status == "processing",
                (ProvisioningJob.lease_expires_at.is_(None)) | (ProvisioningJob.lease_expires_at < now))
            # 全自动：租约过期的中断任务直接排队重试，不转人工。
            await db.execute(update(ProvisioningMailbox).where(ProvisioningMailbox.id.in_(interrupted),
                ProvisioningMailbox.status != "consumed").values(status="processing",
                last_error_code="INTERRUPTED", last_error_message="任务中断，已自动重排"))
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.status == "processing",
                (ProvisioningJob.lease_expires_at.is_(None)) | (ProvisioningJob.lease_expires_at < now),
                ProvisioningJob.attempt_count < ProvisioningJob.max_attempts)
                .values(status="retryable_failed", error_code="INTERRUPTED",
                        error_message="任务中断，已自动重排", next_retry_at=None,
                        lease_owner=None, lease_expires_at=None))
            # 次数已用尽的才终止。
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.status == "processing",
                (ProvisioningJob.lease_expires_at.is_(None)) | (ProvisioningJob.lease_expires_at < now),
                ProvisioningJob.attempt_count >= ProvisioningJob.max_attempts)
                .values(status="permanent_failed", error_code="INTERRUPTED",
                        error_message="任务中断且重试次数已用尽",
                        lease_owner=None, lease_expires_at=None))
            await db.commit()
            rows = (await db.execute(
                select(ProvisioningJob)
                .where(
                    ProvisioningJob.attempt_count < ProvisioningJob.max_attempts,
                    (ProvisioningJob.execution_batch_id.is_(None)) | select(ProvisioningBatch.id).where(
                        ProvisioningBatch.id==ProvisioningJob.execution_batch_id,ProvisioningBatch.state=="active",
                        batch_running<ProvisioningBatch.concurrency,
                        (ProvisioningBatch.next_dispatch_at.is_(None)) | (ProvisioningBatch.next_dispatch_at<=now)).exists(),
                    (ProvisioningJob.status.in_(("queued", "retryable_failed"))
                     & ((ProvisioningJob.next_retry_at.is_(None)) | (ProvisioningJob.next_retry_at <= now)))
                    ,
                )
                .order_by(ProvisioningJob.id)
                .limit(limit)
            )).scalars().all()
            for job in rows:
                await db.refresh(job, ["mailbox"])
                mailbox = job.mailbox
                batch = await db.get(ProvisioningBatch,job.execution_batch_id) if job.execution_batch_id else None
                out.append({
                    "job_id": job.id,
                    "public_job_id": job.public_job_id,
                    "mailbox_id": job.mailbox_id,
                    "email": mailbox.email_normalized,
                    "verification_url": encryption_service.decrypt_token(mailbox.verification_url_encrypted),
                    "attempt_count": job.attempt_count,
                    "max_attempts": job.max_attempts,
                    "runtime_config_encrypted": job.runtime_config_encrypted,
                    "execution_batch_id":job.execution_batch_id,"goal":batch.goal if batch else "authorize",
                    "seat_type":batch.seat_type if batch else None,
                    "pause_on_manual":batch.pause_on_manual if batch else False,
                })
        return out

    async def lease_job(self, job_id: int, owner: str, *, legacy_limit: int | None = None) -> bool:
        """抢占租约；返回是否成功（失败说明被其他实例占用）。"""
        now = get_now()
        expires = now + timedelta(minutes=LEASE_MINUTES)
        async with AsyncSessionLocal() as db:
            from sqlalchemy import func
            from sqlalchemy.orm import aliased
            target=await db.get(ProvisioningJob,job_id)
            if target is None:
                return False
            if target.execution_batch_id:
                batch=await db.get(ProvisioningBatch,target.execution_batch_id)
                active=select(func.count(ProvisioningJob.id)).where(ProvisioningJob.execution_batch_id==batch.id,
                    ProvisioningJob.status=="processing").scalar_subquery()
                gate=await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==batch.id,ProvisioningBatch.state=="active",
                    (ProvisioningBatch.next_dispatch_at.is_(None)) | (ProvisioningBatch.next_dispatch_at<=now),active<ProvisioningBatch.concurrency)
                    .values(next_dispatch_at=now+timedelta(seconds=batch.start_interval)))
                if gate.rowcount!=1:
                    await db.rollback()
                    return False
            all_running=aliased(ProvisioningJob)
            legacy_conditions=[select(func.count(all_running.id)).where(all_running.status=="processing").scalar_subquery()<20]
            if not target.execution_batch_id and legacy_limit is not None:
                alias=aliased(ProvisioningJob)
                active=select(func.count(alias.id)).where(alias.execution_batch_id.is_(None),alias.status=="processing").scalar_subquery()
                legacy_conditions.append(active<legacy_limit)
            res = await db.execute(update(ProvisioningJob)
                                   .where(ProvisioningJob.id == job_id,
                                          *legacy_conditions,
                                          ProvisioningJob.attempt_count < ProvisioningJob.max_attempts,
                                          ProvisioningJob.status.in_(("queued", "retryable_failed")),
                                          (ProvisioningJob.next_retry_at.is_(None)) | (ProvisioningJob.next_retry_at <= now))
                                   .values(status="processing", lease_owner=owner,
                                           lease_expires_at=expires, started_at=now,
                                           heartbeat_at=now, attempt_count=ProvisioningJob.attempt_count + 1,
                                           email_otp_encrypted=None, email_otp_received_at=None, email_otp_expires_at=None))
            if res.rowcount:
                await db.commit()
            else:
                await db.rollback()
            return res.rowcount > 0

    async def set_mailbox_status(self, mailbox_id: int, status: str, *, error_code: str = "",
                                 error_message: str = "") -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(update(ProvisioningMailbox)
                             .where(ProvisioningMailbox.id == mailbox_id)
                             .values(status=status, last_error_code=error_code or None,
                                     last_error_message=(error_message or "")[:500] or None))
            await db.commit()

    async def mark_job_stage(self, job_id: int, stage: str) -> None:
        async with AsyncSessionLocal() as db:
            result = await db.execute(update(ProvisioningJob).where(*self._owned(job_id))
                             .values(stage=stage, heartbeat_at=get_now()))
            if result.rowcount != 1:
                await db.rollback()
                raise RuntimeError("任务已暂停或租约已变化")
            await db.commit()

    async def complete_job(self, job_id: int, account_id: int | None = None,
                           asset_id: int | None = None) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(update(ProvisioningJob)
                             .where(*self._owned(job_id))
                             .values(status="completed", stage="completed",
                                     finished_at=get_now(), heartbeat_at=get_now(),
                                     result_asset_id=asset_id, error_code=None, error_message=None,
                                     lease_owner=None, lease_expires_at=None))
            await db.commit()

    async def defer_workspace(self, job_id: int, seat_type: str) -> None:
        """Retain the registered account and retry its workspace stage in one minute."""
        message = "等待高级席位" if seat_type == "premium" else "等待标准席位"
        async with AsyncSessionLocal() as db:
            job = await db.scalar(select(ProvisioningJob).where(*self._owned(job_id)))
            if job is None:
                return
            job.status = "retryable_failed"
            job.stage = "workspace"
            job.action = message
            job.error_code = "WAITING_SEAT"
            job.error_message = message + "，每 60 秒自动核验后继续"
            job.next_retry_at = get_now() + timedelta(seconds=60)
            # A capacity wait is not a registration/OAuth failure or another try.
            job.attempt_count = max(0, job.attempt_count - 1)
            job.finished_at = None
            job.heartbeat_at = get_now()
            job.lease_owner = None
            job.lease_expires_at = None
            await db.commit()

    async def fail_job(self, job_id: int, *, retryable: bool, error_code: str,
                       error_message: str, retry_delay_seconds: int = 60,
                       release_mailbox: bool = False, mailbox_id: int | None = None) -> None:
        """失败按已领取的尝试次数决定重试；交互验证和中断转人工核对。"""
        now = get_now()
        next_retry = now + timedelta(seconds=retry_delay_seconds) if retryable else None
        status = "retryable_failed" if retryable else "permanent_failed"
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(ProvisioningJob).where(*self._owned(job_id)))
            job = res.scalar_one_or_none()
            if job is None:
                return
            job.status = status
            job.stage = job.stage or "register"
            job.next_retry_at = next_retry
            job.error_code = (error_code or "")[:128] or None
            job.error_message = (error_message or "")[:500] or None
            job.heartbeat_at = now
            if retryable and job.attempt_count >= job.max_attempts:
                job.status = "permanent_failed"
                job.next_retry_at = None
                retryable = False
            if not retryable:
                job.finished_at = now
            # 全自动运行：接码/授权类失败一律走正常重试，不再转人工。
            # 仅 WORKSPACE_PENDING 例外——该状态表示账号已产出并涉及远端工作区，
            # 自动重跑会改动远端交付结果，必须由人工在工作台继续。
            if error_code == "WORKSPACE_PENDING":
                job.status = "manual_required"
                job.next_retry_at = None
            elif error_code in {"CAPTCHA_REQUIRED", "SMS_PENDING", "SMS_UNAVAILABLE",
                                "SMS_BUDGET", "OAUTH_PENDING", "EMAIL_OTP_REQUIRED",
                                "INTERRUPTED"}:
                # 这些是可自愈的失败（接码被拒、授权步骤漂移、任务中断等），
                # 只要重试次数未用尽就继续自动重跑。
                if job.attempt_count < job.max_attempts:
                    job.status = "retryable_failed"
                    job.next_retry_at = now + timedelta(seconds=retry_delay_seconds)
                    job.finished_at = None
                else:
                    job.status = "permanent_failed"
                    job.next_retry_at = None
                    job.finished_at = now
            job.lease_owner = None
            job.lease_expires_at = None
            await db.commit()
        if release_mailbox and mailbox_id:
            # 释放邮箱回池，等待下一轮注册任务再次使用
            # 全自动：邮箱回到待用状态，供后续重试直接复用。
            await self.set_mailbox_status(mailbox_id, "pending", error_code=error_code,
                                          error_message="上一轮未完成，已自动放回池中")

    async def add_event(self, job_id: int, level: str, stage: str, status: str, message: str) -> None:
        """写事件日志，并把最新消息同步为任务的「当前动作」（前端实时显示）。"""
        cleaned = _clean_message(message)
        async with AsyncSessionLocal() as db:
            db.add(ProvisioningJobEvent(job_id=job_id, level=level, stage=stage,
                                        status=status, message=cleaned))
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.id == job_id, ProvisioningJob.status == "processing")
                             .values(action=cleaned[:200], heartbeat_at=get_now()))
            await db.commit()

    # ---------- 账号库 ----------

    async def save_account(self, job_id: int, mailbox_id: int, tokens: dict,
                           verification_url: str = "", goal: str = "authorize") -> int:
        """Preserve registered accounts; complete only after OAuth credentials persist."""
        from app.register.credentials import apply_credentials
        async with AsyncSessionLocal() as db:
            job = await db.scalar(select(ProvisioningJob).where(*self._owned(job_id)))
            if job is None:
                raise RuntimeError("任务已暂停或租约已变化，账号结果未覆盖")
            if not tokens.get("email") or not tokens.get("access_token"):
                raise ValueError("账号结果不完整，不能标记生产完成")
            existing = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.email == tokens["email"].strip().lower()))
            if existing is not None:
                if existing.source_job_id != job_id:
                    raise ValueError("账号已存在于其他来源任务，需人工核对")
            row = existing or RegisteredAccount(
                email=tokens["email"].strip().lower(),
                chatgpt_password=tokens.get("password") if tokens.get("password_set") else None,
                account_id=tokens.get("account_id"),
                chatgpt_account_id=tokens.get("chatgpt_account_id"),
                organization_id=tokens.get("organization_id"),
                device_id=tokens.get("device_id"),
                verification_url_encrypted=(
                    encryption_service.encrypt_token(verification_url) if verification_url else None),
                sms_verified=tokens.get("sms_verified") or "none",
                phone_number=(tokens.get("phone") or "").strip() or None,
                password_set="1" if tokens.get("password_set") else "0",
                join_status="none",
                sell_status="pending",
                source_job_id=job_id,
            )
            complete = apply_credentials(row, tokens)
            db.add(row)
            await db.flush()
            account_id = row.id
            # The executing worker still has to defer/retry an incomplete OAuth
            # stage. Keep its lease until that outcome is recorded atomically;
            # clearing it here made the worker's fail_job() a silent no-op.
            continuation = goal != "register" and (not complete or goal == "deliver")
            finished = complete or goal=="register"
            job.status = "processing" if continuation else "completed" if finished else "manual_required"
            job.stage = "workspace" if complete and goal == "deliver" else "completed" if finished else "oauth"
            job.finished_at = get_now()
            job.heartbeat_at = get_now()
            if not continuation:
                job.lease_owner = None
                job.lease_expires_at = None
            else:
                job.finished_at = None
            job.error_code = None if finished else "OAUTH_PENDING"
            job.error_message = None if finished else row.oauth_error
            job.action = "待加入工作区" if complete and goal == "deliver" else "账号注册完成" if goal=="register" else "RT 已保存，授权完成" if complete else "账号已注册，待补授权"
            job.next_retry_at = None
            await db.execute(update(ProvisioningMailbox).where(ProvisioningMailbox.id == mailbox_id).values(
                status="consumed", attempt_count=job.attempt_count, last_error_code=None, last_error_message=None))
            await db.commit()
        return account_id


def get_now():
    from app.utils.time_utils import get_now as _get_now
    return _get_now()
