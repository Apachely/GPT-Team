"""Unified, read-through task history. Original rows and event IDs remain intact."""
from __future__ import annotations

import json
import re
import hashlib
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import String, case, cast, func, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (CredentialAsset, OperationLog, ProvisioningBatch, ProvisioningJob, ProvisioningJobEvent, ProvisioningMailbox,
                        RedemptionCode, RedemptionQueueJob, RedemptionQueueEvent, Team, WarrantyBinding, WarrantyEvent,
                        WarrantyOperation)
from app.register.models import AccountOperation, RefreshJob, RegisteredAccount
from app.services.account_operations import _view
from app.services.redemption_diagnostics import diagnose
from app.utils.redaction import short_redemption_code
from app.utils.time_utils import get_now, to_app_timezone_iso

router = APIRouter(prefix="/json-assets/task-history", tags=["admin-task-history"])
NO_STORE = {"Cache-Control": "no-store, private"}
ACTIVE = {"pending", "queued", "processing", "running", "cancelling", "retryable_failed", "waiting_seat", "review", "waiting_user"}
NAMES = {"register": "注册账号", "authorize": "注册并授权", "deliver": "产出成品", "join": "加入工作区",
         "add_phone": "补授权", "verify_asset": "成品核验", "liveness": "测活", "repair": "401／凭据修复", "redemption": "前台兑换",
         "warranty": "质保任务", "replacement": "换绑", "cleanup": "卡密关闭／清退",
         "security_cleanup": "匿名／未授权清理", "expiry_cleanup": "到期清退",
         "system_maintenance": "系统维护"}
AUDIT_TASK_TYPES = {
    "system.member.unauthorized_auto_kick": "security_cleanup",
    "system.member.admin_invited_auto_kick": "security_cleanup",
    "system.member.warranty_auto_kick": "expiry_cleanup",
    "member.email_authorization_cleanup_confirmed": "security_cleanup",
    "member.anonymous_cleanup_confirmed": "security_cleanup",
}
WORKBENCH_TYPES = {
    "redemption": ("redemption", "replacement"),
    "registration": ("register", "authorize", "deliver"),
    "liveness": ("liveness", "verify_asset"),
}
LABELS = {"pending": "排队中", "queued": "排队中", "processing": "执行中", "running": "执行中", "completed": "已完成",
          "partial_failed": "部分未完成", "failed": "失败", "permanent_failed": "失败", "retryable_failed": "等待重试",
          "manual_required": "待处理", "paused": "已暂停", "cancelled": "已取消", "cancelling": "等待当前项结束",
          "quarantined": "异常", "waiting_seat": "等待席位", "needs_review": "待核对", "review": "待核对", "waiting_user": "等待用户操作"}
REDEMPTION_STAGES = {"queued": "等待处理", "validating": "核对交付信息", "sending_invite": "发送工作区邀请",
    "recording": "保存兑换记录", "rejected": "邀请未成功", "reconciling": "核对邀请结果",
    "completed": "兑换完成", "failed": "兑换未完成", "needs_review": "等待核对结果", "cancelled": "已取消等待"}
WARRANTY_STAGES = {
    "queued": "排队中", "running": "执行中", "review": "待人工核对", "waiting_user": "等待用户退出旧账号",
    "waiting_user_old_exit": "等待旧账号退出", "confirming": "确认成员身份", "removing": "解除旧账号",
    "awaiting_removal_visibility": "等待解除结果", "inviting": "邀请新账号", "sending": "发送工作区邀请",
    "awaiting_invite_visibility": "等待邀请生效", "reconciling": "核对邀请结果", "completed": "兑换／换绑完成",
    "failed": "兑换／换绑失败", "cancelled": "已取消", "closing": "关闭卡密", "destroyed": "已结束",
}
WARRANTY_EVENT_LABELS = {
    "rate_limit_failed": "上游429限流，本次失败并返还次数，母号状态保持",
    "invite_response": "邀请接口返回结果",
    "rate_limit_failover": "母号限流，自动切换其他母号",
    "rate_limit_order_bound": "订单指定母号限流，返还本次次数",
    "confirmed": "已确认兑换",
    "order_seat_reserved": "已锁定订单席位",
    "invite_sending": "正在发送工作区邀请",
    "invite_reconciled": "已核实邀请已生效",
    "binding_committed": "新账号绑定已完成",
    "member_removed": "成员已移除",
    "member_joined_verified": "已按官方 UID 确认加入，未重复发送邀请",
    "grant_released_shared": "本卡绑定已解除，其他授权保留成员",
    "removal_response_completed": "官方已接受移除请求，等待成员列表同步",
    "removal_visibility_confirmed": "已核实成员已从官方列表移除",
    "invite_unconfirmed_failed": "邀请未能核实生效",
    "invite_outcome_protected": "邀请已发送或待核实，保留卡密占用",
    "invite_missing_manual_retry": "邀请未出现在官方列表，等待重新核对",
    "invite_abandoned_released": "邀请确认超时，已释放本次绑定",
    "invite_resend": "已重新发送工作区邀请",
    "invite_manual_retry": "已安排手动核对后的邀请重试",
    "waiting_user_old_exit": "等待旧账号自行退出工作区",
    "member_self_exit_confirmed": "已确认旧账号退出工作区",
    "needs_review": "需要管理员核对",
    "admin_retry_requested": "已安排继续核对原任务",
    "admin_remote_resolution": "已记录管理员核查结论",
    "legacy_policy_migrated": "历史卡密迁移完成",
    "policy_edited": "卡密规则已调整",
    "close_requested": "已发起卡密清退",
    "card_destroyed": "卡密已销毁，本卡授权已全部解除",
    "user_cancelled_before_execution": "用户已取消本次操作",
    "waiting_user_timeout": "等待用户操作超时",
    "seat_prepared": "已准备可兑换席位",
    "invite_missing_reinviting": "未查到邀请，正在重新邀请",
    "automatic_retry_scheduled": "已安排自动重试",
    "refunded_without_redemption": "未兑换退款已处理",
    "authorized_extension_8h": "已记录授权延长 8 小时",
    "expired_removal_retry_authorized": "到期清退已安排重试",
    "failed_after_old_release": "旧绑定已释放，新绑定未成功",
    "authorized_first_success_7d": "首次成功后的授权期限已设置",
    "redemption_refunded": "兑换返还已处理",
    "expired_removal_absence_reconciled": "已核实到期成员不在工作区",
    "admin_release_unconfirmed": "管理员已释放未确认操作",
    "released": "操作占用已释放",
    "invite_missing_auto_released": "未查到邀请，操作已自动释放",
    "historic_agent_order_imported": "历史会员订单已导入",
    "admin_usage_refund": "管理员已返还使用次数",
    "admin_stale_quota_released": "管理员已释放过期次数预留",
    "admin_restore_for_redeem": "管理员已恢复兑换资格",
    "admin_remove_phase_confirmed": "管理员已确认移除阶段",
    "admin_force_removal_confirmed": "管理员已确认强制移除结果",
    "admin_bulk_refund_cancel": "管理员批量返还并取消操作",
}


