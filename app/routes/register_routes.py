"""M3/M4 路由：前台 401 修复页签 + 管理端账号库/工作区池/批量加队。

- 前台：/refresh（兑换页页签）上传单个/批量 JSON → 核对 → 确认 → 修复 → 下载
- 管理端：/admin/json-assets 下账号库、工作区池、批量加入工作区、批量修复
"""
from __future__ import annotations

import hashlib
import json
import logging

from fastapi import APIRouter, Depends, Request, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.register import join as join_service
from app.register import refresh as refresh_service
from app.register.models import RegisteredAccount
from app.services import account_operations
from app.services.request_limits import retry_after

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="app/templates")

router = APIRouter(tags=["register-ext"])


def _ip_hash(request: Request) -> str:
    ip = request.client.host if request.client else "?"
    return hashlib.sha256(ip.encode()).hexdigest()[:16]


NO_STORE = {"Cache-Control": "no-store, private", "Vary": "Accept, X-Workspace-Data"}


@router.get("/admin/notifications")
async def notification_snapshot(unread:bool=True,category:str="",page:int=Query(1,ge=1,le=100000),db:AsyncSession=Depends(get_db),principal:dict=Depends(require_super_admin_session)):
    from app.services import admin_notifications
    return JSONResponse(await admin_notifications.page(db,principal["principal_id"],unread=unread,category=category,page=page),headers=NO_STORE)


@router.get("/admin/notifications/events")
async def notification_events(request:Request, unread:bool=True,category:str="",page:int=Query(1,ge=1,le=100000),principal:dict=Depends(require_super_admin_session),db:AsyncSession=Depends(get_db)):
    from app.services import admin_notifications
    from app.services.task_stream import snapshot_session, snapshot_stream
    from app.database import AsyncSessionLocal
    await db.rollback()
    async def load():
        async with snapshot_session(AsyncSessionLocal) as db:
            return await admin_notifications.page(db,principal["principal_id"],unread=unread,category=category,page=page)
    return snapshot_stream(request,load,interval=5)


@router.post("/admin/notifications/read")
async def notification_read(request:Request,db:AsyncSession=Depends(get_db),principal:dict=Depends(require_super_admin_session)):
    from app.services import admin_notifications
    data=await _json_object(request)
    keys=data.get("keys")
    if data.get("all") is not True and (not isinstance(keys,list) or not 1<=len(keys)<=30 or any(not isinstance(k,str) or len(k)>160 for k in keys)):
        raise HTTPException(422,"请选择通知")
    await admin_notifications.mark_read(db,principal["principal_id"],None if data.get("all") is True else keys)
    return JSONResponse({"success":True},headers=NO_STORE)


@router.get("/admin/customer-actions")
async def customer_actions(q:str=Query("",max_length=255),page:int=Query(1,ge=1,le=100000),db:AsyncSession=Depends(get_db),principal:dict=Depends(require_super_admin_session)):
    from app.models import CustomerActionReceipt
    stmt=select(CustomerActionReceipt)
    if q.strip():
        stmt=stmt.where(CustomerActionReceipt.email.contains(q.strip(),autoescape=True))
    total=await db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows=(await db.scalars(stmt.order_by(CustomerActionReceipt.id.desc()).offset((page-1)*25).limit(25))).all()
    return JSONResponse({"items":[{"id":r.id,"action":r.action,"email":r.email,"ip_address":r.ip_address,"user_agent":r.user_agent,
        "outcome":r.outcome,"message":r.message,"accepted_at":str(r.accepted_at),"completed_at":str(r.completed_at) if r.completed_at else None,
        "notice_version":r.notice_version,"notice_text":r.notice_text,"notice_hash":r.notice_hash,"bytes_returned":r.bytes_returned,
        "content_sha256":r.content_sha256,"delivery_id":r.delivery_id,"repair_job_id":r.repair_job_id} for r in rows],"total":total,"page":page},headers=NO_STORE)


async def _json_object(request: Request):
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > 2 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="请求内容过大")
    try:
        data = json.loads(chunks)
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=422, detail="需要有效的 JSON 请求")
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="请求内容必须是对象")
    return data


