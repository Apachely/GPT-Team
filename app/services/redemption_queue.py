"""Confirmed FIFO redemptions, bounded workers and conservative crash recovery."""
import asyncio
import hashlib
import json
import logging
import re
import secrets
from contextvars import ContextVar
from datetime import timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.database import AsyncSessionLocal
from app.models import (AgentCodeAllocation, CredentialDeliveryRecord, CustomerActionReceipt, RedemptionCode,
                        RedemptionRecord, RedemptionQueueJob, RedemptionQueueEvent, RedemptionQueueConfirmation,
                        Team, TeamEmailMapping)
from app.services.encryption import encryption_service
from app.services.redemption_diagnostics import diagnose
from app.utils.time_utils import get_now, to_app_timezone_iso

logger = logging.getLogger(__name__)

MAX_QUEUED = 200
# 只有"已经开始执行"的任务才有硬超时（2 分钟）；排队阶段纯粹等待名额，
# 不因时间被自动释放，避免队列被反复清空（用户明确要求）。
EXECUTION_TIMEOUT = 120
# 兼容旧引用：None 表示排队永不超时释放，只能等到名额或由用户主动取消。
MAX_QUEUE_WAIT_SECONDS = None
# 待核对任务的自愈：邀请已 accepted 但保存失败时，本地既没记录、官方也可能没落位。
# 核对一次官方名单后有界收口——在场则补写记录判成功，缺席则释放卡密判失败。
# 只核对、绝不重发邀请，因此不存在无限邀请。
REVIEW_RECONCILE_GRACE_SECONDS = 300
RUNNING = {}
_context = ContextVar("redemption_queue_execution", default=None)
_dispatch_lock = asyncio.Lock()
_reconcile_lock = asyncio.Lock()
_last_reconcile = None


class OutcomeUncertain(Exception):
    pass


def in_queue_execution():
    return _context.get() is not None


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _pack(value):
    return encryption_service.encrypt_token(json.dumps(value, ensure_ascii=False))


def _unpack(value):
    return json.loads(encryption_service.decrypt_token(value)) if value else None


def add_event(db, job, stage, message):
    from app.register.service import _clean_message
    from app.utils.redaction import mask_email_for_display
    clean = str(message or "")
    payload = _unpack(job.payload_encrypted) or {}
    for secret in (payload.get("code"), encryption_service.decrypt_token(job.token_encrypted) if job.token_encrypted else None):
        if secret:
            clean=clean.replace(str(secret),"[已隐藏]")
    clean=re.sub(r"https?://[^\s<>]+|/(?:redeem/delivery|refresh/download|redeem/tasks)/[^\s<>]+","[链接已隐藏]",clean,flags=re.I)
    clean=re.sub(r"(?i)(?:Bearer|Basic)\s+[^\s,;]+","[凭据已隐藏]",clean)
    clean=re.sub(r'''(?i)["']?(?:access_token|refresh_token|id_token|session_token|password|authorization|confirmation_token)["']?\s*[=:]\s*["']?[^\s,;}]+''',"[凭据已隐藏]",clean)
    clean=re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*","[凭据已隐藏]",clean)
    clean=re.sub(r"\b[A-Za-z0-9_-]{40,}\b","[凭据已隐藏]",clean)
    clean = _clean_message(mask_email_for_display(clean),limit=1024)
    job.stage, job.message = stage, clean[:512]
    db.add(RedemptionQueueEvent(task_id=job.id, stage=stage, message=clean[:1024]))


async def _by_token(db, token):
    if len(token) != 64:
        raise HTTPException(404, "任务不存在或查询凭证无效")
    job = await db.scalar(select(RedemptionQueueJob).where(RedemptionQueueJob.token_hash == _hash(token)))
    if not job:
        raise HTTPException(404, "任务不存在或查询凭证无效")
    return job


async def view(db, job, *, reveal_token=False):
    from app.services.redemption_dispatch import queue_details
    queue_state = await queue_details(db, "ordinary", job.id)
    result = _unpack(job.result_encrypted) if job.status == "completed" else None
    diagnostic = diagnose(job.message)
    team = await db.get(Team, job.target_team_id) if job.target_team_id else None
    value = {"success": True, "queue_number": job.id, "status": job.status, "stage": job.stage,
        "message": job.message, **queue_state,
        "can_cancel": job.status == "queued", "can_resume": False, "result": result,
        "error_code": diagnostic["error_code"] if job.status in {"failed", "needs_review"} else None,
        "reason_code": diagnostic["reason_code"] if job.status in {"failed", "needs_review"} else None,
        "reason_label": diagnostic["reason_label"] if job.status in {"failed", "needs_review"} else None,
        "reason": diagnostic["reason"] if job.status in {"failed", "needs_review"} else None,
        "retryable": diagnostic["retryable"] if job.status in {"failed", "needs_review"} else None,
        # 明确回传上游状态码，前台按 429 显示“限流、未扣次数”而不是模糊文案。
        "upstream_status_code": 429 if job.status in {"failed", "needs_review"}
            and diagnostic["error_code"] == "UPSTREAM_RATE_LIMITED" else None,
        "team_id": job.target_team_id,
        "team_name": team.team_name if team else None,
        "created_at": to_app_timezone_iso(job.created_at), "started_at": to_app_timezone_iso(job.started_at),
        "finished_at": to_app_timezone_iso(job.finished_at)}
    if reveal_token:
        value["task_token"] = encryption_service.decrypt_token(job.token_encrypted)
    return value


