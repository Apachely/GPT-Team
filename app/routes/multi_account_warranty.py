"""Card-scoped multi-account warranty confirmation and durable task polling."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.maintenance import require_redemptions_open
from app.services.multi_account_warranty import multi_account_warranty_service as service
from app.services.download_audit import client_metadata
from app.services.request_limits import retry_after
from app.services.member_identity import member_identity_service
from app.utils.invite_email import InviteEmail

router = APIRouter(prefix="/warranty", tags=["multi-account-warranty"])
HEADERS = {"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"}


def _limit(request, action, maximum):
    if retry_after("multi-warranty-" + action, client_metadata(request)["ip_address"] or "unknown", limit=maximum):
        raise HTTPException(429, "请求过于频繁，请稍后重试", headers={"Retry-After": "10", **HEADERS})


class WarrantySessionRequest(BaseModel):
    warranty_session_token: str = Field(..., min_length=1, max_length=4096)


class WarrantyPreviewRequest(WarrantySessionRequest):
    email: InviteEmail
    old_binding_id: int | None = Field(None, ge=1)


class WarrantyConfirmRequest(WarrantySessionRequest):
    confirmation_token: str = Field(..., min_length=1, max_length=16384)
    accepted: bool = False


class IdentityStartRequest(WarrantySessionRequest):
    binding_id: int = Field(..., ge=1)


class IdentityCheckRequest(IdentityStartRequest):
    challenge_id: str = Field(..., min_length=16, max_length=64)


@router.post("/identity/reconcile")
async def identity_reconcile(payload: IdentityStartRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "identity-reconcile", 20)
    return JSONResponse(await member_identity_service.reconcile(db, payload.warranty_session_token,
        payload.binding_id), headers=HEADERS)


@router.post("/identity/start")
async def identity_start(payload: IdentityStartRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "identity-start", 10)
    return JSONResponse(await member_identity_service.begin_challenge(db, payload.warranty_session_token, payload.binding_id), headers=HEADERS)


@router.post("/identity/check")
async def identity_check(payload: IdentityCheckRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "identity-check", 30)
    return JSONResponse(await member_identity_service.check_challenge(db, payload.warranty_session_token,
        payload.binding_id, payload.challenge_id), headers=HEADERS)


@router.post("/status")
async def status(payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    card = await service._session_card(db, payload.warranty_session_token)
    return JSONResponse({"success": True, "warranty": await service.snapshot(db, card)}, headers=HEADERS)


@router.post("/confirmation", dependencies=[Depends(require_redemptions_open)])
async def confirmation(payload: WarrantyPreviewRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "confirmation", 30)
    from app.services.redemption_terms import require_verified
    card = await service._session_card(db, payload.warranty_session_token)
    require_verified(request, card.code)
    return JSONResponse(await service.preview(db, payload.warranty_session_token, str(payload.email), payload.old_binding_id), headers=HEADERS)


@router.post("/confirm", dependencies=[Depends(require_redemptions_open)])
async def confirm(payload: WarrantyConfirmRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "confirm", 30)
    return JSONResponse(await service.submit(db, payload.warranty_session_token, payload.confirmation_token, payload.accepted,
                                            http_request=request), headers=HEADERS)


@router.get("/operations/{token}")
async def operation(token: str, request: Request):
    return JSONResponse(await service.operation_status(token), headers=HEADERS)


@router.post("/operations/{token}/cancel")
async def cancel(token: str, payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _limit(request, "cancel", 30)
    return JSONResponse(await service.cancel(db, payload.warranty_session_token, token), headers=HEADERS)


@router.post("/operations/{token}/recheck")
async def recheck(token: str, payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """持卡人自助重新核查：立即读取官方名单，命中即提交，不需要管理员。"""
    _limit(request, "recheck", 60)
    return JSONResponse(await service.recheck(db, payload.warranty_session_token, token), headers=HEADERS)


@router.post("/bindings/{binding_id}/retry-invite", dependencies=[Depends(require_redemptions_open)])
async def retry_invite(binding_id: int, payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """用户明确点击后，仅重发一次当前邀请。"""
    _limit(request, "retry-invite", 3)
    return JSONResponse(await service.retry_invite(db, payload.warranty_session_token, binding_id), headers=HEADERS)


@router.post("/operations/{token}/continue", dependencies=[Depends(require_redemptions_open)])
async def continue_operation(token: str, payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """用户点击“我已退出，继续”：确认旧账号已不在官方名单后自动继续换绑。"""
    _limit(request, "continue", 60)
    return JSONResponse(await service.continue_operation(db, payload.warranty_session_token, token), headers=HEADERS)


@router.post("/operations/{token}/release")
async def release(token: str, payload: WarrantySessionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """用户确认本次未成功：释放名额，可直接在页面重新发起兑换或换绑。"""
    _limit(request, "release", 30)
    return JSONResponse(await service.release_absent(db, payload.warranty_session_token, token), headers=HEADERS)