def _ids(values, maximum=100):
    if not isinstance(values, list) or not 1 <= len(values) <= maximum:
        raise HTTPException(status_code=422, detail=f"请选择 1 至 {maximum} 个账号")
    if any(isinstance(x, bool) or not str(x).isdigit() or not 1 <= int(x) <= 2**31 - 1 for x in values):
        raise HTTPException(status_code=422, detail="账号编号不正确")
    return list(dict.fromkeys(int(x) for x in values))


def _limit(request, scope, limit):
    delay = retry_after(scope, _ip_hash(request), limit=limit)
    if delay:
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试", headers={"Retry-After": str(delay)})


# ================= 前台：卡密核对与凭据刷新 =================

@router.get("/refresh", response_class=HTMLResponse)
async def refresh_page(request: Request):
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/?tab=refresh", status_code=303)


@router.post("/refresh/card/verify")
async def card_repair_verify(request: Request, db: AsyncSession=Depends(get_db)):
    from app.services import card_repair,customer_confirmation
    from app.routes.redeem import _enforce_turnstile
    from app.services.audit import enrich_audit_context
    from app.utils.redaction import fingerprint
    _limit(request,"repair-card-verify",12)
    data=await _json_object(request)
    code=card_repair.normalize_code(data.get("code"))
    enrich_audit_context(target_type="credential_delivery",message="前台使用卡密核对修复订单",details={"card_fingerprint":fingerprint(code,purpose="repair-card")})
    await _enforce_turnstile(db,request,data.get("turnstile_token"))
    subject=await card_repair.lookup(db,code,request=request,download_token=data.get("download_token"))
    task=await card_repair.available_job(db,subject)
    enrich_audit_context(target_type="credential_delivery",target_id=subject["delivery_id"],message="卡密订单及交付账号核对通过",
        details={"asset_id":subject["asset_id"],"order_id":subject["order_id"]})
    return JSONResponse({"success":True,**customer_confirmation.preview(subject),"existing_status":task.status if task else None},headers=NO_STORE)


@router.post("/refresh/card/confirm")
async def card_repair_confirm(request: Request, db: AsyncSession=Depends(get_db)):
    from app.services import card_repair
    from app.services.audit import enrich_audit_context
    _limit(request,"repair-card-confirm",10)
    data=await _json_object(request)
    job,subject,receipt_id=await card_repair.confirm(db,request,data)
    enrich_audit_context(target_type="credential_delivery",target_id=subject["delivery_id"],message="确认卡密订单并提交 JSON 刷新",
        details={"asset_id":subject["asset_id"],"order_id":subject["order_id"],"repair_job":job["task_uuid"],"receipt_id":receipt_id})
    await refresh_service.start_refresh_jobs([subject["asset_id"]])
    return JSONResponse({"success":True,"job":job,"receipt_id":receipt_id},status_code=202,headers=NO_STORE)