async def get_status(token):
    async with AsyncSessionLocal() as db:
        return await view(db, await _by_token(db, token))


async def lookup(confirmation_token):
    from app.services.customer_confirmation import serializer
    from itsdangerous import BadSignature
    try:
        claim = serializer().loads(str(confirmation_token or ""), max_age=7*24*3600)
        nonce = claim["nonce"]
        if not isinstance(nonce, str) or len(nonce) != 32:
            raise ValueError
    except (BadSignature, ValueError, KeyError, TypeError):
        raise HTTPException(404, "未找到本次确认任务，请重新核对卡密") from None
    async with AsyncSessionLocal() as db:
        association = await db.get(RedemptionQueueConfirmation,nonce)
        if not association or association.subject_hash != claim.get("subject"):
            raise HTTPException(404, "本次确认尚未提交")
        job = await db.get(RedemptionQueueJob,association.task_id)
        return await view(db, job, reveal_token=True)


async def submit(payload, http_request):
    from app.routes.redeem import _confirmation_subject, _enforce_turnstile
    from app.services import customer_confirmation as confirmation
    from app.services.lifecycle_lock import lock_code_lifecycle
    from app.services.download_audit import client_metadata
    from app.services.redeem_flow import redeem_flow_service
    from app.services.redemption_email_policy import require_unused_redemption_email
    from app.utils.invite_email import normalize_invite_email
    try:
        email = normalize_invite_email(payload.email) if payload.email is not None else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    safe = {"code":payload.code, "email":email,"team_id":payload.team_id}
    fingerprint = confirmation.digest(safe)
    # A repeated accepted nonce retrieves its task even after the card was used.
    try:
        existing_view = await lookup(payload.confirmation_token)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    else:
        async with AsyncSessionLocal() as db:
            existing = await _by_token(db, existing_view["task_token"])
            if existing.request_fingerprint != fingerprint or payload.accepted is not True:
                raise HTTPException(409, "本次确认与原兑换信息不同")
        return existing_view
    async with lock_code_lifecycle(payload.code):
        async with AsyncSessionLocal() as db:
            await _enforce_turnstile(db,http_request,payload.turnstile_token)
            subject = await _confirmation_subject(payload,db)
            claim = confirmation.validate(subject,payload.confirmation_token,payload.accepted)
            association = await db.get(RedemptionQueueConfirmation,claim["nonce"])
            if association:
                existing = await db.get(RedemptionQueueJob,association.task_id)
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(409,"本次确认与原兑换信息不同")
                return await view(db,existing,reveal_token=True)
            existing = await db.scalar(select(RedemptionQueueJob).where(
                RedemptionQueueJob.redemption_code_id == subject["redemption_code_id"],
                RedemptionQueueJob.status.in_(("queued","processing","needs_review"))))
            if existing:
                if existing.request_fingerprint != fingerprint:
                    raise HTTPException(409,"该卡密已有不同账号或工作区的任务，请先核对原任务")
                receipt_id=await confirmation.accept(db,http_request,subject,payload.confirmation_token,True,commit=False)
                db.add(RedemptionQueueConfirmation(nonce=claim["nonce"],task_id=existing.id,receipt_id=receipt_id,subject_hash=claim["subject"]))
                await db.refresh(existing)
                if existing.status in {"completed","failed","cancelled","needs_review"}:
                    await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id==receipt_id).values(
                        outcome="succeeded" if existing.status=="completed" else "unconfirmed" if existing.status=="needs_review" else existing.status,
                        message=existing.message,completed_at=get_now()))
                await db.commit()
                return await view(db,existing,reveal_token=True)
            validation = await redeem_flow_service.redemption_service.validate_code(payload.code,db)
            if not validation.get("valid"):
                raise HTTPException(409,validation.get("reason") or "兑换码不可用")
            if subject["action"] == "redeem_invite":
                await require_unused_redemption_email(db, email)
            ready, target, reason = await _dispatch_team(db, SimpleNamespace(
                delivery_mode="json" if subject["action"] == "redeem_json" else "invite",
                payload_encrypted=_pack(safe)), set(), validation=validation)
            if not ready and target is None:
                raise HTTPException(409, reason)
            queued = await db.scalar(select(func.count()).select_from(RedemptionQueueJob).where(RedemptionQueueJob.status == "queued"))
            if queued >= MAX_QUEUED:
                raise HTTPException(429,"当前等待任务较多，请稍后再提交",headers={"Retry-After":"10"})
            token = secrets.token_hex(32)
            receipt_id = await confirmation.accept(db,http_request,subject,payload.confirmation_token,True,commit=False)
            # The receipt flush holds SQLite's short writer transaction. Recheck
            # across both queues before enqueueing; no lock spans network I/O.
            if subject["action"] == "redeem_invite":
                await require_unused_redemption_email(db, email)
            # accept(flush) obtains SQLite's writer lock. Recount while holding
            # it, so submissions for different cards cannot exceed capacity.
            queued = await db.scalar(select(func.count()).select_from(RedemptionQueueJob).where(RedemptionQueueJob.status == "queued"))
            if queued >= MAX_QUEUED:
                await db.rollback()
                raise HTTPException(429,"当前等待任务较多，请稍后再提交",headers={"Retry-After":"10"})
            job = RedemptionQueueJob(public_id=secrets.token_hex(16),token_hash=_hash(token),
                token_encrypted=encryption_service.encrypt_token(token),redemption_code_id=subject["redemption_code_id"],
                receipt_id=receipt_id,confirmation_nonce=claim["nonce"],request_fingerprint=fingerprint,
                payload_encrypted=_pack(safe),subject_json=confirmation.canonical(subject),email=safe["email"],
                delivery_mode="json" if subject["action"] == "redeem_json" else "invite",status="queued",**client_metadata(http_request))
            db.add(job)
            try:
                await db.flush()
                db.add(RedemptionQueueConfirmation(nonce=claim["nonce"],task_id=job.id,receipt_id=receipt_id,subject_hash=claim["subject"]))
                add_event(db,job,"queued","已确认，等待系统处理")
                await db.commit()
            except IntegrityError:
                await db.rollback()
                existing = await db.scalar(select(RedemptionQueueJob).where(
                    RedemptionQueueJob.redemption_code_id == subject["redemption_code_id"],
                    RedemptionQueueJob.status.in_(("queued","processing","needs_review"))))
                if not existing or existing.request_fingerprint != fingerprint:
                    raise HTTPException(409,"任务状态已变化，请核对本次提交")
                return await view(db,existing,reveal_token=True)
            return await view(db,job,reveal_token=True)