async def redemption_message_cleaner(db, row, cards=None):
    """Keep original logs intact; never return bearer links or known stored secrets."""
    if cards is None:
        code = await db.scalar(select(RedemptionCode.code).where(RedemptionCode.id == row.redemption_code_id))
    else:
        card = cards.get(row.redemption_code_id)
        code = card.code if card else None
    secrets = [code, row.run_token, row.claim_token, row.confirmation_nonce, row.token_hash,
               row.token_encrypted, row.payload_encrypted, row.result_encrypted]

    def safe(value):
        text = str(value or "")
        for secret in sorted((str(value) for value in secrets if value), key=len, reverse=True):
            text = text.replace(secret, "[已隐藏]")
        # Dynamic upstream errors may echo URL paths or labelled credentials.
        text = re.sub(r"(?i)(/(?:redeem/(?:delivery|tasks)|refresh/download)/)[^\s/?#\"'<>]+", r"\1[已隐藏]", text)
        text = re.sub(r"(?i)((?:[\w-]*token|authorization|password|(?:redemption_)?code|卡密|兑换码)[\"']?\s*[:=：]\s*[\"']?)[^\s,;\"'<>}&]+", r"\1[已隐藏]", text)
        text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [已隐藏]", text)
        text = re.sub(r"\b[A-Za-z0-9_-]{40,}(?:\.[A-Za-z0-9_-]+)*\b", "[已隐藏]", text)
        return clean(text)
    return safe


def clean(value):
    from app.register.service import _clean_message
    return _clean_message(str(value or ""))


def loads(value):
    try:
        return json.loads(value or "[]")
    except (ValueError, TypeError):
        return []


def job_status(job):
    if job.error_code == "BATCH_CANCELLED":
        return "cancelled"
    if job.status in {"queued", "retryable_failed"} and job.error_code in {"WAITING_SEAT", "NO_AVAILABLE_SEAT"}:
        return "waiting_seat"
    return job.status


def base(kind, identifier, subtype, status, created, **extra):
    value = {"key": f"{kind}:{identifier}", "kind": kind, "id": str(identifier), "type": subtype,
            "title": NAMES.get(subtype, subtype), "status": status, "status_label": LABELS.get(status, status),
            "created_at": to_app_timezone_iso(created), "active": status in ACTIVE, **extra}
    value["summary_revision"] = hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return value


def batch_status(batch, jobs):
    if batch.state != "active":
        return batch.state
    states = [job_status(job) for job in jobs]
    if "processing" in states:
        return "running"
    if "waiting_seat" in states:
        return "waiting_seat"
    if any(state in {"queued", "retryable_failed"} for state in states):
        return "queued"
    return "completed" if len(states) == batch.quantity and all(state == "completed" for state in states) else "manual_required"


async def _entity(db, kind, identifier):
    models = {"batch": ProvisioningBatch, "job": ProvisioningJob, "operation": AccountOperation, "repair": RefreshJob,
              "redemption": RedemptionQueueJob, "warranty": WarrantyOperation, "audit": OperationLog}
    if kind not in models:
        raise HTTPException(404, "任务不存在")
    model = models[kind]
    if kind in {"redemption", "audit"} and (not re.fullmatch(r"[0-9]{1,19}", identifier) or not 0 < int(identifier) < 2**63):
        raise HTTPException(404, "任务不存在")
    if kind in {"batch", "job", "redemption", "audit"}:
        if not identifier.isdigit():
            raise HTTPException(404, "任务不存在")
        row = await db.get(model, int(identifier))
    elif kind == "warranty":
        if not re.fullmatch(r"[0-9a-fA-F]{16,64}", identifier):
            raise HTTPException(404, "任务不存在")
        row = await db.get(model, identifier)
    else:
        key = AccountOperation.operation_uuid if kind == "operation" else RefreshJob.task_uuid
        row = await db.scalar(select(model).where(key == identifier))
    if row is None:
        raise HTTPException(404, "任务不存在")
    if kind == "audit" and row.action not in AUDIT_TASK_TYPES:
        raise HTTPException(404, "任务不存在")
    return row