@router.post("/refresh/cancel/{task_uuid}")
async def refresh_cancel(task_uuid: str, request: Request):
    """客户手动停止自己的修复任务（X-Repair-Token 鉴权）。"""
    _limit(request, "repair-cancel", 20)
    try:
        job = await refresh_service.customer_cancel_job(task_uuid, request.headers.get("X-Repair-Token", ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="credential_delivery", message="前台手动停止修复任务",
                         details={"task_uuid": task_uuid})
    return JSONResponse({"success": True, **job}, headers=NO_STORE)


@router.get("/refresh/status/{task_uuid}")
async def refresh_status(task_uuid: str, request: Request):
    _limit(request, "repair-status", 180)
    job = await refresh_service.get_job_status(task_uuid, request.headers.get("X-Repair-Token", ""))
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return JSONResponse(job, headers=NO_STORE)


@router.get("/refresh/events/{task_uuid}")
async def refresh_events(task_uuid: str, request: Request):
    from app.services.task_stream import snapshot_stream
    _limit(request, "repair-events", 60)
    async def load():
        return await refresh_service.get_job_status(task_uuid, request.headers.get("X-Repair-Token", ""))
    if await load() is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return snapshot_stream(request, load, terminal=lambda value: value["status"] in {"completed", "failed"})


@router.get("/refresh/download/{token}")
async def refresh_download_confirmation_page(token: str, request: Request, db: AsyncSession=Depends(get_db)):
    from app.services.download_confirmation import subject
    from app.services.customer_confirmation import preview
    value=preview(await subject(db,token,repair=True))
    if "application/json" in request.headers.get("accept",""):
        return JSONResponse(value,headers={"Cache-Control":"no-store","Vary":"Accept"})
    from urllib.parse import quote
    return RedirectResponse('/#download='+quote('/refresh/download/'+token,safe=''),status_code=303,
        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer","Vary":"Accept"})


@router.post("/refresh/download/{token}")
async def refresh_download(token: str, request: Request, db: AsyncSession=Depends(get_db)):
    """下载修复后的 JSON（一次性令牌，防缓存）。"""
    from app.services.download_confirmation import subject
    from app.services import customer_confirmation as confirmation
    from app.services.download_audit import client_metadata,DownloadResponse
    from app.models import CredentialDownloadEvent
    _limit(request,"repair-download",60)
    data=await _json_object(request)
    try:
        current=await subject(db,token,repair=True)
        from app.services.download_confirmation import export_document
        payload_json, filename = await export_document(db, current, data.get("format"))
    except HTTPException as exc:
        from app.services.download_confirmation import denied
        await denied(db,token,request,exc.status_code,repair=True)
        raise
    receipt_id=await confirmation.accept(db,request,current,data.get("confirmation_token"),data.get("accepted"))
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="credential_delivery",target_id=current["delivery_id"],message="确认下载刷新后的 JSON",
        details={"asset_id":current["asset_id"],"repair_job_id":current["repair_job_id"],"receipt_id":receipt_id})
    event=CredentialDownloadEvent(delivery_id=current["delivery_id"],asset_id=current["asset_id"],receipt_id=receipt_id,
        source="repair",outcome="prepared",http_status=200,**client_metadata(request)) if current["delivery_id"] else None
    result = await refresh_service.consume_download(token, download_event=event,expected_revision=current["file_revision"])
    if result is None:
        await confirmation.finish(db,receipt_id,"denied","下载入口已失效或已使用")
        raise HTTPException(status_code=404, detail="下载链接无效或已过期")
    return DownloadResponse(bind=db.bind,event_id=event.id if event else None,receipt_id=receipt_id,
        content=payload_json,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ================= 管理端：账号库 / 工作区池 / 批量加队 =================

@router.get("/admin/json-assets/workbench")
async def admin_workbench(q: str = Query("",max_length=255), status: str = "", page: int = Query(1,ge=1,le=100000),
    batch_id: int | None = Query(None,ge=1),db: AsyncSession=Depends(get_db),principal: dict=Depends(require_super_admin_session)):
    from app.services.account_workbench import page as workbench_page
    from app.services.json_delivery import JsonDeliveryService
    from sqlalchemy import func
    result=await workbench_page(db,query=q,status=status,page=page,batch_id=batch_id)
    result["json_available_mailboxes"]=await db.scalar(select(func.count()).select_from(JsonDeliveryService.available_mailboxes().subquery())) or 0
    return JSONResponse(result,headers=NO_STORE)


@router.get("/admin/json-assets/batches")
async def admin_batches(page: int=Query(1,ge=1,le=100000),db: AsyncSession=Depends(get_db),principal: dict=Depends(require_super_admin_session)):
    from app.services.provisioning_batches import list_batches
    from app.models import ProvisioningBatch
    return JSONResponse({"batches":await list_batches(db,offset=(page-1)*50),"page":page,
        "total":await db.scalar(select(func.count()).select_from(ProvisioningBatch))},headers=NO_STORE)



@router.get("/admin/json-assets/batches/{batch_id}/logs")
async def admin_batch_logs(
    batch_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    principal: dict = Depends(require_super_admin_session),
):
    """批次全部任务的合并事件日志，按时间顺序排列，分页返回。"""
    from app.models import ProvisioningBatch, ProvisioningJob, ProvisioningJobEvent
    batch = await db.get(ProvisioningBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="批次不存在")
    per_page = 200
    offset = (page - 1) * per_page
    total = await db.scalar(
        select(func.count()).select_from(ProvisioningJobEvent)
        .join(ProvisioningJob, ProvisioningJob.id == ProvisioningJobEvent.job_id)
        .where(ProvisioningJob.execution_batch_id == batch_id)
    )
    rows = (await db.execute(
        select(
            ProvisioningJobEvent.id,
            ProvisioningJobEvent.job_id,
            ProvisioningJobEvent.level,
            ProvisioningJobEvent.stage,
            ProvisioningJobEvent.message,
            ProvisioningJobEvent.created_at,
        )
        .join(ProvisioningJob, ProvisioningJob.id == ProvisioningJobEvent.job_id)
        .where(ProvisioningJob.execution_batch_id == batch_id)
        .order_by(ProvisioningJobEvent.created_at.asc(), ProvisioningJobEvent.id.asc())
        .offset(offset).limit(per_page)
    )).all()
    events = [
        {
            "id": r[0],
            "job_id": r[1],
            "level": r[2],
            "stage": r[3],
            "message": r[4],
            "created_at": r[5].isoformat() if r[5] else None,
        }
        for r in rows
    ]
    return JSONResponse(
        {"batch_id": batch_id, "page": page, "per_page": per_page,
         "total": total, "events": events},
        headers=NO_STORE,
    )

@router.post("/admin/json-assets/batches/{batch_id}/{action}")
async def admin_batch_control(batch_id: int, action: str,db: AsyncSession=Depends(get_db),principal: dict=Depends(require_super_admin_session)):
    from app.services.provisioning_batches import control_batch
    try:
        await control_batch(db,batch_id,action)
    except ValueError as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    if action=="resume":
        from app.register.engine import tick
        await tick()
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="provisioning_batch",target_id=batch_id,message={"pause":"暂停批次派发","resume":"恢复批次派发","cancel":"取消批次未开始任务"}[action])
    return JSONResponse({"success":True,"message":"批次派发状态已更新；当前执行项继续完成"},headers=NO_STORE)


@router.post("/admin/json-assets/assets/{asset_id}/verify")
async def verify_asset(asset_id: int,request: Request,principal: dict=Depends(require_super_admin_session)):
    try:
        job=await account_operations.create("verify_asset",[asset_id],actor_id=principal["principal_id"],
            idempotency_key=request.headers.get("Idempotency-Key",""))
    except ValueError as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    await account_operations.tick()
    return JSONResponse({"success":True,"message":"已加入成品核验",**job},status_code=202,headers=NO_STORE)

@router.get("/admin/json-assets/accounts")
async def admin_accounts(request: Request, join_status: str = "", workspace_type: str = "",
                         sell_status: str = "", q: str = Query("", max_length=255), page: int = Query(1, ge=1, le=100000),
                         db: AsyncSession = Depends(get_db),
                         principal: dict = Depends(require_super_admin_session)):
    from app.routes.admin import build_admin_base_context
    wants_json = request.headers.get("x-workspace-data") == "1" or "application/json" in request.headers.get("accept", "")
    page_size = 25
    total = await join_service.count_accounts(db, join_status=join_status, workspace_type=workspace_type, sell_status=sell_status, q=q)
    page = min(page, max(1, (total + page_size - 1) // page_size))
    accounts = await join_service.list_accounts(
        db, join_status=join_status, workspace_type=workspace_type,
        sell_status=sell_status, q=q, limit=page_size, offset=(page - 1) * page_size)
    from app.services.account_quota import attach
    await attach(db, "accounts", accounts)
    if wants_json:
        return JSONResponse({
            "json_section": "accounts",
            "json_accounts": accounts,
            "json_total": total,
            "json_page": page,
            "json_account_status_options": [
                ("pending", "待验证"), ("submitted", "已提交待确认"), ("done", "已验证"), ("none", "尚未确认"), ("not_required", "本次无需"),
            ],
            "json_join_status_options": [
                ("none", "未加入"), ("joining", "加入中"), ("joined", "已加入"),
                ("switched", "已切换"), ("failed", "失败"), ("pending_confirmation", "待确认邀请"),
            ],
        }, headers={"Cache-Control": "no-store"})
    base = await build_admin_base_context(request, db, principal, "json_assets")
    base["accounts"] = accounts
    base["filters"] = {"join_status": join_status, "workspace_type": workspace_type,
                       "sell_status": sell_status, "q": q}
    return templates.TemplateResponse(request, "admin/json_assets/accounts.html", base)


@router.post("/admin/json-assets/quota/{subject_type}/{subject_id}")
async def admin_account_quota(subject_type: str, subject_id: int, request: Request,
                              principal: dict = Depends(require_super_admin_session)):
    from app.services.account_quota import refresh
    _limit(request, "account-quota", 90)
    if subject_type not in {"accounts", "assets"} or not 1 <= subject_id <= 2**31-1:
        raise HTTPException(status_code=422, detail="账号参数不正确")
    data = await _json_object(request)
    try:
        quota = await refresh(subject_type, subject_id, force=data.get("force") is True)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse({"success":True, "quota":quota}, headers=NO_STORE)


@router.get("/admin/json-assets/workspace-pools")
async def admin_pools(request: Request,
                      db: AsyncSession = Depends(get_db),
                      principal: dict = Depends(require_super_admin_session)):
    from app.routes.admin import build_admin_base_context
    wants_json = request.headers.get("x-workspace-data") == "1" or "application/json" in request.headers.get("accept", "")
    pools = await join_service.list_pools(db)
    if wants_json:
        return JSONResponse({"json_pools": pools}, headers={"Cache-Control": "no-store"})
    base = await build_admin_base_context(request, db, principal, "json_assets")
    base["pools"] = pools
    return templates.TemplateResponse(request, "admin/json_assets/workspace_pools.html", base)


@router.get("/admin/json-assets/join-targets")
async def admin_join_targets(seat_type: str = "standard", include_redemption_disabled: bool = False,
                             request: Request = None,
                             db: AsyncSession = Depends(get_db),
                             principal: dict = Depends(require_super_admin_session)):
    """可指定加入的工作区（Team）+ 缓存可分配席位，供加入对话框多选。

    这里刻意使用与真正加入时完全相同的资格判定，只列出真正能被加入的 Team，
    避免出现"下拉里有、点了却加入失败"的情况。
    """
    if seat_type not in ("standard", "premium"):
        raise HTTPException(status_code=422, detail="席位类型必须为 standard/premium")
    import json as _json
    from app.models import Team
    from sqlalchemy import select as _select
    from app.register.workspace_allocation import eligible
    teams = (await db.scalars(_select(Team).order_by(Team.id))).all()
    kind = "prolite" if seat_type == "premium" else "default"
    rows = []
    for team in teams:
        if not eligible(team, allow_redemption_disabled=include_redemption_disabled):
            continue
        try:
            capacity = _json.loads(team.remote_seat_capacity or "{}")
            details = capacity.get(kind) or {}
        except (ValueError, TypeError):
            details = {}
        available = details.get("operational_available")
        if available is None:
            available = details.get("available")
        try:
            available = int(available) if available is not None else None
        except (ValueError, TypeError):
            available = None
        synced = team.remote_seat_synced_at.isoformat() if team.remote_seat_synced_at else None
        rows.append({
            "id": team.id,  # 传 team_id：与真正加入时的资格判定完全一致
            "team_id": team.id, "seat_type": seat_type,
            "team_name": team.team_name or team.email or f"Team #{team.id}",
            "team_account_id": team.account_id, "plan_type": team.plan_type,
            "expires_at": team.expires_at.isoformat() if team.expires_at else None,
            "available_seats": available, "paid_seats": details.get("paid"),
            "occupied_seats": details.get("occupied"),
            "synced_at": synced,
            "label": f"{team.team_name or team.email or ('Team #' + str(team.id))}",
            "redemption_enabled": getattr(team, "redemption_enabled", True) is not False,
            "note": (
                ("公开兑换已关闭；管理员指定仍可加入。 " if getattr(team, "redemption_enabled", True) is False else "")
                + ("缓存余量，加入时以官方实时核验为准" if available is not None else "余量待核验，加入时会实时检查")
            ),
        })
    rows.sort(key=lambda row: -(row["available_seats"] or 0))
    return JSONResponse({"json_join_targets": rows, "seat_type": seat_type}, headers=NO_STORE)


@router.post("/admin/json-assets/workspace-pools")
async def admin_pools_create(request: Request,
                             principal: dict = Depends(require_super_admin_session)):
    data = await _json_object(request)
    seat_type = str(data.get("seat_type") or "").strip()
    if seat_type not in ("standard", "premium"):
        raise HTTPException(status_code=422, detail="席位类型必须为 standard/premium")
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            pid = await join_service.add_pool(
                db, seat_type=seat_type,
                team_name=str(data.get("team_name") or "").strip()[:255],
                team_account_id=str(data.get("team_account_id") or "").strip()[:255],
                team_id=int(data["team_id"]) if str(data.get("team_id") or "").isdigit() else None,
                total_seats=int(data.get("total_seats") or 0),
                note=str(data.get("note") or "").strip()[:512],
            )
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse({"success": True, "id": pid})


@router.post("/admin/json-assets/workspace-pools/{pool_id}")
async def admin_pools_update(pool_id: int, request: Request,
                             principal: dict = Depends(require_super_admin_session)):
    data = await _json_object(request)
    fields = {k: v for k, v in data.items()
              if k in ("team_name", "team_account_id", "total_seats", "status", "note") and v is not None}
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            await join_service.update_pool(db, pool_id, **fields)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse({"success": True})


@router.post("/admin/json-assets/workspace-pools/{pool_id}/delete")
async def admin_pools_delete(pool_id: int, request: Request,
                             principal: dict = Depends(require_super_admin_session)):
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            await join_service.delete_pool(db, pool_id)
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e))
    return JSONResponse({"success": True})


@router.post("/admin/json-assets/accounts/join")
async def admin_accounts_join(request: Request,
                              principal: dict = Depends(require_super_admin_session)):
    """批量加入工作区：emails 或 account_ids + workspace_type(standard/premium)。"""
    data = await _json_object(request)
    workspace_type = str(data.get("workspace_type") or "").strip()
    if workspace_type not in ("standard", "premium"):
        raise HTTPException(status_code=422, detail="必须选择标准(standard)或高级(premium)工作区")
    if str(data.get("scope") or "").strip().lower() == "all":
        from app.database import AsyncSessionLocal as _ScopeDB
        from app.services.account_workbench import matching_account_ids
        async with _ScopeDB() as scope_db:
            account_ids = await matching_account_ids(scope_db,
                query=str(data.get("q") or "")[:255], status=str(data.get("status") or "")[:64],
                batch_id=int(data["batch"]) if str(data.get("batch") or "").isdigit() else None)
        if not account_ids:
            raise HTTPException(status_code=422, detail="当前筛选条件下没有可加入的账号")
    else:
        account_ids = [int(x) for x in (data.get("account_ids") or []) if str(x).isdigit()]
    emails = [str(x).strip().lower() for x in (data.get("emails") or []) if str(x).strip()]
    from app.database import AsyncSessionLocal
    from sqlalchemy import select
    if emails and not account_ids:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(RegisteredAccount).where(RegisteredAccount.email.in_(emails)))).scalars().all()
            account_ids = [r.id for r in rows]
    if not account_ids:
        raise HTTPException(status_code=422, detail="没有可加入的账号")
    account_ids = _ids(account_ids)
    pool_ids = [int(x) for x in (data.get("pool_ids") or []) if str(x).isdigit()]
    team_ids = [int(x) for x in (data.get("team_ids") or []) if str(x).isdigit()]
    try:
        job = await account_operations.create("join", account_ids, actor_id=principal["principal_id"],
            idempotency_key=request.headers.get("Idempotency-Key", ""), workspace_type=workspace_type,
            pool_ids=pool_ids, team_ids=team_ids)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await account_operations.tick()
    return JSONResponse({"success": True, "message": "任务已提交", **job}, status_code=202, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/add-phone")
@router.post("/admin/json-assets/accounts/authorize")
async def admin_accounts_add_phone(request: Request,
                                    principal: dict = Depends(require_super_admin_session)):
    """补授权，旧 add-phone 地址保留兼容；只在需要时处理手机验证。"""
    data = await _json_object(request)
    if str(data.get("scope") or "").strip().lower() == "all":
        from app.database import AsyncSessionLocal as _ScopeDB
        from app.services.account_workbench import matching_account_ids
        async with _ScopeDB() as scope_db:
            account_ids = await matching_account_ids(scope_db,
                query=str(data.get("q") or "")[:255], status=str(data.get("status") or "")[:64],
                batch_id=int(data["batch"]) if str(data.get("batch") or "").isdigit() else None)
        if not account_ids:
            raise HTTPException(status_code=422, detail="当前筛选条件下没有可操作的账号")
    else:
        account_ids = _ids(data.get("account_ids"))
    try:
        job = await account_operations.create("add_phone", account_ids, actor_id=principal["principal_id"],
            idempotency_key=request.headers.get("Idempotency-Key", ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await account_operations.tick()
    return JSONResponse({"success": True, "message": "任务已提交", **job}, status_code=202, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/delete")
async def admin_accounts_delete(request: Request,
                                principal: dict = Depends(require_super_admin_session)):
    """批量删除账号（账号工作台）。已产出成品/正在加入的账号需 force=true。"""
    from app.services import account_admin_ops
    data = await _json_object(request)
    if str(data.get("scope") or "").strip().lower() == "all":
        from app.database import AsyncSessionLocal as _ScopeDB
        from app.services.account_workbench import matching_account_ids
        async with _ScopeDB() as scope_db:
            account_ids = await matching_account_ids(scope_db,
                query=str(data.get("q") or "")[:255], status=str(data.get("status") or "")[:64],
                batch_id=int(data["batch"]) if str(data.get("batch") or "").isdigit() else None)
        if not account_ids:
            raise HTTPException(status_code=422, detail="当前筛选条件下没有可删除的账号")
    else:
        account_ids = _ids(data.get("account_ids"), maximum=200)
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            result = await account_admin_ops.delete_accounts(db, account_ids, force=bool(data.get("force")))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="registered_account", target_id=",".join(str(v) for v in account_ids[:20]),
        message="删除账号", details={"deleted": result["deleted"], "forced": result.get("forced")})
    return JSONResponse({"success": True, "message": f"已从账号工作台移除 {result['deleted']} 个账号（历史记录保留）",
                         "reload": True, **result}, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/{account_id}/delete")
async def admin_account_delete(account_id: int, request: Request,
                               principal: dict = Depends(require_super_admin_session)):
    from app.services import account_admin_ops
    data = await _json_object(request)
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            result = await account_admin_ops.delete_accounts(db, [account_id], force=bool(data.get("force")))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="registered_account", target_id=account_id, message="删除账号")
    return JSONResponse({"success": True, "message": "账号已从工作台移除，历史记录保留", "reload": True, **result}, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/{account_id}/reset-join")
async def admin_account_reset_join(account_id: int, request: Request,
                                    principal: dict = Depends(require_super_admin_session)):
    """核对上游成员/邀请后，把失败且待核对的账号安全恢复为未加入。"""
    try:
        result = await join_service.reset_pending_join(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    from app.services.audit import enrich_audit_context
    enrich_audit_context(target_type="registered_account", target_id=account_id,
        message="核对后重置加入状态")
    return JSONResponse(result, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/liveness")
async def admin_accounts_liveness(request: Request,
                                  principal: dict = Depends(require_super_admin_session)):
    """账号测活：只探测凭据是否仍然有效，不改变加队或出售状态。"""
    data = await _json_object(request)
    if str(data.get("scope") or "").strip().lower() == "all":
        from app.database import AsyncSessionLocal as _ScopeDB
        from app.services.account_workbench import matching_account_ids
        async with _ScopeDB() as scope_db:
            account_ids = await matching_account_ids(scope_db,
                query=str(data.get("q") or "")[:255], status=str(data.get("status") or "")[:64],
                batch_id=int(data["batch"]) if str(data.get("batch") or "").isdigit() else None)
        if not account_ids:
            raise HTTPException(status_code=422, detail="当前筛选条件下没有可操作的账号")
    else:
        account_ids = _ids(data.get("account_ids"))
    try:
        job = await account_operations.create("liveness", account_ids, actor_id=principal["principal_id"],
            idempotency_key=request.headers.get("Idempotency-Key", ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await account_operations.tick()
    return JSONResponse({"success": True, "message": "任务已提交", **job}, status_code=202, headers=NO_STORE)


@router.post("/admin/json-assets/accounts/refresh")
async def admin_accounts_refresh(request: Request,
                                 principal: dict = Depends(require_super_admin_session)):
    """管理端批量修复（勾选账号库或资产 → 401 重新授权）。"""
    data = await _json_object(request)
    asset_ids = _ids(data.get("asset_ids"), maximum=refresh_service.MAX_BATCH)
    try:
        jobs = await refresh_service.create_refresh_jobs(asset_ids, ip_hash="admin", authorized=True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await refresh_service.start_refresh_jobs(asset_ids)
    return JSONResponse({"jobs": jobs, "task_uuids": [job["task_uuid"] for job in jobs]}, status_code=202, headers=NO_STORE)


@router.get("/admin/json-assets/refresh-jobs")
async def admin_refresh_jobs(request: Request, principal: dict = Depends(require_super_admin_session)):
    from app.database import AsyncSessionLocal
    from sqlalchemy import select
    from app.register.models import RefreshJob
    async with AsyncSessionLocal() as db:
        jobs = (await db.execute(
            select(RefreshJob).order_by(RefreshJob.id.desc()).limit(100))).scalars().all()
        rows = [{
            "id": j.id, "task_uuid": j.task_uuid, "email": j.email_masked,
            "status": j.status, "error": j.error_message,
            "created_at": j.created_at.isoformat() if j.created_at else "",
        } for j in jobs]
    return JSONResponse({"jobs": rows}, headers=NO_STORE)


@router.get("/admin/json-assets/account-operations/{job_uuid}")
async def admin_operation_status(job_uuid: str, principal: dict = Depends(require_super_admin_session)):
    job = await account_operations.status(job_uuid)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return JSONResponse(job, headers=NO_STORE)


@router.get("/admin/json-assets/account-operations/{job_uuid}/events")
async def admin_operation_events(job_uuid: str, request: Request, principal: dict = Depends(require_super_admin_session),
                                 db: AsyncSession = Depends(get_db)):
    from app.services.task_stream import snapshot_stream
    await db.rollback()
    if await account_operations.status(job_uuid) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return snapshot_stream(request, lambda: account_operations.status(job_uuid),
        terminal=lambda value: value["status"] not in {"pending", "running", "cancelling"})


@router.get("/admin/json-assets/account-operations")
async def admin_operation_list(principal: dict = Depends(require_super_admin_session)):
    return JSONResponse({"jobs": await account_operations.recent()}, headers=NO_STORE)


@router.post("/admin/json-assets/account-operations/{job_uuid}/cancel")
async def admin_operation_cancel(job_uuid: str, principal: dict = Depends(require_super_admin_session)):
    try:
        job = await account_operations.cancel(job_uuid)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse({"success": True, **job}, headers=NO_STORE)


@router.post("/admin/json-assets/jobs/{job_id}/verification-code")
async def admin_job_verification(job_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    from app.models import ProvisioningJob
    from app.services.account_auth import account_service, AuthenticationError, ROLE_SUPER_ADMIN
    from app.services.encryption import encryption_service
    from app.services.audit import enrich_audit_context
    from app.utils.time_utils import get_now
    _limit(request, "job-otp-reveal", 30)
    data = await _json_object(request)
    # Older clients may still explicitly request password confirmation.
    if "current_password" in data:
        try:
            await account_service.authenticate_password(db, principal.get("username") or "", str(data.get("current_password") or ""), allowed_roles={ROLE_SUPER_ADMIN})
        except AuthenticationError as exc:
            raise HTTPException(status_code=403, detail="管理员身份确认失败") from exc
    job = await db.get(ProvisioningJob,job_id)
    if not job or not job.email_otp_encrypted or not job.email_otp_expires_at or job.email_otp_expires_at <= get_now():
        raise HTTPException(status_code=404, detail="没有可查看的短时验证码记录")
    enrich_audit_context(target_type="provisioning_job", target_id=job_id, message="已登录管理员查看任务短时邮箱验证码")
    from app.utils.time_utils import to_app_timezone_iso
    return JSONResponse({"job_id":job_id,"otp":encryption_service.decrypt_token(job.email_otp_encrypted),
        "received_at":to_app_timezone_iso(job.email_otp_received_at),
        "message":"验证码已显示",
        "expires_in_seconds":max(0,int((job.email_otp_expires_at-get_now()).total_seconds()))},headers=NO_STORE)


@router.post("/admin/json-assets/accounts/{account_id}/credentials")
async def admin_account_credentials(account_id: int, request: Request, db: AsyncSession = Depends(get_db), principal: dict = Depends(require_super_admin_session)):
    from app.services.account_auth import account_service, AuthenticationError, ROLE_SUPER_ADMIN
    from app.services.audit import enrich_audit_context
    _limit(request, "credential-reveal", 5)
    data = await _json_object(request)
    try:
        await account_service.authenticate_password(db, principal.get("username") or "", str(data.get("current_password") or ""), allowed_roles={ROLE_SUPER_ADMIN})
    except AuthenticationError as exc:
        raise HTTPException(status_code=403, detail="管理员身份确认失败") from exc
    account = await db.get(RegisteredAccount, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    enrich_audit_context(target_type="registered_account", target_id=account_id, message="管理员确认身份后查看账号登录信息")
    return JSONResponse({"email": account.email, "password": account.chatgpt_password if account.password_set == "1" else None,
                         "login_method": "password" if account.password_set == "1" else "email_code"}, headers=NO_STORE)