async def cancel(token):
    async with AsyncSessionLocal() as db:
        job = await _by_token(db,token)
        changed = await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == job.id,
            RedemptionQueueJob.status == "queued").values(status="cancelled",finished_at=get_now()).execution_options(synchronize_session="fetch"))
        if changed.rowcount != 1:
            raise HTTPException(409,"任务已经开始，不能取消；请查看处理结果")
        add_event(db,job,"cancelled","已取消等待，未执行兑换")
        await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id.in_(select(RedemptionQueueConfirmation.receipt_id).where(RedemptionQueueConfirmation.task_id == job.id)))
            .values(outcome="cancelled",message="已取消等待，未执行兑换",completed_at=get_now()))
        await db.commit()
        return await view(db,job)


async def before_invite(db, code, team_id, claim_token):
    context = _context.get()
    if not context:
        return
    job = await db.get(RedemptionQueueJob,context["id"],populate_existing=True)
    if not job or job.status != "processing" or job.run_token != context["owner"] or job.invite_phase != "none":
        raise OutcomeUncertain("邀请发送状态需要核对")
    job.target_team_id, job.claim_token, job.invite_phase = team_id, claim_token, "sending"
    add_event(db,job,"sending_invite","正在发送工作区邀请")
    await db.commit()
    context["invite_phase"] = "sending"


async def remember_claim(db,claim_token,team_id):
    context=_context.get()
    if context:
        await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id==context["id"],
            RedemptionQueueJob.run_token==context["owner"]).values(claim_token=claim_token,target_team_id=team_id))


async def after_invite(db, response):
    context = _context.get()
    if not context:
        return
    job = await db.get(RedemptionQueueJob,context["id"],populate_existing=True)
    if not job or job.run_token != context["owner"]:
        raise OutcomeUncertain("邀请执行状态需要核对")
    status = int(response.get("status_code") or 0)
    known_rejection = not response.get("success") and 400 <= status < 500
    phase = "accepted" if response.get("success") else "rejected" if known_rejection else "uncertain"
    job.invite_phase = phase
    context["invite_phase"] = phase
    add_event(db,job,"recording" if phase == "accepted" else "rejected" if phase == "rejected" else "reconciling",
        "邀请响应已收到，正在保存兑换结果" if phase == "accepted" else "邀请未获接受" if phase == "rejected" else "邀请响应未确认，正在核对，暂不重复发送")
    await db.commit()
    if phase == "uncertain":
        raise OutcomeUncertain("邀请结果尚未确认，请等待核对；系统不会重复发送")