async def summary(db, kind, row, related=None):
    if kind == "audit":
        subtype = AUDIT_TASK_TYPES.get(row.action, "system_maintenance")
        successful = row.result == "success"
        return base(kind, row.id, subtype, "completed" if successful else "failed", row.created_at,
                    total=1, completed=int(successful), message=clean(row.message),
                    error="" if successful else clean(row.message), error_code=row.error_code,
                    actor_name=row.actor_name, action=row.action, request_id=row.request_id,
                    duration_ms=row.duration_ms, stage="处理完成" if successful else "处理未完成",
                    finished_at=to_app_timezone_iso(row.created_at), target_type=row.target_type,
                    target_id=row.target_id)
    if kind == "batch":
        jobs = related["batch_jobs"].get(row.id, []) if related is not None else list(
            (await db.scalars(select(ProvisioningJob).where(ProvisioningJob.execution_batch_id == row.id))).all())
        completed = sum(job.status == "completed" for job in jobs)
        return base(kind, row.id, row.goal, batch_status(row, jobs), row.created_at, total=row.quantity,
                    completed=completed, success_count=completed, failed_count=sum(job_status(job) not in ACTIVE | {"completed", "paused", "cancelled"} for job in jobs),
                    error=clean(row.pause_reason), state=row.state, seat_type=row.seat_type,
                    started_at=to_app_timezone_iso(min((job.started_at for job in jobs if job.started_at), default=None)),
                    finished_at=to_app_timezone_iso(max((job.finished_at for job in jobs if job.finished_at), default=None)) if jobs and all(job.status not in ACTIVE for job in jobs) else None)
    if kind == "job":
        email = related["mailboxes"].get(row.mailbox_id) if related is not None else await db.scalar(
            select(ProvisioningMailbox.email_normalized).where(ProvisioningMailbox.id == row.mailbox_id))
        batch = (related["batches"].get(row.execution_batch_id) if related is not None else
                 await db.get(ProvisioningBatch, row.execution_batch_id)) if row.execution_batch_id else None
        return base(kind, row.id, batch.goal if batch else "authorize", job_status(row), row.created_at, email=email, total=1,
                    completed=int(row.status == "completed"), stage=clean(row.action or row.stage), error=clean(row.error_message),
                    started_at=to_app_timezone_iso(row.started_at), finished_at=to_app_timezone_iso(row.finished_at),
                    parent_key=f"batch:{row.execution_batch_id}" if row.execution_batch_id else None)
    if kind == "operation":
        view = _view(row)
        view.pop("events", None)
        view.pop("results", None)
        view.pop("status", None)
        view.pop("created_at", None)
        return base(kind, row.operation_uuid, row.operation, row.status, row.created_at, **view)
    if kind == "redemption":
        safe = await redemption_message_cleaner(db, row, related["cards"] if related is not None else None)
        mode = row.delivery_mode if row.delivery_mode in {"json", "invite"} else ""
        diagnostic = diagnose(row.message)
        team = (related["teams"].get(row.target_team_id) if related is not None else
                await db.get(Team, row.target_team_id)) if row.target_team_id else None
        card = related["cards"].get(row.redemption_code_id) if related is not None else await db.get(RedemptionCode, row.redemption_code_id)
        safe_message = safe(row.message)
        # Do not use the public queue view: it decrypts customer download results.
        return base(kind, row.id, "redemption", row.status, row.created_at, email=row.email,
                    total=1, completed=int(row.status == "completed"), stage=REDEMPTION_STAGES.get(row.stage, "处理兑换"),
                    message=safe_message, error=safe_message if row.status in {"failed", "needs_review"} else "",
                    error_code=diagnostic["error_code"] if row.status in {"failed", "needs_review"} else None,
                    reason_code=diagnostic["reason_code"] if row.status in {"failed", "needs_review"} else None,
                    reason_label=diagnostic["reason_label"] if row.status in {"failed", "needs_review"} else None,
                    retryable=diagnostic["retryable"] if row.status in {"failed", "needs_review"} else None,
                    started_at=to_app_timezone_iso(row.started_at), finished_at=to_app_timezone_iso(row.finished_at),
                    delivery_mode=mode, ip=row.ip_address, receipt_id=row.receipt_id,
                    card_id=row.redemption_code_id, card_ref=short_redemption_code(card.code) if card and card.code else None,
                    team_id=row.target_team_id, team_name=team.team_name if team else None,
                    result={"delivery_mode": mode, "team_id": row.target_team_id,
                            "redemption_record_id": row.redemption_record_id, "delivery_record_id": row.delivery_record_id}
                           if row.status == "completed" else None)
    if kind == "warranty":
        status = row.status
        terminal = status not in {"queued", "running", "review", "waiting_user"}
        card = related["cards"].get(row.card_id) if related is not None else await db.get(RedemptionCode, row.card_id)
        binding_emails = related["binding_emails"].get(row.card_id, []) if related is not None else (await db.scalars(select(WarrantyBinding.email).where(
            WarrantyBinding.card_id == row.card_id,
            WarrantyBinding.email.is_not(None),
        ))).all()
        if row.kind == "close":
            operation_emails = related["operation_emails"].get(row.card_id, []) if related is not None else (await db.scalars(select(WarrantyOperation.email).where(
                WarrantyOperation.card_id == row.card_id,
                WarrantyOperation.email.is_not(None),
            ))).all()
            candidate_emails = [
                row.email, *(operation_emails or []), *(binding_emails or []),
                getattr(card, "used_by_email", None),
            ]
        else:
            candidate_emails = [row.email] if row.email else [*(binding_emails or []), getattr(card, "used_by_email", None)]
        emails = sorted(dict.fromkeys(
            [str(value).strip() for value in candidate_emails if str(value or "").strip()]
        ), key=str.casefold)
        subject_label = emails[0] if len(emails) == 1 else f"涉及账号 {len(emails)} 个" if emails else None
        subtype = {"close": "cleanup", "replace": "replacement", "add": "redemption"}.get(row.kind, "warranty")
        stage = WARRANTY_STAGES.get(row.stage, "处理质保操作")
        if row.kind == "close":
            stage = {"completed": "卡密清退完成", "destroyed": "卡密清退完成",
                     "failed": "卡密清退未完成", "closing": "正在关闭卡密",
                     "removing": "正在移除成员"}.get(row.stage, stage)
        return base(kind, row.id, subtype, status, row.created_at, email=row.email, total=1,
                    completed=int(status == "completed"), stage=stage,
                    message=clean(row.message), error=clean(row.message) if status in {"failed", "review", "waiting_user"} else "",
                    card_id=row.card_id, operation_kind=row.kind, seat_type=row.seat_type, team_id=row.team_id,
                    binding_id=row.binding_id, old_binding_id=row.old_binding_id, invite_phase=row.invite_phase,
                    old_released=bool(row.old_released), started_at=to_app_timezone_iso(row.created_at),
                    finished_at=to_app_timezone_iso(row.finished_at) if terminal else None,
                    emails=emails, subject_label=subject_label,
                    card_ref=short_redemption_code(card.code) if card and card.code else None,
                    card_status=card.status if card else None,
                    reason=clean(card.warranty_close_reason) if card and row.kind == "close" else None)
    email = related["assets"].get(row.asset_id) if related is not None else await db.scalar(
        select(CredentialAsset.email_normalized).where(CredentialAsset.id == row.asset_id))
    return base(kind, row.task_uuid, "repair", row.status, row.created_at, email=email or row.email_masked,
                total=1, completed=int(row.status == "completed"), error=clean(row.error_message), asset_id=row.asset_id,
                finished_at=to_app_timezone_iso(row.updated_at) if row.status not in ACTIVE else None)


