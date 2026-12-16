"""Koi-based SPA entry points; business APIs and sessions remain authoritative."""
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_principal
from app.services.settings import settings_service
from app.services.turnstile import turnstile_service
from app.routes.admin_sms_catalog import router as sms_catalog_router
from app.routes.system_update import control
from app.services.release_info import public_release_info
from app.utils.branding import DEFAULT_LOGO, site_logo_asset, site_logo_url

router = APIRouter(tags=["console"])
router.include_router(sms_catalog_router)
CONSOLE_DIR = Path(__file__).resolve().parents[1] / "static" / "console"


@router.get("/site-assets/logo/{revision}")
async def uploaded_site_logo(revision: str, request: Request, db: AsyncSession = Depends(get_db)):
    logo = site_logo_asset(await settings_service.get_setting(db, "site_logo", DEFAULT_LOGO))
    if logo is None or revision != logo[0]:
        raise HTTPException(status_code=404, detail="Logo not found")
    etag = '"' + logo[0] + '"'
    headers = {"Cache-Control": "private, max-age=31536000, immutable", "ETag": etag,
               "X-Content-Type-Options": "nosniff"}
    tags = [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]
    if etag in tags or "*" in tags:
        return Response(status_code=304, headers=headers)
    return Response(logo[2], media_type=logo[1], headers=headers)


@router.get("/console-api/login-config")
async def login_config(db: AsyncSession = Depends(get_db)):
    config = await turnstile_service.get_config(db)
    return JSONResponse({
        "site_name": await settings_service.get_setting(db, "site_name", "运营平台"),
        "site_logo": site_logo_url(await settings_service.get_setting(db, "site_logo", DEFAULT_LOGO)),
        "turnstile_enabled": bool(config.enabled and config.site_key and config.secret_key),
        "turnstile_site_key": config.site_key if config.enabled and config.secret_key else "",
        "agent_registration_enabled": await settings_service.is_agent_registration_enabled(db),
        "agent_legacy_ui": bool(settings.agent_legacy_ui),
    }, headers={"Cache-Control": "no-store"})


@router.get("/console-api/session")
async def session(principal: dict = Depends(get_principal)):
    fields = ("principal_id", "role", "username", "display_name", "email", "must_change_password")
    return JSONResponse(
        {"principal": {key: principal.get(key) for key in fields}},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/console-api/release-info")
async def release_info(principal: dict = Depends(get_principal)):
    if principal.get("role") not in ("agent", "super_admin"):
        raise HTTPException(status_code=403, detail="需要工作台账号")
    unavailable = False
    try:
        state = await control("GET", "/status", timeout=3)
        if not isinstance(state, dict):
            state, unavailable = {}, True
    except HTTPException:
        state, unavailable = {}, True
    return JSONResponse(public_release_info(
        state, unavailable=unavailable,
        can_update=principal.get("role") == "super_admin" and not principal.get("must_change_password"),
    ), headers={"Cache-Control": "no-store"})


def _login_redirect(role: str, next: str | None):
    base = f"/{role}-v2/"
    target = next or base
    try:
        path = urlsplit(target).path
    except ValueError:
        target = path = base
    if (
        not target.startswith(base) or any(ord(char) <= 32 for char in target)
        or "\\" in target or "%" in path
        or any(part in (".", "..") for part in path.split("/"))
        or path.rstrip("/") == base + "login"
    ):
        target = base
    return RedirectResponse(f"/{role}/login?{urlencode({'next': target})}", status_code=303)


@router.get("/admin-v2/login", include_in_schema=False)
@router.get("/admin-v2/login/", include_in_schema=False)
async def admin_login(next: str | None = None):
    return _login_redirect("admin", next)


@router.get("/agent-v2/login", include_in_schema=False)
@router.get("/agent-v2/login/", include_in_schema=False)
async def agent_login(next: str | None = None):
    return _login_redirect("agent", next)


@router.get("/admin-v2", include_in_schema=False)
@router.get("/admin-v2/{path:path}", include_in_schema=False)
@router.get("/agent-v2", include_in_schema=False)
@router.get("/agent-v2/{path:path}", include_in_schema=False)
async def console_shell(request: Request, path: str = ""):
    if settings.agent_legacy_ui and request.url.path.startswith("/agent-v2"):
        page = path.strip("/")
        target = {"": "/agent", "orders": "/agent/orders", "funds": "/agent/recharge",
                  "network": "/agent/network", "profile": "/agent/profile", "support": "/agent/support"}.get(page, "/agent")
        if page == "orders" and request.query_params.get("order", "").isdigit():
            target = "/agent/orders/" + request.query_params["order"]
        elif page == "network" and request.query_params.get("tab") in {"invites", "pricing"}:
            target = "/agent/" + request.query_params["tab"]
        elif page == "funds" and request.query_params.get("tab") == "ledger":
            target = "/agent/ledger"
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
    index = CONSOLE_DIR / "index.html"
    if not index.is_file():
        raise HTTPException(status_code=503, detail="管理界面尚未构建，请先运行 frontend 的 build")
    return FileResponse(index, media_type="text/html", headers={"Cache-Control": "no-store"})
