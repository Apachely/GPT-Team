"""Quarantined imports become sellable only after a bounded upstream check."""
import asyncio
import json
import secrets
from datetime import timedelta
from sqlalchemy import select, update
from app.database import AsyncSessionLocal
from app.models import CredentialAsset
from app.services.asset_import import resolve_import
from app.services.chatgpt import ChatGPTService
from app.services.json_delivery import JsonDeliveryError, decrypt_payload, encrypt_payload, _fingerprint
from app.utils.jwt_parser import JWTParser
from app.utils.time_utils import get_now


def require_bundle(payload):
    base=payload.get("tokens") if isinstance(payload.get("tokens"),dict) else payload
    oauth=payload.get("oauth") if isinstance(payload.get("oauth"),dict) else base
    values={"access_token":base.get("access_token") or oauth.get("access_token"),
            "refresh_token":oauth.get("refresh_token") or base.get("refresh_token"),
            "id_token":oauth.get("id_token") or base.get("id_token")}
    missing=[name for name,value in values.items() if not isinstance(value,str) or not value.strip()]
    if missing:
        raise JsonDeliveryError("成品凭据不完整，缺少："+"、".join(missing))
    return values,oauth


_last_sweep_at = 0.0


async def sweep_delivered_assets_liveness(*, interval_seconds: int = 600, max_age_seconds: int = 3600) -> int:
    """定期探测已交付资产的工作区凭据：工作区停用/凭据失效写入 validation_error，
    恢复后清除，让“账号状态”真实反映上游（内部限频，可高频调用）。"""
    import time as _t
    global _last_sweep_at
    now = _t.time()
    if now - _last_sweep_at < interval_seconds:
        return 0
    _last_sweep_at = now
    from sqlalchemy import or_ as _or
    async with AsyncSessionLocal() as db:
        assets = (await db.scalars(select(CredentialAsset).where(
            CredentialAsset.status.in_(("ready", "reserved", "delivered")),
            _or(CredentialAsset.last_validated_at.is_(None),
                CredentialAsset.last_validated_at < get_now() - timedelta(seconds=max_age_seconds)),
        ).order_by(CredentialAsset.last_validated_at.asc().nullsfirst()).limit(10))).all()
    if not assets:
        return 0
    from app.services.chatgpt import ChatGPTService
    probed = 0
    for asset in assets:
        try:
            payload = decrypt_payload(asset.payload_encrypted)
            at = payload.get("access_token") or ""
            if not at:
                continue
            svc = ChatGPTService()
            try:
                async with AsyncSessionLocal() as db:
                    if asset.workspace_account_id:
                        # 工作区级探测：只有 wham/usage 能发现 deactivated_workspace
                        info = await asyncio.wait_for(svc.get_usage_limits(at, asset.workspace_account_id, db,
                            identifier=f"sweep-asset-{asset.id}"), timeout=30)
                    else:
                        info = await asyncio.wait_for(svc.get_account_info(at, db, identifier=f"sweep-asset-{asset.id}"), timeout=30)
                ok = bool(info.get("success"))
                detail = str(info.get("error") or "")
                status_code = info.get("status_code")
            finally:
                await svc.close()
            async with AsyncSessionLocal() as db:
                if ok:
                    await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset.id).values(
                        validation_error=None, last_validated_at=get_now()))
                else:
                    low = detail.lower()
                    if "deactivated" in low or "payment required" in low:
                        reason = "工作区已停用或账号不可用"
                    elif status_code in (401, 403) or "unauthorized" in low:
                        reason = "凭据已失效（401），请重新授权"
                    else:
                        reason = f"上游核验失败：{detail[:200]}"
                    await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset.id).values(
                        validation_error=reason, last_validated_at=get_now()))
                await db.commit()
            probed += 1
        except Exception:
            continue
    return probed


