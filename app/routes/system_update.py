"""Session-only facade; the application never receives Docker access or a Gitee token."""
from fastapi import APIRouter, Depends, HTTPException
import httpx
from pydantic import BaseModel, Field

from app.config import settings
from app.dependencies.auth import require_super_admin_session
from app.services.audit import audit_business_event

router = APIRouter(prefix="/admin/system-update", tags=["system-update"])


async def control(method, path, body=None, *, timeout=30):
    if not settings.release_update_socket:
        from app import __version__
        return {"success": True, "enabled": False, "current_version": __version__,
                "rollback_versions": [], "message": "未安装在线更新服务"}
    try:
        transport = httpx.AsyncHTTPTransport(uds=settings.release_update_socket)
        async with httpx.AsyncClient(transport=transport, base_url="http://update-control", timeout=timeout) as client:
            response = await client.request(method, path, json=body)
        if response.status_code >= 400:
            raise HTTPException(response.status_code, detail=response.json().get("message", "更新服务暂不可用"))
        return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, detail="在线更新服务未连接，请检查服务器服务状态") from exc


@router.get("/status")
async def status(principal=Depends(require_super_admin_session)):
    from app.services.release_info import bundled_notes
    return {**await control("GET", "/status"), "current_release": bundled_notes()}


@router.post("/check")
async def check(principal=Depends(require_super_admin_session)):
    result = await control("POST", "/check", {"actor_id": principal["principal_id"]})
    audit_business_event("system.release.check", "system", message="检查签名发布版本")
    return result


class ApplyRelease(BaseModel):
    release_id: int = Field(gt=0)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/apply")
async def apply(payload: ApplyRelease, principal=Depends(require_super_admin_session)):
    if not settings.release_update_socket:
        raise HTTPException(409, detail="未安装在线更新服务")
    result = await control("POST", "/apply", {**payload.model_dump(), "actor_id": principal["principal_id"]})
    audit_business_event("system.release.apply", "system", message="提交签名版本更新",
                         details={"release_id": payload.release_id, "sha256": payload.digest})
    return result