def forbid_invite_retry():
    context = _context.get()
    return bool(context and context.get("invite_phase") != "none")


def uncertain_invite():
    context = _context.get()
    return bool(context and context.get("invite_phase") in {"sending","accepted","uncertain"})


async def mark_invite_not_sent(db):
    """Reset the invite phase after a proven "ghost success".

    The provider can answer HTTP 200 with an empty ``account_invites`` list,
    creating nothing.  That is a definite non-delivery, not an uncertain
    outcome, so the phase is reset to ``none`` and the retry loop may pick a
    different workspace instead of quarantining the card.
    """
    context = _context.get()
    if not context:
        return
    context["invite_phase"] = "none"
    await db.execute(update(RedemptionQueueJob).where(
        RedemptionQueueJob.id == context["id"],
        RedemptionQueueJob.run_token == context["owner"],
    ).values(invite_phase="none"))
    await db.commit()


async def link_record(db, record):
    context = _context.get()
    if context:
        await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == context["id"],
            RedemptionQueueJob.run_token == context["owner"]).values(redemption_record_id=record.id,invite_phase="recorded"))
        # The record link participates in the caller's transaction. Keep the
        # in-memory outcome uncertain until committed facts can be read back.


async def persist_json_result(db, response, delivery_id):
    context = _context.get()
    if context:
        await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == context["id"],
            RedemptionQueueJob.run_token == context["owner"]).values(delivery_record_id=delivery_id,result_encrypted=_pack(response)))


async def _receipt_outcome(db, job_id, status, message):
    await db.execute(update(CustomerActionReceipt).where(
        CustomerActionReceipt.id.in_(select(RedemptionQueueConfirmation.receipt_id).where(
            RedemptionQueueConfirmation.task_id == job_id)))
        .values(outcome=status, message=message, completed_at=get_now()))


async def _finalize_present_job(db, job, code, team, observed):
    """官方名单已确认该邮箱在工作区：补写兑换结果并判成功。"""
    from app.services.redeem_flow import redeem_flow_service
    now = get_now()
    provider_seat = "prolite" if code.seat_type == "premium" else "default"
    code.status = "used"
    code.used_by_email = job.email
    code.used_team_id = job.target_team_id
    code.used_at = now
    valid_hours = getattr(code, "valid_hours_after_redeem", None)
    try:
        valid_hours = int(valid_hours) if valid_hours else 0
    except (TypeError, ValueError):
        valid_hours = 0
    if code.absolute_expires_at or valid_hours > 0:
        code.valid_until_at = code.absolute_expires_at or (now + timedelta(hours=valid_hours))
    if code.absolute_expires_at and code.has_warranty:
        code.warranty_expires_at = code.absolute_expires_at
    code.redeeming_at = code.redeeming_token = None

    record = RedemptionRecord(
        email=job.email, code=code.code, team_id=job.target_team_id, account_id=team.account_id,
        is_warranty_redemption=bool(code.has_warranty), seat_type=code.seat_type,
    )
    if observed.get("status") == "joined" and observed.get("user_id"):
        record.member_user_id = observed["user_id"]
        record.identity_verified_at = now
        record.identity_evidence_type = "official_email"
    db.add(record)
    await db.flush()

    allocation = await db.scalar(select(AgentCodeAllocation).where(
        AgentCodeAllocation.redemption_code_id == code.id))
    if allocation is not None and allocation.status == "allocated":
        allocation.status, allocation.redeemed_at = "redeemed", now

    mapping = await db.scalar(select(TeamEmailMapping).where(
        TeamEmailMapping.team_id == job.target_team_id, TeamEmailMapping.email == job.email))
    if mapping is not None:
        mapping.status, mapping.source, mapping.seat_type = observed.get("status") or "invited", "redeem", provider_seat
        mapping.missing_sync_count = 0
    else:
        db.add(TeamEmailMapping(team_id=job.target_team_id, email=job.email, status=observed.get("status") or "invited",
                                source="redeem", seat_type=provider_seat, missing_sync_count=0))

    job.redemption_record_id, job.invite_phase = record.id, "recorded"
    job.status, job.finished_at, job.run_token, job.lease_expires_at = "completed", now, None, None
    expires_iso = to_app_timezone_iso(code.valid_until_at or (code.warranty_expires_at if code.has_warranty else None))
    job.result_encrypted = _pack({
        "success": True, "delivery_mode": "invite", "message": "兑换已完成（系统核对官方成员后补记）",
        "status_token": redeem_flow_service.create_status_token(record.id, record.email, record.team_id),
        "code_valid_until": expires_iso,
        "team_info": {"id": team.id, "team_name": team.team_name, "redeemed_email": record.email,
                      "seat_type": code.seat_type, "code_valid_until": expires_iso,
                      "team_expires_at": to_app_timezone_iso(team.expires_at)},
    })
    add_event(db, job, "completed", "已核对官方成员在场，补记兑换结果，未重复发送邀请")
    await _receipt_outcome(db, job.id, "succeeded", "已核对官方成员，兑换结果已补记")
    return True


