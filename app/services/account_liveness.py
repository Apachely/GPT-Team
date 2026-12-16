"""Persist real account observations; expired credentials do not mean a ban.

Every call probes upstream. A short OAuth lease and ciphertext comparisons keep
token rotation from overwriting a concurrent authorization or another observer.
No account transaction remains open across an upstream request.
"""
import asyncio
import base64
import json
import logging
import secrets
from datetime import timedelta

from sqlalchemy import Text, cast, or_, select, update

from app.database import AsyncSessionLocal
from app.register.models import RegisteredAccount
from app.services.chatgpt import ChatGPTService
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)
PROBE_TIMEOUT = 35
CHECK_TIMEOUT = 160
LEASE_SECONDS = 220
AUTH = "https://api.openai.com/auth"
PROFILE = "https://api.openai.com/profile"
TOKEN_FIELDS = ("access_token", "oauth_access_token", "refresh_token", "id_token")
BANNED_CODES = {"account_deactivated", "account_deleted", "account_banned", "account_disabled",
                "user_deactivated", "user_deleted", "user_banned", "user_disabled", "deactivated_user"}
CREDENTIAL_CODES = {"invalid_grant", "token_invalidated", "invalid_token", "token_expired",
                    "expired_token", "invalid_refresh_token", "refresh_token_revoked"}


def _claims(token):
    """Claims only bind identity; a local JWT decode never establishes liveness."""
    try:
        middle = token.split(".")[1]
        decoded = json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)))
        return decoded if isinstance(decoded, dict) else {}
    except (ValueError, TypeError, IndexError, UnicodeError):
        return {}


def _email(claims):
    profile = claims.get(PROFILE)
    profile = profile if isinstance(profile, dict) else {}
    return str(claims.get("email") or profile.get("email") or "").strip().lower()


def _subjects(claims):
    auth = claims.get(AUTH)
    auth = auth if isinstance(auth, dict) else {}
    return {key: str(value) for key, value in {
        "sub": claims.get("sub"), "user": auth.get("chatgpt_user_id") or auth.get("user_id")
    }.items() if value}


def _anchors(snapshot):
    expected = snapshot["email"].strip().lower()
    known = {}
    for key in ("id_token", "oauth_access_token", "access_token"):
        claims = _claims(snapshot[key] or "")
        if _email(claims) == expected:
            for kind, subject in _subjects(claims).items():
                known.setdefault(kind, set()).add(subject)
    return known


def _identity_matches(token, snapshot, *, companions=()):
    expected = snapshot["email"].strip().lower()
    claims = _claims(token or "")
    email = _email(claims)
    known = _anchors(snapshot)
    # A refreshed identity token may anchor an AT that contains only a user ID.
    for companion in companions:
        other = _claims(companion or "")
        other_email = _email(other)
        if other_email and other_email != expected:
            return False
        for kind, subject in _subjects(other).items():
            if kind in known and subject not in known[kind]:
                return False
            if other_email == expected:
                known.setdefault(kind, set()).add(subject)
    if email and email != expected:
        return False
    subjects = _subjects(claims)
    if any(kind in known and subject not in known[kind] for kind, subject in subjects.items()):
        return False
    return bool(email == expected or any(subject in known.get(kind, set()) for kind, subject in subjects.items()))


def _refresh_client(snapshot):
    """Prefer the RT's identity-token client; never guess from a workspace AT."""
    identity = _claims(snapshot["id_token"] or "")
    if snapshot["id_token"] and not _identity_matches(snapshot["id_token"], snapshot):
        return None
    audience = identity.get("aud")
    if isinstance(audience, list):
        clients = [str(item) for item in audience if isinstance(item, str) and "://" not in item]
        audience = clients[0] if len(clients) == 1 else None
    if isinstance(audience, str) and audience and "://" not in audience:
        return audience
    for key in ("id_token", "oauth_access_token"):
        token = snapshot[key]
        if token and _identity_matches(token, snapshot):
            client = _claims(token).get("client_id")
            if isinstance(client, str) and client.strip():
                return client.strip()
    return None


