"""管理员 JSON 账号中心。"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.models import CredentialAsset, ProvisioningJob, ProvisioningJobEvent, ProvisioningMailbox, RedemptionCode, WarrantyTicket
from app.services.audit import enrich_audit_context
from app.services.encryption import encryption_service
from app.services.json_delivery import JsonDeliveryError, json_delivery_service
from app.services.mailbox_pool import USAGE_OPTIONS, describe_usage, used_expression
from app.services.production_config import load_config, public_config, save_config
from app.utils.time_utils import get_now

router = APIRouter(prefix="/json-assets", tags=["admin-json-assets"])


async def _payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    if "application/json" in content_type:
        value = await request.json()
    else:
        form = await request.form()
        value = dict(form)
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail="请求参数无效")
    return {key: item for key, item in value.items() if key not in {"csrf_token", "_csrf"}}


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _status_label(value: str) -> str:
    return {
        "ready": "可售",
        "reserved": "已预留",
        "delivered": "已交付",
        "revoked": "已撤销",
        "expired": "已过期",
        "quarantined": "异常隔离",
        "queued": "待处理",
        "processing": "处理中",
        "completed": "已完成",
        "retryable_failed": "可重试失败",
        "manual_required": "待人工处理",
        "permanent_failed": "永久失败",
        "paused": "已暂停",
        "failed": "失败",
        "consumed": "已使用",
        "pending": "待使用",
        "reviewing": "核验中",
        "waiting_user": "待用户补充",
        "replaced": "已替换",
        "rejected": "已驳回",
        "closed": "已关闭",
        "missing": "未生成",
        "unbound": "未绑定",
    }.get(value, value or "未知")


def _stage_label(value: str) -> str:
    return {
        "queued": "待注册",
        "register": "自动注册",
        "verify": "邮箱验证",
        "oauth": "OAuth 授权",
        "workspace": "分配工作区",
        "export": "整理凭据",
        "persist": "写入账号库",
        "completed": "账号已保存",
    }.get(str(value or "").strip().lower(), value or "待处理")


def _code_label(value: str) -> str:
    return {
        "unused": "未使用",
        "used": "已使用",
        "warranty_active": "质保中",
        "destroyed": "已作废",
        "expired": "已过期",
    }.get(str(value or "").strip().lower(), value or "未绑定")


def _mask_code(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "****"
    return f"{raw[:4]}****{raw[-4:]}"


def _source_host(encrypted_url: str) -> str:
    try:
        from urllib.parse import urlsplit

        host = urlsplit(encryption_service.decrypt_token(encrypted_url)).hostname
        return host or "接码 URL 已保存"
    except Exception:
        return "接码 URL 已保存"


def _decorate_job(item: dict[str, Any]) -> dict[str, Any]:
    item["stage_label"] = _stage_label(item.get("stage"))
    item["status_label"] = {"queued": "待启动", "processing": "执行中", "manual_required": "待处理"}.get(item.get("status"), _status_label(item.get("status")))
    if item.get("error_code") == "SMS_PENDING":
        item["status_label"] = "待接码"
        item["status_tone"] = "warning"
        item["sms_pending"] = True
    if item.get("error_code") == "OAUTH_PENDING":
        item["status_label"] = "待补授权"
        item["status_tone"] = "warning"
        item["action"] = "账号已注册，待补授权"
    return item


def _mailbox_pool_query(query: str = "", status_filter: str = ""):
    stmt = select(ProvisioningMailbox)
    if query:
        stmt = stmt.where(or_(
            ProvisioningMailbox.email_normalized.contains(query.strip(), autoescape=True),
            ProvisioningMailbox.batch_id.contains(query.strip(), autoescape=True),
        ))
    if status_filter in {"used", "unused"}:
        stmt = stmt.where(used_expression() if status_filter == "used" else ~used_expression())
    elif status_filter:
        stmt = stmt.where(ProvisioningMailbox.status == status_filter)
    return stmt


async def _mailbox_pool_rows(
    db: AsyncSession,
    *,
    limit: int = 25,
    offset: int = 0,
    query: str = "",
    status_filter: str = "",
) -> list[dict[str, Any]]:
    stmt = _mailbox_pool_query(query, status_filter).order_by(ProvisioningMailbox.created_at.desc(), ProvisioningMailbox.id.desc()).offset(offset).limit(limit)
    mailboxes = list((await db.execute(stmt)).scalars().all())
    if not mailboxes:
        return []
    mailbox_ids = [mailbox.id for mailbox in mailboxes]
    linked_asset = select(CredentialAsset.id).where(
        CredentialAsset.source_job_id == ProvisioningJob.id,
    ).correlate(ProvisioningJob).exists()
    result = await db.execute(
        select(ProvisioningJob, linked_asset)
        .where(ProvisioningJob.mailbox_id.in_(mailbox_ids))
        .order_by(ProvisioningJob.created_at.desc(), ProvisioningJob.id.desc())
    )
    by_mailbox: dict[int, ProvisioningJob] = {}
    delete_reasons: dict[int, str] = {}
    edit_reasons: dict[int, str] = {}
    for job, has_asset in result.all():
        by_mailbox.setdefault(job.mailbox_id, job)
        reason = json_delivery_service.job_delete_reason(job, has_asset)
        if reason:
            delete_reasons[job.mailbox_id] = reason
        if job.status == "processing" or (job.lease_owner and job.lease_expires_at and job.lease_expires_at > get_now()):
            edit_reasons[job.mailbox_id] = "正在执行的邮箱来源不能修改"

    rows: list[dict[str, Any]] = []
    from app.register.models import RegisteredAccount
    emails=[mailbox.email_normalized for mailbox in mailboxes]
    accounts={row.email:row for row in (await db.scalars(select(RegisteredAccount).where(RegisteredAccount.email.in_(emails)))).all()}
    known=set(accounts)
    known.update((await db.scalars(select(CredentialAsset.email_normalized).where(CredentialAsset.email_normalized.in_(emails)))).all())
    for mailbox in mailboxes:
        job = by_mailbox.get(mailbox.id)
        rows.append({
            "id": mailbox.id,
            "email": mailbox.email_normalized,
            "email_value": mailbox.email_normalized,
            "batch_id": mailbox.batch_id,
            "status": mailbox.status,
            "status_label": {"queued": "已入队", "processing": "使用中"}.get(mailbox.status, _status_label(mailbox.status)),
            **describe_usage(mailbox, job,known_account=mailbox.email_normalized in known,account=accounts.get(mailbox.email_normalized)),
            "edit_block_reason": edit_reasons.get(mailbox.id, ""),
            "delete_block_reason": delete_reasons.get(mailbox.id, ""),
            "source_host": _source_host(mailbox.verification_url_encrypted),
            "job_id": job.id if job else None,
            "created_at": mailbox.created_at,
            "updated_at": mailbox.updated_at,
        })
    return rows


async def _context(request: Request, db: AsyncSession, principal: dict[str, Any], section: str = "jobs", *, query: str = "", status_filter: str = "", page: int = 1, mailbox_status: str = "", include_pool: bool = True) -> dict[str, Any]:
    from app.routes.admin import build_admin_base_context

    section = {
        "overview": "jobs",
        "import": "mailbox_pool",
        "deliveries": "jobs",
        "warranty": "assets",
        "logs": "jobs",
    }.get(section, section)
    section = section if section in {"assets", "mailbox_pool", "jobs", "history", "accounts"} else "jobs"
    query = query.strip()
    page_size = 25
    asset_rows, jobs, mailboxes = [], [], []
    total = 0
    status_counts = {}
    pending_batches = []
    if section == "assets":
        stmt = (
            select(CredentialAsset, RedemptionCode)
            .outerjoin(RedemptionCode, RedemptionCode.id == CredentialAsset.reserved_code_id)
        )
        if query:
            stmt = stmt.where(or_(
                CredentialAsset.email_normalized.contains(query, autoescape=True),
                CredentialAsset.asset_uuid.contains(query, autoescape=True),
                RedemptionCode.code.contains(query, autoescape=True),
            ))
        if status_filter:
            if status_filter=="ready":
                from app.services.json_delivery import available_asset_conditions
                stmt=stmt.where(*available_asset_conditions())
            else:
                stmt = stmt.where(CredentialAsset.status == status_filter)
        total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        asset_result = await db.execute(stmt.order_by(CredentialAsset.created_at.desc(), CredentialAsset.id.desc()).offset((page - 1) * page_size).limit(page_size))
        for asset, code in asset_result.all():
            asset_rows.append({
                "id": asset.id,
                "asset_uuid": asset.asset_uuid,
                "email": asset.email_normalized,
                "provider": asset.provider,
                "team_id": asset.team_id,
                "status": asset.status,
                "status_label": _status_label("expired" if asset.status == "ready" and asset.credential_expires_at and asset.credential_expires_at <= get_now() else asset.status),
                "card_status": code.status if code else "unbound",
                "card_status_label": _code_label(code.status) if code else "未绑定",
                "card_code": _mask_code(code.code) if code else None,
                "credential_expires_at": asset.credential_expires_at,
                "seat_type": asset.seat_type,
                "last_validated_at": asset.last_validated_at,
                "delivered_at": asset.delivered_at,
                "created_at": asset.created_at,
                "source_job_id": asset.source_job_id,
            })
        from app.services.account_quota import attach
        await attach(db, "assets", asset_rows)
        status_counts = dict((await db.execute(select(CredentialAsset.status, func.count()).group_by(CredentialAsset.status))).all())
    if section in {"jobs", "history"}:
        filters = dict(section=section, query=query, status_filter=status_filter)
        stmt = json_delivery_service.jobs_query(**filters)
        total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        jobs = await json_delivery_service.list_jobs(db, limit=page_size, offset=(page - 1) * page_size, **filters)
        status_rows = (await db.execute(select(ProvisioningJob.status, func.count()).group_by(ProvisioningJob.status))).all()
        status_counts = dict(status_rows)
    if section == "accounts":
        from app.register.join import list_accounts
        account_rows = await list_accounts(db, q=query, join_status=status_filter)
        total = len(account_rows)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        accounts = account_rows[(page - 1) * page_size: page * page_size]
        status_counts = {}
    if section == "jobs" and include_pool:
        available = json_delivery_service.available_mailboxes().subquery()
        pending_batches = [
            {"batch_id": batch, "count": count}
            for batch, count in (await db.execute(select(available.c.batch_id, func.count()).group_by(available.c.batch_id).order_by(available.c.batch_id))).all()
        ]
    if section == "mailbox_pool":
        stmt = _mailbox_pool_query(query, mailbox_status)
        total = int(await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        page = min(page, max(1, (total + page_size - 1) // page_size))
        mailboxes = await _mailbox_pool_rows(db, limit=page_size, offset=(page - 1) * page_size, query=query, status_filter=mailbox_status)
        used = used_expression()
        counts = (await db.execute(select(used, func.count()).select_from(ProvisioningMailbox).group_by(used))).all()
        status_counts = {"used": 0, "unused": 0}
        for is_used, count in counts:
            status_counts["used" if is_used else "unused"] = count
    for item in jobs:
        _decorate_job(item)
    options = {
        "jobs": [("queued", "待启动"), ("processing", "执行中"), ("manual_required", "待处理"), ("retryable_failed", "可重试"), ("paused", "已暂停")],
        "history": [("completed", "已完成"), ("permanent_failed", "失败"), ("quarantined", "已隔离")],
        "assets": [("ready", "可售"), ("reserved", "已预留"), ("delivered", "已交付"), ("revoked", "已撤销"), ("expired", "已过期"), ("quarantined", "已隔离")],
        "mailbox_pool": USAGE_OPTIONS,
        "accounts": [("none", "未触发"), ("pending", "待接码"), ("done", "已接码")],
    }.get(section, [])
    list_total = sum(status_counts.get(value, 0) for value, _ in options)
    pagination_params = {"section": section, "q": query, "status": status_filter}
    if section == "mailbox_pool":
        pagination_params = {"section": section, "q": query, "mailbox_status": mailbox_status}
    page_count = max(1, (total + page_size - 1) // page_size)
    base = await build_admin_base_context(request, db, principal, "json_assets")
    base.update({
        "json_section": section, "json_assets": asset_rows, "json_jobs": jobs,
        "json_accounts": accounts if section == "accounts" else [],
        "json_mailboxes": mailboxes, "json_job_status_counts": status_counts,
        "mailbox_query": query, "mailbox_status": mailbox_status,
        "json_query": query, "json_status": mailbox_status if section == "mailbox_pool" else status_filter, "json_status_options": options,
        "json_total": total, "json_list_total": list_total, "json_page": page, "json_page_count": page_count,
        "json_prev_url": "/admin/json-assets?" + urlencode({**pagination_params, "page": max(1, page - 1)}),
        "json_next_url": "/admin/json-assets?" + urlencode({**pagination_params, "page": min(page_count, page + 1)}),
        "json_pending_batches": pending_batches,
        "json_available_mailboxes": sum(item["count"] for item in pending_batches),
    })
    # A stable revision lets polling preserve the DOM when nothing has changed.
    table_state = [jobs, status_counts, total, list_total, page, page_count, pagination_params]
    base["json_table_revision"] = hashlib.sha256(
        json.dumps(table_state, sort_keys=True, default=str).encode()
    ).hexdigest()
    if section == "mailbox_pool":
        base["active_page"] = "mailbox_pool"
    return base


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def json_assets_page(request: Request, section: str = Query("jobs"), status_filter: str = Query("", alias="status"), q: str = Query("", max_length=255), page: int = Query(1, ge=1), mailbox_status: str = "", db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    from app.main import templates

    if section == "logs":
        params = {"section": "jobs"}
        if str(request.query_params.get("job") or "").isdigit():
            params["job"] = request.query_params["job"]
        return RedirectResponse("/admin/json-assets?" + urlencode(params), status_code=303)
    context = await _context(request, db, principal, section, query=q, status_filter=status_filter, page=page, mailbox_status=mailbox_status)
    return templates.TemplateResponse(request, "admin/json_assets/index.html", context, headers={"Cache-Control": "no-store"})


@router.get("/jobs/table", response_class=HTMLResponse)
async def json_jobs_table(request: Request, q: str = Query("", max_length=255), status_filter: str = Query("", alias="status"), page: int = Query(1, ge=1), db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    from app.main import templates

    context = await _context(request, db, principal, "jobs", query=q, status_filter=status_filter, page=page, include_pool=False)
    return templates.TemplateResponse(request, "admin/json_assets/_jobs.html", context, headers={"Cache-Control": "no-store"})


@router.get("/logs/live")
async def json_live_logs(job_id: int | None = Query(None, ge=1), q: str = Query("", max_length=255), level: str = "", db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    selected = None
    otp = None
    audit = None
    if job_id is not None:
        rows = await json_delivery_service.list_jobs(db, limit=1, job_id=job_id)
        if not rows:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = _decorate_job(rows[0])
        selected = {key: job.get(key) for key in ("id", "public_job_id", "email", "stage", "stage_label", "status", "status_label", "attempt_count", "error_code", "error")}
        entity = await db.get(ProvisioningJob, job_id)
        from app.utils.time_utils import to_app_timezone_iso
        selected.update(started_at=to_app_timezone_iso(entity.started_at), finished_at=to_app_timezone_iso(entity.finished_at))
        from app.services import task_audit
        otp = task_audit.verification_metadata(entity)
        audit = await task_audit.summary(db, entity)
    stmt = (
        select(ProvisioningJobEvent, ProvisioningJob.public_job_id, ProvisioningMailbox.email_normalized)
        .join(ProvisioningJob, ProvisioningJob.id == ProvisioningJobEvent.job_id)
        .join(ProvisioningMailbox, ProvisioningMailbox.id == ProvisioningJob.mailbox_id)
    )
    if job_id is not None:
        stmt = stmt.where(ProvisioningJobEvent.job_id == job_id)
    if level in {"DEBUG", "INFO", "WARN", "ERROR"}:
        stmt = stmt.where(ProvisioningJobEvent.level == level)
    if q.strip():
        stmt = stmt.where(or_(
            ProvisioningMailbox.email_normalized.contains(q.strip(), autoescape=True),
            ProvisioningJob.public_job_id.contains(q.strip(), autoescape=True),
            ProvisioningJobEvent.message.contains(q.strip(), autoescape=True),
        ))
    rows = (await db.execute(stmt.order_by(ProvisioningJobEvent.id.desc()).limit(200))).all()
    lines = [
        f"[{event.created_at:%Y-%m-%d %H:%M:%S}] {event.level:<5} {public_id} | {email} | {_stage_label(event.stage)} | {event.message}"
        for event, public_id, email in reversed(rows)
    ]
    return JSONResponse(
        {
            "success": True,
            "generated_at": get_now().strftime("%Y-%m-%d %H:%M:%S"),
            "lines": lines,
            "events": [{"id":event.id,"time":str(event.created_at),"level":event.level,"stage":_stage_label(event.stage),
                        "message":event.message,"job_id":event.job_id,"email":email,"public_job_id":public_id}
                       for event,public_id,email in reversed(rows)],
            "verification":otp,
            "audit":audit,
            "job": selected,
            "limit": 200,
            "last_event_id": rows[0][0].id if rows else None,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/logs/events")
async def json_log_events(request: Request, job_id: int | None = Query(None, ge=1), level: str = "",
                          principal: dict = Depends(require_super_admin_session), db: AsyncSession = Depends(get_db)):
    from app.database import AsyncSessionLocal
    from app.services.task_stream import snapshot_session, snapshot_stream
    await db.rollback()
    async def load():
        async with snapshot_session(AsyncSessionLocal) as db:
            response = await json_live_logs(job_id=job_id, q="", level=level, db=db, principal=principal)
            value = json.loads(response.body)
            value.pop("generated_at", None)
            return value
    await load()
    return snapshot_stream(request, load, terminal=lambda value: bool(value.get("job")) and value["job"]["status"]
        in {"completed", "permanent_failed", "failed", "manual_required", "paused", "cancelled"})


@router.post("/jobs")
async def create_provisioning_jobs(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    # Compatibility for already-open 1.6.96/97 pages; these are display-only.
    data.pop("_advanced", None)
    data.pop("_group", None)
    from pydantic import ValidationError
    try:
        from app.services.provisioning_batches import create_batch
        import secrets
        batch = await create_batch(db,data,request.headers.get("Idempotency-Key") or secrets.token_hex(16))
        job_ids=(await db.scalars(select(ProvisioningJob.id).where(ProvisioningJob.execution_batch_id==batch.id))).all()
    except ValidationError as exc:
        await db.rollback()
        names={"quantity":"任务数量","concurrency":"并发数","start_interval":"启动间隔","max_attempts":"最大尝试次数",
               "retry_delay":"重试间隔","sms_budget":"接码预算","sms_max_price":"单号最高价","goal":"任务目标"}
        errors=exc.errors(include_input=False,include_context=False,include_url=False)
        if any(item["type"]=="extra_forbidden" for item in errors):
            detail="请求包含不支持的设置，请刷新页面后重新创建任务"
        else:
            detail="、".join(dict.fromkeys(names.get(item["loc"][0] if item["loc"] else "","任务设置") for item in errors))+"不符合要求，请检查后重试"
        raise HTTPException(status_code=422, detail=detail) from None
    except (JsonDeliveryError, ValueError) as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enrich_audit_context(target_type="provisioning_job", message="从邮箱池创建注册任务", details={"job_ids": job_ids})
    from app.register.engine import tick
    await tick()
    return JSONResponse({"success": True, "message": f"已创建并入队 {len(job_ids)} 条任务", "batch_id":batch.id,"reload": True}, headers={"Cache-Control": "no-store"})


@router.get("/runtime-config")
async def runtime_config(db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    try:
        config, raw = await load_config(db)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse(public_config(config, raw), headers={"Cache-Control": "no-store"})


@router.post("/runtime-config")
async def update_runtime_config(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    try:
        result = await save_config(db, await _payload(request))
    except ValueError as exc:
        await db.rollback()
        # Validation messages must not echo input containing provider credentials.
        from pydantic import ValidationError
        detail = "; ".join(item["msg"] for item in exc.errors(include_input=False)) if isinstance(exc, ValidationError) else str(exc)
        raise HTTPException(status_code=422, detail=detail) from exc
    enrich_audit_context(target_type="setting", target_id="production_runtime_config", message="更新生产运行配置")
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post('/runtime-config/proxy-test')
async def test_runtime_proxy(request:Request,db:AsyncSession=Depends(get_db),principal:dict=Depends(require_super_admin_session)):
    from app.services.production_config import ProductionConfig,revision
    from app.services.runtime_proxy import test_connection
    from pydantic import ValidationError
    import asyncio
    data=await _payload(request)
    allowed={'revision','action','proxy_mode','proxy_url','proxy_pool','dynamic_proxy_url','proxy_username','proxy_password','clear_proxy_url','clear_proxy_pool','clear_dynamic_proxy_url'}
    if set(data)-allowed or data.get('action') not in {'extract','connect'}:
        raise HTTPException(422,'代理测试参数不正确')
    try:
        current,raw=await load_config(db)
        if data.get('revision')!=revision(raw):raise ValueError('运行配置已变化，请重新打开后测试')
        values=current.model_dump()
        for name in allowed-{'revision','action'}:
            if not name.startswith('clear_') and data.get(name) not in ('',None):values[name]=data[name]
        for name in ('proxy_url','proxy_pool','dynamic_proxy_url'):
            if data.get('clear_'+name) is True:values[name]=''
        config=ProductionConfig.model_validate(values)
        result=await asyncio.wait_for(test_connection(config,data['action']),timeout=40)
        enrich_audit_context(target_type='setting',target_id='production_runtime_config',message='代理连接测试',details={'mode':config.proxy_mode,'action':data['action'],'success':True})
        return JSONResponse({'success':True,**result},headers={'Cache-Control':'no-store'})
    except ValidationError:
        raise HTTPException(422,'请核对连接方式和代理地址格式；测试不会保存配置') from None
    except asyncio.TimeoutError:
        raise HTTPException(422,'代理测试超时，配置未保存') from None
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None


@router.post("/mailboxes/bulk")
@router.post("/jobs/bulk")
async def bulk_production_records(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    resource = "jobs" if request.url.path.endswith("/jobs/bulk") else "mailboxes"
    action = data.get("action")
    force = bool(data.get("force"))
    if action not in ({"delete", "retry"} if resource == "jobs" else {"delete", "quarantined", "pending"}):
        raise HTTPException(status_code=422, detail="批量操作不支持")
    scope = str(data.get("scope") or "ids").strip().lower()
    if scope not in {"ids", "all"}:
        raise HTTPException(status_code=422, detail="批量操作范围不正确")
    if scope == "ids":
        raw_ids = data.get("ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 100 or any(type(value) is not int or value < 1 for value in raw_ids):
            raise HTTPException(status_code=422, detail="请选择 1 至 100 条有效记录")
        ids = list(dict.fromkeys(raw_ids))
    else:
        # 全选当前筛选条件下的全部邮箱（跨页），上限 2000 条
        if resource != "mailboxes":
            raise HTTPException(status_code=422, detail="该批量操作不支持全选范围")
        from app.models import ProvisioningMailbox
        query = str(data.get("query") or "")[:255]
        mailbox_status = str(data.get("mailbox_status") or "")[:64]
        ids = [row.id for row in (await db.execute(
            _mailbox_pool_query(query, mailbox_status)
            .order_by(ProvisioningMailbox.created_at.desc(), ProvisioningMailbox.id.desc())
            .limit(2000)
        )).scalars()]
        if not ids:
            raise HTTPException(status_code=422, detail="当前筛选条件下没有可操作的邮箱")
    try:
        # One transaction: a blocked record prevents a misleading partial success.
        for record_id in sorted(ids):
            if resource == "jobs" and action == "retry":
                from app.models import ProvisioningJob, ProvisioningMailbox
                job = await db.get(ProvisioningJob, record_id)
                if job is None:
                    raise JsonDeliveryError(f"任务 {record_id} 不存在")
                if job.status not in {"permanent_failed", "retryable_failed", "manual_required", "paused"}:
                    raise JsonDeliveryError(f"任务 {record_id} 状态 {job.status} 不可重试")
                job.status = "retryable_failed"
                job.attempt_count = 0
                job.max_attempts = max(job.max_attempts or 3, 3)
                job.error_code = None
                job.error_message = None
                job.next_retry_at = None
                job.finished_at = None
                job.lease_owner = None
                job.lease_expires_at = None
                if job.mailbox_id:
                    mb = await db.get(ProvisioningMailbox, job.mailbox_id)
                    if mb and mb.status in {"manual_required", "error"}:
                        mb.status = "pending"
            elif resource == "jobs":
                await json_delivery_service.delete_job(db, record_id)
            elif action == "delete":
                await json_delivery_service.delete_mailbox(db, record_id, force=force)
            else:
                await json_delivery_service.update_mailbox(db, record_id, status=action)
        await db.commit()
    except JsonDeliveryError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=f"未修改任何记录：{exc}") from exc
    enrich_audit_context(target_type=f"provisioning_{resource}", message="批量管理生产记录", details={"ids": ids, "action": action})
    return JSONResponse({"success": True, "message": f"已处理 {len(ids)} 条记录", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/delete")
async def delete_provisioning_job(job_id: int, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    try:
        await json_delivery_service.delete_job(db, job_id)
        await db.commit()
    except JsonDeliveryError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="provisioning_job", target_id=job_id, message="删除未关联成品的注册任务")
    return JSONResponse({"success": True, "message": "任务已删除", "reload": True}, headers={"Cache-Control": "no-store"})

@router.get("/import", response_class=HTMLResponse)
async def json_import_page(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    from app.main import templates
    context = await _context(request, db, principal, "import")
    return templates.TemplateResponse(request, "admin/json_assets/index.html", context)


@router.post("/import")
async def import_json_mailboxes(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    content = str(data.get("content") or data.get("text") or "")
    if not content.strip():
        raise HTTPException(status_code=422, detail="请粘贴邮箱----接码URL 内容")
    try:
        result = await json_delivery_service.import_mailboxes(db, content, batch_id=data.get("batch_id"))
    except JsonDeliveryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enrich_audit_context(target_type="provisioning_batch", target_id=result["batch_id"], message="导入 JSON 账号邮箱来源", details={"counts": result["counts"]})
    if _wants_html(request):
        return RedirectResponse(url="/admin/json-assets?section=mailbox_pool", status_code=status.HTTP_303_SEE_OTHER)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/mailboxes/{mailbox_id}")
async def update_json_mailbox(mailbox_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    try:
        mailbox = await json_delivery_service.update_mailbox(
            db,
            mailbox_id,
            email=str(data.get("email") or "").strip() or None,
            verification_url=str(data.get("verification_url") or "").strip() or None,
            status=str(data.get("status") or "").strip() or None,
            batch_id=str(data["batch_id"]) if "batch_id" in data else None,
        )
        await db.commit()
    except (JsonDeliveryError, ValueError) as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enrich_audit_context(target_type="provisioning_mailbox", target_id=mailbox.id, message="更新邮箱池来源", details={"status": mailbox.status})
    return JSONResponse({"success": True, "message": "邮箱池记录已更新", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/mailboxes/{mailbox_id}/delete")
async def delete_json_mailbox(mailbox_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    force = bool(data.get("force"))
    try:
        await json_delivery_service.delete_mailbox(db, mailbox_id, force=force)
        await db.commit()
    except JsonDeliveryError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    enrich_audit_context(target_type="provisioning_mailbox", target_id=mailbox_id, message="删除邮箱池来源")
    return JSONResponse({"success": True, "message": "邮箱池记录已删除", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/assets/manual")
async def create_manual_asset(request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    data = await _payload(request)
    email = str(data.get("email") or "").strip()
    raw_json = data.get("payload_json") or data.get("payload")
    if not raw_json:
        raise HTTPException(status_code=422, detail="JSON 内容不能为空")
    try:
        payload = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
        from app.services.asset_import import resolve_import
        email, detected_type, workspace_id, detected_by = await resolve_import(db, payload, email, str(data.get("seat_type") or "auto"))
        from app.services.asset_readiness import require_bundle
        require_bundle(payload)
        asset = await json_delivery_service.create_asset(db, email=email, payload=payload, provider=str(data.get("provider") or "manual"), team_id=int(data["team_id"]) if str(data.get("team_id") or "").isdigit() else None, seat_type=detected_type, workspace_account_id=workspace_id or None)
        asset.status="quarantined"
        asset.validation_error="等待成品核验"
        asset.last_validated_at=None
        await db.commit()
    except (JsonDeliveryError, ValueError) as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    enrich_audit_context(target_type="credential_asset", target_id=asset.id, message="手工录入 JSON 账号资产")
    from app.services import account_operations
    import secrets
    operation=await account_operations.create("verify_asset",[asset.id],actor_id=principal["principal_id"],idempotency_key=secrets.token_hex(16))
    await account_operations.tick()
    return JSONResponse({"success": True, "asset_id": asset.id, "asset_uuid": asset.asset_uuid, "seat_type":detected_type,
        "detected_by":detected_by, "message": "JSON 已接收并加入核验，通过后进入成品库存",**operation}, headers={"Cache-Control": "no-store"})


@router.post("/assets/{asset_id}/revoke")
async def revoke_asset(asset_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    asset = await db.get(CredentialAsset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="JSON 资产不存在")
    if asset.status == "delivered":
        raise HTTPException(status_code=409, detail="已交付资产请通过质保或售后流程处理")
    if asset.status != "ready":
        raise HTTPException(status_code=409, detail="仅未预留的可售资产允许撤销")
    asset.status = "revoked"
    await db.commit()
    enrich_audit_context(target_type="credential_asset", target_id=asset.id, message="撤销 JSON 账号资产")
    return JSONResponse({"success": True, "message": "资产已撤销", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/start")
async def start_provisioning_job(job_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    job = await db.get(ProvisioningJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="生产任务不存在")
    await _require_dispatchable_batch(db,job)
    from app.register.models import RegisteredAccount
    if await db.scalar(select(RegisteredAccount.id).where(RegisteredAccount.source_job_id == job_id).limit(1)):
        raise HTTPException(status_code=409, detail="该任务已有账号产出，请在账号库处理，不要重复注册")
    if job.status not in {"queued", "paused", "retryable_failed"}:
        raise HTTPException(status_code=409, detail="当前任务状态不能启动")
    # Legacy start links remain compatible; new batches start on creation.
    job.status = "queued"
    job.stage = "queued"
    job.error_code = None
    job.error_message = None
    job.next_retry_at = None
    job.lease_owner = None
    job.lease_expires_at = None
    json_delivery_service.record_job_event(db, job, "任务已入队，等待自动执行（内建浏览器引擎）")
    mailbox = await db.get(ProvisioningMailbox, job.mailbox_id)
    if mailbox:
        mailbox.status = "pending"
        mailbox.last_error_code = None
        mailbox.last_error_message = None
    await db.commit()
    return JSONResponse({"success": True, "message": "任务已入队，将自动执行", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/pause")
async def pause_provisioning_job(job_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    job = await db.get(ProvisioningJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="生产任务不存在")
    if job.status not in {"queued", "processing", "manual_required", "retryable_failed"}:
        raise HTTPException(status_code=409, detail="当前任务状态不能暂停")
    job.status = "paused"
    previous_owner = job.lease_owner
    previous_expiry = job.lease_expires_at
    json_delivery_service.record_job_event(db, job, "管理员暂停任务")
    await db.commit()
    from app.register.engine import RUNNING, cancel_local_job
    local_task = RUNNING.get(job_id)
    await cancel_local_job(job_id)
    # Pause regression: worker cleanup owns only processing rows. Release the
    # unchanged lease after this process's task exits; keep other live leases.
    if (local_task is not None and local_task.done()) or not previous_owner or (previous_expiry and previous_expiry <= get_now()):
        await db.execute(update(ProvisioningJob).where(ProvisioningJob.id == job_id,
            ProvisioningJob.status == "paused", ProvisioningJob.lease_owner == previous_owner)
            .values(lease_owner=None, lease_expires_at=None))
        await db.commit()
    return JSONResponse({"success": True, "message": "任务已暂停", "reload": True}, headers={"Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/retry")
async def retry_provisioning_job(job_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    job = await db.get(ProvisioningJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="生产任务不存在")
    await _require_dispatchable_batch(db,job)
    from app.register.models import RegisteredAccount
    if await db.scalar(select(RegisteredAccount.id).where(RegisteredAccount.source_job_id == job_id).limit(1)):
        raise HTTPException(status_code=409, detail="该任务已有账号产出，请在账号库处理，不要重复注册")
    if job.status not in {"retryable_failed", "manual_required", "paused"}:
        raise HTTPException(status_code=409, detail="当前任务状态不能重试")
    if job.error_code == "INTERRUPTED":
        # 服务重启导致的中断不计入尝试次数，直接重置后重试
        job.attempt_count = 0
    elif job.attempt_count >= job.max_attempts:
        raise HTTPException(status_code=409, detail="任务已达到尝试上限，请先人工核对来源，避免重复注册")
    job.status = "queued"
    job.stage = "queued"
    job.error_code = None
    job.error_message = None
    job.finished_at = None
    json_delivery_service.record_job_event(db, job, "管理员重新入队，等待启动")
    mailbox = await db.get(ProvisioningMailbox, job.mailbox_id)
    if mailbox:
        mailbox.status = "queued"
        mailbox.last_error_code = None
        mailbox.last_error_message = None
    await db.commit()
    return JSONResponse({"success": True, "message": "任务已重新入队", "reload": True}, headers={"Cache-Control": "no-store"})


async def _require_dispatchable_batch(db,job):
    if job.execution_batch_id:
        from app.models import ProvisioningBatch
        batch=await db.get(ProvisioningBatch,job.execution_batch_id)
        if not batch or batch.state!="active" or job.error_code=="BATCH_CANCELLED":
            raise HTTPException(status_code=409,detail="批次未在派发状态，请在工作台处理批次；已取消任务不能重新启动")


@router.post("/warranty/{ticket_id}/close")
async def close_warranty_ticket(ticket_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict[str, Any] = Depends(require_super_admin_session)):
    ticket = await db.get(WarrantyTicket, ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="质保工单不存在")
    data = await _payload(request)
    ticket.status = str(data.get("status") or "closed")[:32]
    if ticket.status not in {"rejected", "closed", "reviewing", "waiting_user"}:
        ticket.status = "closed"
    ticket.resolution = str(data.get("resolution") or "管理员已处理")[:4000]
    ticket.handled_at = get_now()
    await db.commit()
    return JSONResponse({"success": True, "message": "质保工单已更新", "reload": True}, headers={"Cache-Control": "no-store"})


async def _download_registered_asset(account_id, request, db, principal, format):
    from app.register.models import RegisteredAccount
    from app.services.admin_asset_downloads import prepare_download
    account = await db.get(RegisteredAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if not account.asset_id:
        raise HTTPException(404, "该账号尚未生成成品资产，请先加入工作区")
    asset = await db.get(CredentialAsset, account.asset_id)
    if not asset or asset.email_normalized.strip().lower() != account.email.strip().lower():
        raise HTTPException(409, "成品与账号关联不一致，请先核对")
    try:
        response = await prepare_download(db, asset.id, principal["principal_id"], request, format)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    enrich_audit_context(target_type="credential_asset", target_id=asset.id,
        message="管理员下载账号成品 JSON", details={"asset_id":asset.id,
        "download_event_id":response.event_id,"source":"admin","format":format})
    return response


@router.get("/accounts/{account_id}/asset-download")
async def download_account_asset(
    account_id: int, request: Request,
    format: str = Query("cpa", pattern="^(cpa|sub2api)$"),
    db: AsyncSession = Depends(get_db),
    principal: dict[str, Any] = Depends(require_super_admin_session),
):
    """Download this account's complete CPA or Sub2API document."""
    return await _download_registered_asset(account_id, request, db, principal, format)