def _release_held_card(code, job):
    if code.redeeming_token and code.redeeming_token == job.claim_token:
        code.redeeming_token = code.redeeming_at = None


async def reconcile_review_jobs(limit: int = 20) -> dict:
    """有界自愈 needs_review 任务：只核对官方名单，绝不重发邀请。

    邀请已 accepted 但保存失败的任务会永久卡住（既无记录也不放行重试）。
    这里在宽限期后核对一次官方名单：
    - 在场 → 补写兑换记录并判成功；
    - 缺席 → 释放卡密占用并判失败，让用户可重新兑换。
    任务一经收口即不再是 needs_review，因此每条最多处理一次，天然有界。
    """
    from app.services.member_identity import member_identity_service
    stats = {"scanned": 0, "completed": 0, "released": 0, "skipped": 0, "failed": 0}
    cutoff = get_now() - timedelta(seconds=REVIEW_RECONCILE_GRACE_SECONDS)
    async with AsyncSessionLocal() as db:
        jobs = list((await db.scalars(select(RedemptionQueueJob).where(
            RedemptionQueueJob.status == "needs_review",
            # ``sending`` is included: a request that died before its response was
            # recorded (for example an invite rejected with 409 by a stale member
            # guard) leaves the phase at ``sending`` and would otherwise never be
            # reconciled.  Release still requires verified absence, so this is safe.
            RedemptionQueueJob.invite_phase.in_(("accepted", "sending", "uncertain")),
            RedemptionQueueJob.target_team_id.is_not(None),
            RedemptionQueueJob.finished_at.is_not(None),
            RedemptionQueueJob.finished_at <= cutoff,
            or_(RedemptionQueueJob.lease_expires_at.is_(None), RedemptionQueueJob.lease_expires_at <= get_now()),
        ).order_by(RedemptionQueueJob.id).limit(limit))).all())
        stats["scanned"] = len(jobs)
        for job in jobs:
            # End the reader transaction before the official inspector writes
            # identity evidence through its own session.
            job.lease_expires_at = get_now() + timedelta(seconds=90)
            await db.commit()
            code = await db.get(RedemptionCode, job.redemption_code_id)
            team = await db.get(Team, job.target_team_id)
            if not code or not team or code.redemption_policy != "standard":
                stats["skipped"] += 1
                continue
            if code.status not in ("unused", "used"):
                stats["skipped"] += 1
                continue
            if code.status == "used":
                stats["skipped"] += 1
                continue
            await db.commit()
            try:
                observed = await member_identity_service.inspect(job.target_team_id, job.email)
            except Exception:
                stats["failed"] += 1
                continue
            if not observed.get("success"):
                stats["failed"] += 1
                continue
            await db.refresh(job)
            await db.refresh(code)
            await db.refresh(team)
            if job.status != "needs_review" or code.status != "unused":
                stats["skipped"] += 1
                continue
            if (observed.get("present") and observed.get("complete") is True
                    and observed.get("account_id") == team.account_id
                    and observed.get("seat_type") == code.seat_type):
                await _finalize_present_job(db, job, code, team, observed)
                await db.commit()
                stats["completed"] += 1
            elif observed.get("complete") is True and observed.get("absence_verified") is True and observed.get("account_id") == team.account_id:
                _release_held_card(code, job)
                job.status, job.finished_at, job.run_token, job.lease_expires_at = "failed", get_now(), None, None
                add_event(db, job, "failed", "核对官方名单未发现该邮箱，已释放卡密，可重新兑换")
                await _receipt_outcome(db, job.id, "failed", "邀请未落入工作区，卡密已释放，请重新兑换")
                await db.commit()
                # The invite is confirmed absent, so drop any one-shot external
                # invite fence left behind; otherwise the retry for this
                # (team, email) is rejected with 409 until the lease lapses.
                if job.target_team_id and team.account_id:
                    try:
                        from app.services.multi_account_warranty import release_external_invite_guard
                        await release_external_invite_guard(db, team.account_id, job.email)
                        await db.commit()
                    except Exception:
                        logger.exception("释放邀请守卫失败: job=%s", job.id)
                stats["released"] += 1
            else:
                stats["skipped"] += 1
        return {"success": True, **stats}


