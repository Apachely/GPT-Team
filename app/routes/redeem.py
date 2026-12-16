"""
兑换路由
处理用户兑换码验证和加入 Team 的请求
"""
import asyncio
import json
import logging
import time
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse, JSONResponse, Response
from pydantic import BaseModel, Field, StrictBool
from typing import Optional, List, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.maintenance import require_redemptions_open
from app.services.deployment_gate import paused as deployment_paused
from app.services.redeem_flow import redeem_flow_service
from app.models import CardProduct, RedemptionCode, RedemptionRecord, Team, TeamEmailMapping
from sqlalchemy import select
from app.services.turnstile import get_request_ip, turnstile_service
from app.services.audit import audit_business_event, enrich_audit_context
from app.services.json_delivery import JsonDeliveryError, json_delivery_service
from app.services.lifecycle_lock import lock_code_lifecycle
from app.utils.time_utils import get_now
from app.utils.invite_email import InviteEmail
from app.services import redemption_terms

logger = logging.getLogger(__name__)

# 创建路由器
router = APIRouter(
    prefix="/redeem",
    tags=["redeem"]
)
from app.routes.redemption_tasks import router as redemption_tasks_router
router.include_router(redemption_tasks_router)
from app.routes.multi_account_warranty import router as multi_account_warranty_router
router.include_router(multi_account_warranty_router)

_REDEMPTION_STATUS_SYNC_INTERVAL_SECONDS = 30.0
_redemption_status_sync_locks: Dict[int, asyncio.Lock] = {}
_redemption_status_last_attempt: Dict[int, float] = {}


# 请求模型
class VerifyCodeRequest(BaseModel):
    """验证兑换码请求"""
    code: str = Field(..., description="兑换码", min_length=1)
    turnstile_token: Optional[str] = Field(None, description="Turnstile 响应 token")
    download_token: Optional[str] = Field(None, max_length=2048, repr=False)
    terms_version: Optional[str] = Field(None, max_length=64)
    terms_accepted: StrictBool = False


class RedeemRequest(BaseModel):
    """兑换请求"""
    email: Optional[InviteEmail] = Field(None, description="用户邮箱；邮箱邀请模式必填，JSON 模式可不填")
    code: str = Field(..., description="兑换码", min_length=1)
    team_id: Optional[int] = Field(None, description="Team ID (可选，不提供则自动选择)")
    turnstile_token: Optional[str] = Field(None, description="Turnstile 响应 token")
    confirmation_token: Optional[str] = Field(None, max_length=4096)
    accepted: bool = False


# 响应模型
class TeamInfo(BaseModel):
    """Team 信息"""
    id: int
    team_name: str
    current_members: int
    max_members: int
    expires_at: Optional[str]
    subscription_plan: Optional[str]


class VerifyCodeResponse(BaseModel):
    """验证兑换码响应"""
    success: bool
    valid: bool
    reason: Optional[str] = None
    teams: List[TeamInfo] = []
    delivery_mode: str = "invite"
    product: Optional[Dict[str, Any]] = None
    asset_preview: Optional[Dict[str, Any]] = None
    redownload: bool = False
    download_url: Optional[str] = None
    download_expires_at: Optional[str] = None
    code_valid_until: Optional[str] = None
    message: Optional[str] = None
    error: Optional[str] = None
    warranty: Optional[Dict[str, Any]] = None
    warranty_session_token: Optional[str] = None


class RedeemResponse(BaseModel):
    """兑换响应"""
    success: bool
    message: Optional[str] = None
    status_token: Optional[str] = None
    team_info: Optional[Dict[str, Any]] = None
    delivery_mode: str = "invite"
    delivery_token: Optional[str] = None
    download_url: Optional[str] = None
    product: Optional[Dict[str, Any]] = None
    code_valid_until: Optional[str] = None
    error: Optional[str] = None


class RedemptionStatusResponse(BaseModel):
    active: bool
    state: str
    message: str
    checked_at: str
    email: Optional[str] = None