@router.get("/accounts/{account_id}/export/cpa")
async def download_account_cpa(
    account_id: int, request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict[str, Any] = Depends(require_super_admin_session),
):
    return await _download_registered_asset(account_id, request, db, principal, "cpa")


@router.post("/accounts/export/sub2api")
async def download_accounts_sub2api(
    request: Request,
    db: AsyncSession = Depends(get_db),
    principal: dict[str, Any] = Depends(require_super_admin_session),
):
    """Export selected accounts as a merged sub2api JSON (plaintext)."""
    import os
    from fastapi.responses import Response as _Resp
    from app.register.models import RegisteredAccount as _RA
    from app.services.asset_export import AssetExportError, save_sub2api_file, DEFAULT_EXPORT_DIR
    from app.services.json_delivery import decrypt_payload
    from app.models import CredentialAsset

    data = await _payload(request)
    ids = [int(i) for i in (data.get("account_ids") or []) if str(i).isdigit()]
    if not ids:
        raise HTTPException(status_code=422, detail="请选择至少一个账号")

    payloads = []
    for aid in ids:
        acct = (await db.execute(select(_RA).where(_RA.id == aid))).scalar_one_or_none()
        if not acct or not acct.asset_id:
            continue
        asset = (await db.execute(select(CredentialAsset).where(CredentialAsset.id == acct.asset_id))).scalar_one_or_none()
        if not asset:
            continue
        try:
            payloads.append(decrypt_payload(asset.payload_encrypted))
        except Exception:
            pass

    if not payloads:
        raise HTTPException(status_code=404, detail="所选账号均无可导出的资产，请先加入工作区")

    try:
        fpath = save_sub2api_file(payloads, DEFAULT_EXPORT_DIR)
    except AssetExportError as exc:
        raise HTTPException(409, str(exc)) from None
    content = open(fpath, "rb").read()
    fname = os.path.basename(fpath)
    return _Resp(content=content, media_type="application/json; charset=utf-8",
                 headers={"Content-Disposition": f"attachment; filename={fname}", "Cache-Control": "no-store"})


