"""JSON 账号交付、库存和邮箱生产任务服务。

该服务只负责可复用的业务原语：导入来源、保存标准化 JSON、资产预留、
交付令牌和质保工单。真实供应商注册适配器可以在后续接入生产任务阶段，
不会影响已经入库的成品 JSON 交付。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import timedelta
from typing import Any, Iterable, Optional

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    AgentCodeAllocation,
    AssetReservation,
    CardProduct,
    CredentialAsset,
    CredentialDeliveryRecord,
    ProvisioningJob,
    ProvisioningJobEvent,
    ProvisioningMailbox,
    ProvisioningSmsCharge,
    RedemptionCode,
    RedemptionRecord,
    Team,
    WarrantyTicket,
)
from app.services.encryption import encryption_service
from app.register.models import RegisteredAccount
from app.services.lifecycle_lock import lock_code_lifecycle
from app.utils.time_utils import get_now

EMAIL_SOURCE_RE = re.compile(r"^\s*([^\s@]+@[^\s@]+)\s*----\s*(https?://\S+)\s*$", re.I)
VALID_ASSET_STATUSES = {"ready", "reserved", "delivered", "revoked", "expired", "quarantined"}
TERMINAL_JOB_STATUSES = {"completed", "permanent_failed", "quarantined"}


class JsonDeliveryError(Exception):
    """Expected JSON delivery rule rejection."""


def _secret() -> bytes:
    return settings.effective_encryption_key.encode("utf-8")


def _fingerprint(value: str) -> str:
    return hmac.new(_secret(), value.encode("utf-8"), hashlib.sha256).hexdigest()


def _token_hash(token: str) -> str:
    return _fingerprint("delivery-token:" + token)


def normalize_email(email: Any) -> str:
    value = str(email or "").strip().lower()
    if not value or "@" not in value or len(value) > 255:
        raise JsonDeliveryError("邮箱格式不正确")
    return value


def asset_seat_type(payload: dict, explicit: str | None = None) -> str | None:
    raw = str(explicit or payload.get("workspace_type") or payload.get("seat_type") or "").strip().lower()
    if raw in {"standard", "default"}:
        return "standard"
    if raw in {"premium", "prolite"}:
        return "premium"
    plan = str(payload.get("plan_type") or "").lower()
    return {"team_standard": "standard", "team_premium": "premium"}.get(plan)


def available_asset_conditions(seat_type: str | None = None, *, fixed_expiry=False):
    occupied = select(AssetReservation.id).where(AssetReservation.asset_id == CredentialAsset.id,
        AssetReservation.status.in_(("reserved", "consumed"))).exists()
    conditions = [CredentialAsset.status == "ready", CredentialAsset.reserved_code_id.is_(None),
                  CredentialAsset.delivered_at.is_(None), ~occupied,
                  or_(CredentialAsset.credential_expires_at.is_(None), CredentialAsset.credential_expires_at > get_now())]
    if seat_type:
        conditions.append(CredentialAsset.seat_type == seat_type)
    else:
        conditions.append(CredentialAsset.seat_type.in_(("standard", "premium")))
    if fixed_expiry:
        conditions.append(select(Team.id).where(
            Team.id == CredentialAsset.team_id, Team.account_id == CredentialAsset.workspace_account_id,
            Team.pool_type == "normal", Team.status != "deleted",
            Team.account_id.is_not(None),
        ).exists())
    return conditions


def validate_payload(payload: Any) -> dict[str, Any]:
    """校验并规范化成可交付的 JSON 对象。"""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise JsonDeliveryError("JSON 内容格式不正确") from exc
    if not isinstance(payload, dict):
        raise JsonDeliveryError("JSON 内容必须是对象")
    cleaned = dict(payload)
    if not any(cleaned.get(key) for key in ("access_token", "refresh_token", "id_token", "session_token", "token")):
        # 允许供应商使用嵌套 tokens，但必须至少有一个凭据字段。
        tokens = cleaned.get("tokens")
        if not isinstance(tokens, dict) or not any(tokens.get(key) for key in ("access_token", "refresh_token", "id_token", "session_token", "token")):
            raise JsonDeliveryError("JSON 缺少可交付的账号凭据")
    cleaned.setdefault("schema_version", 1)
    cleaned["schema_version"] = int(cleaned["schema_version"] or 1)
    return cleaned


def encrypt_payload(payload: dict[str, Any]) -> str:
    return encryption_service.encrypt_token(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def decrypt_payload(ciphertext: str) -> dict[str, Any]:
    try:
        raw = encryption_service.decrypt_token(ciphertext)
        value = json.loads(raw)
    except Exception as exc:
        raise JsonDeliveryError("JSON 资产解密失败") from exc
    if not isinstance(value, dict):
        raise JsonDeliveryError("JSON 资产内容无效")
    return value


def mask_email(email: str) -> str:
    value = str(email or "")
    if "@" not in value:
        return "***"
    local, domain = value.split("@", 1)
    return (local[:2] + "***" if len(local) > 2 else "***") + "@" + domain


def mask_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """后台预览只保留键名和脱敏值，不返回完整凭据。"""
    result: dict[str, Any] = {}
    secret_keys = {"access_token", "refresh_token", "id_token", "session_token", "token", "client_secret", "password", "chatgpt_password", "verification_url"}
    for key, value in payload.items():
        if key in secret_keys or any(part in str(key).lower() for part in ("token", "secret", "password")):
            text = str(value or "")
            result[key] = (text[:4] + "..." + text[-4:]) if len(text) > 10 else "***"
        elif isinstance(value, dict):
            result[key] = mask_payload(value)
        else:
            result[key] = value
    return result


class JsonDeliveryService:
    async def import_mailboxes(self, session: AsyncSession, text: str, *, batch_id: Optional[str] = None) -> dict[str, Any]:
        batch = (batch_id or f"MAIL-{get_now():%Y%m%d%H%M%S}-{secrets.token_hex(3).upper()}").strip()[:64]
        rows: list[dict[str, Any]] = []
        counts = {"importable": 0, "duplicate": 0, "invalid": 0}
        seen: set[str] = set()
        for line_no, raw_line in enumerate(str(text or "").splitlines(), 1):
            line = raw_line.strip()
            if not line:
                continue
            match = EMAIL_SOURCE_RE.match(line)
            if not match:
                counts["invalid"] += 1
                rows.append({"line": line_no, "value": line[:160], "status": "invalid", "reason": "格式应为邮箱----接码URL"})
                continue
            email = normalize_email(match.group(1))
            source = match.group(2)
            fingerprint = _fingerprint(email + "|" + source)
            if fingerprint in seen or (await session.scalar(select(ProvisioningMailbox.id).where(ProvisioningMailbox.source_fingerprint == fingerprint))) is not None:
                counts["duplicate"] += 1
                rows.append({"line": line_no, "email": email, "status": "duplicate", "reason": "邮箱来源已导入"})
                continue
            seen.add(fingerprint)
            mailbox = ProvisioningMailbox(
                email_normalized=email,
                verification_url_encrypted=encryption_service.encrypt_token(source),
                source_fingerprint=fingerprint,
                batch_id=batch,
                status="pending",
            )
            session.add(mailbox)
            await session.flush()
            counts["importable"] += 1
            rows.append({"line": line_no, "email": email, "status": "importable"})
        await session.commit()
        return {
            "success": True, "batch_id": batch, "counts": counts, "rows": rows,
            "message": f"已导入 {counts['importable']} 条邮箱，跳过 {counts['duplicate']} 条重复来源，{counts['invalid']} 条格式无效",
        }

    def record_job_event(self, session: AsyncSession, job: ProvisioningJob, message: str, *, level: str = "INFO") -> None:
        session.add(ProvisioningJobEvent(
            job_id=job.id, level=level, stage=job.stage, status=job.status, message=message[:1024],
        ))

    @staticmethod
    def available_mailboxes():
        from sqlalchemy.orm import aliased
        other = aliased(ProvisioningMailbox)
        # Only mailboxes with an in-flight (non-terminal) job are occupied:
        # a failed registration releases the source back into the pool so the
        # same mailbox can be re-registered in a later batch.
        used = select(ProvisioningJob.id).join(other,other.id==ProvisioningJob.mailbox_id).where(
            other.email_normalized==ProvisioningMailbox.email_normalized,
            ProvisioningJob.status.in_(("queued","processing","retryable_failed","paused","manual_required"))).correlate(ProvisioningMailbox)
        first = select(func.min(other.id)).where(other.email_normalized==ProvisioningMailbox.email_normalized,
            other.status=="pending").correlate(ProvisioningMailbox).scalar_subquery()
        return select(ProvisioningMailbox).where(
            ProvisioningMailbox.status == "pending",
            or_(ProvisioningMailbox.last_error_code.is_(None),ProvisioningMailbox.last_error_code!="TASK_DELETED"),
            ProvisioningMailbox.id == first, ~used.exists(),
            ~select(RegisteredAccount.id).where(RegisteredAccount.email==ProvisioningMailbox.email_normalized).exists(),
            ~select(CredentialAsset.id).where(CredentialAsset.email_normalized==ProvisioningMailbox.email_normalized).exists(),
        )

    async def create_jobs(self, session: AsyncSession, *, quantity: int, batch_id: str | None = None,
                          execution_batch_id: int | None = None, snapshot=None) -> list[int]:
        from app.services.production_config import snapshot_config

        if not 1 <= quantity <= 500:
            raise JsonDeliveryError("每次可创建 1 至 500 条任务")
        stmt = self.available_mailboxes()
        if batch_id:
            stmt = stmt.where(ProvisioningMailbox.batch_id == batch_id)
        mailboxes = list((await session.execute(stmt.order_by(ProvisioningMailbox.id).limit(quantity))).scalars())
        if len(mailboxes) < quantity:
            raise JsonDeliveryError(f"可用邮箱不足，当前范围仅剩 {len(mailboxes)} 条")
        config_snapshot, max_attempts = snapshot or await snapshot_config(session)
        job_ids = []
        for mailbox in mailboxes:
            # Claim each source conditionally so concurrent submissions cannot queue it twice.
            claimed = await session.execute(
                update(ProvisioningMailbox)
                .where(ProvisioningMailbox.id == mailbox.id, ProvisioningMailbox.status == "pending")
                .values(status="queued")
            )
            if claimed.rowcount != 1:
                raise JsonDeliveryError("部分邮箱已被其他任务使用，请刷新后重试")
            job = ProvisioningJob(public_job_id=secrets.token_hex(16), mailbox_id=mailbox.id, execution_batch_id=execution_batch_id,
                status="queued", stage="queued", runtime_config_encrypted=config_snapshot, max_attempts=max_attempts)
            session.add(job)
            await session.flush()
            self.record_job_event(session, job, "从邮箱池创建注册任务")
            job_ids.append(job.id)
        return job_ids

    async def list_mailboxes(self, session: AsyncSession, limit: int = 100) -> list[dict[str, Any]]:
        result = await session.execute(select(ProvisioningMailbox).order_by(ProvisioningMailbox.created_at.desc()).limit(limit))
        return [{"id": row.id, "email": row.email_normalized, "batch_id": row.batch_id, "status": row.status, "attempt_count": row.attempt_count, "error": row.last_error_message, "created_at": row.created_at} for row in result.scalars().all()]

    async def _lock_mailbox(self, session: AsyncSession, mailbox_id: int) -> ProvisioningMailbox:
        locked = await session.execute(update(ProvisioningMailbox).where(
            ProvisioningMailbox.id == mailbox_id,
        ).values(updated_at=ProvisioningMailbox.updated_at))
        if locked.rowcount != 1:
            raise JsonDeliveryError("邮箱来源不存在")
        return await session.get(ProvisioningMailbox, mailbox_id, populate_existing=True)

    @staticmethod
    def job_delete_reason(job: ProvisioningJob, has_asset: bool = False) -> str:
        if job.status == "processing" or (job.lease_owner and job.lease_expires_at and job.lease_expires_at > get_now()):
            return "任务正在执行，请先暂停并等待执行器释放后再删除"
        if job.status == "completed" or job.result_asset_id is not None or has_asset:
            return "任务已关联账号库存，不能删除账号来源记录"
        return ""

    async def update_mailbox(
        self,
        session: AsyncSession,
        mailbox_id: int,
        *,
        email: Optional[str] = None,
        verification_url: Optional[str] = None,
        status: Optional[str] = None,
        batch_id: Optional[str] = None,
    ) -> ProvisioningMailbox:
        mailbox = await self._lock_mailbox(session, mailbox_id)

        normalized_email = normalize_email(email or mailbox.email_normalized)
        source_url = str(verification_url or "").strip()
        if source_url and not re.match(r"^https?://\S+$", source_url, re.I):
            raise JsonDeliveryError("接码 URL 格式不正确")

        jobs = list((await session.execute(select(ProvisioningJob).where(ProvisioningJob.mailbox_id == mailbox.id))).scalars().all())
        if any(job.status == "processing" or (job.lease_owner and job.lease_expires_at and job.lease_expires_at > get_now()) for job in jobs):
            raise JsonDeliveryError("正在执行的邮箱来源不能修改")
        linked_asset = await session.scalar(select(CredentialAsset.id).where(
            CredentialAsset.source_job_id.in_([job.id for job in jobs]),
        ).limit(1)) if jobs else None
        linked_account = await session.scalar(select(RegisteredAccount.id).where(
            RegisteredAccount.source_job_id.in_([job.id for job in jobs])).limit(1)) if jobs else None
        has_derived_asset = linked_asset is not None or linked_account is not None or any(job.result_asset_id is not None or job.status == "completed" for job in jobs)
        if normalized_email != mailbox.email_normalized and has_derived_asset:
            raise JsonDeliveryError("已经生成 JSON 资产的邮箱不能修改邮箱地址")
        if status and status != mailbox.status and has_derived_asset:
            raise JsonDeliveryError("已经生成 JSON 资产的邮箱不能修改生产状态")

        if source_url or normalized_email != mailbox.email_normalized:
            if not source_url:
                source_url = encryption_service.decrypt_token(mailbox.verification_url_encrypted)
            fingerprint = _fingerprint(normalized_email + "|" + source_url)
            duplicate = await session.scalar(
                select(ProvisioningMailbox.id).where(
                    ProvisioningMailbox.source_fingerprint == fingerprint,
                    ProvisioningMailbox.id != mailbox.id,
                )
            )
            if duplicate is not None:
                raise JsonDeliveryError("相同邮箱来源已经存在")
            mailbox.email_normalized = normalized_email
            mailbox.verification_url_encrypted = encryption_service.encrypt_token(source_url)
            mailbox.source_fingerprint = fingerprint

        if batch_id is not None:
            batch_id = batch_id.strip()
            if not batch_id or len(batch_id) > 64:
                raise JsonDeliveryError("批次号须为 1 至 64 个字符")
            mailbox.batch_id = batch_id
        if status:
            if status not in {"pending", "queued", "quarantined"}:
                raise JsonDeliveryError("邮箱池状态不允许手动设置为该值")
            if status == "pending" and jobs:
                raise JsonDeliveryError("已有注册任务的邮箱不能退回待使用")
            mailbox.status = status
            for job in jobs:
                if status == "queued" and job.status in {"paused", "manual_required", "retryable_failed", "quarantined"}:
                    job.status = "queued"
                    job.stage = "queued"
                    job.error_code = None
                    job.error_message = None
                    job.finished_at = None
                    self.record_job_event(session, job, "邮箱来源恢复，任务重新入队")
                elif status == "quarantined" and job.status not in {"completed", "quarantined"}:
                    job.status = "quarantined"
                    job.finished_at = get_now()
                    self.record_job_event(session, job, "邮箱来源已隔离，任务结束", level="WARN")
        return mailbox

    async def delete_mailbox(self, session: AsyncSession, mailbox_id: int, *, force: bool = False) -> None:
        mailbox = await self._lock_mailbox(session, mailbox_id)
        jobs = list((await session.execute(select(ProvisioningJob).where(ProvisioningJob.mailbox_id == mailbox.id))).scalars().all())
        if jobs and await session.scalar(select(ProvisioningSmsCharge.id).where(ProvisioningSmsCharge.job_id.in_([job.id for job in jobs])).limit(1)):
            raise JsonDeliveryError("邮箱已有接码预算审计记录，不能删除来源")
        linked_asset = await session.scalar(select(CredentialAsset.id).where(
            CredentialAsset.source_job_id.in_([job.id for job in jobs]),
        ).limit(1)) if jobs else None
        linked_account = await session.scalar(select(RegisteredAccount.id).where(
            RegisteredAccount.source_job_id.in_([job.id for job in jobs])).limit(1)) if jobs else None
        if linked_asset is not None or linked_account is not None or any(self.job_delete_reason(job) or job.status == "completed" for job in jobs):
            if not force:
                raise JsonDeliveryError("邮箱正在执行任务或已关联账号库存，不能删除")
            # 强制删除：删除邮箱来源及其注册任务，但已生成的账号与成品保留
            # （它们的 source_job_id 通过 ON DELETE SET NULL 变为空，仅失去日志入口）。
            if jobs and await session.scalar(select(ProvisioningSmsCharge.id).where(ProvisioningSmsCharge.job_id.in_([job.id for job in jobs])).limit(1)):
                raise JsonDeliveryError("邮箱有关联的接码预算审计记录，即使强制删除也会被拒绝，请先处理审计")
            job_ids = [job.id for job in jobs]
            await session.execute(delete(ProvisioningJobEvent).where(ProvisioningJobEvent.job_id.in_(job_ids)))
            await session.execute(delete(ProvisioningJob).where(ProvisioningJob.id.in_(job_ids)))
            await session.execute(delete(ProvisioningMailbox).where(ProvisioningMailbox.id == mailbox.id))
            return
        job_ids = [job.id for job in jobs]
        # Explicit cleanup also works when SQLite foreign-key cascades are off.
        await session.execute(delete(ProvisioningJobEvent).where(ProvisioningJobEvent.job_id.in_(job_ids)))
        await session.execute(delete(ProvisioningJob).where(ProvisioningJob.id.in_(job_ids)))
        await session.execute(delete(ProvisioningMailbox).where(ProvisioningMailbox.id == mailbox.id))

    async def delete_job(self, session: AsyncSession, job_id: int) -> None:
        mailbox_id = await session.scalar(select(ProvisioningJob.mailbox_id).where(ProvisioningJob.id == job_id))
        if mailbox_id is None:
            raise JsonDeliveryError("注册任务不存在")
        mailbox = await self._lock_mailbox(session, mailbox_id)
        job = await session.get(ProvisioningJob, job_id, populate_existing=True)
        if job is None:
            raise JsonDeliveryError("注册任务不存在")
        if await session.scalar(select(ProvisioningSmsCharge.id).where(ProvisioningSmsCharge.job_id==job_id).limit(1)):
            raise JsonDeliveryError("任务已有接码预算审计记录，不能删除来源")
        linked_asset = select(CredentialAsset.id).where(CredentialAsset.source_job_id == job_id).exists()
        linked_account = select(RegisteredAccount.id).where(RegisteredAccount.source_job_id == job_id).exists()
        reason = self.job_delete_reason(job, bool(await session.scalar(select(linked_asset | linked_account))))
        if reason:
            raise JsonDeliveryError(reason)
        reusable = job.stage == "queued" or job.error_code == "PROVIDER_ADAPTER_REQUIRED"
        removed = await session.execute(delete(ProvisioningJob).where(
            ProvisioningJob.id == job_id,
            ProvisioningJob.status == job.status,
            ProvisioningJob.result_asset_id.is_(None),
            ~linked_asset,
            ~linked_account,
            or_(ProvisioningJob.lease_owner.is_(None), ProvisioningJob.lease_expires_at.is_(None), ProvisioningJob.lease_expires_at <= get_now()),
        ))
        if removed.rowcount != 1:
            raise JsonDeliveryError("任务状态已变化，请刷新后重试")
        await session.execute(delete(ProvisioningJobEvent).where(ProvisioningJobEvent.job_id == job_id))
        remaining = await session.scalar(select(ProvisioningJob.id).where(ProvisioningJob.mailbox_id == mailbox_id).limit(1))
        if remaining is None and mailbox.status not in {"consumed", "quarantined"}:
            mailbox.status = "pending" if reusable else "manual_required"
            mailbox.last_error_code = None if reusable else "TASK_DELETED"
            mailbox.last_error_message = None if reusable else "任务已删除，请核对邮箱注册状态后再使用"
            mailbox.next_retry_at = None

    @staticmethod
    def jobs_query(*, section: str | None = None, query: str = "", status_filter: str = "", job_id: int | None = None):
        stmt = select(ProvisioningJob, ProvisioningMailbox).join(ProvisioningMailbox, ProvisioningMailbox.id == ProvisioningJob.mailbox_id)
        if section == "jobs":
            pass  # 注册任务显示全部状态（含终态），用状态筛选区分（运行记录并入注册任务）
        elif section == "history":
            stmt = stmt.where(ProvisioningJob.status.in_(TERMINAL_JOB_STATUSES))
        if query:
            stmt = stmt.where(or_(
                ProvisioningMailbox.email_normalized.contains(query, autoescape=True),
                ProvisioningMailbox.batch_id.contains(query, autoescape=True),
                ProvisioningJob.public_job_id.contains(query, autoescape=True),
            ))
        if status_filter:
            stmt = stmt.where(ProvisioningJob.status == status_filter)
        if job_id is not None:
            stmt = stmt.where(ProvisioningJob.id == job_id)
        return stmt

    async def list_jobs(self, session: AsyncSession, limit: int = 100, *, offset: int = 0, **filters) -> list[dict[str, Any]]:
        linked_asset = select(CredentialAsset.id).where(CredentialAsset.source_job_id == ProvisioningJob.id).correlate(ProvisioningJob).exists()
        stmt = self.jobs_query(**filters).add_columns(CredentialAsset.asset_uuid, linked_asset).outerjoin(CredentialAsset, CredentialAsset.id == ProvisioningJob.result_asset_id)
        result = await session.execute(stmt.order_by(ProvisioningJob.updated_at.desc(), ProvisioningJob.id.desc()).offset(offset).limit(limit))
        # 每个任务的最新一条事件日志作为「当前动作」（与任务日志抽屉完全一致）
        latest_events = dict((await session.execute(
            select(ProvisioningJobEvent.job_id, ProvisioningJobEvent.message)
            .where(ProvisioningJobEvent.id.in_(
                select(func.max(ProvisioningJobEvent.id)).group_by(ProvisioningJobEvent.job_id)
            ))
        )).all())
        return [{
            "id": job.id,
            "public_job_id": job.public_job_id,
            "email": mailbox.email_normalized,
            "batch_id": mailbox.batch_id,
            "status": job.status,
            "stage": job.stage,
            "action": latest_events.get(job.id) or job.action,
            "attempt_count": job.attempt_count,
            "error_code": job.error_code,
            "error": job.error_message,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "updated_at": job.updated_at,
            "result_asset_id": job.result_asset_id,
            "result_asset_uuid": asset_uuid,
            "delete_block_reason": self.job_delete_reason(job, has_asset),
        } for job, mailbox, asset_uuid, has_asset in result.all()]

    async def create_asset(
        self,
        session: AsyncSession,
        *,
        email: str,
        payload: Any,
        provider: str = "manual",
        team_id: Optional[int] = None,
        provider_account_id: Optional[str] = None,
        workspace_account_id: Optional[str] = None,
        credential_expires_at=None,
        source_job_id: Optional[int] = None,
        seat_type: Optional[str] = None,
    ) -> CredentialAsset:
        normalized_email = normalize_email(email)
        clean = validate_payload(payload)
        classified = asset_seat_type(clean, seat_type)
        if classified is None:
            raise JsonDeliveryError("请明确该账号的标准或高级席位类型")
        if seat_type and asset_seat_type(clean) not in {None, classified}:
            raise JsonDeliveryError("所选席位类型与账号文件不一致")
        if credential_expires_at is None:
            tokens = clean.get("tokens") if isinstance(clean.get("tokens"), dict) else {}
            access_token = clean.get("access_token") or tokens.get("access_token")
            if isinstance(access_token, str) and access_token.count(".") == 2:
                from app.utils.jwt_parser import JWTParser
                credential_expires_at = JWTParser().get_expiration_time(access_token)
        encrypted = encrypt_payload(clean)
        fingerprint = _fingerprint(json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        duplicate = await session.scalar(select(CredentialAsset).where(CredentialAsset.payload_fingerprint == fingerprint))
        if duplicate is not None:
            raise JsonDeliveryError("相同 JSON 资产已存在")
        asset = CredentialAsset(
            asset_uuid=secrets.token_hex(16),
            provider=(provider or "manual")[:64],
            schema_version=int(clean.get("schema_version") or 1),
            email_normalized=normalized_email,
            provider_account_id=(str(provider_account_id)[:255] if provider_account_id else None),
            team_id=team_id,
            workspace_account_id=(str(workspace_account_id)[:255] if workspace_account_id else None),
            seat_type=classified,
            payload_encrypted=encrypted,
            payload_fingerprint=fingerprint,
            encryption_key_id="default",
            status="ready",
            credential_expires_at=credential_expires_at,
            last_validated_at=get_now(),
            source_job_id=source_job_id,
        )
        session.add(asset)
        await session.flush()
        return asset

    async def inventory_summary(self, session: AsyncSession, product_id: Optional[int] = None) -> dict[str, int]:
        clauses = []
        if product_id:
            product = await session.get(CardProduct, product_id)
            if product and product.seat_type:
                clauses.append(CredentialAsset.seat_type == product.seat_type)
        effective_status = case((
            (CredentialAsset.status == "ready") & CredentialAsset.credential_expires_at.is_not(None) & (CredentialAsset.credential_expires_at <= get_now()), "expired"),
            else_=CredentialAsset.status)
        result = await session.execute(select(effective_status, func.count(CredentialAsset.id)).where(*clauses).group_by(effective_status))
        values = {str(status): int(count or 0) for status, count in result.all()}
        return {"ready": values.get("ready", 0), "reserved": values.get("reserved", 0), "delivered": values.get("delivered", 0), "revoked": values.get("revoked", 0), "expired": values.get("expired", 0), "quarantined": values.get("quarantined", 0), "total": sum(values.values())}

    async def reserve_asset(self, session: AsyncSession, code: RedemptionCode, *, order_id: Optional[int] = None, product: Optional[CardProduct] = None, expires_at=None) -> AssetReservation:
        if code.delivery_mode_snapshot != "json":
            raise JsonDeliveryError("该卡密不是 JSON 交付模式")
        await session.flush()
        existing = await session.scalar(select(AssetReservation).where(
            AssetReservation.redemption_code_id == code.id,
        ).execution_options(populate_existing=True))
        if existing is not None:
            if existing.status != "reserved":
                raise JsonDeliveryError("该卡密的库存预留已结束，不能重新分配")
            return existing
        if code.status != "unused" or code.used_at is not None:
            raise JsonDeliveryError("该卡密已失效或已使用，不能分配库存")
        asset_query = select(CredentialAsset.id).where(*available_asset_conditions(
            product.seat_type if product else code.seat_type or "standard", fixed_expiry=bool(code.fixed_expires_at)))
        candidate = asset_query.order_by(CredentialAsset.created_at, CredentialAsset.id).limit(1).scalar_subquery()
        # Claim inside the caller's transaction in one write, before inserting
        # history. A losing buyer cannot overwrite another code's reservation.
        claimed = await session.execute(
            update(CredentialAsset)
            .where(CredentialAsset.id == candidate, CredentialAsset.status == "ready",
                   CredentialAsset.reserved_code_id.is_(None))
            .values(status="reserved", reserved_code_id=code.id, reserved_order_id=order_id,
                    reserved_at=get_now(), reservation_expires_at=expires_at)
            .returning(CredentialAsset.id)
            .execution_options(synchronize_session="fetch")
        )
        asset_id = claimed.scalar_one_or_none()
        if asset_id is None:
            raise JsonDeliveryError("JSON 可售库存不足，无法生成或分配卡密")
        reservation = AssetReservation(asset_id=asset_id, redemption_code_id=code.id, order_id=order_id, status="reserved", expires_at=expires_at)
        session.add(reservation)
        await session.flush()
        return reservation

    async def release_reservation(self, session: AsyncSession, reservation: AssetReservation, reason: str = "manual") -> bool:
        changed = (await session.execute(
            update(AssetReservation)
            .where(AssetReservation.id == reservation.id, AssetReservation.status == "reserved")
            .values(status="released", released_at=get_now(), release_reason=reason[:128])
            .returning(AssetReservation.asset_id, AssetReservation.redemption_code_id)
            .execution_options(synchronize_session="fetch")
        )).first()
        if changed is None:
            return False
        released = await session.execute(
            update(CredentialAsset)
            .where(CredentialAsset.id == changed.asset_id, CredentialAsset.status == "reserved",
                   CredentialAsset.reserved_code_id == changed.redemption_code_id,
                   CredentialAsset.delivered_at.is_(None))
            .values(status="ready", reserved_code_id=None, reserved_order_id=None,
                    reserved_at=None, reservation_expires_at=None)
            .execution_options(synchronize_session="fetch")
        )
        if released.rowcount != 1:
            raise JsonDeliveryError("JSON 库存绑定已变化，不能释放其他卡密的账号")
        return True

    async def release_for_code(self, session: AsyncSession, code_id: int, reason: str = "manual") -> bool:
        """释放指定卡密尚未消费的 JSON 资产预留。"""
        reservation = await session.scalar(
            select(AssetReservation).where(
                AssetReservation.redemption_code_id == int(code_id),
                AssetReservation.status == "reserved",
            )
        )
        if reservation is None:
            return False
        return await self.release_reservation(session, reservation, reason=reason)

    async def expire_reservations(self, session: AsyncSession, *, limit: int = 500) -> dict[str, int]:
        """释放到期未兑换的 JSON 卡密预留，防止库存长期被占用。"""
        now = get_now()
        rows = list((await session.execute(
            select(AssetReservation.id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == AssetReservation.redemption_code_id)
            .where(
                AssetReservation.status == "reserved",
                AssetReservation.expires_at.is_not(None),
                AssetReservation.expires_at <= now,
            )
            .order_by(AssetReservation.expires_at.asc())
            .limit(limit)
        )).all())
        await session.rollback()
        released = 0
        for reservation_id, code in rows:
            async with lock_code_lifecycle(code):
                await session.rollback()
                reservation = await session.get(AssetReservation, int(reservation_id), populate_existing=True)
                if (
                    reservation is None
                    or reservation.status != "reserved"
                    or reservation.expires_at is None
                    or reservation.expires_at > get_now()
                ):
                    continue
                if not await self.release_reservation(session, reservation, reason="absolute_expiry"):
                    continue
                code_row = await session.scalar(select(RedemptionCode).where(RedemptionCode.id == reservation.redemption_code_id))
                if code_row is not None and code_row.used_at is None and code_row.status == "unused":
                    code_row.status = "expired"
                await session.commit()
                released += 1
        return {"scanned": len(rows), "released": released}

    async def prepare_delivery(self, session: AsyncSession, code: RedemptionCode, *, email: Optional[str] = None, order_id: Optional[int] = None) -> dict[str, Any]:
        if code.delivery_mode_snapshot != "json":
            raise JsonDeliveryError("该卡密不是 JSON 交付模式")
        reservation = await session.scalar(select(AssetReservation).where(AssetReservation.redemption_code_id == code.id, AssetReservation.status == "reserved"))
        if reservation is None:
            raise JsonDeliveryError("该卡密没有可交付的 JSON 资产")
        asset = await session.get(CredentialAsset, reservation.asset_id, populate_existing=True)
        if asset is None or asset.status != "reserved" or asset.reserved_code_id != code.id:
            raise JsonDeliveryError("绑定的 JSON 资产已不可用")
        if asset.seat_type != (code.seat_type or "standard"):
            raise JsonDeliveryError("绑定账号的席位类型与卡密不一致")
        if asset.credential_expires_at and asset.credential_expires_at <= get_now():
            raise JsonDeliveryError("绑定账号凭据已过期，请先由管理员修复")
        now = get_now()
        fixed_team = None
        if code.fixed_expires_at:
            if code.fixed_expires_at <= now:
                raise JsonDeliveryError("卡密已到统一到期时间")
            fixed_team = await session.get(Team, asset.team_id) if asset.team_id else None
            if (not fixed_team or not fixed_team.account_id or fixed_team.status == "deleted"
                    or fixed_team.account_id != asset.workspace_account_id):
                raise JsonDeliveryError("成品所属母号已变化，无法保证统一到期清理，暂停交付")
        consumed = await session.execute(
            update(AssetReservation)
            .where(AssetReservation.id == reservation.id, AssetReservation.status == "reserved")
            .values(status="consumed", consumed_at=now)
            .execution_options(synchronize_session="fetch")
        )
        delivered = await session.execute(
            update(CredentialAsset)
            .where(CredentialAsset.id == asset.id, CredentialAsset.status == "reserved",
                   CredentialAsset.reserved_code_id == code.id, CredentialAsset.delivered_at.is_(None))
            .values(status="delivered", delivered_at=now)
            .execution_options(synchronize_session="fetch")
        )
        if consumed.rowcount != 1 or delivered.rowcount != 1:
            raise JsonDeliveryError("JSON 库存状态已变化，请重新验证卡密")
        token = secrets.token_urlsafe(32)
        record = await session.scalar(select(CredentialDeliveryRecord).where(CredentialDeliveryRecord.redemption_code_id == code.id))
        if record is None:
            record = CredentialDeliveryRecord(redemption_code_id=code.id, asset_id=asset.id, order_id=order_id or reservation.order_id, delivery_token_hash=_token_hash(token), delivery_token_expires_at=now + timedelta(hours=24), status="pending")
            session.add(record)
        else:
            token = secrets.token_urlsafe(32)
            record.delivery_token_hash = _token_hash(token)
            record.delivery_token_expires_at = now + timedelta(hours=24)
            record.status = "pending"
        code.status = "used"
        code.used_at = now
        code.used_by_email = normalize_email(email) if email else "json-delivery@system.local"
        if fixed_team:
            code.used_by_email, code.used_team_id = asset.email_normalized, fixed_team.id
            session.add(RedemptionRecord(code=code.code, email=asset.email_normalized,
                team_id=fixed_team.id, account_id=fixed_team.account_id, redeemed_at=now,
                status="active", seat_type=code.seat_type))
        code.valid_until_at = code.absolute_expires_at or (now + timedelta(hours=int(code.valid_hours_after_redeem)) if code.valid_hours_after_redeem else code.valid_until_at)
        allocation = await session.scalar(select(AgentCodeAllocation).where(
            AgentCodeAllocation.redemption_code_id == code.id))
        if allocation is not None:
            changed = await session.execute(update(AgentCodeAllocation).where(
                AgentCodeAllocation.id == allocation.id,
                AgentCodeAllocation.status == "allocated",
            ).values(status="redeemed").execution_options(synchronize_session="fetch"))
            if changed.rowcount != 1:
                raise JsonDeliveryError("订单卡密状态已变化，不能交付 JSON")
        await session.execute(update(RegisteredAccount).where(RegisteredAccount.asset_id == asset.id).values(sell_status="sold"))
        await session.flush()
        return {"record": record, "asset": asset, "token": token}

    async def consume_download(self, session: AsyncSession, token: str, *, download_event=None, expected_revision=None, expected_subject=None) -> tuple[CredentialDeliveryRecord, dict[str, Any]]:
        """Send the existing delivery again, retaining its original claim times."""
        from fastapi import HTTPException
        from app.services.json_redownload import resolve_download, PROOF_PREFIX
        normalized = str(token or "").strip()
        try:
            _, code, _ = await resolve_download(session, normalized)
            async with lock_code_lifecycle(code.code):
                record, code, asset = await resolve_download(session, normalized)
                if expected_subject and any(expected_subject.get(key) != value for key, value in (
                        ("delivery_id", record.id), ("redemption_code_id", code.id), ("asset_id", asset.id))):
                    raise JsonDeliveryError("交付账号已变化，请重新核对后下载")
                if download_event is not None:
                    download_event.delivery_id, download_event.asset_id = record.id, asset.id
                if expected_revision and hashlib.sha256(asset.payload_encrypted.encode()).hexdigest() != expected_revision:
                    raise JsonDeliveryError("文件已更新，请重新核对后下载")
                payload = decrypt_payload(asset.payload_encrypted)
                if normalize_email(payload.get("email")) != normalize_email(asset.email_normalized):
                    raise JsonDeliveryError("文件账号与原交付账号不一致，请联系售后")
                now = get_now()
                current_asset = select(CredentialAsset.id).where(CredentialAsset.id == asset.id,
                    CredentialAsset.status == "delivered", CredentialAsset.payload_encrypted == asset.payload_encrypted,
                    or_(CredentialAsset.reserved_code_id.is_(None), CredentialAsset.reserved_code_id == code.id)).exists()
                current_code = select(RedemptionCode.id).where(RedemptionCode.id == code.id,
                    RedemptionCode.status.in_(("used", "warranty_active")), RedemptionCode.delivery_mode_snapshot == "json",
                    or_(func.coalesce(RedemptionCode.absolute_expires_at, RedemptionCode.valid_until_at).is_(None),
                        func.coalesce(RedemptionCode.absolute_expires_at, RedemptionCode.valid_until_at) > now)).exists()
                conditions = [CredentialDeliveryRecord.id == record.id,
                    CredentialDeliveryRecord.redemption_code_id == code.id, CredentialDeliveryRecord.asset_id == asset.id,
                    CredentialDeliveryRecord.delivery_token_hash == record.delivery_token_hash,
                    CredentialDeliveryRecord.revoked_at.is_(None),
                    CredentialDeliveryRecord.status.in_(("pending", "delivered")), current_asset, current_code]
                if not normalized.startswith(PROOF_PREFIX):
                    conditions.append(CredentialDeliveryRecord.delivery_token_expires_at > now)
                claimed = await session.execute(update(CredentialDeliveryRecord).where(*conditions)
                    .values(delivery_token_consumed_at=func.coalesce(CredentialDeliveryRecord.delivery_token_consumed_at, now),
                        delivered_at=func.coalesce(CredentialDeliveryRecord.delivered_at, now), status="delivered")
                    .execution_options(synchronize_session="fetch"))
                if claimed.rowcount != 1:
                    raise JsonDeliveryError("文件或交付状态已变化，请重新核对后下载")
                if download_event is not None:
                    session.add(download_event)
                await session.commit()
                return record, payload
        except HTTPException as exc:
            raise JsonDeliveryError(str(exc.detail)) from exc

    async def create_warranty_ticket(self, session: AsyncSession, *, code_id: Optional[int], asset_id: Optional[int], reason: str, requester_type: str = "user", requester_id: Optional[str] = None) -> WarrantyTicket:
        ticket = WarrantyTicket(redemption_code_id=code_id, asset_id=asset_id, reason=str(reason or "账号无法使用")[:4000], requester_type=requester_type[:32], requester_id=(str(requester_id)[:128] if requester_id else None), status="pending")
        session.add(ticket)
        await session.commit()
        return ticket


json_delivery_service = JsonDeliveryService()