async def page_summaries(db, records):
    """Load each source and its associations once for the whole page."""
    models = {"batch": ProvisioningBatch, "job": ProvisioningJob, "operation": AccountOperation,
              "repair": RefreshJob, "redemption": RedemptionQueueJob, "warranty": WarrantyOperation,
              "audit": OperationLog}
    objects = {}
    for kind, model in models.items():
        ids = [record["identifier"] for record in records if record["kind"] == kind]
        if not ids:
            continue
        key = AccountOperation.operation_uuid if kind == "operation" else RefreshJob.task_uuid if kind == "repair" else model.id
        if kind in {"batch", "job", "redemption", "audit"}:
            ids = [int(value) for value in ids]
        for row in (await db.scalars(select(model).where(key.in_(ids)))).all():
            objects[(kind, str(getattr(row, key.key)))] = row
    related = {"batch_jobs": defaultdict(list), "binding_emails": defaultdict(list),
               "operation_emails": defaultdict(list), "cards": {}, "mailboxes": {},
               "batches": {}, "teams": {}, "assets": {}}
    batches = [row.id for (kind, _), row in objects.items() if kind == "batch"]
    if batches:
        for row in (await db.scalars(select(ProvisioningJob).where(ProvisioningJob.execution_batch_id.in_(batches)))).all():
            related["batch_jobs"][row.execution_batch_id].append(row)
    jobs = [row for (kind, _), row in objects.items() if kind == "job"]
    mailbox_ids = {row.mailbox_id for row in jobs}
    if mailbox_ids:
        related["mailboxes"] = dict((await db.execute(select(ProvisioningMailbox.id, ProvisioningMailbox.email_normalized)
                                                    .where(ProvisioningMailbox.id.in_(mailbox_ids)))).all())
    batch_ids = {row.execution_batch_id for row in jobs if row.execution_batch_id}
    if batch_ids:
        related["batches"] = {row.id: row for row in (await db.scalars(
            select(ProvisioningBatch).where(ProvisioningBatch.id.in_(batch_ids)))).all()}
    warranties = [row for (kind, _), row in objects.items() if kind == "warranty"]
    redemptions = [row for (kind, _), row in objects.items() if kind == "redemption"]
    card_ids = {row.card_id for row in warranties} | {row.redemption_code_id for row in redemptions}
    if card_ids:
        related["cards"] = {row.id: row for row in (await db.scalars(
            select(RedemptionCode).where(RedemptionCode.id.in_(card_ids)))).all()}
    warranty_cards = {row.card_id for row in warranties}
    if warranty_cards:
        for cid, email in (await db.execute(select(WarrantyBinding.card_id, WarrantyBinding.email).where(
                WarrantyBinding.card_id.in_(warranty_cards), WarrantyBinding.email.is_not(None)))).all():
            related["binding_emails"][cid].append(email)
    close_cards = {row.card_id for row in warranties if row.kind == "close"}
    if close_cards:
        for cid, email in (await db.execute(select(WarrantyOperation.card_id, WarrantyOperation.email).where(
                WarrantyOperation.card_id.in_(close_cards), WarrantyOperation.email.is_not(None)))).all():
            related["operation_emails"][cid].append(email)
    team_ids = {row.target_team_id for row in redemptions if row.target_team_id}
    if team_ids:
        related["teams"] = {row.id: row for row in (await db.scalars(select(Team).where(Team.id.in_(team_ids)))).all()}
    asset_ids = {row.asset_id for (kind, _), row in objects.items() if kind == "repair" and row.asset_id}
    if asset_ids:
        related["assets"] = dict((await db.execute(select(CredentialAsset.id, CredentialAsset.email_normalized)
                                                 .where(CredentialAsset.id.in_(asset_ids)))).all())
    return [await summary(db, record["kind"], objects[(record["kind"], record["identifier"])], related)
            for record in records if (record["kind"], record["identifier"]) in objects]