@router.get("/accounts/{account_id}/delivery-history")
async def account_delivery_history(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    principal: dict[str, Any] = Depends(require_super_admin_session),
):
    """返回账号的交付/兑换历史记录，用于管理后台抽屉展示。"""
    from app.register.models import RegisteredAccount as _RA
    from app.models import CredentialAsset, CredentialDeliveryRecord, RedemptionCode

    account = (await db.execute(select(_RA).where(_RA.id == account_id))).scalar_one_or_none()
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    result = {
        "account_id": account_id,
        "email": account.email,
        "sell_status": account.sell_status,
        "asset_id": account.asset_id,
        "deliveries": [],
    }

    if not account.asset_id:
        return JSONResponse(result, headers=NO_STORE)

    asset = (await db.execute(
        select(CredentialAsset).where(CredentialAsset.id == account.asset_id)
    )).scalar_one_or_none()
    if asset:
        result["asset_status"] = asset.status
        result["asset_created_at"] = asset.created_at.isoformat() if asset.created_at else None
        result["delivered_at"] = asset.delivered_at.isoformat() if asset.delivered_at else None

    # Load delivery records
    deliveries = (await db.execute(
        select(CredentialDeliveryRecord)
        .where(CredentialDeliveryRecord.asset_id == account.asset_id)
        .order_by(CredentialDeliveryRecord.created_at.desc())
        .limit(20)
    )).scalars().all()

    for d in deliveries:
        entry = {
            "id": d.id,
            "status": d.status,
            "delivered_at": d.delivered_at.isoformat() if d.delivered_at else None,
            "revoked_at": d.revoked_at.isoformat() if d.revoked_at else None,
            "revoke_reason": d.revoke_reason,
            "issued_ip": d.issued_ip,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "redemption_code": None,
        }
        # Load associated redemption code info
        if d.redemption_code_id:
            code_obj = await db.get(RedemptionCode, d.redemption_code_id)
            if code_obj:
                entry["redemption_code"] = {
                    "code": code_obj.code,
                    "used_at": code_obj.redeemed_at.isoformat() if hasattr(code_obj, "redeemed_at") and code_obj.redeemed_at else None,
                }
                # Check redemption records for buyer email
                from app.models import RedemptionRecord
                rec = (await db.execute(
                    select(RedemptionRecord)
                    .where(RedemptionRecord.code == code_obj.code)
                    .order_by(RedemptionRecord.redeemed_at.desc())
                    .limit(1)
                )).scalar_one_or_none()
                if rec:
                    entry["redeemed_by_email"] = rec.email
                    entry["redeemed_at"] = rec.redeemed_at.isoformat() if rec.redeemed_at else None
                    entry["redemption_status"] = rec.status
        result["deliveries"].append(entry)

    return JSONResponse(result, headers=NO_STORE)