def _classify_failure(result):
    try:
        status = int(result.get("status_code") or 0)
    except (ValueError, TypeError):
        status = 0
    code = str(result.get("error_code") or "").strip().lower()
    # Some endpoints nest their code in error/detail; never store raw responses.
    try:
        data = result.get("error")
        data = json.loads(data) if isinstance(data, str) else data
        if isinstance(data, dict):
            nested = data.get("error") or data.get("detail") or data
            if isinstance(nested, dict):
                code = code or str(nested.get("code") or "").strip().lower()
            elif isinstance(nested, str) and nested in BANNED_CODES | CREDENTIAL_CODES:
                code = code or nested
    except (ValueError, TypeError):
        pass
    if status == 429:
        return "unknown", "上游限流，暂时无法确认账号状态，请稍后重试"
    if status >= 500 or not status:
        return "unknown", "网络、代理或上游服务异常，本次未能确认账号状态"
    if code in BANNED_CODES:
        return "banned", "上游明确返回账号已停用或封禁（" + code + "）"
    if status == 401 or code in CREDENTIAL_CODES:
        return "invalid_credentials", "登录凭据已失效，请重新授权后检测；这不代表账号被封禁"
    return "unknown", "上游未能确认账号状态（HTTP " + str(status) + "），请稍后重试"


def _result(account_id, status, message, *, checked_at=None, persisted=False):
    return {"id": account_id, "status": status, "verdict": status, "message": message,
            "result": message, "checked_at": checked_at.isoformat() if checked_at else None,
            "persisted": persisted}


async def _snapshot(db, account_id):
    account = await db.get(RegisteredAccount, account_id, populate_existing=True)
    if account is None:
        return None
    raw = (await db.execute(select(*(cast(getattr(RegisteredAccount, key), Text) for key in TOKEN_FIELDS))
                           .where(RegisteredAccount.id == account_id))).one()
    return {"id": account.id, "email": account.email, "asset_id": account.asset_id,
            **{key: getattr(account, key) for key in TOKEN_FIELDS}, "raw": dict(zip(TOKEN_FIELDS, raw))}


def _owned(snapshot, owner):
    conditions = [RegisteredAccount.id == snapshot["id"], RegisteredAccount.email == snapshot["email"],
                  RegisteredAccount.join_status != "joining",
                  RegisteredAccount.oauth_run_token == owner, RegisteredAccount.oauth_lease_expires_at > get_now()]
    conditions.append(RegisteredAccount.asset_id.is_(None) if snapshot["asset_id"] is None
                      else RegisteredAccount.asset_id == snapshot["asset_id"])
    # EncryptedText encrypts afresh on SQL binding, so comparisons must use the
    # original ciphertext cast as ordinary TEXT, not plaintext token equality.
    for key, original in snapshot["raw"].items():
        column = cast(getattr(RegisteredAccount, key), Text)
        conditions.append(column.is_(None) if original is None else column == original)
    return conditions


async def _claim(account_id, owner):
    async with AsyncSessionLocal() as db:
        changed = await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == account_id,
            RegisteredAccount.join_status != "joining",
            or_(RegisteredAccount.oauth_run_token.is_(None), RegisteredAccount.oauth_lease_expires_at < get_now()))
            .values(oauth_run_token=owner, oauth_lease_expires_at=get_now() + timedelta(seconds=LEASE_SECONDS)))
        if changed.rowcount != 1:
            exists = await db.scalar(select(RegisteredAccount.id).where(RegisteredAccount.id == account_id))
            await db.rollback()
            return None, "账号正在授权、加队或检测，请等待当前任务完成" if exists else "账号不存在"
        snapshot = await _snapshot(db, account_id)
        await db.commit()
        return snapshot, None


async def _save_rotation(snapshot, owner, refreshed):
    values = {"oauth_access_token": refreshed["access_token"], "oauth_checked_at": get_now()}
    for key in ("refresh_token", "id_token"):
        if isinstance(refreshed.get(key), str) and refreshed[key].strip():
            values[key] = refreshed[key]
    async with AsyncSessionLocal() as db:
        result = await db.execute(update(RegisteredAccount).where(*_owned(snapshot, owner)).values(**values))
        if result.rowcount != 1:
            await db.rollback()
            return None
        new_snapshot = await _snapshot(db, snapshot["id"])
        await db.commit()
        return new_snapshot


async def _persist(snapshot, owner, status, message):
    checked_at = get_now()
    async with AsyncSessionLocal() as db:
        changed = await db.execute(update(RegisteredAccount).where(*_owned(snapshot, owner)).values(
            liveness_status=status, liveness_checked_at=checked_at, liveness_message=message[:512]))
        await db.commit()
    if changed.rowcount != 1:
        return _result(snapshot["id"], "unknown", "账号凭据在检测期间发生变化，请重新检测")
    return _result(snapshot["id"], status, message, checked_at=checked_at, persisted=True)


async def _request(service, identifier, method, *args):
    async with AsyncSessionLocal() as db:
        if isinstance(service, ChatGPTService):
            # Proxy settings are loaded before network I/O, and the pooled HTTP
            # session then needs no live database transaction.
            await service._get_session(db, identifier)
            await db.rollback()
        return await asyncio.wait_for(method(*args, db, identifier=identifier), timeout=PROBE_TIMEOUT)