def history_query(*, include_search=True, workbench=False):
    """Exclude background sources before counting/paging the workbench list."""
    P, J, O, R, Q, W = ProvisioningBatch, ProvisioningJob, AccountOperation, RefreshJob, RedemptionQueueJob, WarrantyOperation
    states = select(J.execution_batch_id.label("bid"),
                    func.sum(case((J.status == "processing", 1), else_=0)).label("running"),
                    func.sum(case((J.status.in_(("queued", "retryable_failed")) & J.error_code.in_(("WAITING_SEAT", "NO_AVAILABLE_SEAT")), 1), else_=0)).label("waiting"),
                    func.sum(case((J.status.in_(("queued", "retryable_failed")), 1), else_=0)).label("queued"),
                    func.sum(case((J.status == "completed", 1), else_=0)).label("completed")).group_by(J.execution_batch_id).subquery()
    status = case((P.state != "active", P.state), (states.c.running > 0, "running"), (states.c.waiting > 0, "waiting_seat"),
                  (states.c.queued > 0, "queued"), (states.c.completed == P.quantity, "completed"), else_="manual_required")
    # Search also covers emails inside multi-account tasks, without exposing credentials.
    batch_emails = select(func.group_concat(ProvisioningMailbox.email_normalized, " ")).select_from(J).join(ProvisioningMailbox).where(J.execution_batch_id == P.id).correlate(P).scalar_subquery()
    safe_payload = case((func.json_valid(O.payload_json) == 1, O.payload_json), else_="{}")
    ids = func.json_each(safe_payload, "$.account_ids").table_valued("value")
    operation_emails = select(func.group_concat(RegisteredAccount.email, " ")).select_from(RegisteredAccount).where(
        RegisteredAccount.id.in_(select(ids.c.value))).correlate(O).scalar_subquery()
    asset_emails = select(func.group_concat(CredentialAsset.email_normalized, " ")).where(
        CredentialAsset.id.in_(select(ids.c.value))).correlate(O).scalar_subquery()
    operation_search = case((O.operation == "verify_asset", asset_emails), else_=operation_emails)
    warranty_emails = select(func.group_concat(WarrantyBinding.email, " ")).where(
        WarrantyBinding.card_id == W.card_id).correlate(W).scalar_subquery()
    related_operation = W.__table__.alias("related_warranty_operation")
    closed_operation_emails = select(func.group_concat(related_operation.c.email, " ")).where(
        related_operation.c.card_id == W.card_id).correlate(W).scalar_subquery()
    closed_card_email = select(RedemptionCode.used_by_email).where(
        RedemptionCode.id == W.card_id).correlate(W).scalar_subquery()
    warranty_search = case((W.kind == "close",
        func.coalesce(W.email, "") + " " + func.coalesce(warranty_emails, "") + " "
        + func.coalesce(closed_operation_emails, "") + " " + func.coalesce(closed_card_email, "")),
        else_=func.coalesce(W.email, warranty_emails))
    standalone_status = case((J.error_code == "BATCH_CANCELLED", "cancelled"),
        (J.status.in_(("queued", "retryable_failed")) & J.error_code.in_(("WAITING_SEAT", "NO_AVAILABLE_SEAT")), "waiting_seat"), else_=J.status)
    def columns(kind, ident, created, subtype, state, email):
        return literal(kind).label("kind"), cast(ident, String).label("identifier"), created.label("created_at"), subtype.label("type"), state.label("status"), email.label("email")
    batches = select(*columns("batch", P.id, P.created_at, P.goal, status, batch_emails if include_search else literal(""))).outerjoin(states, states.c.bid == P.id)
    operations = select(*columns("operation", O.operation_uuid, O.created_at, O.operation, O.status, operation_search if include_search else literal("")))
    warranties = select(*columns("warranty", W.id, W.created_at, case(
        (W.kind == "close", "cleanup"), (W.kind == "replace", "replacement"),
        (W.kind == "add", "redemption"), else_="warranty"), W.status,
        warranty_search if include_search else literal("")))
    if workbench:
        batches = batches.where(P.goal.in_(WORKBENCH_TYPES["registration"]))
        operations = operations.where(O.operation.in_(WORKBENCH_TYPES["liveness"]))
        warranties = warranties.where(W.kind.in_(("add", "replace")))
    sources = [
        batches,
        select(*columns("job", J.id, J.created_at, literal("authorize"), standalone_status, ProvisioningMailbox.email_normalized)).join(ProvisioningMailbox).where(J.execution_batch_id.is_(None)),
        operations,
        select(*columns("redemption", Q.id, Q.created_at, literal("redemption"), Q.status, Q.email)),
        warranties,
    ]
    # Full history and explicit detail links remain available for audit use.
    if not workbench:
        sources.extend([
            select(*columns("repair", R.task_uuid, R.created_at, literal("repair"), R.status, CredentialAsset.email_normalized)).outerjoin(CredentialAsset, CredentialAsset.id == R.asset_id),
            select(*columns("audit", OperationLog.id, OperationLog.created_at, case(
                AUDIT_TASK_TYPES, value=OperationLog.action, else_="system_maintenance"),
                case((OperationLog.result == "success", "completed"), else_="failed"),
                func.coalesce(OperationLog.target_label, OperationLog.message, ""))).where(
                    OperationLog.action.in_(tuple(AUDIT_TASK_TYPES))),
        ])
    return union_all(*sources).subquery()


