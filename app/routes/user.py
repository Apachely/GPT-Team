"""
用户路由
处理用户兑换页面
"""
import asyncio
import json
import logging
from fastapi import APIRouter, Request, Depends
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.services.announcements import announcement_service
from app.services.turnstile import turnstile_service
from app.services.public_overview_snapshot import public_overview_snapshot
from app.services.deployment_gate import paused as deployment_paused

logger = logging.getLogger(__name__)

MAINTENANCE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
    "Expires": "0",
}

# 创建路由器
router = APIRouter(
    tags=["user"]
)


async def _announcement_account_id(request: Request, db: AsyncSession):
    from fastapi import HTTPException
    from app.dependencies.auth import get_principal
    session = request.scope.get("session", {})
    if session.get("customer") or not (session.get("user") or session.get("principal_id")):
        return None
    try:
        principal = await get_principal(request, db)
    except HTTPException as exc:
        if exc.status_code in {401, 403}:
            return None
        raise
    return int(principal["principal_id"]) if principal.get("role") == "agent" else None


@router.get("/seat-overview/events")
async def seat_overview_events(request: Request):
    """通过 SSE 持续推送匿名车位概览；仅数据变化时发送完整事件。"""
    from app.database import AsyncSessionLocal

    async def stream():
        previous = None
        # Existing streams must drain before the updater snapshots application data.
        while not deployment_paused() and not await request.is_disconnected():
            async with AsyncSessionLocal() as session:
                snapshot = await public_overview_snapshot(session, pool_type="normal")
            if snapshot.revision != previous:
                previous = snapshot.revision
                yield f"event: seat-overview\ndata: {snapshot.encoded}\n\n"
            else:
                yield ": keep-alive\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/seat-overview")
async def seat_overview(db: AsyncSession = Depends(get_db)):
    """公开匿名车位概览，供兑换页实时刷新。"""
    snapshot = await public_overview_snapshot(db, pool_type="normal")
    return Response(
        content=snapshot.encoded,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


async def _maintenance_page_response(request: Request, db: AsyncSession):
    """Return the public maintenance page when the administrator enabled it."""
    from app.main import templates
    from app.services.settings import settings_service

    config = await settings_service.get_maintenance_config(db)
    if not config["enabled"]:
        return None

    site_name = (
        await settings_service.get_setting(
            db,
            "site_name",
            "运营平台",
            use_cache=False,
        )
        or "运营平台"
    ).strip() or "运营平台"
    site_logo = (
        await settings_service.get_setting(
            db,
            "site_logo",
            "/static/brand/black-cat-logo.png",
            use_cache=False,
        )
        or "/static/brand/black-cat-logo.png"
    ).strip() or "/static/brand/black-cat-logo.png"
    if not (site_logo.startswith("/static/brand/") or site_logo.startswith("data:image/")):
        site_logo = "/static/brand/black-cat-logo.png"

    return templates.TemplateResponse(
        request,
        "user/maintenance.html",
        {
            "request": request,
            "site_name": site_name,
            "site_logo": site_logo,
            "maintenance_title": config["title"],
            "maintenance_message": config["message"],
            "maintenance_eta": config["eta"],
            "maintenance_contact": config["contact"],
        },
        headers=MAINTENANCE_HEADERS,
    )


@router.get("/", response_class=HTMLResponse)
@router.get("/redeem", response_class=HTMLResponse, include_in_schema=False)
async def redeem_page(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    用户兑换页面

    Args:
        request: FastAPI Request 对象
        db: 数据库会话

    Returns:
        用户兑换页面 HTML
    """
    try:
        from app.main import templates
        from app.services.settings import settings_service

        maintenance_response = await _maintenance_page_response(request, db)
        if maintenance_response is not None:
            return maintenance_response

        site_name = (await settings_service.get_setting(db, "site_name", "运营平台") or "运营平台").strip() or "运营平台"
        site_logo = (await settings_service.get_setting(db, "site_logo", "/static/brand/black-cat-logo.png") or "/static/brand/black-cat-logo.png").strip() or "/static/brand/black-cat-logo.png"
        if not (site_logo.startswith("/static/brand/") or site_logo.startswith("data:image/")):
            site_logo = "/static/brand/black-cat-logo.png"
        purchase_urls = await settings_service.get_card_purchase_urls(db)
        card_purchase_url = purchase_urls["redeem"]

        await db.rollback()
        seat_overview = (await public_overview_snapshot(db, pool_type="normal")).value
        seat_template = settings_service.normalize_seat_template(
            await settings_service.get_setting(db, "seat_display_template", "classic")
        )
        active_announcements = await announcement_service.list_active(db, account_id=await _announcement_account_id(request, db))
        turnstile = await turnstile_service.get_public_config(db)
        logger.info("用户访问兑换页面")

        return templates.TemplateResponse(
            request,
            "user/redeem.html",
            {
                "request": request,
                "remaining_spots": seat_overview["available_seats"],
                "seat_overview": seat_overview,
                "seat_template": seat_template,
                "announcements": [
                    announcement_service.public_projection(item) for item in active_announcements
                ],
                "turnstile_enabled": turnstile["enabled"],
                "turnstile_site_key": turnstile["site_key"],
                "site_name": site_name,
                "site_logo": site_logo,
                "card_purchase_url": card_purchase_url,
            },
            headers={"Cache-Control": "no-store", "Vary": "Cookie"},
        )

    except Exception as e:
        logger.exception("渲染兑换页面失败")
        return HTMLResponse(
            content="<h1>页面加载失败</h1><p>系统暂时不可用，请稍后重试。</p>",
            status_code=500
        )


@router.get("/channel/{agent_no}", response_class=HTMLResponse)
async def channel_redeem_page(agent_no: str, request: Request, db: AsyncSession = Depends(get_db)):
    maintenance_response = await _maintenance_page_response(request, db)
    if maintenance_response is not None:
        return maintenance_response

    from urllib.parse import quote
    from fastapi import HTTPException
    from app.routes.agent_portal import _require_cdk_redeemer, _safe_purchase_url
    from app.routes.agent_auth import templates, _public_context
    from app.services.distribution_channel import public_channel

    owner, profile = await public_channel(db, agent_no)
    authenticated, account_id = False, None
    if request.session.get("customer") or request.session.get("user") or request.session.get("principal_id"):
        try:
            redeemer = await _require_cdk_redeemer(request, db)
            authenticated = True
            if redeemer["kind"] == "agent":
                account_id = int(redeemer["canonical_id"])
        except HTTPException as exc:
            if exc.status_code not in {401, 403}:
                raise
    notices = await announcement_service.list_active(db, audience="user", account_id=account_id, owner_agent_id=owner.id)
    context = await _public_context(request, db)
    try:
        from app.services.settings import settings_service
        platform_purchase_url = (await settings_service.get_card_purchase_urls(db)).get("agent", "")
    except Exception:
        platform_purchase_url = ""
    context.update({
        "agent_public_page": True, "authenticated": authenticated,
        "login_url": "/agent/login?return_to=" + quote(f"/channel/{owner.agent_no}", safe=""),
        "channel": {"agent_no": owner.agent_no, "display_name": context.get("site_name") or "平台",
            "contact_type": "", "contact_value": "",
            "support_note": "充值由平台管理员统一提供", "purchase_url": _safe_purchase_url(platform_purchase_url)},
        "agent_announcements": [announcement_service.public_projection(item) for item in notices],
    })
    return templates.TemplateResponse(request, "agent/channel_redeem.html", context,
        headers={"Cache-Control": "no-store", "Vary": "Cookie"})