async def _probe(service, state, owner, emit):
    snapshot = state[0]
    identifier = "liveness-%s-%s" % (snapshot["id"], owner[:10])
    failures = []
    seen = set()
    for key, label in (("access_token", "会话凭据"), ("oauth_access_token", "OAuth 凭据")):
        token = snapshot[key]
        if not token or token in seen:
            continue
        seen.add(token)
        if not _identity_matches(token, snapshot):
            failures.append(("invalid_credentials", "凭据无法对应当前邮箱，请重新授权后检测"))
            continue
        probe = await _request(service, identifier, service.get_account_info, token)
        if probe.get("success"):
            return "alive", "账号存活，" + label + "已通过实时校验"
        failure = _classify_failure(probe)
        if failure[0] in {"banned", "unknown"}:
            return failure
        failures.append(failure)
        emit(label + "未通过，继续核验可用凭据")
    if not snapshot["refresh_token"]:
        return failures[-1] if failures else ("invalid_credentials", "未保存可验证的凭据，请先授权后检测")
    if snapshot["asset_id"]:
        return "unknown", "账号已关联成品，现有凭据无法完成检测；请在成品库存核验或修复，避免轮换交付凭据"
    client_id = _refresh_client(snapshot)
    if not client_id:
        return "unknown", "无法确认当前刷新凭据对应的 OAuth 客户端，请先重新授权"
    emit("现有凭据不可用，使用原 OAuth 客户端刷新后再次验证")
    refreshed = await _request(service, identifier, service.refresh_access_token_with_refresh_token,
                               snapshot["refresh_token"], client_id)
    if not refreshed.get("success") or not refreshed.get("access_token"):
        return _classify_failure(refreshed)
    fresh = refreshed["access_token"]
    fresh_identity = refreshed.get("id_token")
    if (not _identity_matches(fresh, snapshot, companions=(fresh_identity,)) or
            (fresh_identity and not _identity_matches(fresh_identity, snapshot, companions=(fresh,)))):
        return "invalid_credentials", "刷新结果与当前账号归属不一致，凭据未保存，请重新授权"
    # Save verified rotation before a further request: a later timeout must not
    # discard a one-use RT returned successfully by the upstream token endpoint.
    updated = await _save_rotation(snapshot, owner, refreshed)
    if updated is None:
        return "unknown", "账号凭据在检测期间发生变化，请重新检测"
    state[0] = updated
    emit("同账号刷新凭据已安全保存，正在核验账号实际状态")
    probe = await _request(service, identifier, service.get_account_info, fresh)
    if probe.get("success"):
        return "alive", "账号存活，凭据刷新后已通过实时校验"
    return _classify_failure(probe)


async def check_account_liveness(account_id, *, event=None, service=None):
    """Check one account now; event(message) emits only non-sensitive progress."""
    owner = secrets.token_hex(24)
    emit = event or (lambda message: None)
    state = [None]
    owns_service = service is None
    try:
        state[0], unavailable = await _claim(account_id, owner)
        if state[0] is None:
            return _result(account_id, "unknown", unavailable)
        if service is None:
            service = ChatGPTService()
            service.MAX_RETRIES = 1
        emit("开始实时校验账号状态")
        try:
            status, message = await asyncio.wait_for(_probe(service, state, owner, emit), timeout=CHECK_TIMEOUT)
        except asyncio.TimeoutError:
            status, message = "unknown", "探测超时，本次未能确认账号状态，请稍后重试"
        except Exception as exc:
            logger.warning("account liveness failed account=%s type=%s", account_id, type(exc).__name__)
            status, message = "unknown", "探测过程异常，本次未能确认账号状态，请稍后重试"
        result = await _persist(state[0], owner, status, message)
        emit(result["message"])
        return result
    finally:
        # Match owner even after cancellation; never release another worker's lease.
        async with AsyncSessionLocal() as db:
            await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == account_id,
                RegisteredAccount.oauth_run_token == owner).values(oauth_run_token=None, oauth_lease_expires_at=None))
            await db.commit()
        if owns_service and service is not None:
            await service.close()


async def check_liveness(ids, *, event=None):
    """Account-operation worker contract; only explicitly selected IDs are probed."""
    details = []
    for account_id in ids:
        def emit(message, _id=account_id):
            if event:
                event(_id, message)
        details.append(await check_account_liveness(account_id, event=emit))
    alive = sum(item["status"] == "alive" for item in details)
    return {"success": bool(details) and alive == len(details), "alive": alive, "details": details}