@router.get("")
async def history(q: str = Query("", max_length=255), type: str = "", status: str = "", from_date: str = Query("", alias="from"),
                  to_date: str = Query("", alias="to"), page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=100),
                  scope: Literal["all", "workbench"] = "all",
                  db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    source = history_query(include_search=bool(q.strip()), workbench=scope == "workbench")
    stmt = select(source)
    if q.strip():
        stmt = stmt.where(or_(source.c.email.contains(q.strip(), autoescape=True), source.c.identifier.contains(q.strip(), autoescape=True)))
    if scope == "workbench" and type in WORKBENCH_TYPES:
        stmt = stmt.where(source.c.type.in_(WORKBENCH_TYPES[type]))
    elif type == "warranty":
        stmt = stmt.where(source.c.kind == "warranty")
    elif type:
        stmt = stmt.where(source.c.type == type)
    if status:
        stmt = stmt.where(source.c.status.in_(ACTIVE) if status == "active" else source.c.status == status)
    try:
        if from_date:
            stmt = stmt.where(source.c.created_at >= datetime.strptime(from_date, "%Y-%m-%d"))
        if to_date:
            stmt = stmt.where(source.c.created_at < datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1))
    except ValueError:
        raise HTTPException(422, "日期格式应为 YYYY-MM-DD")
    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = (await db.execute(stmt.order_by(source.c.created_at.desc(), source.c.kind, source.c.identifier.desc()).offset((page-1)*page_size).limit(page_size))).mappings().all()
    items = await page_summaries(db, records)
    return JSONResponse({"items": items, "total": total, "page": page, "page_size": page_size}, headers=NO_STORE)


