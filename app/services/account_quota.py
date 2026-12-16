"""Read-only upstream quota snapshots, separate from inventory and seat limits."""
import asyncio
import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import CredentialAsset
from app.register.models import AccountQuotaSnapshot, RegisteredAccount
from app.services.chatgpt import ChatGPTService
from app.services.json_delivery import _fingerprint, decrypt_payload, JsonDeliveryError
from app.utils.time_utils import get_now
from app.utils.plan_parser import normalize_plan, plan_from_token

CACHE_SECONDS = 300
RETRY_SECONDS = 30
RUNNING = {}
LIMIT = asyncio.Semaphore(2)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError):
        return None


def normalize_windows(windows, checked_at):
    result = []
    if not isinstance(windows, list):
        return result
    for window in windows[:12]:
        if not isinstance(window, dict):
            continue
        used = _number(window.get("used_percent"))
        remaining = round(100 - used, 1) if used is not None and used <= 100 else None
        if window.get("limit_reached") is True:
            remaining = 0.0
        reset_at = None
        try:
            if window.get("reset_at") is not None:
                raw = window["reset_at"]
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    reset_at = datetime.fromtimestamp(raw, timezone.utc).astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)
                elif isinstance(raw, str):
                    reset_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    if reset_at.tzinfo:
                        reset_at = reset_at.astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)
            elif _number(window.get("reset_after_seconds")) is not None:
                reset_at = checked_at + timedelta(seconds=float(window["reset_after_seconds"]))
        except (ValueError, OverflowError, OSError, TypeError):
            reset_at = None
        label = str(window.get("label") or "额度窗口")[:64]
        result.append({"label": label, "kind": str(window.get("kind") or "unknown")[:64],
            "remaining_percent": remaining, "reset_at": reset_at.isoformat() if reset_at else None})
    return result


def view(snapshot=None):
    if snapshot is None:
        return {"status":"unknown", "windows":[], "checked_at":None, "last_success_at":None,
                "stale":True, "fresh_until":None, "source":"upstream_usage", "message":"尚未查询",
                "plan_type":None,"plan_checked_at":None,"plan_stale":True}
    now = get_now()
    windows = json.loads(snapshot.windows_json or "[]")
    stale = snapshot.status != "ok" or snapshot.last_success_at is None or (now-snapshot.last_success_at).total_seconds() > CACHE_SECONDS
    for window in windows:
        if window.get("reset_at"):
            deadline = datetime.fromisoformat(window["reset_at"])
            if deadline.tzinfo:
                deadline = deadline.astimezone(ZoneInfo(settings.timezone)).replace(tzinfo=None)
            window["reset_at"] = deadline.replace(tzinfo=ZoneInfo(settings.timezone)).isoformat()
            if deadline <= now:
                window["remaining_percent"] = None
                window["reset_pending"] = True
                stale = True
    return {"status":snapshot.status, "windows":windows, "stale":stale,
            "plan_type":snapshot.plan_type,
            "plan_checked_at":snapshot.plan_checked_at.isoformat() if snapshot.plan_checked_at else None,
            "plan_stale":snapshot.status == "error" or snapshot.plan_checked_at is None or (now-snapshot.plan_checked_at).total_seconds() > CACHE_SECONDS,
            "fresh_until":(snapshot.last_success_at+timedelta(seconds=CACHE_SECONDS)).replace(tzinfo=ZoneInfo(settings.timezone)).isoformat() if snapshot.last_success_at else None,
            "checked_at":snapshot.checked_at.isoformat() if snapshot.checked_at else None,
            "last_success_at":snapshot.last_success_at.isoformat() if snapshot.last_success_at else None,
            "source":"upstream_usage", "message":snapshot.error_message or ("上游未提供额度" if not windows else "")}


async def attach(db, subject_type, rows):
    ids = [row["id"] for row in rows]
    snapshots = (await db.scalars(select(AccountQuotaSnapshot).where(
        AccountQuotaSnapshot.subject_type == subject_type, AccountQuotaSnapshot.subject_id.in_(ids)))).all() if ids else []
    found = {row.subject_id:row for row in snapshots}
    model = RegisteredAccount if subject_type == "accounts" else CredentialAsset
    subjects = {row.id:row for row in (await db.scalars(select(model).where(model.id.in_(ids)))).all()} if ids else {}
    for row in rows:
        snapshot = found.get(row["id"])
        if snapshot and row["id"] in subjects:
            try:
                token, workspace_id = _tokens(subject_type, subjects[row["id"]])
                valid = snapshot.credential_fingerprint == _fingerprint("quota:"+token+"|"+workspace_id)
            except JsonDeliveryError:
                valid = False
            if not valid:
                snapshot = None
        row["quota"] = view(snapshot)
        row["account_plan"] = {"type":None,"source":"unknown","checked_at":None,"stale":True}
        subject = subjects.get(row["id"])
        if snapshot and snapshot.plan_type:
            row["account_plan"] = {"type":snapshot.plan_type,"source":"upstream", "checked_at":row["quota"]["plan_checked_at"],"stale":row["quota"]["plan_stale"]}
        elif subject:
            try:
                token, _ = _tokens(subject_type, subject)
                declared = plan_from_token(token)
                if declared:
                    row["account_plan"].update(type=declared,source="token")
                elif subject_type == "assets":
                    declared = normalize_plan(decrypt_payload(subject.payload_encrypted).get("plan_type"))
                    if declared:
                        row["account_plan"].update(type=declared,source="file")
            except JsonDeliveryError:
                row["quota"] = {**view(),"status":"error","message":"账号凭据无法读取"}