async def _executor(job_id, owner):
    from app.routes.redeem import RedeemRequest, execute_confirmed_redemption
    async with AsyncSessionLocal() as db:
        job = await db.get(RedemptionQueueJob,job_id)
        payload = RedeemRequest(**_unpack(job.payload_encrypted),accepted=True)
        scope = {"type":"http","method":"POST","scheme":"http","path":"/redeem/confirm","query_string":b"",
                 "headers":[(b"user-agent",(job.user_agent or "").encode("latin-1",errors="replace"))],
                 "client":(job.ip_address or "unknown",0),"server":("localhost",8008)}
        return await execute_confirmed_redemption(payload,Request(scope),db,
            queued_receipt_id=job.receipt_id,queued_subject=json.loads(job.subject_json),
            dispatch_team_id=job.target_team_id)


async def _dispatch_team(db, job, busy, *, validation=None):
    """Use local inventory only; busy Teams wait without consuming a worker."""
    if job.delivery_mode != "invite":
        return True, None, None
    payload = _unpack(job.payload_encrypted) or {}
    from app.services.redeem_flow import redeem_flow_service as flow
    from app.services.seat_inventory import seat_inventory_service
    if validation is None:
        validation = await flow.redemption_service.validate_code(payload.get("code", ""), db)
    if not validation.get("valid"):
        return True, None, None
    metadata = validation.get("redemption_code") or {}
    seat_type = flow._resolve_seat_type(metadata)
    warranty_required = flow._resolve_warranty_requirement(metadata)

    if payload.get("team_id") is not None:
        target = int(payload["team_id"])
        reservation = await seat_inventory_service.reservation_for_code(db, payload.get("code", ""))
        if reservation is None:
            check = await flow.validate_team_for_dispatch(
                db,
                target,
                seat_type=seat_type,
                warranty_required=warranty_required,
                allowed_team_ids=metadata.get("allowed_team_ids"),
            )
            if not check.get("success"):
                return False, None, (check.get("error") or "目标 Team 当前不可兑换") + "；本次未发送邀请、未扣次数，请重新兑换"
        if target in busy:
            return False, target, "目标 Team 正在处理其他兑换，已排队等待该 Team 空闲"
        return True, target, None
    reservation = await seat_inventory_service.reservation_for_code(db, payload["code"])
    if reservation is not None:
        if reservation.team_id in busy:
            return False, reservation.team_id, "订单预留的 Team 正在处理其他兑换，已排队等待该 Team 空闲"
        return True, reservation.team_id, None
    kwargs = dict(email=payload.get("email"), warranty_required=flow._resolve_warranty_requirement(metadata),
                  seat_type=seat_type, allowed_team_ids=metadata.get("allowed_team_ids"))
    selected = await flow.select_team_auto(db, exclude_team_ids=sorted(busy), **kwargs)
    if selected.get("success"):
        return True, selected["team_id"], None
    # A second local-only check distinguishes a busy eligible Team from zero
    # inventory. It never dispatches another worker to the occupied Team.
    if busy:
        available = await flow.select_team_auto(db, **kwargs)
        if available.get("success") and available["team_id"] in busy:
            return False, available["team_id"], "可兑换 Team 正在处理其他兑换，您正在排队中，等待处理"
    label = "高级" if seat_type == "premium" else "标准"
    return False, None, f"当前暂无可兑换的{label}席位；本次未发送邀请、未扣次数，请稍后重新兑换"


async def _fail_queued(db, job, message):
    """Only unsent queued jobs can take the no-side-effect fast exit."""
    changed = await db.execute(update(RedemptionQueueJob).where(
        RedemptionQueueJob.id == job.id, RedemptionQueueJob.status == "queued",
        RedemptionQueueJob.invite_phase == "none",
    ).values(status="failed", finished_at=get_now(), run_token=None, lease_expires_at=None)
        .execution_options(synchronize_session="fetch"))
    if changed.rowcount != 1:
        await db.rollback()
        return
    if job.claim_token:
        await db.execute(update(RedemptionCode).where(
            RedemptionCode.id == job.redemption_code_id,
            RedemptionCode.redeeming_token == job.claim_token,
        ).values(redeeming_token=None, redeeming_at=None))
    add_event(db, job, "failed", message)
    await db.execute(update(CustomerActionReceipt).where(
        CustomerActionReceipt.id.in_(select(RedemptionQueueConfirmation.receipt_id).where(
            RedemptionQueueConfirmation.task_id == job.id))
    ).values(outcome="failed", message=job.message, completed_at=get_now()))
    await db.commit()