async def _enforce_turnstile(
    db: AsyncSession,
    http_request: Request,
    token: Optional[str],
) -> None:
    verification = await turnstile_service.verify(
        db,
        token,
        remote_ip=get_request_ip(http_request),
    )
    if not verification.success:
        raise HTTPException(
            status_code=(
                status.HTTP_503_SERVICE_UNAVAILABLE
                if verification.unavailable or verification.misconfigured
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=verification.error or "人机验证失败",
        )


@router.get("/terms")
async def redemption_terms_preview():
    return JSONResponse(redemption_terms.preview(), headers={"Cache-Control": "no-store"})


@router.post("/verify", response_model=VerifyCodeResponse)
async def verify_code(
    request: VerifyCodeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    验证兑换码并返回可用 Team 列表

    Args:
        request: 验证请求
        db: 数据库会话

    Returns:
        验证结果和可用 Team 列表
    """
    try:
        from app.services.request_limits import retry_after
        if retry_after("redemption-verify", get_request_ip(http_request), limit=30):
            raise HTTPException(429, "验证过于频繁，请稍后重试", headers={"Retry-After": "60"})
        redemption_terms.acknowledge(http_request, request.code, request.terms_version, request.terms_accepted)
        await _enforce_turnstile(db, http_request, request.turnstile_token)
        # 审计中间件不读请求体，这里补上卡密的短码与指纹，
        # 否则这条日志只有一个空目标，无法回答"哪张卡被验证了"。
        await _enrich_redemption_audit(request.code, None)
        enrich_audit_context(details={"terms_version": redemption_terms.VERSION,
                                     "terms_hash": redemption_terms.notice_hash(), "terms_confirmed": True,
                                     "terms_confirmation_method": "button"})
        logger.info("验证兑换码请求")

        from app.services.json_redownload import for_code
        card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == request.code))
        if card is not None and card.redemption_policy == "multi_account":
            from app.services.multi_account_warranty import multi_account_warranty_service
            warranty = await multi_account_warranty_service.snapshot(db, card)
            return JSONResponse({"success": True, "valid": True, "delivery_mode": "invite",
                "teams": [], "warranty": warranty,
                "warranty_session_token": multi_account_warranty_service.issue_session(card)},
                headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"})
        existing = await for_code(db, request.code, request=http_request, download_token=request.download_token)
        if existing:
            return JSONResponse(VerifyCodeResponse(**existing).model_dump(), headers={"Cache-Control": "no-store"})

        result = await redeem_flow_service.verify_code_and_get_teams(
            request.code,
            db
        )

        if not result["success"]:
            # success=False 代表发生了可预期的业务错误（如未找到可用 Team），
            # 并非服务器内部异常；返回 400 更能反映真实语义，便于前端友好提示。
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result["error"]
            )

        return VerifyCodeResponse(
            success=result.get("success", False),
            valid=result.get("valid", False),
            reason=result.get("reason"),
            teams=[TeamInfo(**team) for team in result.get("teams", [])],
            delivery_mode=result.get("delivery_mode") or "invite",
            product=result.get("product"),
            asset_preview=result.get("asset_preview"),
            error=result.get("error")
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("验证兑换码失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="验证失败，请稍后重试"
        )


async def _enrich_redemption_audit(code: Any, email: Any) -> None:
    """把"哪张卡 + 哪个邮箱"补进审计日志。

    审计中间件刻意不读请求体，而兑换码和邮箱都在 POST body 里，所以此前
    ``customer.code.verify`` / ``customer.redeem`` 只能记到一个空目标。这里在
    路由内补充语义：目标摘要写成"邮箱 · 卡密短码"，卡密只保留首尾字符与
    不可逆指纹（不落可盗用的原文），邮箱按成员类日志的既有规则保留明文，
    便于管理员按邮箱或短码溯源。
    """
    from app.utils.redaction import fingerprint, short_redemption_code

    label_parts = []
    details: dict[str, Any] = {}
    if email:
        label_parts.append(str(email))
    if code:
        label_parts.append(short_redemption_code(str(code)))
        details["code_fingerprint"] = fingerprint(str(code), purpose="redemption-code")
    if not label_parts:
        return
    enrich_audit_context(target_label=" · ".join(label_parts), details=details or None)


async def _confirmation_subject(request, db):
    row = await db.scalar(select(RedemptionCode).where(RedemptionCode.code==request.code).execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404,"兑换码无效")
    if row.redemption_policy == "multi_account":
        raise HTTPException(409, "请使用多账号质保的新增或换绑确认入口")
    mode = str(row.delivery_mode_snapshot or "invite")
    if mode != "json" and not request.email:
        raise HTTPException(422,"请填写本次兑换账号的邮箱")
    product = await db.get(CardProduct,row.product_id) if row.product_id else None
    asset=None
    if mode=="json":
        from app.models import CredentialAsset,AssetReservation
        asset=await db.scalar(select(CredentialAsset).join(AssetReservation,AssetReservation.asset_id==CredentialAsset.id).where(
            AssetReservation.redemption_code_id==row.id,AssetReservation.status=="reserved").execution_options(populate_existing=True))
    return {"action":"redeem_json" if mode=="json" else "redeem_invite", "redemption_code_id":row.id,
        "email":asset.email_normalized if asset else (str(request.email).strip().lower() if mode!="json" and request.email else None),
        "asset_id":asset.id if asset else None,
        "team_id":request.team_id,"product_id":row.product_id,"product_name":product.name if product else "Team 套餐",
        "seat_type":row.seat_type,"valid_until":str(row.valid_until_at or row.expires_at or ""),
        "warranty":str(row.has_warranty) if hasattr(row,"has_warranty") else None}


@router.post("/confirmation", dependencies=[Depends(require_redemptions_open)])
async def redemption_confirmation(request: RedeemRequest, http_request: Request, db: AsyncSession=Depends(get_db)):
    redemption_terms.require_verified(http_request, request.code)
    from app.services.customer_confirmation import preview
    from app.services.request_limits import retry_after
    from app.services.download_audit import client_metadata
    if retry_after("redemption-confirmation",client_metadata(http_request)["ip_address"] or "unknown",limit=30):
        raise HTTPException(429,"请求过于频繁，请稍后重试")
    validation = await redeem_flow_service.redemption_service.validate_code(request.code,db)
    if not validation.get("valid"):
        raise HTTPException(409, validation.get("reason") or "兑换码不可用")
    subject = await _confirmation_subject(request, db)
    if subject["action"] == "redeem_invite":
        from app.services.redemption_email_policy import require_unused_redemption_email
        await require_unused_redemption_email(db, subject["email"])
    return JSONResponse(preview(subject),headers={"Cache-Control":"no-store"})


@router.post("/confirm", dependencies=[Depends(require_redemptions_open)])
async def confirm_redeem(
    request: RedeemRequest,
    http_request: Request,
):
    redemption_terms.require_verified(http_request, request.code)
    from app.services import redemption_queue
    from app.services.request_limits import retry_after
    from app.services.download_audit import client_metadata
    if retry_after("redemption-submit",client_metadata(http_request)["ip_address"] or "unknown",limit=30):
        raise HTTPException(429,"提交过于频繁，请稍后重试",headers={"Retry-After":"10"})
    # 审计中间件不读请求体；这里补上"邮箱 · 卡密短码"，让兑换日志能按卡或按人溯源。
    await _enrich_redemption_audit(request.code, request.email)
    value=await redemption_queue.submit(request,http_request)
    await redemption_queue.tick()
    return JSONResponse(value,status_code=202,headers={"Cache-Control":"no-store, private","Referrer-Policy":"no-referrer"})


async def execute_confirmed_redemption(
    request: RedeemRequest,
    http_request: Request,
    db: AsyncSession,
    *, queued_receipt_id: int, queued_subject: dict, dispatch_team_id: Optional[int] = None,
):
    """
    确认兑换并加入 Team

    Args:
        request: 兑换请求
        db: 数据库会话

    Returns:
        兑换结果
    """
    receipt_id = queued_receipt_id
    from app.services import customer_confirmation as confirmation
    try:
        logger.info("处理兑换请求: team_id=%s", request.team_id)
        confirmed_subject=await _confirmation_subject(request,db)
        if confirmed_subject != queued_subject:
            raise HTTPException(409,"兑换信息已变化，请重新核对本次账号及商品")

        # JSON 卡密不需要用户填写邮箱，也不经过 Team 邀请流程。
        validate_result = await redeem_flow_service.redemption_service.validate_code(request.code, db)
        code_meta = validate_result.get("redemption_code") or {}
        if validate_result.get("valid") and str(code_meta.get("delivery_mode") or "invite") == "json":
            try:
                async with lock_code_lifecycle(request.code):
                    if await _confirmation_subject(request,db)!=confirmed_subject:
                        raise HTTPException(409,"本次分配账号已变化，请重新确认")
                    # 验证和领取必须在同一把卡密生命周期锁内再次确认，
                    # 避免两个并发请求同时拿到同一条 JSON 资产。
                    locked_validation = await redeem_flow_service.redemption_service.validate_code(request.code, db)
                    if not locked_validation.get("valid"):
                        raise JsonDeliveryError(locked_validation.get("reason") or "兑换码已失效")
                    locked_meta = locked_validation.get("redemption_code") or {}
                    if str(locked_meta.get("delivery_mode") or "invite") != "json":
                        raise JsonDeliveryError("兑换码交付方式已发生变化")
                    code_row = await db.get(RedemptionCode, int(locked_meta["id"]))
                    if code_row is None:
                        raise JsonDeliveryError("兑换码不存在")
                    prepared = await json_delivery_service.prepare_delivery(
                        db,
                        code_row,
                        email=str(request.email) if request.email else None,
                        order_id=None,
                    )
                    from app.services.download_audit import client_metadata
                    meta = client_metadata(http_request)
                    prepared["record"].issued_ip = meta["ip_address"]
                    prepared["record"].issued_user_agent = meta["user_agent"]
                    await db.flush()
                    product = await db.get(CardProduct, code_row.product_id) if code_row.product_id else None
                    saved_response = RedeemResponse(success=True,message="JSON 账号领取成功",delivery_mode="json",
                        delivery_token=prepared["token"],download_url=f"/redeem/delivery/{prepared['token']}",
                        product={"id":product.id,"name":product.name,"sku":product.sku} if product else None,
                        code_valid_until=code_row.valid_until_at.isoformat() if code_row.valid_until_at else (code_row.expires_at.isoformat() if code_row.expires_at else None))
                    from app.services.redemption_queue import persist_json_result
                    await persist_json_result(db,saved_response.model_dump(),prepared["record"].id)
                    await db.commit()
                delivery_token = prepared["token"]
                product = await db.get(CardProduct, code_row.product_id) if code_row.product_id else None
                await confirmation.finish(db,receipt_id,"succeeded","JSON 领取已完成")
                return RedeemResponse(
                    success=True,
                    message="JSON 账号领取成功",
                    delivery_mode="json",
                    delivery_token=delivery_token,
                    download_url=f"/redeem/delivery/{delivery_token}",
                    product={"id": product.id, "name": product.name, "sku": product.sku} if product else None,
                    code_valid_until=code_row.valid_until_at.isoformat() if code_row.valid_until_at else (code_row.expires_at.isoformat() if code_row.expires_at else None),
                )
            except JsonDeliveryError as exc:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if not request.email:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="邮箱邀请模式请填写接收邮箱")
        result = await redeem_flow_service.redeem_and_join_team(
            str(request.email),
            request.code,
            request.team_id,
            db,
            dispatch_team_id=dispatch_team_id,
        )

        if not result["success"]:
            # 根据错误类型返回不同的状态码
            error_msg = result.get("error") or "未知原因"
            if result.get("error_code") == "email_already_used":
                raise HTTPException(status_code=409, detail=error_msg)
            if any(kw in error_msg for kw in ["不存在", "已使用", "已消费", "已结束", "已过期", "截止时间", "已满", "席位", "质保", "无效", "失效", "正在处理中", "maximum number of seats", "当前兑换码不会被消耗", "请选择其他 Team", "已加入所有可用 Team", "没有新的可用 Team", "仅可加入"]):
                status_code = status.HTTP_400_BAD_REQUEST
                if any(kw in error_msg for kw in ["已满", "席位", "正在处理中", "maximum number of seats", "当前兑换码不会被消耗", "请选择其他 Team", "已加入所有可用 Team", "没有新的可用 Team"]):
                    status_code = status.HTTP_409_CONFLICT
                raise HTTPException(
                    status_code=status_code,
                    detail=error_msg
                )
            else:
                # 默认系统内部错误
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=error_msg
                )

        await confirmation.finish(db,receipt_id,"succeeded","邮箱邀请兑换已完成")
        return RedeemResponse(
            success=result.get("success", False),
            message=result.get("message"),
            status_token=result.get("status_token"),
            team_info=result.get("team_info"),
            delivery_mode="invite",
            code_valid_until=(result.get("team_info") or {}).get("code_valid_until"),
            error=result.get("error")
        )

    except HTTPException:
        await db.rollback()
        if receipt_id:
            await confirmation.finish(db,receipt_id,"failed","兑换未完成，请核对业务结果")
        raise
    except Exception:
        await db.rollback()
        if receipt_id:
            await confirmation.finish(db,receipt_id,"unconfirmed","执行中断，需核对业务结果")
        logger.exception("兑换失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="兑换失败，请稍后重试"
        )


@router.get("/delivery/{token}")
async def json_download_confirmation_page(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    from app.main import templates
    from app.services.download_confirmation import subject
    from app.services.customer_confirmation import preview
    data=preview(await subject(db,token))
    if "application/json" in request.headers.get("accept",""):
        return JSONResponse(data,headers={"Cache-Control":"no-store","Vary":"Accept"})
    from urllib.parse import quote
    from fastapi.responses import RedirectResponse
    return RedirectResponse('/#download='+quote('/redeem/delivery/'+token,safe=''),status_code=303,
        headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer","Vary":"Accept"})


@router.post("/delivery/{token}")
async def download_json_delivery(token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """在入口有效期内重复下载这张卡密已领取的原账号。"""
    from app.models import CredentialDownloadEvent
    from app.services.download_audit import client_metadata, DownloadResponse
    from app.services.request_limits import retry_after
    from app.utils.time_utils import get_now
    meta = client_metadata(request)
    if retry_after("json-download", meta["ip_address"] or "unknown", limit=60):
        raise HTTPException(status_code=429, detail="下载请求过于频繁，请稍后再试", headers={"Retry-After":"60"})
    event = CredentialDownloadEvent(**meta, outcome="prepared", http_status=200, requested_at=get_now())
    from app.services.download_confirmation import subject
    from app.services import customer_confirmation as confirmation
    from app.routes.register_routes import _json_object
    data=await _json_object(request)
    try:
        current=await subject(db,token)
        from app.services.download_confirmation import export_document
        body, filename = await export_document(db, current, data.get("format"))
    except HTTPException as exc:
        from app.services.download_confirmation import denied
        await denied(db,token,request,exc.status_code)
        raise
    try:
        receipt_id=await confirmation.accept(db,request,current,data.get("confirmation_token"),data.get("accepted"))
    except HTTPException as exc:
        from app.services.download_confirmation import denied
        await denied(db,token,request,exc.status_code,message=str(exc.detail))
        raise
    event.receipt_id=receipt_id
    event.delivery_id, event.asset_id = current["delivery_id"], current["asset_id"]
    try:
        _record, payload = await json_delivery_service.consume_download(db, token, download_event=event, expected_revision=current["file_revision"], expected_subject=current)
    except JsonDeliveryError as exc:
        await db.rollback()
        await confirmation.finish(db,receipt_id,"denied",str(exc)[:255])
        if event.delivery_id:
            event.outcome, event.http_status, event.message, event.completed_at = "denied", 404, str(exc)[:255], get_now()
            db.add(event)
            await db.commit()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return DownloadResponse(
        bind=db.bind, event_id=event.id, receipt_id=receipt_id,
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, private",
            "Pragma": "no-cache",
        },
    )


async def _redemption_status_payload(token: str, db: AsyncSession) -> RedemptionStatusResponse:
    """状态查询核心，供 JSON 与 SSE 两种传输方式复用。"""
    return await redemption_status(token=token, db=db)


async def _sync_redemption_team_status(team_id: int, db: AsyncSession) -> bool:
    """同一进程内限制状态页对单个 Team 的实时同步频率。"""
    now = time.monotonic()
    last_attempt = _redemption_status_last_attempt.get(team_id)
    if last_attempt is not None and now - last_attempt < _REDEMPTION_STATUS_SYNC_INTERVAL_SECONDS:
        return False

    lock = _redemption_status_sync_locks.setdefault(team_id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        last_attempt = _redemption_status_last_attempt.get(team_id)
        if last_attempt is not None and now - last_attempt < _REDEMPTION_STATUS_SYNC_INTERVAL_SECONDS:
            return False

        # 在请求开始前记录时间，失败请求同样进入冷却期，避免上游故障时形成重试风暴。
        _redemption_status_last_attempt[team_id] = now
        try:
            await redeem_flow_service.team_service.sync_team_info(team_id, db)
        except Exception:
            logger.warning("兑换状态实时同步失败，回退本地映射 team_id=%s", team_id)
            return False
        return True


@router.get("/status/events")
async def redemption_status_events(token: str, request: Request):
    """SSE 推送兑换成员状态；状态变化或心跳时持续保持连接。"""
    from app.database import AsyncSessionLocal

    async def stream():
        previous = None
        # Stop status subscriptions, not the underlying redemption task.
        while not deployment_paused() and not await request.is_disconnected():
            async with AsyncSessionLocal() as session:
                payload = await _redemption_status_payload(token, session)
            data = payload.model_dump()
            encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            if encoded != previous:
                previous = encoded
                yield f"event: redemption-status\ndata: {encoded}\n\n"
            else:
                yield ": keep-alive\n\n"
            if not payload.active:
                break
            await asyncio.sleep(2)

    return StreamingResponse(
        stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/status", response_model=RedemptionStatusResponse)
async def redemption_status(
    token: str,
    db: AsyncSession = Depends(get_db),
):
    """检查当前兑换记录是否仍在工作区；凭证签名避免暴露查询参数。"""
    from app.utils.time_utils import get_now

    try:
        payload = redeem_flow_service.parse_status_token(token)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    record = await db.get(RedemptionRecord, int(payload["record_id"]))
    if not record:
        return RedemptionStatusResponse(
            active=False,
            state="record_missing",
            message="兑换记录已不存在",
            checked_at=get_now().isoformat(),
            email=None,
        )

    normalized_email = redeem_flow_service.team_service._normalize_member_email(payload.get("email"))
    if record.team_id != int(payload["team_id"]) or record.email.lower() != normalized_email:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="兑换状态凭证不匹配")

    if (record.status or "active") != "active":
        return RedemptionStatusResponse(
            active=False,
            state=record.status or "inactive",
            message="已离开工作区，兑换码已标记过期",
            checked_at=get_now().isoformat(),
            email=record.email,
        )

    # SSE 每 2 秒检查本地状态，但同一 Team 的官方同步最多每 30 秒执行一次。
    # 同步失败时保留本地状态，不把网络波动误判为离开。
    await _sync_redemption_team_status(record.team_id, db)

    mapping_result = await db.execute(
        select(TeamEmailMapping).where(
            TeamEmailMapping.team_id == record.team_id,
            TeamEmailMapping.email == normalized_email,
        )
    )
    mapping = mapping_result.scalar_one_or_none()
    if mapping and mapping.status == "removed":
        return RedemptionStatusResponse(
            active=False,
            state="left_workspace",
            message="已离开工作区，兑换码已标记过期",
            checked_at=get_now().isoformat(),
            email=record.email,
        )

    team = await db.get(Team, record.team_id)
    if team is None or team.status in {"deleted", "expired", "banned"}:
        return RedemptionStatusResponse(
            active=False,
            state="workspace_unavailable",
            message="工作区已不可用，倒计时已停止",
            checked_at=get_now().isoformat(),
            email=record.email,
        )

    return RedemptionStatusResponse(
        active=True,
        state=(mapping.status if mapping else "active"),
        message="仍在工作区",
        checked_at=get_now().isoformat(),
        email=record.email,
    )