def _tokens(subject_type, row):
    if subject_type == "assets":
        if row.status in {"revoked", "quarantined"}:
            return "", ""
        payload = decrypt_payload(row.payload_encrypted)
        nested = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
        token = payload.get("access_token") or nested.get("access_token") or ""
        account_id = row.workspace_account_id or payload.get("chatgpt_account_id") or payload.get("account_id") or nested.get("account_id") or ""
    elif subject_type == "accounts":
        token = row.access_token or ""
        account_id = row.team_account_id or row.chatgpt_account_id or row.account_id or ""
    else:
        raise ValueError("账号类型不正确")
    return str(token), str(account_id)


async def _credentials(db, subject_type, subject_id):
    model = RegisteredAccount if subject_type == "accounts" else CredentialAsset
    row = await db.get(model, subject_id)
    if row is None:
        raise LookupError("账号不存在")
    return _tokens(subject_type, row)


async def _fetch(subject_type, subject_id, force):
    async with LIMIT:
        async with AsyncSessionLocal() as db:
            token, workspace_id = await _credentials(db, subject_type, subject_id)
            fingerprint = _fingerprint("quota:"+token+"|"+workspace_id)
            old = await db.scalar(select(AccountQuotaSnapshot).where(AccountQuotaSnapshot.subject_type == subject_type,
                AccountQuotaSnapshot.subject_id == subject_id))
            minimum_age = RETRY_SECONDS if force or (old and old.status != "ok") else CACHE_SECONDS
            if old and old.credential_fingerprint == fingerprint and old.checked_at and (get_now()-old.checked_at).total_seconds() < minimum_age:
                return view(old)
        checked_at = get_now()
        windows, error, status, plan = [], "", "unknown", None
        if not token:
            error = "没有可查询的 Access Token"
        else:
            service = ChatGPTService()
            try:
                async with AsyncSessionLocal() as db:
                    response = await asyncio.wait_for(service.get_usage_limits(token, workspace_id, db,
                        identifier=f"quota-{subject_type}-{subject_id}"), timeout=12)
                if response.get("success"):
                    plan = normalize_plan(response.get("plan_type"))
                    windows = normalize_windows(response.get("usage_limits"), checked_at)
                    status = "ok" if windows else "unknown"
                    error = "" if windows else "上游未提供额度"
                else:
                    status, error = "error", "额度查询失败，请核对凭据或稍后刷新"
                    detail = str(response.get("error") or "")
                    if "deactivated" in detail.lower() or "payment required" in detail.lower():
                        error = "工作区已停用（Payment Required），账号不可用"
                    elif response.get("status_code") in (401, 403) or "unauthorized" in detail.lower():
                        error = "凭据已失效（401/403），账号不可用"
            except Exception:
                status, error = "error", "额度查询超时或暂不可用"
            finally:
                await service.close()
        async with AsyncSessionLocal() as db:
            current_token, current_workspace = await _credentials(db, subject_type, subject_id)
            if _fingerprint("quota:"+current_token+"|"+current_workspace) != fingerprint:
                return {**view(), "message":"凭据已更新，请重新查询"}
            snapshot = await db.scalar(select(AccountQuotaSnapshot).where(AccountQuotaSnapshot.subject_type == subject_type,
                AccountQuotaSnapshot.subject_id == subject_id))
            if snapshot is None:
                snapshot = AccountQuotaSnapshot(subject_type=subject_type, subject_id=subject_id,
                    credential_fingerprint=fingerprint, windows_json="[]")
                db.add(snapshot)
            if snapshot.credential_fingerprint != fingerprint:
                snapshot.plan_type = None
                snapshot.plan_checked_at = None
            if plan:
                snapshot.plan_type, snapshot.plan_checked_at = plan, checked_at
            if snapshot.credential_fingerprint != fingerprint or status != "error":
                snapshot.windows_json = json.dumps(windows, ensure_ascii=False)
                snapshot.last_success_at = checked_at if status == "ok" else None
            snapshot.credential_fingerprint = fingerprint
            snapshot.checked_at, snapshot.status, snapshot.error_message = checked_at, status, error or None
            # 资产健康联动：配额探测失败（工作区停用/凭据失效）写入资产的
            # validation_error，工作台“账号状态”随即显示异常；恢复后清除。
            if subject_type == "assets":
                from sqlalchemy import update as _asset_update
                from app.models import CredentialAsset as _CA
                if status == "ok":
                    await db.execute(_asset_update(_CA).where(_CA.id == subject_id,
                        _CA.validation_error.in_(("工作区已停用（Payment Required），账号不可用",
                                                  "凭据已失效（401/403），账号不可用"))).values(validation_error=None))
                else:
                    await db.execute(_asset_update(_CA).where(_CA.id == subject_id,
                        _CA.status.in_(("ready", "reserved", "delivered"))).values(
                        validation_error=str(error or "额度查询失败，请核对凭据或稍后刷新")[:400]))
            await db.commit()
            return view(snapshot)


async def refresh(subject_type, subject_id, force=False):
    if subject_type not in {"accounts", "assets"}:
        raise ValueError("账号类型不正确")
    key = (subject_type, subject_id)
    if key not in RUNNING:
        if len(RUNNING) >= 50:
            return {**view(), "message":"查询队列忙，请稍后刷新"}
        task = asyncio.create_task(_fetch(subject_type, subject_id, force))
        RUNNING[key] = task
        def done(completed):
            if RUNNING.get(key) is completed:
                RUNNING.pop(key, None)
            if not completed.cancelled():
                completed.exception()
        task.add_done_callback(done)
    return await asyncio.shield(RUNNING[key])


async def shutdown():
    tasks = list(RUNNING.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    RUNNING.clear()