async def _finish(job_id,owner,status,message,result=None):
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(RedemptionQueueJob).where(RedemptionQueueJob.id == job_id,
            RedemptionQueueJob.status == "processing",RedemptionQueueJob.run_token == owner))
        if not job:
            return
        if status != "completed":
            committed = await committed_result(db,job)
            if committed is not None:
                status,message,result = "completed","已恢复保存的兑换结果",committed
        diagnostic = diagnose(message)
        if status in {"failed", "needs_review"}:
            message = (
                f"{diagnostic['reason_label']}：{diagnostic['message']}"
                if diagnostic["message"] and diagnostic["message"] != diagnostic["reason_label"]
                else diagnostic["reason_label"]
            )
        job.status,job.finished_at = status,get_now()
        job.run_token = job.lease_expires_at = None
        if result is not None:
            job.result_encrypted = _pack(result)
        if status in {"failed","cancelled"} and job.invite_phase in {"none","rejected"} and job.claim_token:
            await db.execute(update(RedemptionCode).where(RedemptionCode.id==job.redemption_code_id,
                RedemptionCode.redeeming_token==job.claim_token).values(redeeming_token=None,redeeming_at=None))
        add_event(db,job,status,message)
        await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id.in_(select(RedemptionQueueConfirmation.receipt_id).where(RedemptionQueueConfirmation.task_id == job.id)))
            .values(outcome="succeeded" if status == "completed" else "unconfirmed" if status == "needs_review" else "failed",
                    message=job.message,completed_at=get_now()))
        await db.commit()


async def _worker(job_id,owner):
    context = {"id":job_id,"owner":owner,"invite_phase":"none"}
    context_token = _context.set(context)
    heartbeat = asyncio.create_task(_heartbeat(job_id,owner))
    try:
        result = await asyncio.wait_for(_executor(job_id,owner),timeout=EXECUTION_TIMEOUT)
        if hasattr(result,"model_dump"):
            result = result.model_dump()
        if result.get("success"):
            await _finish(job_id,owner,"completed",result.get("message") or "兑换已完成",result)
        else:
            await _finish(job_id,owner,"needs_review" if uncertain_invite() else "failed",result.get("error") or "兑换未完成")
    except asyncio.CancelledError:
        await _finish(job_id,owner,"needs_review" if uncertain_invite() else "failed",
                      "执行中断，已保存进度，请核对兑换结果；不会自动重复邀请" if uncertain_invite()
                      else "执行已停止，尚未发送邀请，卡密占用已释放")
        raise
    except Exception as exc:
        detail = getattr(exc,"detail",None)
        # Python 3.10 里 asyncio.wait_for 抛的是 asyncio.TimeoutError，与内建
        # TimeoutError 并不是同一个类，必须一起判断。
        if isinstance(exc,(asyncio.TimeoutError,TimeoutError)):
            # 只有真正开始执行的任务才会走到这里：超过 2 分钟强制收口。
            # 未发出邀请时直接返还卡密占用；邀请状态不确定时保留任务核对。
            message = ("执行超过 2 分钟仍未完成，已停止本次执行；邀请结果需要核对，不会自动重复发送"
                       if uncertain_invite() else
                       "执行超过 2 分钟仍未完成，已自动停止并释放卡密占用；本次未发送邀请、未扣次数，可重新兑换")
        else:
            message = detail if isinstance(detail,str) else str(exc) if isinstance(exc,OutcomeUncertain) else "兑换执行未完成，请核对任务结果"
        await _finish(job_id,owner,"needs_review" if uncertain_invite() else "failed",message)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat,return_exceptions=True)
        _context.reset(context_token)
        RUNNING.pop(job_id,None)


async def _heartbeat(job_id,owner):
    while True:
        await asyncio.sleep(20)
        async with AsyncSessionLocal() as db:
            await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == job_id,
                RedemptionQueueJob.status == "processing",RedemptionQueueJob.run_token == owner)
                .values(lease_expires_at=get_now()+timedelta(minutes=3)))
            await db.commit()