async def verify_assets(ids, *, event=None):
    summary={"success":0,"failed":0,"details":[]}
    for aid in ids:
        owner=secrets.token_hex(16)
        clean=None
        acquired=False
        emit=lambda message:event(aid,message) if event else None
        try:
            async with AsyncSessionLocal() as db:
                asset=await db.get(CredentialAsset,aid)
                if asset is None:
                    raise JsonDeliveryError("资产不存在")
                if asset.status=="ready":
                    summary["success"]+=1
                    summary["details"].append({"id":aid,"result":"资产已经通过核验，未重复执行"})
                    continue
                if asset.status!="quarantined":
                    raise JsonDeliveryError("仅待核验资产可以执行此操作，历史交付未修改")
                changed=await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid,CredentialAsset.status=="quarantined",
                    (CredentialAsset.validation_run_token.is_(None)) | (CredentialAsset.validation_lease_expires_at<get_now()))
                    .values(validation_run_token=owner,validation_lease_expires_at=get_now()+timedelta(minutes=5),validation_error="核验中"))
                if changed.rowcount!=1:
                    raise JsonDeliveryError("该资产已有核验任务")
                await db.commit()
                acquired=True
                clean=decrypt_payload(asset.payload_encrypted)
                expected_email,expected_seat,workspace=asset.email_normalized,asset.seat_type,asset.workspace_account_id
            tokens,oauth=require_bundle(clean)
            emit("成品字段完整，开始核对 RT")
            svc=ChatGPTService()
            try:
                async with AsyncSessionLocal() as db:
                    refreshed=await asyncio.wait_for(svc.refresh_access_token_with_refresh_token(tokens["refresh_token"],
                        str(oauth.get("client_id") or "app_EMoamEEZ73f0CkXaXp7hrann"),db,identifier=f"asset-verify-{aid}"),timeout=35)
                if not refreshed.get("success") or not refreshed.get("access_token") or not refreshed.get("id_token"):
                    raise JsonDeliveryError("RT 校验未返回完整 OAuth 凭据，资产保留待处理")
                updated={"access_token":refreshed["access_token"],"refresh_token":refreshed.get("refresh_token") or tokens["refresh_token"],
                    "id_token":refreshed["id_token"],"client_id":oauth.get("client_id") or "app_EMoamEEZ73f0CkXaXp7hrann"}
                clean["oauth"]=updated
                clean["refresh_token"],clean["id_token"]=updated["refresh_token"],updated["id_token"]
                if isinstance(clean.get("tokens"),dict):
                    clean["tokens"]={**clean["tokens"],**updated}
                parser=JWTParser()
                if str(parser.extract_email(updated["access_token"]) or "").lower()!=expected_email.lower():
                    raise JsonDeliveryError("RT 对应账号与文件邮箱不一致，未放入可售库存")
                if str(parser.extract_email(tokens["access_token"]) or "").lower()!=expected_email.lower():
                    raise JsonDeliveryError("原始访问凭据与 RT 的账号不一致，未放入可售库存")
                if str(parser.extract_email(updated["id_token"]) or "").lower()!=expected_email.lower() or not parser.get_expiration_time(updated["id_token"]) or parser.get_expiration_time(updated["id_token"])<=get_now():
                    raise JsonDeliveryError("身份凭据的账号或有效期未通过核验")
                expiry=parser.get_expiration_time(tokens["access_token"])
                if not expiry or expiry<=get_now():
                    clean["access_token"]=updated["access_token"]
                else:
                    clean["access_token"]=tokens["access_token"]
                clean["email"]=expected_email
                if clean.get("session_token"):
                    async with AsyncSessionLocal() as db:
                        session=await asyncio.wait_for(svc.refresh_access_token_with_session_token(clean["session_token"],db,
                            account_id=workspace,identifier=f"asset-session-{aid}"),timeout=25)
                    if not session.get("success") or str(parser.extract_email(session.get("access_token") or "") or "").lower()!=expected_email.lower():
                        raise JsonDeliveryError("会话凭据未通过同账号核验，未放入可售库存")
                    clean["access_token"]=session["access_token"]
                    if session.get("session_token"):
                        clean["session_token"]=session["session_token"]
                if workspace:
                    clean["workspace_account_id"]=workspace
                emit("RT 已核对，检查实际工作区和成员席位")
                async with AsyncSessionLocal() as db:
                    email,seat,workspace,_=await resolve_import(db,clean,expected_email,expected_seat,require_live=True)
                expiry=parser.get_expiration_time(clean["access_token"])
                if not expiry or expiry<=get_now():
                    raise JsonDeliveryError("访问凭据已过期或有效期无法确认")
            finally:
                await svc.close()
            async with AsyncSessionLocal() as db:
                claim=await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid,CredentialAsset.validation_run_token==owner,
                    CredentialAsset.status=="quarantined").values(validation_error=None))
                if claim.rowcount!=1:
                    raise JsonDeliveryError("核验执行权已变化，结果未覆盖")
                duplicate=await db.scalar(select(CredentialAsset.id).where(CredentialAsset.id!=aid,CredentialAsset.email_normalized==email,
                    CredentialAsset.status.in_(("ready","reserved","delivered"))).limit(1))
                if duplicate:
                    raise JsonDeliveryError("该账号已有可售或已交付资产，不能重复入库出售")
                await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid,CredentialAsset.validation_run_token==owner)
                    .values(status="ready",payload_encrypted=encrypt_payload(clean),payload_fingerprint=_fingerprint(json.dumps(clean,ensure_ascii=False,sort_keys=True,separators=(",",":"))),
                            workspace_account_id=workspace,seat_type=seat,credential_expires_at=expiry,last_validated_at=get_now(),
                            validation_error=None,validation_run_token=None,validation_lease_expires_at=None))
                await db.commit()
            emit("成品核验通过，已进入可售库存")
            summary["success"]+=1
            summary["details"].append({"id":aid,"result":"成品核验通过"})
        except (Exception,asyncio.CancelledError) as exc:
            message=str(exc)[:400] if isinstance(exc,JsonDeliveryError) else "核验未完成，资产保留待处理"
            if acquired:
                async with AsyncSessionLocal() as db:
                    values={"validation_error":message,"validation_run_token":None,"validation_lease_expires_at":None}
                    if clean:
                        values["payload_encrypted"]=encrypt_payload(clean)
                        values["payload_fingerprint"]=_fingerprint(json.dumps(clean,ensure_ascii=False,sort_keys=True,separators=(",",":")))
                    await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid,CredentialAsset.validation_run_token==owner,
                        CredentialAsset.status=="quarantined").values(**values))
                    await db.commit()
            emit(message)
            if isinstance(exc,asyncio.CancelledError):
                raise
            summary["failed"]+=1
            summary["details"].append({"id":aid,"result":message})
    return summary