async def task_detail(db, kind, identifier, *, before=None, account_id=None, limit=200):
    row = await _entity(db, kind, identifier)
    view = await summary(db, kind, row)
    actions = []
    children = []
    if kind == "audit":
        detail = loads(row.details_json)
        events = [{"id": row.id, "time": to_app_timezone_iso(row.created_at),
                   "level": "INFO" if row.result == "success" else "ERROR",
                   "stage": view["title"], "message": clean(row.message)}]
        # Stored audit JSON is already sanitized; render scalar summaries only.
        view["summary_details"] = {
            key: clean(value) for key, value in detail.items()
            if key in {"checked", "kicked", "reconciled", "failed", "deferred", "processed",
                       "destroyed", "scanned", "team_id", "email", "uid", "reason", "error_code"}
            and isinstance(value, (str, int, float, bool))
        } if isinstance(detail, dict) else {}
        view.update(events=events, event_total=1, earlier_count=0, children=[], actions=[])
        return view
    if kind == "batch":
        if row.state == "active" and view["status"] != "completed":
            actions.append({"label": "暂停", "url": f"/admin/json-assets/batches/{row.id}/pause"})
        if row.state == "paused":
            actions.append({"label": "继续", "url": f"/admin/json-assets/batches/{row.id}/resume"})
        if row.state == "cancelled":
            actions.append({"label": "重新启动", "url": f"/admin/json-assets/batches/{row.id}/resume",
                            "confirm": "重新启动该批次？被取消且未执行的任务将重新入队。"})
        if row.state != "cancelled" and view["status"] != "completed":
            actions.append({"label": "取消未开始项", "url": f"/admin/json-assets/batches/{row.id}/cancel", "confirm": "取消未开始项？正在执行的账号将继续完成。"})
        jobs = (await db.scalars(select(ProvisioningJob).where(ProvisioningJob.execution_batch_id == row.id).order_by(ProvisioningJob.id))).all()
        children = [await summary(db, "job", job) for job in jobs]
    if kind == "job":
        batch = await db.get(ProvisioningBatch, row.execution_batch_id) if row.execution_batch_id else None
        dispatchable = (batch is None or batch.state == "active") and row.error_code != "BATCH_CANCELLED"
        existing = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.source_job_id == row.id).limit(1))
        from app.register.credentials import oauth_complete
        continuation = bool(batch and batch.goal == "deliver" and existing and not existing.asset_id
            and existing.email.casefold() == str(view.get("email") or "").casefold() and oauth_complete(
            {key: getattr(existing, key) for key in ("oauth_status", "refresh_token", "oauth_access_token", "id_token")}))
        if dispatchable and (not existing or continuation):
            if row.status in {"queued", "processing", "manual_required", "retryable_failed"}:
                actions.append({"label": "暂停", "url": f"/admin/json-assets/jobs/{row.id}/pause"})
            if row.status in {"retryable_failed", "manual_required", "paused"} and row.attempt_count < row.max_attempts:
                actions.append({"label": "继续" if row.status == "paused" else "重试", "url": f"/admin/json-assets/task-history/job/{row.id}/resume-workspace" if continuation else f"/admin/json-assets/jobs/{row.id}/retry"})
    if kind in {"batch", "job"}:
        stmt = select(ProvisioningJobEvent).join(ProvisioningJob, ProvisioningJob.id == ProvisioningJobEvent.job_id)
        stmt = stmt.where(ProvisioningJob.execution_batch_id == row.id) if kind == "batch" else stmt.where(ProvisioningJobEvent.job_id == row.id)
        event_total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        if before:
            stmt = stmt.where(ProvisioningJobEvent.id < before)
        rows = (await db.scalars(stmt.order_by(ProvisioningJobEvent.id.desc()).limit(limit))).all()
        events = [{"id": event.id, "time": to_app_timezone_iso(event.created_at), "level": event.level, "stage": event.stage,
                   "job_id": event.job_id, "message": clean(event.message)} for event in reversed(rows)]
        earlier = await db.scalar(select(func.count()).select_from(stmt.where(ProvisioningJobEvent.id < events[0]["id"]).subquery())) if events else 0
    elif kind == "redemption":
        stmt = select(RedemptionQueueEvent).where(RedemptionQueueEvent.task_id == row.id)
        event_total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        if before is not None:
            stmt = stmt.where(RedemptionQueueEvent.id < before)
        rows = (await db.scalars(stmt.order_by(RedemptionQueueEvent.id.desc()).limit(limit))).all()
        safe = await redemption_message_cleaner(db, row)
        events = []
        for event in reversed(rows):
            diagnostic = diagnose(event.message)
            events.append({
                "id": event.id,
                "time": to_app_timezone_iso(event.created_at),
                "level": "ERROR" if event.stage == "failed" else "WARN" if event.stage == "needs_review" else "INFO",
                "stage": REDEMPTION_STAGES.get(event.stage, "处理兑换"),
                "message": safe(event.message),
                "error_code": diagnostic["error_code"] if event.stage in {"failed", "needs_review"} else None,
                "reason_label": diagnostic["reason_label"] if event.stage in {"failed", "needs_review"} else None,
                "team_id": row.target_team_id,
            })
        earlier = await db.scalar(select(func.count()).select_from(stmt.where(RedemptionQueueEvent.id < events[0]["id"]).subquery())) if events else 0
    elif kind == "warranty":
        stmt = select(WarrantyEvent).where(WarrantyEvent.operation_id == row.id)
        event_total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        if before is not None:
            stmt = stmt.where(WarrantyEvent.id < before)
        rows = (await db.scalars(stmt.order_by(WarrantyEvent.id.desc()).limit(limit))).all()
        card = await db.get(RedemptionCode, row.card_id)
        card_ref = short_redemption_code(card.code) if card and card.code else None
        operation_ids = {event.operation_id for event in rows if event.operation_id}
        operation_rows = (await db.scalars(select(WarrantyOperation).where(
            WarrantyOperation.id.in_(operation_ids)
        ))).all() if operation_ids else []
        operation_map = {operation.id: operation for operation in operation_rows}
        parsed = []
        binding_ids = set()
        for event in rows:
            detail = loads(event.detail_json)
            detail = detail if isinstance(detail, dict) else {}
            value = detail.get("binding_id")
            if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                binding_ids.add(int(value))
            parsed.append((event, detail))
        binding_rows = (await db.scalars(select(WarrantyBinding).where(
            WarrantyBinding.id.in_(binding_ids)
        ))).all() if binding_ids else []
        binding_map = {binding.id: binding for binding in binding_rows}

        def event_view(event, detail):
            operation = operation_map.get(event.operation_id)
            binding_id = detail.get("binding_id")
            binding = binding_map.get(int(binding_id)) if str(binding_id or "").isdigit() else None
            evidence = detail.get("removal_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            subject_email = (
                detail.get("email") or evidence.get("email")
                or (binding.email if binding else None)
                or (operation.email if operation else None)
                or row.email
            )
            team_id = (
                detail.get("team_id") or evidence.get("team_id")
                or (binding.team_id if binding else None)
                or (operation.team_id if operation else None)
                or row.team_id
            )
            label = WARRANTY_EVENT_LABELS.get(
                event.kind, WARRANTY_STAGES.get(event.kind, f"事件：{clean(event.kind)}")
            )
            raw_message = detail.get("message") or detail.get("error")
            if raw_message:
                message = clean(raw_message)
                message = message if message == label else f"{label}：{message}"
            elif event.kind == "close_requested" and detail.get("reason"):
                message = f"{label}，原因：{clean(detail['reason'])}"
            else:
                message = label
            level = "ERROR" if any(token in event.kind.lower() for token in ("failed", "error", "expired")) else "WARN" if any(token in event.kind.lower() for token in ("review", "uncertain", "waiting")) else "INFO"
            single_subject = view.get("subject_label") if len(view.get("emails") or []) == 1 else None
            subject_email = subject_email or single_subject
            return {"id": event.id, "time": to_app_timezone_iso(event.created_at), "level": level,
                    "stage": label, "subject_email": subject_email,
                    "team_id": team_id, "card_ref": card_ref, "message": message}

        events = [event_view(event, detail) for event, detail in reversed(parsed)]
        earlier = await db.scalar(select(func.count()).select_from(stmt.where(WarrantyEvent.id < events[0]["id"]).subquery())) if events else 0
    else:
        events = loads(row.events_json)
        if account_id is not None:
            events = [event for event in events if event.get("account_id") == account_id]
        events = [{**event, "id": int(event.get("id") or index+1), "message": clean(event.get("message"))} for index, event in enumerate(events)]
        event_total = len(events)
        eligible = [event for event in events if before is None or event["id"] < before]
        events = eligible[-limit:]
        earlier = max(0, len(eligible)-len(events))
        if kind == "operation":
            payload = loads(row.payload_json)
            ids = payload.get("account_ids", []) if isinstance(payload, dict) else []
            model = CredentialAsset if row.operation == "verify_asset" else RegisteredAccount
            email_column = CredentialAsset.email_normalized if model == CredentialAsset else RegisteredAccount.email
            emails = dict((await db.execute(select(model.id, email_column).where(model.id.in_(ids)))).all()) if ids else {}
            results = {result.get("id"): result for result in loads(row.results_json)}
            for index, aid in enumerate(ids):
                result = results.get(aid)
                state = ("completed" if result.get("success") else "failed") if result else row.status if index == row.cursor else "pending"
                children.append({"key": view["key"], "account_id": aid, "email": emails.get(aid) or f"账号 #{aid}", "status": state,
                                 "status_label": LABELS.get(state, state), "error": clean(result.get("message")) if result else ""})
            if row.status in {"pending", "running", "waiting_seat"}:
                actions.append({"label": "取消未开始项", "url": f"/admin/json-assets/account-operations/{row.operation_uuid}/cancel", "confirm": "取消未开始项？当前账号继续处理。"})
            if row.status in {"partial_failed", "failed", "cancelled"}:
                actions.append({"label": "重试未完成项", "url": f"/admin/json-assets/task-history/operation/{row.operation_uuid}/retry", "confirm": "创建新任务处理未完成项？原任务和日志将保留。"})
        elif kind == "repair" and row.status == "failed":
            actions.append({"label": "重试修复", "url": "/admin/json-assets/accounts/refresh", "body": {"asset_ids": [row.asset_id]}})
    view.update(events=events, event_total=event_total, earlier_count=earlier, children=children, actions=actions)
    return view


