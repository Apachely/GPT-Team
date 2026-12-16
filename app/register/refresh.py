"""Proof-authorized credential refresh; fulfillment state remains independent."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
from datetime import timedelta

from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer
from sqlalchemy import select, update, func
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import CredentialAsset, CredentialDeliveryRecord, RedemptionCode
from app.register.models import RefreshJob, RegisteredAccount
from app.register.browser import BrowserEngine, BrowserError
from app.services.runtime_proxy import resolve_proxy
from app.register import fingerprint as fp_lib
from app.register.mail_url import URLMailboxProvider
from app.services.encryption import encryption_service
from app.services.json_delivery import decrypt_payload, encrypt_payload, validate_payload, mask_email, _fingerprint
from app.utils.time_utils import get_now
from app.utils.jwt_parser import JWTParser

logger = logging.getLogger(__name__)
RUNNING_REFRESHES: dict[int, asyncio.Task] = {}
DOWNLOAD_TTL_HOURS = 24
MAX_BATCH = 20
MAX_RUNNING = 2
ACTIVE = ("pending", "running")


class RepairAuthorizationError(ValueError):
    pass

class AccountDeactivatedError(Exception):
    """OpenAI 已删除或停用该账号，修复无法继续，需换号。"""
    code = "ACCOUNT_DEACTIVATED"


def _looks_like_deactivation(text: str) -> bool:
    t = (text or "").lower()
    return any(s in t for s in (
        "deleted or deactivated",
        "has been deleted",
        "account is deactivated",
        "account has been deactivated",
    ))


def _serializer(purpose: str, *, timed: bool = False):
    cls = URLSafeTimedSerializer if timed else URLSafeSerializer
    return cls(settings.effective_session_secret_key, salt="credential-repair:v2:" + purpose)


def _hash(value: str) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


def task_access_token(job: RefreshJob) -> str:
    return _serializer("task").dumps({"job": job.task_uuid, "asset": job.asset_id})


def _download_token(job: RefreshJob) -> str:
    return _serializer("download").dumps({"job": job.task_uuid, "asset": job.asset_id})


def has_current_download_token(job: RefreshJob) -> bool:
    return bool(job.download_token_hash and hmac.compare_digest(
        job.download_token_hash, _hash(_download_token(job))))


async def _public_delivery_allowed(db, asset: CredentialAsset) -> bool:
    if asset.status != "delivered":
        return False
    record = await db.scalar(select(CredentialDeliveryRecord).where(
        CredentialDeliveryRecord.asset_id == asset.id,
        CredentialDeliveryRecord.status == "delivered",
        CredentialDeliveryRecord.delivery_token_consumed_at.is_not(None),
    ).order_by(CredentialDeliveryRecord.id.desc()))
    if record is None:
        return False
    from app.services.card_repair import resolve_delivery
    from fastapi import HTTPException
    try:
        await resolve_delivery(db, record.id, asset_id=asset.id)
    except HTTPException:
        return False
    return True


async def create_refresh_jobs(asset_ids: list[int], ip_hash: str = "", *, authorized: bool = False, public: bool = False) -> list[dict]:
    if not authorized:
        raise RepairAuthorizationError("需要验证账号文件或管理员权限")
    ids = list(dict.fromkeys(int(x) for x in asset_ids))
    if not 1 <= len(ids) <= MAX_BATCH:
        raise ValueError(f"单次最多 {MAX_BATCH} 个修复任务")
    descriptors = []
    for asset_id in ids:
        async with AsyncSessionLocal() as db:
            asset = await db.get(CredentialAsset, asset_id)
            if asset is None or asset.status not in {"ready", "reserved", "delivered"}:
                raise ValueError("账号已撤销、已过期或不可修复")
            if public and not await _public_delivery_allowed(db, asset):
                raise RepairAuthorizationError("当前账号不允许修复")
            job = await db.scalar(select(RefreshJob).where(RefreshJob.asset_id == asset_id, RefreshJob.status.in_(ACTIVE)))
            if job is None:
                job = RefreshJob(task_uuid=secrets.token_hex(16), asset_id=asset_id,
                                 email_masked=mask_email(asset.email_normalized), status="pending", ip_hash=ip_hash[:64])
                db.add(job)
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    job = await db.scalar(select(RefreshJob).where(RefreshJob.asset_id == asset_id, RefreshJob.status.in_(ACTIVE)))
                    if job is None:
                        raise
            descriptors.append({"task_uuid": job.task_uuid, "asset_id": job.asset_id,
                                "access_token": task_access_token(job), "status": job.status})
    return descriptors


async def verify_uploads(payloads: list[dict]) -> list[dict]:
    """Match already delivered JSON proof to an existing repair task.

    This is a narrow compatibility helper for recovery clients. It never
    creates a task, returns the stored JSON, or accepts an email by itself;
    the submitted credential must match the encrypted asset payload and the
    task must still have an active or unconsumed completed result.
    """
    if not isinstance(payloads, list) or len(payloads) > MAX_BATCH:
        raise ValueError(f"单次最多 {MAX_BATCH} 个修复证明")
    result = []
    for submitted in payloads:
        item = dict(submitted) if isinstance(submitted, dict) else {}
        email = str(item.get("email") or "").strip().lower()
        presented = [str(item.get(key) or "") for key in ("access_token", "refresh_token", "id_token", "session_token")]
        match = None
        if email and any(presented):
            async with AsyncSessionLocal() as db:
                assets = (await db.scalars(select(CredentialAsset).where(
                    CredentialAsset.email_normalized == email,
                    CredentialAsset.status.in_(("ready", "reserved", "delivered")),
                ).order_by(CredentialAsset.id.desc()).limit(5))).all()
                for asset in assets:
                    try:
                        stored = decrypt_payload(asset.payload_encrypted)
                    except Exception:
                        continue
                    stored_tokens = [str(stored.get(key) or "") for key in ("access_token", "refresh_token", "id_token", "session_token")]
                    if not any(any(hmac.compare_digest(value, candidate) for value in stored_tokens if value) for candidate in presented if candidate):
                        continue
                    job = await db.scalar(select(RefreshJob).where(
                        RefreshJob.asset_id == asset.id,
                        (
                            RefreshJob.status.in_(ACTIVE)
                            | ((RefreshJob.status == "completed")
                               & RefreshJob.download_token_hash.is_not(None)
                               & RefreshJob.download_token_consumed_at.is_(None)
                               & (RefreshJob.download_token_expires_at > get_now()))
                        ),
                    ).order_by(RefreshJob.id.desc()).limit(1))
                    if job:
                        match = {"task_uuid": job.task_uuid, "asset_id": job.asset_id,
                                 "access_token": task_access_token(job), "status": job.status}
                        break
        result.append({"email": email, "task": match} if match else {"email": email})
    return result


async def _fail_job(job_id: int, run_token: str, code: str, message: str):
    async with AsyncSessionLocal() as db:
        result=await db.execute(update(RefreshJob).where(RefreshJob.id == job_id, RefreshJob.run_token == run_token,
            RefreshJob.status == "running").values(status="failed", error_code=code, error_message=message[:400],
            run_token=None, lease_expires_at=None))
        if result.rowcount:
            from app.services.card_repair import finish_receipts
            await finish_receipts(db,job_id,False,message)
        await db.commit()


async def _refresh_payload(asset_id: int, payload: dict, email: str, workspace_id: str | None, event=None) -> dict:
    emit = event or (lambda message: None)
    from app.services.chatgpt import ChatGPTService
    from app.services.production_config import load_config

    async with AsyncSessionLocal() as db:
        cfg, _ = await load_config(db)
        account = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.asset_id == asset_id))
        mailbox_url = encryption_service.decrypt_token(account.verification_url_encrypted) if account and account.verification_url_encrypted else ""
        password = ((account.chatgpt_password or "") if account.password_set == "1" else "") if account else payload.get("chatgpt_password") or ""
    provider = URLMailboxProvider(email, mailbox_url) if mailbox_url else None

    def sync_token_identity(token: str):
        claims = JWTParser().decode_token(token) or {}
        auth = claims.get("https://api.openai.com/auth") or {}
        organization_id = auth.get("poid") or auth.get("organization_id") or auth.get("org_id")
        if not organization_id:
            for item in (auth.get("organizations") or claims.get("organizations") or []):
                if isinstance(item, dict) and (item.get("id") or item.get("organization_id")):
                    organization_id = item.get("id") or item.get("organization_id")
                    break
        if organization_id:
            payload["organization_id"] = str(organization_id)
            oauth = payload.get("oauth")
            if not isinstance(oauth, dict):
                oauth = {}
                payload["oauth"] = oauth
            oauth["organization_id"] = str(organization_id)

    # 修复必须重新登录：会话快速刷新不产生新 RT，旧 RT 一旦被消费
    # （refresh_token_reused），客户拿到修复 JSON 用 RT 换 AT 依然 401。
    # 先执行完整协议 OAuth 重新授权换取全新 RT + AT。
    proxy = await resolve_proxy(cfg, email, event=emit)
    emit("执行完整重新登录（协议 OAuth 重新授权，换取全新 RT）")
    from app.register.protocol_oauth import run_protocol_oauth
    oauth_result = await asyncio.wait_for(run_protocol_oauth(
        email=email, password=password, verification_url=mailbox_url or "",
        cfg=cfg, proxy=proxy, event=emit, prefer_email_otp=not bool(password)), timeout=480)
    if oauth_result.get("refresh_token") and oauth_result.get("oauth_access_token"):
        emit("完整重新授权取得新 RT，恢复工作区会话凭据")
        svc = ChatGPTService()
        try:
            ws_at = ""
            session_token = payload.get("session_token") or ""
            if session_token:
                async with AsyncSessionLocal() as db:
                    exchange = await svc.refresh_access_token_with_session_token(
                        session_token, db, account_id=workspace_id, identifier=f"repair-ws-{asset_id}")
                if exchange.get("success") and exchange.get("access_token"):
                    ws_at = exchange["access_token"]
                    if exchange.get("session_token"):
                        payload["session_token"] = exchange["session_token"]
            if not ws_at:
                emit("旧会话凭据已失效，浏览器重新登录补充会话")
                engine = BrowserEngine(proxy=proxy, fingerprint=fp_lib.generate_fingerprint(),
                                       debug_dir="/app/data/register_debug", event=emit, email_timeout=cfg.email_timeout)
                tokens = await engine.login(email, password, mail_provider=provider, timeout=420)
                if tokens.get("session_token"):
                    session_token = tokens["session_token"]
                    async with AsyncSessionLocal() as db:
                        exchange = await svc.refresh_access_token_with_session_token(
                            session_token, db, account_id=workspace_id, identifier=f"repair-ws2-{asset_id}")
                    if exchange.get("success") and exchange.get("access_token"):
                        ws_at = exchange["access_token"]
                        payload["session_token"] = tokens["session_token"]
            if not ws_at:
                ws_at = oauth_result["oauth_access_token"]
            async with AsyncSessionLocal() as db:
                info = await svc.get_account_info(oauth_result["oauth_access_token"], db, identifier=f"repair-full-{asset_id}")
                if info.get("success"):
                    for _a in info.get("accounts", []):
                        if _a.get("account_id") == workspace_id and _a.get("is_deactivated"):
                            raise AccountDeactivatedError(
                                "目标工作区账号已被 OpenAI 停用，无法修复，请更换账号后重新交付")
                if not info.get("success") or not any(a.get("account_id") == workspace_id and not a.get("is_deactivated")
                                                 for a in info.get("accounts", [])):
                    raise ValueError("完整重新授权后未确认目标工作区（工作区可能已停用），原凭据未覆盖")
        finally:
            await svc.close()
        # 顶层 access_token 必须是 codex OAuth 的 AT：codex 端点只认
        # codex client（app_EMoam...）签发的 AT，chatweb 会话 AT 会 401。
        # 会话凭据保留在 session_token；oauth 子对象保存 codex RT/AT。
        payload["access_token"] = oauth_result["oauth_access_token"]
        payload["refresh_token"] = oauth_result["refresh_token"]
        payload["id_token"] = oauth_result.get("id_token") or payload.get("id_token")
        sync_token_identity(payload["access_token"])
        sync_token_identity(payload["id_token"])
        oauth = payload.setdefault("oauth", {})
        oauth["access_token"] = oauth_result["oauth_access_token"]
        oauth["refresh_token"] = payload["refresh_token"]
        oauth["id_token"] = payload["id_token"]
        oauth["account_id"] = oauth_result.get("oauth_account_id") or oauth.get("account_id") or payload.get("account_id")
        payload["last_refresh"] = get_now().isoformat(timespec="seconds")
        emit("重新登录完成，已取得新 RT 与工作区凭据")
        return validate_payload(payload)
    _oauth_error = str(oauth_result.get("oauth_error") or "")
    if _looks_like_deactivation(_oauth_error):
        raise AccountDeactivatedError(
            "账号已被 OpenAI 停用或删除，无法修复，请更换账号后重新交付")
    emit(f"完整重新授权未取得新凭据（{oauth_result.get('oauth_error') or '未知'}），回退浏览器登录")
    engine = BrowserEngine(proxy=proxy, fingerprint=fp_lib.generate_fingerprint(), debug_dir="/app/data/register_debug", event=emit,email_timeout=cfg.email_timeout)
    tokens = await engine.login(email, password, mail_provider=provider, timeout=420)
    if workspace_id:
        svc = ChatGPTService()
        try:
            async with AsyncSessionLocal() as db:
                info = await svc.get_account_info(tokens.get("access_token") or "", db, identifier=f"repair-check-{asset_id}")
                if not info.get("success") or not any(a.get("account_id") == workspace_id and not a.get("is_deactivated") for a in info.get("accounts", [])):
                    raise ValueError("未确认目标工作区，原凭据未覆盖")
                exchange = await svc.refresh_access_token_with_session_token(tokens.get("session_token") or "", db,
                    account_id=workspace_id, identifier=f"repair-workspace-{asset_id}")
                if not exchange.get("success") or not exchange.get("access_token"):
                    raise ValueError("目标工作区授权未完成，原凭据未覆盖")
                workspace_info = await svc.get_account_info(exchange["access_token"], db, identifier=f"repair-workspace-check-{asset_id}")
                if not workspace_info.get("success") or not any(
                    a.get("account_id") == workspace_id and not a.get("is_deactivated")
                    for a in workspace_info.get("accounts", [])
                ):
                    raise ValueError("工作区凭据核验失败（访问令牌不可用或工作区已停用），原凭据未覆盖")
                tokens["access_token"] = exchange["access_token"]
        finally:
            await svc.close()
    for key in ("access_token", "session_token", "refresh_token", "id_token"):
        if tokens.get(key):
            payload[key] = tokens[key]
    sync_token_identity(payload.get("access_token") or "")
    sync_token_identity(payload.get("id_token") or "")
    payload["last_refresh"] = get_now().isoformat(timespec="seconds")
    return validate_payload(payload)


async def _refresh_one(job_id: int) -> None:
    run_token = secrets.token_hex(16)
    pending_event = None
    def emit(message):
        nonlocal pending_event
        if str(message).startswith(("指纹:", "调试截图:", "页面快照:")):
            return
        previous = pending_event
        async def write():
            from app.utils.redaction import redact
            from app.register.service import _clean_message
            if previous:
                await previous
            async with AsyncSessionLocal() as db:
                job = await db.scalar(select(RefreshJob).where(RefreshJob.id == job_id, RefreshJob.run_token == run_token))
                if job:
                    rows = json.loads(job.events_json or "[]")
                    rows.append({"id":(rows[-1]["id"] if rows else 0)+1,"time":get_now().isoformat(timespec="seconds"),
                                 "message":redact(_clean_message(message))})
                    job.events_json = json.dumps(rows,ensure_ascii=False)
                    await db.commit()
        pending_event = asyncio.create_task(write())
    try:
        async with AsyncSessionLocal() as db:
            claimed = await db.execute(update(RefreshJob).where(RefreshJob.id == job_id, RefreshJob.status == "pending")
                .values(status="running", run_token=run_token, lease_expires_at=get_now() + timedelta(minutes=12)))
            await db.commit()
            if claimed.rowcount != 1:
                return
            job = await db.get(RefreshJob, job_id)
            asset = await db.get(CredentialAsset, job.asset_id)
            if asset is None or asset.status not in {"ready", "reserved", "delivered"}:
                raise ValueError("账号不可修复")
            if job.delivery_id:
                from app.services.card_repair import resolve_delivery
                await resolve_delivery(db,job.delivery_id,asset_id=asset.id)
            elif job.ip_hash != "admin" and not await _public_delivery_allowed(db, asset):
                raise RepairAuthorizationError("交付权限已失效")
            previous_cipher = asset.payload_encrypted
            payload = decrypt_payload(previous_cipher)
            asset_id, email, workspace_id = asset.id, asset.email_normalized, asset.workspace_account_id
        emit("任务开始，已核对文件归属、交付权限及账号状态")
        clean = await asyncio.wait_for(_refresh_payload(asset_id, payload, email, workspace_id, event=emit), timeout=600)
        new_expiry = JWTParser().get_expiration_time(clean.get("access_token") or "")
        if new_expiry is not None and new_expiry <= get_now():
            raise ValueError("修复服务返回的凭据已过期")
        emit("凭据有效期检查通过，保存更新后的文件")
        if pending_event:
            await pending_event
        async with AsyncSessionLocal() as db:
            job = await db.get(RefreshJob, job_id)
            if job is None or job.status != "running" or job.run_token != run_token:
                return
            if job.delivery_id:
                from app.services.card_repair import resolve_delivery
                await resolve_delivery(db,job.delivery_id,asset_id=asset_id)
            values = {"payload_encrypted": encrypt_payload(clean), "last_validated_at": get_now()}
            if new_expiry is not None:
                values["credential_expires_at"] = new_expiry
            updated = await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset_id,
                CredentialAsset.payload_encrypted == previous_cipher,
                CredentialAsset.status.in_(("ready", "reserved", "delivered")))
                .values(**values))
            if updated.rowcount != 1:
                raise ValueError("账号状态已变化，修复结果未覆盖当前库存")
            job.status = "completed"
            job.result_json = json.dumps({"asset_id": asset_id, "email": mask_email(email), "status": "completed"})
            job.download_token_hash = _hash(_download_token(job))
            job.download_token_expires_at = get_now() + timedelta(hours=DOWNLOAD_TTL_HOURS)
            job.download_token_consumed_at = None
            job.run_token = None
            job.lease_expires_at = None
            from app.services.card_repair import finish_receipts
            await finish_receipts(db,job_id,True,"订单账号 JSON 已刷新，可提取更新结果")
            await db.commit()
    except asyncio.CancelledError:
        await _fail_job(job_id, run_token, "INTERRUPTED", "服务退出，任务已中止，请核对后重新提交")
        raise
    except Exception as exc:
        if isinstance(exc, AccountDeactivatedError):
            code = exc.code
            message = str(exc)
            emit(message)
        else:
            code = exc.code if isinstance(exc, BrowserError) else "REFRESH_FAILED"
            message = "修复未完成，原订单和库存绑定保持不变，请查看管理员日志"
            emit("修复未完成，原订单和库存绑定保留")
        if pending_event:
            await pending_event
        await _fail_job(job_id, run_token, code, message)
        logger.warning("credential refresh failed job=%s type=%s code=%s", job_id, type(exc).__name__, code)
    finally:
        if pending_event:
            await asyncio.shield(pending_event)
        if RUNNING_REFRESHES.get(job_id) is asyncio.current_task():
            RUNNING_REFRESHES.pop(job_id, None)


async def customer_cancel_job(task_uuid: str, access_token: str) -> dict:
    """客户在前台手动停止自己的修复任务。"""
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(RefreshJob).where(RefreshJob.task_uuid == task_uuid))
        if job is None or not hmac.compare_digest(str(access_token), task_access_token(job)):
            raise ValueError("任务不存在")
        if job.status not in ACTIVE:
            raise ValueError("任务已结束，无需停止")
    return await admin_cancel_job(task_uuid, error_code="CANCELLED_BY_CUSTOMER",
                                  error_message="客户手动停止了本次修复")


async def admin_cancel_job(task_uuid: str, *, error_code: str = "CANCELLED_BY_ADMIN",
                           error_message: str = "管理员手动结束任务") -> dict:
    """管理员强制结束卡住的修复任务：取消进行中的协程并将任务置为失败。"""
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(RefreshJob).where(RefreshJob.task_uuid == task_uuid))
        if job is None:
            raise ValueError("任务不存在")
        if job.status not in ACTIVE:
            raise ValueError("任务已结束，无需操作")
        job_id = job.id
        # 取消运行中的协程（_refresh_one 的 CancelledError 分支会把任务置 failed）
        task = RUNNING_REFRESHES.pop(job_id, None)
        cancelled = False
        if task is not None and not task.done():
            task.cancel()
            cancelled = True
        if not cancelled:
            # 没有活跃协程（如服务重启后的残留 running）：直接置失败
            await db.execute(update(RefreshJob).where(RefreshJob.id == job_id,
                RefreshJob.status.in_(ACTIVE)).values(
                    status="failed", error_code=error_code,
                    error_message=error_message, run_token=None, lease_expires_at=None))
            from app.services.card_repair import finish_receipts
            await finish_receipts(db, job_id, False, error_message)
        await db.commit()
    return {"task_uuid": task_uuid, "cancelled_running": cancelled,
            "message": "已发送结束指令" if cancelled else "任务已结束"}


async def start_refresh_jobs(asset_ids: list[int] | None = None) -> int:
    free = max(0, MAX_RUNNING - len(RUNNING_REFRESHES))
    if not free:
        return 0
    async with AsyncSessionLocal() as db:
        await db.execute(update(RefreshJob).where(RefreshJob.status == "running",
            (RefreshJob.lease_expires_at.is_(None)) | (RefreshJob.lease_expires_at < get_now()))
            .values(status="failed", error_code="INTERRUPTED", error_message="任务中断，请重新核对后提交", run_token=None, lease_expires_at=None))
        from app.models import CustomerActionReceipt
        await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.action=="repair_json",CustomerActionReceipt.outcome=="accepted",
            CustomerActionReceipt.repair_job_id.in_(select(RefreshJob.id).where(RefreshJob.status=="failed"))).values(
                outcome="failed",message="刷新任务中断或未完成，请重新核对订单",completed_at=get_now()))
        await db.commit()
        query = select(RefreshJob.id).where(RefreshJob.status == "pending")
        if asset_ids:
            query = query.where(RefreshJob.asset_id.in_(asset_ids))
        ids = list((await db.scalars(query.order_by(RefreshJob.id).limit(free))).all())
    started = 0
    for job_id in ids:
        if job_id not in RUNNING_REFRESHES:
            RUNNING_REFRESHES[job_id] = asyncio.create_task(_refresh_one(job_id), name=f"refresh-{job_id}")
            started += 1
    return started


async def get_job_status(task_uuid: str, access_token: str = "", *, admin: bool = False) -> dict | None:
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(RefreshJob).where(RefreshJob.task_uuid == task_uuid))
        if job is None or (not admin and not hmac.compare_digest(str(access_token), task_access_token(job))):
            return None
        if job.delivery_id:
            from app.services.card_repair import resolve_delivery
            from fastapi import HTTPException
            try:
                await resolve_delivery(db,job.delivery_id,asset_id=job.asset_id)
            except HTTPException:
                return None
        downloadable = (job.status == "completed" and has_current_download_token(job) and job.download_token_expires_at
                        and job.download_token_expires_at > get_now() and job.download_token_consumed_at is None)
        # 排队信息：pending 任务前方还有几个任务在等执行位（执行位共 MAX_RUNNING 个）
        queue_ahead = 0
        if job.status == "pending":
            older_pending = int((await db.execute(
                select(func.count(RefreshJob.id)).where(
                    RefreshJob.status == "pending", RefreshJob.id < job.id))).scalar_one() or 0)
            queue_ahead = older_pending + max(0, len(RUNNING_REFRESHES))
        return {"task_uuid": job.task_uuid, "email": job.email_masked, "status": job.status,
                "events":json.loads(job.events_json or "[]"),
                "error_code": job.error_code, "error_message": job.error_message,
                "queue_ahead": queue_ahead,
                "result": json.loads(job.result_json) if job.result_json else None,
                "download_token": _download_token(job) if downloadable else None,
                "created_at": job.created_at.isoformat() if job.created_at else ""}


async def consume_download(token: str, *, download_event=None,expected_revision=None) -> tuple[str, str] | None:
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(RefreshJob).where(RefreshJob.download_token_hash == _hash(token)))
        if job is None or job.status != "completed" or not has_current_download_token(job):
            return None
        asset = await db.get(CredentialAsset, job.asset_id)
        if asset is None or asset.status not in {"ready", "reserved", "delivered"}:
            return None
        if expected_revision and hashlib.sha256(asset.payload_encrypted.encode()).hexdigest()!=expected_revision:
            return None
        # Claim before authority checks. On SQLite this obtains the shared
        # database write lock, so a concurrent destroy/refund cannot commit
        # between the final checks and recording this download. Failure rolls
        # the claim back and returns no credentials.
        claimed = await db.execute(update(RefreshJob).where(
            RefreshJob.id == job.id, RefreshJob.status == "completed",
            RefreshJob.download_token_hash == _hash(token),
            RefreshJob.download_token_consumed_at.is_(None),
            RefreshJob.download_token_expires_at > get_now(),
            select(CredentialAsset.id).where(
                CredentialAsset.id == asset.id,
                CredentialAsset.status.in_(("ready", "reserved", "delivered")),
                CredentialAsset.payload_encrypted == asset.payload_encrypted,
            ).exists(),
        ).values(download_token_consumed_at=get_now()))
        if claimed.rowcount != 1:
            await db.rollback()
            return None
        await db.refresh(asset)
        if job.delivery_id:
            from app.services.card_repair import resolve_delivery
            from fastapi import HTTPException
            try:
                await resolve_delivery(db,job.delivery_id,asset_id=job.asset_id)
            except HTTPException:
                await db.rollback()
                return None
        elif job.ip_hash != "admin" and not await _public_delivery_allowed(db, asset):
            await db.rollback()
            return None
        payload = decrypt_payload(asset.payload_encrypted)
        if download_event is not None:
            db.add(download_event)
        await db.commit()
        return mask_email(asset.email_normalized), json.dumps(payload, ensure_ascii=False, indent=2)


async def shutdown():
    tasks = list(RUNNING_REFRESHES.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    RUNNING_REFRESHES.clear()