async def tick():
    from app.services.redemption_dispatch import execution_available, is_next
    async with _dispatch_lock:
        async with AsyncSessionLocal() as db:
            # Keep ambiguous cards protected from legacy expiry/refund paths.
            pending = (await db.scalars(select(RedemptionQueueJob).where(RedemptionQueueJob.status == "needs_review",
                RedemptionQueueJob.claim_token.is_not(None)))).all()
            for waiting in pending:
                await db.execute(update(RedemptionCode).where(RedemptionCode.id == waiting.redemption_code_id,
                    RedemptionCode.redeeming_token == waiting.claim_token,
                    or_(RedemptionCode.redeeming_at.is_(None),RedemptionCode.redeeming_at < get_now()-timedelta(minutes=1)))
                    .values(redeeming_at=get_now()))
            await db.commit()
            active = await db.scalar(select(func.count()).select_from(RedemptionQueueJob).where(RedemptionQueueJob.status == "processing"))
            from app.services.redeem_flow import active_team_ids
            busy = set((await db.scalars(select(RedemptionQueueJob.target_team_id).where(
                RedemptionQueueJob.status == "processing",
                RedemptionQueueJob.target_team_id.is_not(None)))).all()) | active_team_ids()
            jobs = list((await db.scalars(select(RedemptionQueueJob).where(
                RedemptionQueueJob.status == "queued").order_by(RedemptionQueueJob.id).limit(MAX_QUEUED))).all())
            for job in jobs:
                # 排队阶段不做超时释放：等到名额、Team 空闲，或由用户主动取消。
                if not await db.scalar(select(execution_available())):
                    continue
                if not await is_next(db, "ordinary", job.id):
                    continue
                ready, target, wait_reason = await _dispatch_team(db, job, busy)
                if not ready:
                    if target is None:
                        await _fail_queued(db, job, wait_reason or "没有可兑换席位，请稍后重新兑换")
                        continue
                    if wait_reason and job.message != wait_reason:
                        add_event(db, job, "waiting_for_capacity", wait_reason)
                        await db.commit()
                    continue
                owner = secrets.token_hex(16)
                changed = await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == job.id,
                    RedemptionQueueJob.status == "queued", execution_available()).values(status="processing",run_token=owner,
                    started_at=get_now(),lease_expires_at=get_now()+timedelta(minutes=3),
                    target_team_id=target).execution_options(synchronize_session="fetch"))
                if changed.rowcount != 1:
                    await db.rollback()
                    continue
                add_event(db,job,"validating","开始核对卡密及交付信息")
                await db.commit()
                active += 1
                if target is not None:
                    busy.add(target)
                RUNNING[job.id] = asyncio.create_task(_worker(job.id,owner),name=f"redemption-queue-{job.id}")


async def maintenance_tick():
    """Official review must not delay an HTTP submission or normal dispatch."""
    global _last_reconcile
    if _reconcile_lock.locked() or (_last_reconcile and (get_now() - _last_reconcile).total_seconds() < 30):
        return
    async with _reconcile_lock:
        _last_reconcile = get_now()
        try:
            await reconcile_review_jobs(limit=5)
        except Exception:
            logger.exception("待核对兑换任务自愈失败")


async def committed_result(db,job):
    if job.result_encrypted:
        return _unpack(job.result_encrypted)
    record = await db.get(RedemptionRecord,job.redemption_record_id) if job.redemption_record_id else None
    if not record:
        return None
    code = await db.get(RedemptionCode,job.redemption_code_id)
    if not code or record.code != code.code or record.email.strip().lower() != str(job.email or "").strip().lower():
        return None
    from app.services.redeem_flow import redeem_flow_service
    team = await db.get(Team,record.team_id)
    expiry = code.valid_until_at or (code.warranty_expires_at if code.has_warranty else None)
    return {"success":True,"delivery_mode":"invite","message":"兑换记录已恢复",
        "status_token":redeem_flow_service.create_status_token(record.id,record.email,record.team_id),
        "code_valid_until":to_app_timezone_iso(expiry),
        "team_info":{"id":record.team_id,"team_name":team.team_name if team else "已记录工作区","redeemed_email":record.email,
            "seat_type":record.seat_type,"code_valid_until":to_app_timezone_iso(expiry),
            "team_expires_at":to_app_timezone_iso(team.expires_at) if team else None}}


async def recover():
    """Run before dispatch. Unknown remote outcomes never return to queued."""
    async with AsyncSessionLocal() as db:
        jobs = (await db.scalars(select(RedemptionQueueJob).where(RedemptionQueueJob.status.in_(("processing","needs_review"))))).all()
        for job in jobs:
            result = await committed_result(db,job)
            if result:
                job.result_encrypted, job.status = _pack(result),"completed"
                message = "已恢复此前保存的兑换记录，未重复发送邀请"
            else:
                if job.status == "needs_review":
                    continue
                if job.invite_phase in ("none", "rejected"):
                    job.status = "failed"
                    code = await db.get(RedemptionCode, job.redemption_code_id)
                    if code is not None and code.status == "unused":
                        _release_held_card(code, job)
                    message = "任务中断前未成功发送邀请，卡密占用已释放"
                else:
                    job.status = "needs_review"
                    message = "执行曾中断，兑换结果待核对；系统不会自动重复邀请"
            job.run_token=job.lease_expires_at=None
            job.finished_at=get_now()
            add_event(db,job,job.status,message)
            await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id.in_(select(RedemptionQueueConfirmation.receipt_id).where(RedemptionQueueConfirmation.task_id == job.id)))
                .values(outcome="succeeded" if job.status == "completed" else
                        "failed" if job.status == "failed" else "unconfirmed",message=message,completed_at=get_now()))
        await db.commit()


async def shutdown():
    tasks=list(RUNNING.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks,return_exceptions=True)
    RUNNING.clear()