@router.get("/{kind}/{identifier}")
async def detail(kind: str, identifier: str, before: int | None = Query(None, ge=1), account_id: int | None = Query(None, ge=1),
                 db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    return JSONResponse(await task_detail(db, kind, identifier, before=before, account_id=account_id), headers=NO_STORE)


@router.get("/{kind}/{identifier}/events")
async def events(kind: str, identifier: str, request: Request, account_id: int | None = Query(None, ge=1),
                 principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    from app.services.task_stream import snapshot_session, snapshot_stream
    async def load():
        async with snapshot_session(AsyncSessionLocal) as db:
            return await task_detail(db, kind, identifier, account_id=account_id)
    # Authentication has finished. Its shared request session must not hold a
    # connection for the lifetime of the streaming response.
    await db.rollback()
    await load()
    return snapshot_stream(request, load, interval=2,
                           terminal=lambda value: not value.get("active"))


@router.post("/operation/{identifier}/retry")
async def retry_operation(identifier: str, request: Request, db: AsyncSession = Depends(get_db),
                          principal: dict = Depends(require_super_admin_session)):
    from app.services import account_operations
    from app.services.audit import enrich_audit_context
    row = await _entity(db, "operation", identifier)
    if row.status not in {"partial_failed", "failed", "cancelled"}:
        raise HTTPException(409, "任务尚未结束")
    payload = loads(row.payload_json)
    succeeded = {item.get("id") for item in loads(row.results_json) if item.get("success")}
    ids = [aid for aid in payload.get("account_ids", []) if aid not in succeeded]
    if not ids:
        raise HTTPException(409, "没有未完成项")
    try:
        result = await account_operations.create(row.operation, ids, actor_id=principal["principal_id"],
            idempotency_key=request.headers.get("Idempotency-Key", ""), workspace_type=payload.get("workspace_type", ""))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    await account_operations.tick()
    enrich_audit_context(target_type="account_operation", target_id=row.id, message="保留原任务，重试未完成项")
    return JSONResponse({"success": True, **result, "key": f"operation:{result['job_id']}"}, status_code=202, headers=NO_STORE)


@router.post("/job/{identifier}/resume-workspace")
async def resume_workspace(identifier: str, db: AsyncSession = Depends(get_db),
                           principal: dict = Depends(require_super_admin_session)):
    """Resume only the existing authorized account; never re-register or replace it."""
    from app.register.credentials import oauth_complete
    from app.services.audit import enrich_audit_context
    row = await _entity(db, "job", identifier)
    batch = await db.get(ProvisioningBatch, row.execution_batch_id) if row.execution_batch_id else None
    account = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.source_job_id == row.id))
    mailbox = await db.get(ProvisioningMailbox, row.mailbox_id)
    valid = (batch and batch.goal == "deliver" and batch.state == "active" and row.error_code != "BATCH_CANCELLED"
             and row.status in {"paused", "manual_required", "retryable_failed"} and row.attempt_count < row.max_attempts
             and account and mailbox and account.email.casefold() == mailbox.email_normalized.casefold()
             and not account.asset_id and oauth_complete({key: getattr(account,key) for key in
                 ("oauth_status", "refresh_token", "oauth_access_token", "id_token")}))
    if not valid:
        raise HTTPException(409, "当前账号或任务不满足继续分配条件，请核对授权、成品和任务状态")
    if row.lease_owner and row.lease_expires_at and row.lease_expires_at > get_now():
        raise HTTPException(409, "当前执行尚未结束，请稍后继续")
    changed = await db.execute(update(ProvisioningJob).where(ProvisioningJob.id == row.id,
        ProvisioningJob.status == row.status, ProvisioningJob.lease_owner == row.lease_owner,
        ProvisioningJob.attempt_count == row.attempt_count,
        select(ProvisioningBatch.id).where(ProvisioningBatch.id == row.execution_batch_id,
            ProvisioningBatch.state == "active", ProvisioningBatch.goal == "deliver").exists(),
        select(RegisteredAccount.id).where(RegisteredAccount.id == account.id, RegisteredAccount.source_job_id == row.id,
            RegisteredAccount.asset_id.is_(None), RegisteredAccount.oauth_status == "completed",
            ProvisioningMailbox.id == row.mailbox_id, func.lower(RegisteredAccount.email) == func.lower(ProvisioningMailbox.email_normalized)).exists())
        .values(status="queued", stage="workspace", action="等待继续分配工作区", error_code=None, error_message=None,
                finished_at=None, next_retry_at=None, lease_owner=None, lease_expires_at=None)
        .execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, "任务状态已变化，请查看最新记录")
    db.add(ProvisioningJobEvent(job_id=row.id, level="INFO", stage="workspace", status="queued",
        message="管理员继续分配工作区，沿用已授权账号"))
    await db.commit()
    enrich_audit_context(target_type="provisioning_job", target_id=row.id, message="沿用已有账号继续分配工作区")
    from app.register.engine import tick
    await tick()
    return JSONResponse({"success": True, "message": "已继续分配工作区，原账号和历史保留"}, headers=NO_STORE)

@router.post("/repair/{task_uuid}/cancel")
async def cancel_repair_job(task_uuid: str, request: Request, db: AsyncSession = Depends(get_db),
                            principal: dict = Depends(require_super_admin_session)):
    """强制结束卡住的 401 修复任务。"""
    from app.register.refresh import admin_cancel_job
    from app.services.audit import enrich_audit_context
    try:
        result = await admin_cancel_job(task_uuid)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    enrich_audit_context(target_type="repair_job", message="管理员强制结束修复任务",
                         details={"task_uuid": task_uuid, **result})
    return JSONResponse({"success": True, **result}, headers=NO_STORE)
