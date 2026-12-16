"""M3：加入工作区独立功能（不在注册链路内）。

流程：账号库批量勾选 → 选标准/高级 → 按官方实时空位自动分配工作区
→ 浏览器登录账号 → 团队 send_invite（平台已有 ChatGPTService）→ 账号接受邀请
→ 切换工作区 → 生成 Team JSON → 加密入 credential_assets(ready) → 待出售
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
from datetime import datetime, timedelta

from sqlalchemy import select, update, func

from app.database import AsyncSessionLocal
from app.models import ProvisioningMailbox, Team
from app.register.models import RegisteredAccount, WorkspacePool
from app.register.browser import BrowserEngine, BrowserError
from app.register.credentials import apply_credentials, oauth_complete
from app.services.runtime_proxy import resolve_proxy
from app.register import fingerprint as fp_lib
from app.register.mail_url import URLMailboxProvider
from app.services.encryption import encryption_service
from app.services.json_delivery import encrypt_payload, JsonDeliveryService
from app.register.workspace_allocation import SeatUnavailable

logger = logging.getLogger(__name__)

# OpenAI 对邀请接口有并发限制：同一时刻只允许一个 send_invite 请求在途，
# 否则上游会限流/拒绝，导致成员名单迟迟无法确认。所有加入任务共享这把锁。
_INVITE_LOCK = asyncio.Lock()
_INVITE_ATTEMPTS = 3
_INVITE_BACKOFF = (2.0, 5.0, 10.0)

RUNNING_JOINS: dict[int, asyncio.Task] = {}


def accounts_query(*, join_status="", workspace_type="", sell_status="", q=""):
    stmt = select(RegisteredAccount).where(RegisteredAccount.archived_at.is_(None))
    if join_status:
        stmt = stmt.where(RegisteredAccount.join_status == join_status)
    if workspace_type:
        stmt = stmt.where(RegisteredAccount.workspace_type == workspace_type)
    if sell_status:
        stmt = stmt.where(RegisteredAccount.sell_status == sell_status)
    if q:
        stmt = stmt.where(RegisteredAccount.email.contains(q, autoescape=True))
    return stmt


async def count_accounts(db, **filters) -> int:
    return int(await db.scalar(select(func.count()).select_from(accounts_query(**filters).subquery())) or 0)


async def list_accounts(db, *, join_status: str = "", workspace_type: str = "",
                        sell_status: str = "", q: str = "", limit: int = 200, offset: int = 0, account_ids=None) -> list[dict]:
    from app.utils.time_utils import to_app_timezone_iso
    stmt = accounts_query(join_status=join_status, workspace_type=workspace_type, sell_status=sell_status, q=q)
    if account_ids is not None:
        stmt=stmt.where(RegisteredAccount.id.in_(account_ids))
    stmt = stmt.order_by(RegisteredAccount.id.desc()).offset(max(0, offset)).limit(max(1, min(200, limit)))
    rows = (await db.execute(stmt)).scalars().all()
    _sms_label = {"done": "已验证", "pending": "待验证", "submitted": "已提交待确认", "none": "尚未确认", "not_required": "本次无需", "failed": "未通过"}
    _oauth_label = {"pending": "待授权", "running": "授权中", "completed": "RT 已保存", "unverified": "待核对"}
    _join_label = {"none": "未加入", "joining": "加入中", "joined": "已加入", "switched": "已切换", "failed": "加入失败", "pending_confirmation": "加入失败 · 待核对", "waiting_seat": "等待席位"}
    _type_label = {"standard": "标准", "premium": "高级"}
    _sell_label = {"pending": "待出售", "sold": "已出售"}
    return [{
        "id": r.id, "email": r.email,
        "password_configured": bool(r.chatgpt_password and r.password_set == "1"),
        "login_method_label": "密码登录" if r.password_set == "1" and r.chatgpt_password else "邮箱验证码",
        "source_job_id": r.source_job_id,
        "credentials_present": {key:bool(getattr(r,key)) for key in ("access_token","session_token","refresh_token","id_token")},
        "oauth_status": r.oauth_status, "oauth_status_label": _oauth_label.get(r.oauth_status, "待授权"),
        "oauth_error": r.oauth_error, "oauth_checked_at": r.oauth_checked_at.isoformat() if r.oauth_checked_at else None,
        "liveness_status": r.liveness_status or "unchecked",
        "liveness_checked_at": to_app_timezone_iso(r.liveness_checked_at),
        "liveness_message": r.liveness_message or "",
        "join_error": r.join_error or "",
        "password_set": r.password_set or "1",
        "join_status": r.join_status,
        "join_status_label": ("等待高级席位" if r.workspace_type == "premium" else "等待标准席位")
            if r.join_status == "waiting_seat" else _join_label.get(r.join_status, r.join_status),
        "workspace_type": r.workspace_type,
        "workspace_type_label": _type_label.get(r.workspace_type, "—"),
        "team_name": r.team_name,
        "sell_status": r.sell_status,
        "sell_status_label": "未形成交付资产" if not r.asset_id else _sell_label.get(r.sell_status, r.sell_status),
        "asset_id": r.asset_id,
        "sms_verified": r.sms_verified,
        "sms_verified_label": _sms_label.get(r.sms_verified or "none", r.sms_verified or "none"),
        "phone_number": r.phone_number or "",
        "created_at": r.created_at.isoformat() if r.created_at else "",
        "updated_at": r.updated_at.isoformat() if r.updated_at else "",
    } for r in rows]


async def list_pools(db) -> list[dict]:
    rows = (await db.execute(select(WorkspacePool).order_by(WorkspacePool.seat_type, WorkspacePool.id))).scalars().all()
    return [{
        "id": r.id, "seat_type": r.seat_type, "team_name": r.team_name,
        "team_account_id": r.team_account_id, "team_id": r.team_id,
        "total_seats": r.total_seats, "used_seats": r.used_seats, "reserved_seats": r.reserved_seats,
        "status": r.status, "note": r.note,
    } for r in rows]


async def add_pool(db, *, seat_type: str, team_name: str, team_account_id: str = "",
                   team_id: int | None = None, total_seats: int = 0, note: str = "") -> int:
    if seat_type not in {"standard", "premium"} or not 1 <= int(total_seats) <= 10000:
        raise ValueError("席位类型或数量不正确")
    team = await db.get(Team, team_id) if team_id else await db.scalar(select(Team).where(Team.account_id == team_account_id))
    if team is None or team.status not in {"active", "full"}:
        raise ValueError("请关联已经导入且有效的 Team")
    if team_account_id and team.account_id != team_account_id:
        raise ValueError("团队标识与所选 Team 不一致")
    team_id, team_account_id = team.id, team.account_id
    pool = WorkspacePool(seat_type=seat_type, team_name=team_name,
                         team_account_id=team_account_id, team_id=team_id,
                         total_seats=total_seats, used_seats=0, status="active", note=note)
    db.add(pool)
    await db.flush()
    await db.commit()
    return pool.id


async def update_pool(db, pool_id: int, **fields) -> None:
    pool = await db.get(WorkspacePool, pool_id)
    if pool is None:
        raise ValueError("工作区池不存在")
    if "status" in fields and fields["status"] not in {"active", "paused"}:
        raise ValueError("工作区池状态不正确")
    if "team_account_id" in fields and fields["team_account_id"] != pool.team_account_id:
        if pool.used_seats or pool.reserved_seats:
            raise ValueError("已有占用的工作区池不能更换团队")
        team = await db.scalar(select(Team).where(Team.account_id == fields["team_account_id"]))
        if team is None:
            raise ValueError("团队未导入")
        fields["team_id"] = team.id
    if "total_seats" in fields:
        total = int(fields["total_seats"])
        if total < pool.used_seats + pool.reserved_seats or not 1 <= total <= 10000:
            raise ValueError("总名额不能小于已有占用与预留")
        fields["total_seats"] = total
    await db.execute(update(WorkspacePool).where(WorkspacePool.id == pool_id).values(**fields))
    await db.commit()


async def delete_pool(db, pool_id: int) -> None:
    pool = (await db.execute(select(WorkspacePool).where(WorkspacePool.id == pool_id))).scalar_one_or_none()
    if pool and (pool.used_seats > 0 or pool.reserved_seats > 0):
        raise ValueError("该工作区池已有占用，不可删除（可停用）")
    if pool:
        await db.delete(pool)
        await db.commit()


async def _pick_pool(db, seat_type: str, event=None, pool_ids=None, team_ids=None) -> WorkspacePool | None:
    from app.register.workspace_allocation import pick_pool
    emit = event or (lambda message: None)
    if team_ids:
        pool = await pick_pool_from_team_ids(db, seat_type, team_ids, event=event)
        if pool is not None:
            return pool
        emit("指定的目标工作区当前都没有实时空位，任务不会改用其他工作区")
        return None
    if pool_ids:
        pool = await pick_pool_from_ids(db, seat_type, pool_ids, event=event)
        if pool is not None:
            return pool
        emit("指定的目标工作区当前都不可分配，任务不会改用其他工作区")
        return None
    return await pick_pool(db, seat_type, event=event)


def _pool_team(pool: WorkspacePool, seat_type: str) -> bool:
    return bool(pool and pool.seat_type == seat_type and pool.status == "active")


async def _pool_team_eligible(db, pool, seat_type: str, *, allow_redemption_disabled=False) -> bool:
    """账号上次的 assigned_pool 是否仍指向一个可分配的工作区。"""
    # Historical pool switches must not strand an existing upstream invitation.
    # The team and live roster are still verified before resuming.
    if pool is None or pool.seat_type != seat_type:
        return False
    from app.models import Team as _Team
    from app.register.workspace_allocation import eligible
    team = await db.get(_Team, pool.team_id) if pool.team_id else await db.scalar(
        select(_Team).where(_Team.account_id == pool.team_account_id))
    return bool(team is not None and eligible(team, allow_redemption_disabled=allow_redemption_disabled))


async def pick_pool_from_team_ids(db, seat_type: str, team_ids, event=None):
    """只在运营多选的 Team 里挑选；逐个核验实时席位，全部无空位时返回 None。"""
    import asyncio as _asyncio
    from app.register.workspace_allocation import (
        SeatUnavailable, SnapshotError, compatibility_pool, eligible, free_seats, live_snapshot,
    )
    from app.models import Team as _Team
    from app.services.redeem_flow import _team_lock_manager
    emit = event or (lambda message: None)
    for team_id in [int(value) for value in team_ids]:
        team = await db.get(_Team, team_id)
        if team is None or not eligible(team, allow_redemption_disabled=True):
            emit(f"指定工作区 #{team_id} 当前不可分配，跳过")
            continue
        try:
            async with _team_lock_manager.acquire(team.id):
                await db.refresh(team)
                snapshot = await _asyncio.wait_for(
                    live_snapshot(db, team, allow_redemption_disabled=True), timeout=35)
                if free_seats(snapshot, seat_type) > 0:
                    pool = await compatibility_pool(db, team, seat_type, snapshot)
                    await db.commit()
                    return pool
                emit(f"指定工作区 #{team_id} 实时余量为 0，尝试下一个")
        except (SnapshotError, SeatUnavailable, _asyncio.TimeoutError) as exc:
            emit(f"指定工作区 #{team_id} 暂不可分配：{type(exc).__name__}: {exc}")
            await db.rollback()
    return None


async def pick_pool_from_ids(db, seat_type: str, pool_ids, event=None):
    """兼容旧接口：按工作区池 ID 挑选，内部转换为对应 Team。"""
    emit = event or (lambda message: None)
    team_ids = []
    for pool_id in [int(value) for value in pool_ids]:
        pool = await db.get(WorkspacePool, pool_id)
        if not _pool_team(pool, seat_type):
            continue
        team_ids.append(pool.team_id or 0)
    return await pick_pool_from_team_ids(db, seat_type, [t for t in team_ids if t], event=event) if team_ids else None


async def _login_account(db, account: RegisteredAccount, cfg, event=None) -> dict:
    """浏览器登录账号（免密账号走邮箱 OTP），返回 tokens。"""
    proxy = await resolve_proxy(cfg, account.email, event=event)
    fp = fp_lib.generate_fingerprint()
    engine = BrowserEngine(proxy=proxy, fingerprint=fp, debug_dir="/app/data/register_debug", event=event,email_timeout=cfg.email_timeout)
    mail_provider = None
    if account.verification_url_encrypted:
        url = encryption_service.decrypt_token(account.verification_url_encrypted)
        mail_provider = URLMailboxProvider(account.email, url)
    tokens = await engine.login(
        account.email, (account.chatgpt_password or "") if account.password_set == "1" else "",
        mail_provider=mail_provider, timeout=420,
    )
    return tokens


async def _accept_invite(account: RegisteredAccount, cfg, invite_url: str) -> dict:
    proxy = await resolve_proxy(cfg, account.email)
    fp = fp_lib.generate_fingerprint()
    engine = BrowserEngine(proxy=proxy, fingerprint=fp, debug_dir="/app/data/register_debug")
    return await engine.accept_team_invite(invite_url)


async def join_one(db, account: RegisteredAccount, pool: WorkspacePool, cfg, event=None,
                   *, allow_redemption_disabled=False) -> dict:
    # Share the redemption lock. No persisted local seat hold is created.
    from app.services.redeem_flow import _team_lock_manager
    # The account probe may wait on a network timeout; do it before taking the
    # team's public redemption lock so other customers can use that workspace.
    await _require_live_account(db, account, event=event)
    team = await db.get(Team, pool.team_id) if pool.team_id else await db.scalar(
        select(Team).where(Team.account_id == pool.team_account_id))
    if team is None:
        raise SeatUnavailable("工作区已不可用，等待重新分配")
    async with _team_lock_manager.acquire(team.id):
        await db.refresh(account)
        await db.refresh(team)
        return await _join_one_locked(db, account, pool, team, cfg, event=event,
                                      allow_redemption_disabled=allow_redemption_disabled)


async def _require_live_account(db, account, event=None):
    emit = event or (lambda message: None)
    if account.asset_id or account.join_status in {"joining", "switched"}:
        raise ValueError("该账号正在处理或已加入工作区")
    if not oauth_complete({key:getattr(account,key) for key in ("oauth_status","refresh_token","oauth_access_token","id_token")}):
        raise ValueError("账号尚未完成 OAuth，请先补授权并保存 RT，再加入交付流程")
    # Probe before claiming a join or issuing any invitation. The liveness
    # service saves its result and rotated credentials in a short transaction.
    # End this session's read snapshot first, then reload the actual credentials.
    from app.services.account_liveness import check_account_liveness
    emit("加入前核验当前邮箱账号是否可用")
    account_id = account.id
    await db.commit()
    liveness = await check_account_liveness(account_id, event=emit)
    await db.refresh(account)
    if liveness.get("status") != "alive":
        raise ValueError("账号存活核验未通过，未发送邀请：" +
                         str(liveness.get("message") or "暂无法确认账号状态，请核验后重试"))
    emit("账号存活核验通过，继续核验目标工作区席位")


async def _join_one_locked(db, account, pool, team, cfg, event=None,
                           *, allow_redemption_disabled=False) -> dict:
    """单个账号加入工作区：send_invite(平台已有) → 接受 → 切工作区 → 资产。"""
    emit = event or (lambda message: None)
    emit("核对账号 OAuth 完整性和工作区名额")
    if account.join_status in {"joining", "switched"}:
        raise ValueError("该账号正在处理或已加入工作区")
    if not oauth_complete({key:getattr(account,key) for key in ("oauth_status","refresh_token","oauth_access_token","id_token")}):
        raise ValueError("账号尚未完成 OAuth，请先补授权并保存 RT，再加入交付流程")
    resuming = account.join_status == "pending_confirmation" and account.assigned_pool_id == pool.id
    from app.register.workspace_allocation import live_snapshot, free_seats
    from app.services.team_seat_snapshot import SnapshotError, member_email, seat_type
    try:
        snapshot_call = live_snapshot(db, team, allow_redemption_disabled=True) \
            if allow_redemption_disabled else live_snapshot(db, team)
        snapshot = await asyncio.wait_for(snapshot_call, timeout=45)
    except (SnapshotError, asyncio.TimeoutError) as exc:
        raise SeatUnavailable(f"官方席位尚未核验，等待重试（{type(exc).__name__}: {exc}）") from exc
    if resuming:
        # A crash can happen after the local claim but before send_invite. Only
        # an actual upstream member/invite justifies skipping that request.
        if not isinstance(snapshot.get("members"), list) or not isinstance(snapshot.get("invites"), list):
            raise SeatUnavailable("官方邀请明细尚未确认，等待重新核验")
        email = account.email.strip().lower()
        active_invites = [row for row in snapshot["invites"] if str(next((row.get(key) for key in
            ("invite_status", "state", "status") if row.get(key) not in (None, "")), "")).strip().lower()
            in {"2", "pending", "invited", "sent", "open", "active"}]
        remote = [row for row in [*snapshot["members"], *active_invites] if member_email(row) == email]
        expected = "prolite" if pool.seat_type == "premium" else "default"
        if any(seat_type(row) != expected for row in remote):
            raise ValueError("该账号的官方席位类型与任务不一致，保留原工作区等待核对")
        resuming = bool(remote)
    if not resuming and free_seats(snapshot, pool.seat_type) <= 0:
        raise SeatUnavailable("等待高级席位" if pool.seat_type == "premium" else "等待标准席位",
                              reassign=account.join_status == "pending_confirmation")
    locked_account = await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == account.id,
        RegisteredAccount.join_status.notin_(("joining", "switched")), RegisteredAccount.asset_id.is_(None),
        RegisteredAccount.oauth_status == "completed", RegisteredAccount.oauth_run_token.is_(None))
        .values(join_status="joining", assigned_pool_id=pool.id, join_error=None))
    if locked_account.rowcount != 1:
        await db.rollback()
        raise ValueError("账号已被其他任务占用")
    account.join_status = "joining"
    account.workspace_type = pool.seat_type
    account.assigned_pool_id = pool.id
    account.join_error = None
    await db.commit()

    from app.services.chatgpt import ChatGPTService
    emit("账号执行权已锁定，已核验官方工作区及对应席位")
    team_at = snapshot["access_token"]
    svc = ChatGPTService()
    try:
        if not resuming:
            emit("向目标团队提交邀请请求（已排队，等待串行发送）")
            # 邀请全局串行：上游对邀请接口限流，并发发送会被拒绝/延迟生效，
            # 导致后续成员名单确认失败。失败自动重试（退避递增）。
            last_error = ""
            invitation = None
            for _attempt in range(1, _INVITE_ATTEMPTS + 1):
                async with _INVITE_LOCK:
                    invitation = await svc.send_invite(access_token=team_at, account_id=team.account_id,
                                          email=account.email, db_session=db,
                                          seat_type="prolite" if pool.seat_type == "premium" else "default")
                if invitation and invitation.get("success"):
                    break
                last_error = str((invitation or {}).get("error") or "上游拒绝")[:160]
                if _attempt < _INVITE_ATTEMPTS:
                    await asyncio.sleep(_INVITE_BACKOFF[_attempt - 1])
            if invitation is None or not invitation.get("success"):
                raise ValueError(f"上游邀请尚未确认（{last_error}），保留账号等待核对，未产生可售资产")
    finally:
        await svc.close()

    # 2) 纯协议：用 RT 刷新 AT，轮询成员名单，换取工作区凭据，全程无浏览器
    emit("邀请步骤完成，用 RT 刷新凭据核对成员身份（纯协议）")
    OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
    svc = ChatGPTService()
    try:
        from app.services.team import TeamService
        rt = ""
        try:
            rt = encryption_service.decrypt_token(account.refresh_token) if account.refresh_token else ""
        except Exception:
            rt = account.refresh_token or ""
        if not rt:
            raise ValueError("账号缺少 refresh_token，无法用协议流加入工作区；请先补授权")
        emit("用 RT 刷新访问凭据")
        refreshed = await svc.refresh_access_token_with_refresh_token(
            rt, OAUTH_CLIENT_ID, db, identifier=f"join-rt-{account.id}")
        if not refreshed.get("success") or not refreshed.get("access_token"):
            # RT 单次使用：一旦被消费（refresh_token_reused）刷新必然失败。
            # 只有完整重新登录（协议 OAuth 重新授权）才能拿到全新 RT，否则
            # 产出的 JSON 客户拿到手仍是 401。这里自动重新授权后继续。
            emit(f"RT 刷新失败（{refreshed.get('error') or '未知错误'}），执行完整重新登录获取新 RT")
            from app.register.protocol_oauth import run_protocol_oauth
            from app.services.production_config import load_config as _load_cfg
            mailbox_url = ""
            try:
                mailbox_url = encryption_service.decrypt_token(account.verification_url_encrypted) if account.verification_url_encrypted else ""
            except Exception:
                mailbox_url = account.verification_url_encrypted or ""
            password = ((account.chatgpt_password or "") if account.password_set == "1" else "") if account else ""
            _cfg, _ = await _load_cfg(db)
            _proxy = await resolve_proxy(_cfg, account.email, event=emit)
            oauth_result = await asyncio.wait_for(run_protocol_oauth(
                email=account.email, password=password, verification_url=mailbox_url,
                cfg=_cfg, proxy=_proxy, event=emit, prefer_email_otp=not bool(password),
                preferred_workspace_id=team.account_id), timeout=480)
            if not oauth_result.get("refresh_token") or not oauth_result.get("oauth_access_token"):
                raise ValueError(f"重新登录未取得新 RT：{oauth_result.get('oauth_error') or '未知错误'}")
            refreshed = {"success": True, "access_token": oauth_result["oauth_access_token"],
                         "refresh_token": oauth_result["refresh_token"],
                         "id_token": oauth_result.get("id_token") or ""}
            emit("完整重新登录取得新 RT，继续加入工作区")
        access_token = refreshed["access_token"]

        # RT 换出的 AT 可能仍绑定旧的个人工作区（授权时未加入团队）。
        # 客户调用 codex 时 RT/AT 必须绑定目标团队工作区，且导出校验也要求
        # access_token 的 chatgpt_account_id == workspace_account_id。
        # 不匹配时执行完整协议重新授权：此时账号已是团队成员，consent 流程
        # 会选中目标团队工作区，产出的新 RT/AT 即绑定团队（已验证此路径）。
        def _at_account_id(token: str) -> str:
            try:
                from app.utils.jwt_parser import JWTParser
                claims = JWTParser().decode_token(token)
                auth = (claims or {}).get("https://api.openai.com/auth") or {}
                return str(auth.get("chatgpt_account_id") or "").strip()
            except Exception:
                return ""

        at_account = _at_account_id(access_token)
        if at_account and team.account_id and at_account != team.account_id:
            emit(f"RT 换出的凭据仍绑定原工作区（{at_account[:12]}...），执行完整重新授权以绑定目标团队工作区")
            from app.register.protocol_oauth import run_protocol_oauth
            from app.services.production_config import load_config as _load_cfg
            mailbox_url = ""
            try:
                mailbox_url = encryption_service.decrypt_token(account.verification_url_encrypted) if account.verification_url_encrypted else ""
            except Exception:
                mailbox_url = account.verification_url_encrypted or ""
            password = ((account.chatgpt_password or "") if account.password_set == "1" else "") if account else ""
            _cfg, _ = await _load_cfg(db)
            _proxy = await resolve_proxy(_cfg, account.email, event=emit)
            oauth_result = await asyncio.wait_for(run_protocol_oauth(
                email=account.email, password=password, verification_url=mailbox_url,
                cfg=_cfg, proxy=_proxy, event=emit, prefer_email_otp=not bool(password),
                preferred_workspace_id=team.account_id), timeout=480)
            if not oauth_result.get("refresh_token") or not oauth_result.get("oauth_access_token"):
                raise ValueError(f"重新授权未取得新 RT：{oauth_result.get('oauth_error') or '未知错误'}")
            refreshed = {"success": True, "access_token": oauth_result["oauth_access_token"],
                         "refresh_token": oauth_result["refresh_token"],
                         "id_token": oauth_result.get("id_token") or ""}
            access_token = refreshed["access_token"]
            emit("完整重新授权完成，凭据已绑定目标团队工作区")

        # Persist provider rotation before later membership/asset checks can fail.
        # Rolling back a rotated RT would lose the only working credential.
        if refreshed.get("refresh_token"):
            account.refresh_token = refreshed["refresh_token"]
        if refreshed.get("id_token"):
            account.id_token = refreshed["id_token"]
        account.oauth_access_token = access_token
        await db.commit()
        import asyncio as _aio
        target = None
        emit("查询账号工作区清单，等待邀请生效（最长 60 秒）")
        for _attempt in range(12):
            info = await svc.get_account_info(access_token, db, identifier=f"join-verify-{account.id}-{_attempt}")
            target = next((item for item in info.get("accounts", []) if item.get("account_id") == team.account_id), None)
            if info.get("success") and target and not target.get("is_deactivated") and target.get("has_active_subscription"):
                break
            target = None
            if _attempt < 11:
                await _aio.sleep(5)
        if target is None:
            raise ValueError("60 秒内未确认加入目标工作区，邀请可能尚未生效或已过期")
        emit("确认团队成员名单")
        members = await svc.get_members(team_at, team.account_id, db, identifier=f"join-member-{account.id}")
        member = next((item for item in members.get("members", []) if TeamService._member_email_from_payload(item) == account.email.lower()), None)
        if not members.get("success") or member is None:
            raise ValueError("团队成员名单尚未确认该账号，未产生可售资产")
        actual_type = TeamService._normalize_provider_seat_type(member.get("seat_type") or member.get("provider_seat_type"))
        expected_types = {"premium", "prolite"} if pool.seat_type == "premium" else {"standard", "default"}
        if actual_type not in expected_types:
            raise ValueError(f"实际席位等级 {actual_type!r} 与期望 {pool.seat_type!r} 不匹配，未产生可售资产")
        emit("成员及席位等级匹配，换取工作区凭据")
        ws_access_token = ""
        session_token = ""
        try:
            session_token = encryption_service.decrypt_token(account.session_token) if account.session_token else ""
        except Exception:
            session_token = account.session_token or ""
        if session_token:
            exchanged = await svc.refresh_access_token_with_session_token(
                session_token, db, account_id=team.account_id,
                identifier=f"join-workspace-{account.id}")
            if exchanged.get("success") and exchanged.get("access_token"):
                ws_access_token = exchanged["access_token"]
                if exchanged.get("session_token"):
                    session_token = exchanged["session_token"]
        if not ws_access_token:
            # 会话凭据已失效：静默回退到 codex 的 AT（connectors scope）会让
            # 客户拿到 JSON 后调模型 401。用浏览器重新登录补充网页会话，
            # 再换目标工作区凭据，保证产出的是新会话 token。
            emit("会话凭据失效，浏览器重新登录补充网页会话")
            from app.services.production_config import load_config as _load_cfg2
            _cfg2, _ = await _load_cfg2(db)
            _proxy2 = await resolve_proxy(_cfg2, account.email, event=emit)
            engine = BrowserEngine(proxy=_proxy2, fingerprint=fp_lib.generate_fingerprint(),
                                   debug_dir="/app/data/register_debug", event=emit, email_timeout=_cfg2.email_timeout)
            provider = None
            try:
                mb = encryption_service.decrypt_token(account.verification_url_encrypted) if account.verification_url_encrypted else ""
                if mb:
                    provider = URLMailboxProvider(account.email, mb)
            except Exception:
                pass
            password2 = ((account.chatgpt_password or "") if account.password_set == "1" else "") if account else ""
            tokens = await engine.login(account.email, password2, mail_provider=provider, timeout=420)
            if tokens.get("session_token"):
                session_token = tokens["session_token"]
                exchanged2 = await svc.refresh_access_token_with_session_token(
                    session_token, db, account_id=team.account_id,
                    identifier=f"join-workspace2-{account.id}")
                if exchanged2.get("success") and exchanged2.get("access_token"):
                    ws_access_token = exchanged2["access_token"]
                    if exchanged2.get("session_token"):
                        session_token = exchanged2["session_token"]
            if not ws_access_token:
                raise ValueError("工作区会话凭据未能恢复（网页会话或工作区不可用），未产生可售资产；请重新授权后重试")
        tokens = {
            "access_token": access_token,
            "session_token": session_token,
            "refresh_token": refreshed.get("refresh_token") or rt,
            "id_token": refreshed.get("id_token") or "",
            "account_id": team.account_id,
            "chatgpt_account_id": team.account_id,
            "organization_id": target.get("organization_id") or "",
            "email": account.email,
        }
        if refreshed.get("refresh_token"):
            account.refresh_token = refreshed["refresh_token"]
        if refreshed.get("id_token"):
            account.id_token = refreshed["id_token"]
    finally:
        await svc.close()
    # 顶层 access_token 必须同时满足两个条件：
    #   1) codex client（app_EMoam...）签发 —— codex 端点只认这个 client，否则 401
    #   2) chatgpt_account_id = 目标团队工作区 —— 导出校验要求凭据与成品绑定一致
    # 同时满足的是"RT 换出的 AT"（上方 access_token 变量 / tokens.refresh_token 换新），
    # 不是 oauth_access_token（个人工作区）也不是会话 AT（chatweb client）。
    account.access_token = tokens.get("access_token") or access_token or account.oauth_access_token or account.access_token
    account.session_token = tokens.get("session_token") or account.session_token
    account.refresh_token = tokens.get("refresh_token") or account.refresh_token
    account.id_token = tokens.get("id_token") or account.id_token
    account.account_id = tokens.get("account_id") or account.account_id
    account.chatgpt_account_id = tokens.get("chatgpt_account_id") or account.chatgpt_account_id
    account.organization_id = tokens.get("organization_id") or account.organization_id
    account.team_account_id = team.account_id
    account.team_name = team.team_name or team.email
    account.expires_at = team.expires_at
    account.join_status = "joined"
    account.join_error = None

    # 3) 生成 Team JSON 并加密入库为 ready 资产
    payload = {
        "email": account.email,
        "chatgpt_password": (account.chatgpt_password or "") if account.password_set == "1" else "",
        "access_token": account.access_token or "",
        "refresh_token": account.refresh_token or "",
        "session_token": account.session_token or "",
        "id_token": account.id_token or "",
        "account_id": account.account_id or "",
        "chatgpt_account_id": account.chatgpt_account_id or "",
        "organization_id": account.organization_id or "",
        "team_name": team.team_name or team.email or "",
        "workspace_type": pool.seat_type,
        "plan_type": f"team_{pool.seat_type}",
        "seats": 1,
        "last_refresh": get_now().isoformat(timespec="seconds"),
        "oauth": {"access_token": account.oauth_access_token, "refresh_token": account.refresh_token,
                  "id_token": account.id_token, "account_id": account.oauth_account_id,
                  "client_id": "app_EMoamEEZ73f0CkXaXp7hrann"},
    }
    svc2 = JsonDeliveryService()
    emit("核验通过，生成并加密保存成品 JSON")
    # Reject incomplete bundles before making a sellable asset. Both public
    # formats are derived from this exact account, never a Team owner account.
    from app.services.asset_export import normalize_export_payload, save_export_pair, DEFAULT_EXPORT_DIR
    normalize_export_payload(payload)
    # Keep both disk formats available, in addition to the encrypted asset.
    try:
        save_export_pair(payload, DEFAULT_EXPORT_DIR)
    except Exception as _ex:
        logger.warning("asset_export pair failed: %s", type(_ex).__name__)
        emit("成品凭据完整，但导出文件保存失败；账号数据保留，请重试下载")
    asset = await svc2.create_asset(
        db, email=account.email, payload=payload, provider="openai", team_id=team.id,
        provider_account_id=account.account_id or None,
        workspace_account_id=team.account_id, source_job_id=account.source_job_id,
    )
    await db.flush()
    account.asset_id = asset.id
    account.sell_status = "pending"
    account.join_status = "switched"
    account.join_error = None
    if account.source_job_id:
        from app.models import ProvisioningJob, ProvisioningBatch
        source=await db.get(ProvisioningJob,account.source_job_id)
        batch=await db.get(ProvisioningBatch,source.execution_batch_id) if source and source.execution_batch_id else None
        if source and batch and batch.goal=="deliver" and source.status=="manual_required":
            source.status,source.stage,source.action="completed","completed","成品已生成并入库"
            source.result_asset_id=asset.id
            source.error_code=source.error_message=None
            source.finished_at=get_now()
    # Historical WorkspacePool counters are preserved and no longer allocate seats.
    await db.commit()
    return {"account_id": account.id, "asset_id": asset.id, "email": account.email}


async def start_add_phone(account_ids: list[int], *, event=None, config=None) -> dict:
    """Compatible route for supplementing OAuth; phone status is not the goal."""
    from app.services.production_config import load_config
    from app.database import AsyncSessionLocal as _ASL
    summary = {"total": len(account_ids), "success": 0, "failed": 0, "details": []}
    loop, event_thread = asyncio.get_running_loop(), threading.get_ident()

    if config is None:
        async with _ASL() as cfg_db:
            cfg, _ = await load_config(cfg_db)
    else:
        cfg = config
    from app.register.config import sms_config_dict
    from app.register.sms_provider import PhoneCallbackController
    for aid in account_ids:
        owner = secrets.token_hex(16)
        acquired = False
        engine = None
        def emit(message, account_id=aid):
            if event:
                if threading.get_ident() == event_thread:
                    event(account_id, message)
                else:
                    loop.call_soon_threadsafe(event, account_id, message)
        try:
            async with _ASL() as db:
                account = (await db.execute(
                    select(RegisteredAccount).where(RegisteredAccount.id == aid))).scalar_one_or_none()
                if account is None:
                    raise ValueError("账号不存在")
                if account.oauth_status == "completed" and account.refresh_token and account.oauth_access_token and account.id_token:
                    summary["success"] += 1
                    summary["details"].append({"id": aid, "result": "已有完整 OAuth 凭据，未重复执行"})
                    continue
                if account.asset_id:
                    raise ValueError("账号已有交付资产，请在交付库存处理凭据，避免改变历史交付")
                claimed = await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == aid,
                    (RegisteredAccount.oauth_run_token.is_(None)) | (RegisteredAccount.oauth_lease_expires_at < get_now()))
                    .values(oauth_status="running", oauth_run_token=owner,
                            oauth_lease_expires_at=get_now()+timedelta(minutes=15), oauth_error=None))
                if claimed.rowcount != 1:
                    raise ValueError("该账号已有授权任务，请等待完成后再试")
                await db.commit()
                acquired = True
                email = account.email
                password = (account.chatgpt_password or "") if account.password_set == "1" else ""
                mail_provider = None
                if account.verification_url_encrypted:
                    url = encryption_service.decrypt_token(account.verification_url_encrypted)
                    mail_provider = URLMailboxProvider(account.email, url)
                proxy = await resolve_proxy(cfg, account.email, event=emit)
                sms_cfg = sms_config_dict(cfg, proxy=proxy)
                sms_ctrl = PhoneCallbackController(
                    cfg.sms_platform, sms_cfg,
                    service=sms_cfg["sms_service"], country=sms_cfg["sms_country"],
                    log_fn=emit,
                ) if sms_cfg else None
                fp = fp_lib.generate_fingerprint()
                engine = BrowserEngine(proxy=proxy, fingerprint=fp, event=emit, debug_dir="/app/data/register_debug",email_timeout=cfg.email_timeout)
            emit(f"开始补授权：{email}（账号已注册，不重复注册）")
            # 补授权走 HTTP 协议链路，与注册任务的授权阶段一致。
            # 浏览器路径在 OAuth 页只能轮询已知元素，识别不到就报“需人工核对”，
            # 且手机验证在 WhatsApp 通道下拿不到短信；协议链路可显式指定
            # channel=sms 并按区换号，因此这里不再使用 engine.add_phone。
            from app.register.protocol_oauth import run_protocol_oauth
            verification_url = ""
            if mail_provider is not None:
                verification_url = getattr(mail_provider, "inbox_url", "") or ""
            try:
                result = await asyncio.wait_for(
                    run_protocol_oauth(
                        email=email,
                        password=password,
                        verification_url=verification_url,
                        cfg=cfg,
                        proxy=proxy or "",
                        event=lambda msg, **_kw: emit(msg),
                        prefer_email_otp=not bool(password),
                    ),
                    timeout=420,
                )
            except asyncio.TimeoutError:
                result = {
                    "oauth_status": "pending",
                    "oauth_error": "授权超时（420 秒）：接码或授权步骤未在时限内完成",
                    "sms_verified": "failed",
                }
            async with _ASL() as db:
                account = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.id == aid,
                    RegisteredAccount.oauth_run_token == owner, RegisteredAccount.oauth_lease_expires_at > get_now()))
                if account is None:
                    raise ValueError("授权执行权已变化，结果未覆盖")
                complete = apply_credentials(account, result)
                account.oauth_run_token = None
                account.oauth_lease_expires_at = None
                if complete and account.source_job_id:
                    from app.models import ProvisioningJob, ProvisioningJobEvent
                    job = await db.get(ProvisioningJob, account.source_job_id)
                    if job and job.status in {"manual_required", "paused"} and job.error_code in {"OAUTH_PENDING", "SMS_PENDING", "INTERRUPTED"}:
                        from app.models import ProvisioningBatch
                        batch=await db.get(ProvisioningBatch,job.execution_batch_id) if job.execution_batch_id else None
                        deliver=batch and batch.goal=="deliver"
                        job.status, job.stage, job.action = ("manual_required", "workspace", "授权已完成，待加入工作区") if deliver else ("completed", "completed", "补授权完成，RT 已保存")
                        job.error_code = "WORKSPACE_PENDING" if deliver else None
                        job.error_message = "请在工作台继续加入并核验工作区" if deliver else None
                        job.finished_at = get_now()
                        db.add(ProvisioningJobEvent(job_id=job.id, level="INFO", stage="completed", status="completed", message="补授权已完成，RT 已保存"))
                await db.commit()
                if complete:
                    message = f"补授权完成：RT/AT/ID 已保存（{email}）"
                else:
                    message = f"补授权未完成：{account.oauth_error or '授权未返回 RT'}"
            emit(message)
            summary["success" if complete else "failed"] += 1
            summary["details"].append({"id": aid, "result": message})
        except (Exception, asyncio.CancelledError) as exc:
            from app.utils.redaction import redact
            message = (redact(str(exc))[:400] if isinstance(exc, (BrowserError, ValueError))
                       else f"授权未完成（{type(exc).__name__}），原凭据保留：{redact(str(exc))[:220]}")
            if acquired:
                async with _ASL() as db:
                    values = {"oauth_status":"pending", "oauth_error":message, "oauth_run_token":None,
                              "oauth_lease_expires_at":None, "oauth_checked_at":get_now()}
                    if engine and engine.sms_state in {"pending", "submitted", "done"}:
                        values["sms_verified"] = engine.sms_state
                    await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == aid,
                        RegisteredAccount.oauth_run_token == owner).values(**values))
                    await db.commit()
            emit(message)
            if isinstance(exc, asyncio.CancelledError):
                raise
            summary["failed"] += 1
            summary["details"].append({"id": aid, "result": message})
    return summary


async def start_join(account_ids: list[int], workspace_type: str, *, config=None, event=None,
                     pool_ids=None, team_ids=None) -> dict:
    """Join existing accounts; absent verified capacity is a resumable queue state."""
    from app.services.production_config import load_config
    from app.database import AsyncSessionLocal as _ASL
    from app.services.lifecycle_lock import lock_code_lifecycle
    summary = {"total": len(account_ids), "success": 0, "failed": 0, "waiting": 0, "details": []}
    if workspace_type not in {"standard", "premium"}:
        raise ValueError("请选择标准或高级席位")
    target_pools = list(dict.fromkeys(int(value) for value in (pool_ids or [])))
    target_teams = list(dict.fromkeys(int(value) for value in (team_ids or [])))
    allow_redemption_disabled = bool(target_teams)
    if config is None:
        async with _ASL() as cfg_db:
            cfg, _ = await load_config(cfg_db)
    else:
        cfg = config
    for aid in account_ids:
        async with lock_code_lifecycle("registered-account-join:" + str(aid)):
            async with _ASL() as db:
                emit = (lambda message, aid=aid: event(aid, message)) if event else None
                try:
                    account = await db.get(RegisteredAccount, aid)
                    if account is None:
                        raise ValueError("账号不存在")
                    email = account.email
                    if account.asset_id or account.join_status in {"joining", "switched"}:
                        raise ValueError("账号已产出成品或正在加入，不可重复执行")
                    if not oauth_complete({key: getattr(account, key) for key in
                        ("oauth_status", "refresh_token", "oauth_access_token", "id_token")}):
                        raise ValueError("账号尚未完成 OAuth，请先补授权并保存 RT")
                    pool = None
                    if account.join_status == "pending_confirmation" and account.assigned_pool_id:
                        # 上次记录的目标工作区可能已被删除或失效，此时必须重新分配，
                        # 否则会一直卡在"工作区不可分配"而无法加入。
                        cached = await db.get(WorkspacePool, account.assigned_pool_id)
                        if target_teams and cached and cached.team_id not in target_teams:
                            raise ValueError("账号已有上一次加入任务的目标母号待核对，不能改投其他母号；请先核对或重置")
                        if await _pool_team_eligible(
                                db, cached, workspace_type,
                                allow_redemption_disabled=allow_redemption_disabled):
                            pool = cached
                        elif emit:
                            emit("上次记录的目标工作区已不可用，重新分配可加入的工作区")
                    if pool is None:
                        try:
                            pool = await asyncio.wait_for(_pick_pool(db, workspace_type, event=emit,
                                pool_ids=target_pools, team_ids=target_teams), timeout=60)
                        except asyncio.TimeoutError as exc:
                            raise SeatUnavailable("官方席位核验尚未完成，等待下一次自动核验") from exc
                    if pool is None or pool.seat_type != workspace_type:
                        raise SeatUnavailable("等待高级席位" if workspace_type == "premium" else "等待标准席位")
                    result = await asyncio.wait_for(
                        join_one(db, account, pool, cfg, event=emit,
                                 allow_redemption_disabled=allow_redemption_disabled),
                        timeout=600)
                    summary["success"] += 1
                    summary["details"].append({"id": aid, "email": email, **result})
                except SeatUnavailable as exc:
                    await db.rollback()
                    account = await db.get(RegisteredAccount, aid)
                    if account and not account.asset_id and (account.join_status not in {"joining", "pending_confirmation"}
                            or exc.reassign and account.join_status == "pending_confirmation"):
                        account.join_status = "waiting_seat"
                        account.workspace_type = workspace_type
                        account.join_error = str(exc)[:512]
                        await db.commit()
                    message = "等待高级席位" if workspace_type == "premium" else "等待标准席位"
                    if emit:
                        emit(f"{message}；{exc}；60 秒后自动核验")
                    summary["waiting"] += 1
                    summary["details"].append({"id": aid, "waiting": True, "seat_type": workspace_type,
                                               "result": message, "reason": str(exc)})
                except (Exception, asyncio.CancelledError) as exc:
                    await db.rollback()
                    logger.warning("join account %s incomplete: %s", aid, type(exc).__name__)
                    account = await db.get(RegisteredAccount, aid)
                    if account and not account.asset_id and account.join_status not in {"joined", "switched"}:
                        if account.join_status == "joining":
                            account.join_status = "pending_confirmation"
                        from app.utils.redaction import redact
                        account.join_error = redact(str(exc))[:512]
                        await db.commit()
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    message = f"失败: {redact(str(exc))}"
                    summary["failed"] += 1
                    summary["details"].append({"id": aid, "result": message})
    return summary


async def reset_pending_join(account_id: int) -> dict:
    """Only clear a pending join after the assigned Team has no matching record.

    A failed network check leaves the local state untouched. This prevents a
    second invitation from being sent while an upstream invitation is still
    outstanding.
    """
    from app.services.lifecycle_lock import lock_code_lifecycle
    from app.register.workspace_allocation import live_snapshot
    from app.services.team_seat_snapshot import member_email

    async with lock_code_lifecycle(f"registered-account-join:{int(account_id)}"):
        async with AsyncSessionLocal() as db:
            account = await db.get(RegisteredAccount, int(account_id))
            if account is None:
                raise ValueError("账号不存在")
            if account.asset_id or account.join_status in {"joining", "switched"}:
                raise ValueError("账号正在加入或已经形成成品，不能重置")
            if account.join_status != "pending_confirmation":
                raise ValueError("只有“加入失败 · 待核对”的账号可以重置")
            if not account.assigned_pool_id:
                raise ValueError("没有记录上次加入的目标工作区，无法安全核对")
            pool = await db.get(WorkspacePool, account.assigned_pool_id)
            team = await db.get(Team, pool.team_id) if pool and pool.team_id else None
            if team is None and pool and pool.team_account_id:
                team = await db.scalar(select(Team).where(Team.account_id == pool.team_account_id))
            if team is None:
                raise ValueError("上次目标工作区不存在，不能确认上游状态；请先处理目标工作区")
            # A deleted/retired Team has had its provider refresh credential
            # destroyed by the Team deletion flow, so it cannot be queried for
            # a member or invitation. It also cannot be the destination of a
            # future join. Clear only this explicitly retired state; an
            # expired Team with a refresh credential still goes through the
            # upstream reconciliation path below.
            if team.status in {"deleted", "expired", "banned", "deactivated"} and not team.refresh_token_encrypted:
                account.join_status = "none"
                account.workspace_type = None
                account.assigned_pool_id = None
                account.team_account_id = None
                account.team_name = None
                account.expires_at = None
                account.join_error = None
                await db.commit()
                return {"success": True, "message": "原目标工作区已停用且无可用凭据，账号已恢复为未加入"}
            try:
                snapshot = await asyncio.wait_for(
                    live_snapshot(db, team, allow_redemption_disabled=True), timeout=45)
            except Exception as exc:
                await db.rollback()
                raise ValueError(f"官方成员/邀请核对失败，未修改账号状态：{type(exc).__name__}") from exc
            email = account.email.strip().lower()
            remote = [row for row in [*(snapshot.get("members") or []), *(snapshot.get("invites") or [])]
                      if member_email(row) == email]
            if remote:
                raise ValueError("官方仍有该邮箱的成员或邀请记录，不能重置；请先处理上游记录")
            account.join_status = "none"
            account.workspace_type = None
            account.assigned_pool_id = None
            account.team_account_id = None
            account.team_name = None
            account.expires_at = None
            account.join_error = None
            await db.commit()
            return {"success": True, "message": "已核对上游无成员/邀请，账号已重置为未加入"}


def get_now():
    from app.utils.time_utils import get_now as now
    return now()
