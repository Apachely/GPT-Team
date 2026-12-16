"""Durable grants and closure with fenced, automatic remote reconciliation."""
import asyncio
import hashlib
import json
import random
import secrets
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import timedelta

from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import (
    RedemptionCode, RedemptionRecord, Team, TeamEmailMapping, TeamSeatPool,
    WarrantyBinding, WarrantyOperation, WarrantyMemberGuard, WarrantySeatHold, WarrantyEvent,
    AgentCodeAllocation, AgentOrderItem, AgentOrder, SeatReservation,
)
from app.services.encryption import encryption_service
from app.services.redemption_diagnostics import diagnose
from app.utils.time_utils import get_now, to_app_timezone, to_app_timezone_iso
from app.utils.warranty_seats import team_warranty_enabled, warranty_seat_enabled_clause

POLICY = "multi_account"
LIVE_BINDINGS = ("reserved", "invited", "joined", "releasing", "review")
# ``ACTIVE_OPERATIONS`` 只属于后台执行器（tick）：它应当自动推进的工作。
ACTIVE_OPERATIONS = ("queued", "running", "review")
# ``OPEN_OPERATIONS`` 表示"尚未终结、仍占着名额"的操作，供快照/关闭/退款判定使用。
# ``waiting_user`` 是等用户自己动手（例如旧账号需自行退出工作区）的状态，
# 后台执行器不会自动推进它，但它依然是"未结"的，不能提前释放名额或结束卡密。
WAITING_USER = "waiting_user"
OPEN_OPERATIONS = ("queued", "running", "review", WAITING_USER)
SETTLED_OPERATIONS = ("completed", "failed", "cancelled")
UNSETTLED_REMOVALS = ("sending", "uncertain", "confirming")
TERMINAL = ("closing", "destroyed", "migration_required")
# 只有已开始执行的任务才有 120 秒硬超时；排队阶段不计时、不自动释放。
EXECUTION_TIMEOUT = 120
LEASE_SECONDS = EXECUTION_TIMEOUT
AUTO_RETRY_DELAY_SECONDS = 30
# 兼容旧引用：None 表示排队永不因时间被释放，只能等到名额或由用户取消。
MAX_INITIAL_QUEUE_WAIT_SECONDS = None
# 首次兑换/换绑的邀请若长时间无法被官方名单证实，把它判为失败并释放名额，
# 让用户直接重新发起，而不是无限期挂着等人工核对。
INVITE_UNCERTAIN_MAX_SECONDS = 120
# 已提交邀请每 30 分钟核对一次，不自动补发。
RECONCILE_THROTTLE_SECONDS = 1800
RECONCILE_ABANDON_SECONDS = 6 * 3600
INVITE_MISSING_MESSAGE = "官方名单已无该邮箱及邀请，请核对账号后重新发送邀请"
MANUAL_RESEND_LIMIT = 1
MANUAL_RESEND_EXHAUSTED = "本次绑定已使用1次手动重发，不能再次发送，请联系管理员核对。"
# 上游邀请接口返回 2xx 即代表邀请已成功发出：官方名单里暂时看不到该邮箱
# （邀请尚未被接受、名单缓存等）不再视为失败，也不撤销已成功发放的授权。
# 旧的“长期缺席就自动回收次数/授权”的规则因此停用；保留常量与实现，
# 便于确需人工回滚时再显式打开。
RECONCILE_ABANDON_ENABLED = False
_reconcile_last_attempt = {}
_remote_owner = ContextVar("multi_warranty_remote_owner", default=None)
_remote_account = ContextVar("multi_warranty_remote_account", default=None)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _seat_available(team, pool, seat_type):
    """以官方快照判定真实可分配/可售席位，绝不用 manual_limit 当可兑换名额。"""
    from app.services.team import team_service
    if seat_type == "premium":
        return bool(team_service._premium_seat_availability(team, pool).get("available"))
    return bool(team_service._standard_seat_availability(team).get("available"))


def digest(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def _serializer(salt):
    return URLSafeTimedSerializer(settings.effective_session_secret_key, salt=salt)


def _email(value):
    from app.utils.invite_email import normalize_invite_email
    try:
        return normalize_invite_email(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def is_multi_account(card):
    return bool(card and card.redemption_policy == POLICY)


def expired(card, now=None):
    now = now or get_now()
    deadline = card.warranty_deadline or (
        card.activation_deadline if card.warranty_start_mode == "first_success" else None
    )
    return bool(deadline and deadline <= now)


def _usable(card):
    if not is_multi_account(card):
        raise HTTPException(400, "该卡不使用多账号质保规则")
    if card.pool_type != "normal" or card.delivery_mode_snapshot != "invite":
        raise HTTPException(409, "该策略只支持普通池邀请卡")
    if card.status not in ("unused", "used", "warranty_active"):
        raise HTTPException(409, "卡码已终止或不可用，不能继续兑换")
    if card.warranty_state in TERMINAL or card.status in ("destroyed", "expired"):
        raise HTTPException(409, "卡码已失效或正在清退，不能继续兑换或恢复")
    if expired(card):
        raise HTTPException(409, "卡码已到期，不能继续兑换或恢复")
    fixed = card.warranty_start_mode == "fixed" and card.fixed_expires_at and card.warranty_deadline == card.fixed_expires_at
    if not card.max_bindings or (not card.warranty_duration_hours and not fixed) or card.used_redemptions is None:
        raise HTTPException(409, "卡码规则尚未配置完整，需要管理员核对迁移")


def _validate_rule_values(max_redemptions, max_bindings, warranty_start_mode, warranty_duration_hours, fixed_expires_at=None):
    if max_redemptions is not None and (isinstance(max_redemptions, bool) or not isinstance(max_redemptions, int) or max_redemptions < 1):
        raise ValueError("每张卡可兑换次数必须明确为不限次数或正整数")
    if isinstance(max_bindings, bool) or not isinstance(max_bindings, int) or not 1 <= max_bindings <= 1000:
        raise ValueError("同时绑定上限必须为1至1000的整数")
    if warranty_start_mode == "fixed":
        if fixed_expires_at is None or warranty_duration_hours is not None:
            raise ValueError("统一到期模式必须设置到期时间且不设置相对时长")
        return
    if fixed_expires_at is not None:
        raise ValueError("按时长起算不能同时设置统一到期时间")
    if warranty_start_mode not in ("creation", "first_success"):
        raise ValueError("起算方式必须为创建即计时或首次成功起算")
    if not isinstance(warranty_duration_hours, int) or isinstance(warranty_duration_hours, bool) or not 1 <= warranty_duration_hours <= 87600:
        raise ValueError("使用时长必须为1至87600小时")


def validate_product_policy(product):
    """Return immutable issue-time policy terms, or None for a standard product."""
    policy = getattr(product, "redemption_policy", None) or "standard"
    if policy == "standard":
        return None
    if policy != POLICY:
        raise ValueError("不支持的商品兑换策略")
    if (getattr(product, "delivery_mode", None) != "invite"
            or getattr(product, "seat_allocation_mode", None) not in ("redeem", "order")
            or getattr(product, "supply_mode", None) != "instant"
            or not getattr(product, "has_warranty", False)):
        raise ValueError("多账号商品必须为即时邀请交付并启用质保")
    if getattr(product, "seat_type", None) not in ("standard", "premium"):
        raise ValueError("商品席位类型无效")
    terms = {key: getattr(product, key, None) for key in (
        "max_redemptions", "max_bindings", "warranty_start_mode", "warranty_duration_hours", "activation_window_hours")}
    _validate_rule_values(*(terms[key] for key in (
        "max_redemptions", "max_bindings", "warranty_start_mode", "warranty_duration_hours")),
        fixed_expires_at=getattr(product, "fixed_expires_at", None))
    window = terms["activation_window_hours"]
    if terms["warranty_start_mode"] == "first_success":
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 87600:
            raise ValueError("首次成功起算必须设置1至87600小时的首次兑换窗口")
    elif window is not None:
        raise ValueError("创建即计时不能同时设置首次兑换窗口")
    if product.seat_allocation_mode == "order":
        if (terms["max_bindings"] != 1 or terms["warranty_start_mode"] not in ("creation", "fixed")
                or int(getattr(product, "delivery_delay_minutes", 0) or 0) != 0):
            raise ValueError("下单锁位多账号商品须为同时1个绑定、开卡即计时且计时缓冲为0")
        return {"redemption_policy": POLICY, **terms, "order_warranty_reservation_version": 1}
    return {"redemption_policy": POLICY, **terms}


@asynccontextmanager
async def write_transaction(db):
    """Never discard a caller's pending work, and reset old SQLite read snapshots."""
    if db.in_transaction():
        await db.flush()
        await db.commit()
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(text("BEGIN IMMEDIATE"))
    else:
        await db.begin()
    try:
        yield
        await db.flush()
        await db.commit()
    except BaseException:
        await db.rollback()
        raise


@contextmanager
def remote_action_context(owner, account_id=None):
    marker = _remote_owner.set(owner)
    account_marker = _remote_account.set(account_id)
    try:
        yield
    finally:
        _remote_owner.reset(marker)
        _remote_account.reset(account_marker)


def in_remote_action():
    return _remote_owner.get() is not None


def _definite_failure(result):
    from app.services.team_rate_limit import is_rate_limited
    if is_rate_limited(result) and not result.get("uncertain"):
        return True
    if result.get("uncertain") is False or result.get("phase") == "rejected":
        return True
    status = result.get("status_code") or result.get("http_status") or 0
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 425, 429)


def _remote_workspace_terminal_status(result):
    """Classify only explicit upstream workspace loss, never transient failures."""
    status = result.get("status_code") or result.get("http_status") or 0
    if isinstance(status, int) and (status == 429 or status >= 500):
        return None
    error_code = str(result.get("error_code") or "").strip().lower()
    error_text = str(result.get("error") or "").strip().lower()
    deleted_codes = {
        "account_not_found",
        "workspace_not_found",
        "workspace_deleted",
        "team_not_found",
    }
    deactivated_codes = {
        "account_deactivated",
        "deactivated_workspace",
        "token_revoked",
        "token_invalidated",
        "invalid_refresh_token",
        "refresh_token_revoked",
    }
    if error_code in deleted_codes or any(
        phrase in error_text
        for phrase in (
            "account was deleted",
            "account not found",
            "workspace not found",
            "workspace was deleted",
            "workspace has been deleted",
        )
    ):
        return "deleted"
    if error_code in deactivated_codes or any(
        phrase in error_text
        for phrase in (
            "account has been deactivated",
            "account is deactivated",
            "workspace has been deactivated",
            "token_revoked",
            "token invalidated",
            "refresh token revoked",
        )
    ):
        return "deactivated"
    return None


async def _protected(db, team_id, email, *, exclude_card_id=None, include_legacy=True):
    team = await db.get(Team, team_id)
    scope = select(Team.id).where(Team.account_id == team.account_id) if team and team.account_id else select(Team.id).where(Team.id == team_id)
    query = select(WarrantyBinding.id).join(RedemptionCode, RedemptionCode.id == WarrantyBinding.card_id).where(
        WarrantyBinding.team_id.in_(scope), WarrantyBinding.email == email,
        WarrantyBinding.state.in_(LIVE_BINDINGS),
        RedemptionCode.warranty_state.notin_(("closing", "destroyed")),
        or_(RedemptionCode.warranty_deadline.is_(None), RedemptionCode.warranty_deadline > get_now()),
    )
    if exclude_card_id is not None:
        query = query.where(WarrantyBinding.card_id != exclude_card_id)
    if await db.scalar(query.limit(1)):
        return True
    quarantined = select(RedemptionRecord.id).join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code).where(
        RedemptionRecord.team_id.in_(scope), func.lower(RedemptionRecord.email) == email,
        RedemptionRecord.status == "active", RedemptionCode.redemption_policy == POLICY,
        RedemptionCode.warranty_state == "migration_required")
    if await db.scalar(quarantined.limit(1)):
        return True
    if not include_legacy:
        return False
    legacy = select(RedemptionRecord.id).join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code).where(
        RedemptionRecord.team_id.in_(scope), func.lower(RedemptionRecord.email) == email,
        RedemptionRecord.status == "active", RedemptionCode.redemption_policy != POLICY,
        RedemptionCode.status.notin_(("destroyed", "expired")),
    )
    if await db.scalar(legacy.limit(1)):
        return True
    return bool(await db.scalar(select(TeamEmailMapping.id).where(
        TeamEmailMapping.team_id.in_(scope), TeamEmailMapping.email == email,
        TeamEmailMapping.status.in_(("invited", "joined")), TeamEmailMapping.is_admin_invited.is_(True)).limit(1)))


async def require_removal_unprotected(db, team_id, email, exclude_card_id=None):
    if await _protected(db, team_id, str(email).strip().lower(), exclude_card_id=exclude_card_id):
        raise HTTPException(409, "该成员仍有其他有效授权，只能解除本卡绑定")
    return True


async def _acquire_member(db, team, email, owner, action):
    if not team or not team.account_id:
        raise HTTPException(409, "工作区身份无法确认")
    key = digest(team.account_id + "\n" + email)
    row = await db.get(WarrantyMemberGuard, key)
    if row is None:
        row = WarrantyMemberGuard(key=key, account_id=team.account_id, team_id=team.id, email=email)
        db.add(row)
        await db.flush()
    if row.owner and row.owner != owner:
        # A one-shot external holder (``external:...``) has no background
        # reconciler: once its lease lapses nothing will ever release the row,
        # so a leftover ``invite_confirmed``/``uncertain`` phase would fence the
        # member forever and make every later removal fail with 409.  Reclaim
        # only that orphan class, and only after the lease window has closed.
        # Operation-owned guards (owner == WarrantyOperation.id) are still
        # governed by the operation reconciler and are never stolen here.
        stale_external = (
            str(row.owner).startswith("external:")
            and row.lease_until is not None
            and row.lease_until <= get_now()
        )
        if stale_external:
            # A crashed worker must not permanently fence the member. The
            # legacy external entry point has no durable operation to
            # reconcile, so reclaiming its expired lease is safe.
            row.owner, row.phase, row.lease_until = None, "idle", None
            row.updated_at = get_now()
        else:
            # Even an expired sending lease can have an HTTP request on the wire.
            raise HTTPException(409, "该账号仍有处理中或待核查的成员操作")
    row.owner, row.action, row.phase = owner, action, "held"
    row.version = (row.version or 0) + 1
    row.lease_until, row.updated_at = get_now() + timedelta(seconds=LEASE_SECONDS), get_now()
    return row


class _ExternalLease:
    def __init__(self, db, key, owner, bypass=False):
        self.db, self.key, self.owner, self.bypass = db, key, owner, bypass
        self.resolved = bypass

    async def resolve(self, result):
        if self.bypass:
            return
        async with write_transaction(self.db):
            row = await self.db.get(WarrantyMemberGuard, self.key)
            if row and row.owner == self.owner:
                if result.get("success") and row.action == "invite":
                    row.phase = "invite_confirmed"
                elif result.get("success") or _definite_failure(result):
                    row.owner, row.phase, row.lease_until = None, "idle", None
                else:
                    row.phase = "uncertain"
                row.updated_at = get_now()
        self.resolved = True


@asynccontextmanager
async def external_member_guard(db, account_id, email, action="invite", allow_protected=False):
    """Hook for legacy remote entry points; commits pending work before HTTP.

    Call lease.resolve(result) after the request. New warranty grants are
    protected, while legacy card removal retains its existing local semantics.
    ``allow_protected`` lets an explicit administrator revoke bypass the
    "member still has a multi-account authorization" protection.
    """
    email = str(email or "").strip().lower()
    if not email:
        raise HTTPException(409, "无法确认成员邮箱，不能执行成员变更")
    owner = _remote_owner.get()
    key = digest(str(account_id) + "\n" + email)
    if owner:
        if _remote_account.get() and str(account_id) != _remote_account.get():
            raise HTTPException(409, "工作区上游身份已变化，停止成员操作")
        row = await db.get(WarrantyMemberGuard, key)
        if not row or row.owner != owner or row.phase not in ("held", "sending"):
            raise HTTPException(409, "成员操作授权已失效")
        yield _ExternalLease(db, key, owner, bypass=True)
        return
    owner = "external:" + secrets.token_hex(16)
    async with write_transaction(db):
        team = await db.scalar(select(Team).where(Team.account_id == account_id))
        if not team:
            raise HTTPException(409, "无法确认工作区，不能执行成员变更")
        if action == "remove" and not allow_protected and await _protected(db, team.id, email, include_legacy=False):
            raise HTTPException(409, "该成员有多账号卡授权，请使用卡码换绑或销毁入口")
        row = await _acquire_member(db, team, email, owner, action)
        row.phase = "sending"
    lease = _ExternalLease(db, key, owner)
    try:
        yield lease
    finally:
        if not lease.resolved:
            await lease.resolve({"success": False, "uncertain": True})


class MultiAccountWarrantyService:
    def __init__(self, session_factory=None, gateway=None):
        self.Session = session_factory or AsyncSessionLocal
        self.gateway = gateway or TeamGateway(self.Session)
        self._tasks = {}
        self._task_started = {}
        self._timeout_requests = set()
        self._maintenance_task = None

    def configure_card(self, card, *, max_redemptions, max_bindings,
                       warranty_start_mode, warranty_duration_hours, activation_deadline=None,
                       agent_purchase=False, fixed_expires_at=None):
        from app.services.product_expiry import parse_deadline, apply_card_deadline
        fixed_expires_at = parse_deadline(fixed_expires_at)
        _validate_rule_values(max_redemptions, max_bindings, warranty_start_mode, warranty_duration_hours, fixed_expires_at)
        if (card.used_at is not None or card.status in ("used", "warranty_active", "expired", "destroyed")
                or (is_multi_account(card) and card.warranty_state in TERMINAL)):
            raise ValueError("不能通过重新配置生成规则恢复或重置已有卡码")
        if ((card.product_id is not None and not agent_purchase) or card.delivery_mode_snapshot not in (None, "invite")
                or card.pool_type not in (None, "normal")):
            raise ValueError("多账号商品卡必须由代理采购流程生成，且只支持普通池邀请卡")
        now = card.created_at or get_now()
        now = to_app_timezone(now).replace(tzinfo=None)
        activation_deadline = to_app_timezone(activation_deadline).replace(tzinfo=None) if activation_deadline else None
        if warranty_start_mode == "fixed" and fixed_expires_at <= now:
            raise ValueError("统一到期时间已过，不能发行卡密")
        if warranty_start_mode == "first_success":
            if not activation_deadline or activation_deadline <= now:
                raise ValueError("首次成功起算必须设置晚于创建时间的首次兑换截止")
        elif activation_deadline is not None:
            raise ValueError("创建即计时不使用首次兑换截止")
        card.created_at = now
        card.redemption_policy, card.reusable_by_seat = POLICY, False
        card.max_redemptions, card.max_bindings = max_redemptions, max_bindings
        card.used_redemptions, card.reserved_redemptions = 0, 0
        card.warranty_start_mode, card.warranty_duration_hours = warranty_start_mode, warranty_duration_hours
        card.warranty_started_at = now if warranty_start_mode in ("creation", "fixed") else None
        card.warranty_deadline = fixed_expires_at if warranty_start_mode == "fixed" else now + timedelta(hours=warranty_duration_hours) if warranty_start_mode == "creation" else None
        card.activation_deadline = activation_deadline
        card.warranty_state = "active" if warranty_start_mode in ("creation", "fixed") else "inactive"
        card.warranty_version = 1
        card.has_warranty = True
        card.delivery_mode_snapshot = "invite"
        # Legacy clocks do not control this policy, but reporting stays coherent.
        card.warranty_expires_at = card.warranty_deadline
        card.absolute_expires_at = card.warranty_deadline
        card.valid_until_at = card.warranty_deadline
        card.expires_at = activation_deadline
        apply_card_deadline(card, fixed_expires_at)

    async def _agent_allocation(self, db, card, *, require_active=True):
        row = (await db.execute(select(AgentCodeAllocation, AgentOrderItem, AgentOrder)
            .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
            .join(AgentOrder, AgentOrder.id == AgentOrderItem.order_id)
            .where(AgentCodeAllocation.redemption_code_id == card.id))).one_or_none()
        if row is None:
            if card.product_id is not None or card.created_by_agent_id is not None:
                raise HTTPException(409, "代理卡缺少有效订单分配，不能继续兑换")
            return None
        allocation, item, order = row
        try:
            snapshot = json.loads(item.product_snapshot_json or "{}")
        except (TypeError, ValueError):
            snapshot = {}
        if (not isinstance(snapshot, dict) or snapshot.get("redemption_policy") != POLICY
                or item.product_id != card.product_id or allocation.agent_id != card.created_by_agent_id
                or order.agent_id != allocation.agent_id or allocation.seat_type != card.seat_type
                or snapshot.get("seat_type") != card.seat_type):
            raise HTTPException(409, "代理卡订单快照或归属不一致，需要管理员核对")
        if require_active and (order.status not in ("paid", "partially_refunded")
                or allocation.status not in ("allocated", "redeemed")):
            raise HTTPException(409, "代理卡订单已退款或已结束，不能继续兑换")
        reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
        if snapshot.get("order_warranty_reservation_version") == 1:
            if (snapshot.get("seat_allocation_mode") != "order" or snapshot.get("warranty_start_mode") not in ("creation", "fixed")
                    or snapshot.get("max_bindings") != 1 or card.max_bindings != 1
                    or card.warranty_start_mode != snapshot.get("warranty_start_mode") or not card.warranty_started_at or not card.warranty_deadline
                    or reservation is None or reservation.allocation_id != allocation.id
                    or reservation.order_item_id != item.id or reservation.agent_id != allocation.agent_id
                    or reservation.product_id != card.product_id or reservation.seat_type != card.seat_type):
                raise HTTPException(409, "下单锁位卡的发行快照或预留归属不一致，需要管理员核对")
            if require_active and reservation.status not in ("reserved", "redeemed"):
                raise HTTPException(409, "下单锁位卡的资源预留已结束")
        elif reservation is not None:
            raise HTTPException(409, "多账号卡不能使用旧的下单单席位预留，需要管理员核对")
        return allocation

    async def _initial_order_reservation(self, db, card):
        """Only a versioned, unused purchase hold may fund the first operation."""
        reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
        if reservation is None or reservation.status != "reserved":
            return None
        if card.used_redemptions:
            raise HTTPException(409, "已使用卡仍有未结算订单预留，需要核对")
        events = list((await db.scalars(select(WarrantyEvent).where(
            WarrantyEvent.card_id == card.id, WarrantyEvent.kind == "order_seat_reserved"))).all())
        try:
            evidence = json.loads(events[0].detail_json) if len(events) == 1 else {}
        except (TypeError, ValueError):
            evidence = {}
        team = await db.get(Team, reservation.team_id)
        if (not isinstance(evidence, dict) or evidence.get("reservation_id") != reservation.id
                or evidence.get("team_id") != reservation.team_id or evidence.get("seat_type") != card.seat_type
                or not team or not team.account_id or evidence.get("account_id") != team.account_id):
            raise HTTPException(409, "订单预留工作区身份缺失或已变化，需要管理员核对")
        return reservation

    async def _assert_usable(self, db, card):
        _usable(card)
        return await self._agent_allocation(db, card)

    def issue_session(self, card):
        return _serializer("multi-warranty-session-v1").dumps({"card_id": card.id})

    async def _session_card(self, db, token):
        try:
            claim = _serializer("multi-warranty-session-v1").loads(str(token), max_age=1800)
            card = await db.get(RedemptionCode, int(claim["card_id"]))
        except (BadSignature, KeyError, TypeError, ValueError):
            raise HTTPException(401, "卡码验证已过期，请重新验证卡码") from None
        if not is_multi_account(card):
            raise HTTPException(401, "卡码会话无效")
        return card

    async def _event(self, db, card_id, kind, detail, op=None):
        db.add(WarrantyEvent(card_id=card_id, operation_id=op, kind=kind, detail_json=canonical(detail)))

    async def snapshot(self, db, card):
        if isinstance(card, int):
            card = await db.get(RedemptionCode, card)
        if not is_multi_account(card):
            raise HTTPException(400, "该卡不使用多账号质保规则")
        now = get_now()
        bindings = list((await db.scalars(select(WarrantyBinding).where(
            WarrantyBinding.card_id == card.id, WarrantyBinding.state != "removed"
        ).order_by(WarrantyBinding.slot_no))).all())
        items = []
        for binding in bindings:
            team = await db.get(Team, binding.team_id) if binding.team_id else None
            identity_verified = bool(team and binding.account_id == team.account_id)
            shared = await _protected(db, binding.team_id, binding.email, exclude_card_id=card.id) if identity_verified else False
            guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email)) if binding.account_id else None
            owner_op = await db.get(WarrantyOperation, guard.owner) if guard and guard.owner else None
            from app.member_identity_models import MemberIdentity
            if identity_verified and binding.member_user_id:
                member_rows = list((await db.scalars(select(MemberIdentity).where(
                    MemberIdentity.account_id == binding.account_id,
                    MemberIdentity.user_id == binding.member_user_id,
                    MemberIdentity.evidence_type.in_(("official_member_id", "official_email"))))).all())
            else:
                member_rows = list((await db.scalars(select(MemberIdentity).where(
                    MemberIdentity.account_id == binding.account_id, MemberIdentity.email == binding.email,
                    MemberIdentity.evidence_type == "official_email"))).all()) if identity_verified else []
            member_identity = member_rows[0] if len(member_rows) == 1 else None
            items.append({"id": binding.id, "email": binding.email, "team_id": binding.team_id,
                "binding_id": binding.id, "operation_id": owner_op.id if owner_op and owner_op.card_id == card.id else binding.operation_id,
                "team_name": team.team_name if team else None, "state": binding.state,
                "status": "invite_missing" if binding.state == "invited" and binding.last_error == INVITE_MISSING_MESSAGE else binding.state,
                "slot_no": binding.slot_no, "version": binding.version,
                "created_at": to_app_timezone_iso(binding.created_at), "shared": shared,
                "identity_verified": identity_verified,
                "member_identity": {"verified": member_identity is not None,
                    "name": member_identity.display_name if member_identity else None,
                    "member_id_hint": "…" + member_identity.user_id[-6:] if member_identity else None},
                "remove_phase": binding.remove_phase, "error": binding.last_error,
                "phase": binding.remove_phase, "message": binding.last_error,
                "remove_attempts": binding.remove_attempts,
                "manual_resend_count": binding.manual_resend_count,
                "manual_resend_remaining": max(0, MANUAL_RESEND_LIMIT - (binding.manual_resend_count or 0)),
                "remote_removal": bool(identity_verified and not shared and binding.state != "reserved")})
        removed = list((await db.execute(select(WarrantyBinding, WarrantyOperation.message).outerjoin(
            WarrantyOperation, WarrantyOperation.id == WarrantyBinding.operation_id
        ).where(
            WarrantyBinding.card_id == card.id, WarrantyBinding.state == "removed"
        ).order_by(WarrantyBinding.released_at.desc(), WarrantyBinding.id.desc()).limit(100))).all())
        history = []
        for b, operation_message in removed:
            team = await db.get(Team, b.team_id) if b.team_id else None
            unsent_reservation = (b.team_id is None and b.record_id is None and b.remove_phase == "none"
                                  and b.release_reason in ("failed", "cancelled"))
            history_message = (
                "未发送邀请，已释放预留（未扣次数）" if unsent_reservation
                else "成员移除已确认" if b.remove_phase == "confirmed"
                else "本卡绑定已解除，成员因其他授权保留" if b.remove_phase == "shared_retained"
                else "本卡绑定已解除"
            )
            history.append({"id": b.id, "email": b.email, "team_id": b.team_id,
                "team_name": team.team_name if team else None, "state": b.state,
                "status": b.state, "slot_no": b.slot_no, "remove_phase": b.remove_phase, "phase": b.remove_phase,
                "error": b.last_error, "release_reason": b.release_reason,
                "message": history_message,
                "failure_reason": operation_message if unsent_reservation else None,
                "shared": b.remove_phase == "shared_retained", "remote_removal": b.remove_phase == "confirmed",
                "binding_id": b.id, "operation_id": b.operation_id,
                "created_at": to_app_timezone_iso(b.created_at), "released_at": to_app_timezone_iso(b.released_at),
                "removed_at": to_app_timezone_iso(b.released_at)})
        op = await db.scalar(select(WarrantyOperation).where(
            WarrantyOperation.card_id == card.id, WarrantyOperation.status.in_(OPEN_OPERATIONS)
        ).order_by(WarrantyOperation.kind != "close", WarrantyOperation.created_at).limit(1))
        recent_operations = list((await db.scalars(select(WarrantyOperation).where(
            WarrantyOperation.card_id == card.id).order_by(WarrantyOperation.created_at.desc()).limit(20))).all())
        operations = []
        for item in recent_operations:
            old = await db.get(WarrantyBinding, item.old_binding_id) if item.old_binding_id else None
            operations.append({**await self._queue_operation_view(db, item), "remove_phase": old.remove_phase if old else "none"})
        closing = card.warranty_state in TERMINAL or expired(card, now) or card.status in ("expired", "destroyed")
        unavailable_reason = None
        try:
            await self._assert_usable(db, card)
        except HTTPException as exc:
            unavailable_reason = str(exc.detail)
        remaining = None if card.max_redemptions is None else max(
            0, card.max_redemptions - (card.used_redemptions or 0) - card.reserved_redemptions)
        deadline = card.warranty_deadline
        # busy 只反映后台仍在自动推进的操作；waiting_user 需要用户点一下，
        # 不应把整张卡标记为"忙"，否则用户看到"处理中"却永远等不到结果。
        busy = bool(op and op.status in ACTIVE_OPERATIONS)
        op_view = await self._queue_operation_view(db, op) if op else None
        return {"redemption_policy": POLICY, "seat_type": card.seat_type, "warranty_version": card.warranty_version,
            "warranty_state": "closing" if expired(card, now) and card.warranty_state not in TERMINAL else card.warranty_state,
            "can_redeem": unavailable_reason is None and not closing and not op and (remaining is None or remaining > 0),
            "unavailable_reason": unavailable_reason,
            "busy": busy, "max_redemptions": card.max_redemptions,
            "used_redemptions": card.used_redemptions, "reserved_redemptions": card.reserved_redemptions,
            "remaining_redemptions": remaining, "max_bindings": card.max_bindings, "binding_count": len(items),
            "bindings": items, "history_bindings": history, "cleanup_items": items + history, "operations": operations,
            "warranty_start_mode": card.warranty_start_mode,
            "warranty_duration_hours": card.warranty_duration_hours,
            "fixed_expires_at": to_app_timezone_iso(card.fixed_expires_at),
            "warranty_started_at": to_app_timezone_iso(card.warranty_started_at),
            "warranty_deadline": to_app_timezone_iso(deadline),
            "activation_deadline": to_app_timezone_iso(card.activation_deadline) if card.warranty_start_mode == "first_success" and not card.warranty_started_at else None,
            "remaining_seconds": max(0, int((deadline - now).total_seconds())) if deadline else None,
            "server_now": to_app_timezone_iso(now), "active_operation": op_view,
            "self_service": op_view and self._self_service_view(op_view) or None}

    async def destruction_preview(self, db, card):
        snapshot = await self.snapshot(db, card)
        items = []
        for b in snapshot["bindings"]:
            action = "review" if b["state"] in ("reserved", "review", "releasing") or not b["identity_verified"] else "protected" if b["shared"] else "remove"
            items.append({**b, "action": action, "reason": "仍有其他有效授权" if action == "protected" else "操作结果待核查" if action == "review" else "解除本卡授权并清退成员"})
        return {"bindings": items, "actual_removal_count": sum(x["action"] == "remove" for x in items),
            "protected_count": sum(x["action"] == "protected" for x in items),
            "unknown_count": sum(x["action"] == "review" for x in items)}

    async def preview(self, db, session_token, email, old_binding_id=None):
        from app.services.redemption_email_policy import require_unused_redemption_email
        email = _email(email)
        card = await self._session_card(db, session_token)
        await self._assert_usable(db, card)
        state = await self.snapshot(db, card)
        existing = next((b for b in state["bindings"] if b["email"] == email), None)
        if existing:
            return {"success": True, "already_bound": True, "binding": existing, "warranty": state}
        await require_unused_redemption_email(db, email)
        if state["busy"]:
            raise HTTPException(409, "本卡已有处理中或待核查的操作")
        if state["remaining_redemptions"] == 0:
            raise HTTPException(409, "可兑换次数已用完，现有绑定可继续使用至到期")
        full = state["binding_count"] >= card.max_bindings
        old = next((b for b in state["bindings"] if b["id"] == old_binding_id), None)
        if full and not old:
            raise HTTPException(409, "当前绑定已满，请明确选择一个要解除的旧账号")
        if not full and old_binding_id is not None:
            raise HTTPException(409, "当前有空闲名额，请使用新增绑定")
        if old and old["state"] not in ("invited", "joined"):
            raise HTTPException(409, "所选旧账号仍在处理中，不能替换")
        subject = {"card_id": card.id, "card_version": card.warranty_version, "action": "replace" if old else "add",
            "email": email, "new_email": email, "old_binding_id": old["id"] if old else None,
            "old_version": old["version"] if old else None, "old_email": old["email"] if old else None,
            "shared_old": bool(old and old["shared"]), "remote_removal": bool(old and old["remote_removal"]),
            "seat_type": card.seat_type, "remaining_after": None if state["remaining_redemptions"] is None else state["remaining_redemptions"] - 1,
            "warranty_start_mode": card.warranty_start_mode, "warranty_deadline": state["warranty_deadline"],
            "warranty_duration_hours": card.warranty_duration_hours, "activation_deadline": state["activation_deadline"],
            "binding_versions": [[b["id"], b["version"]] for b in state["bindings"]],
            "retained_emails": [b["email"] for b in state["bindings"] if not old or b["id"] != old["id"]],
            "target_selection": "auto_matching_warranty_pool",
            "target_scope": {"pool_type": "normal", "warranty_required": True, "seat_type": card.seat_type},
            "nonce": secrets.token_hex(16)}
        notice = [f"加入账号：{email}", "本次成功消耗1次；待接受邀请也占绑定名额。新增和换绑不延长卡码期限。"]
        notice.append("邮箱最近使用记录满10天且无有效绑定后可再次兑换；未完成的任务不能重复提交。")
        if old:
            notice.insert(0, f"解除本卡对 {old['email']} 的绑定；账号因其他有效授权继续留在Team。" if old["shared"] else f"移出账号：{old['email']}，将失去本卡提供的Team席位。")
            notice.append("若旧绑定已解除而新邀请失败，将保留空位，本次不扣成功次数；不会自动重新邀请旧账号。")
        notice.append("卡码到期或管理员销毁后永久失效；远端结果未知时先核查，不重复发起兑换。")
        notice.append("目标Team由系统在相同席位类型的质保工作区中自动选择。")
        token = _serializer("multi-warranty-confirm-v1").dumps({"subject": subject, "notice": notice})
        return {"success": True, "confirmation_token": token, "subject": subject, "notice": notice,
            "title": "确认替换绑定账号" if old else "确认新增绑定账号",
            "confirm_label": "确认解除本卡绑定并换绑" if old and old["shared"] else "确认移出并换绑" if old else "确认新增绑定",
            "warranty": state}

    def _operation_view(self, op):
        diagnostic = diagnose(op.message)
        return {"success": True, "operation_id": op.id, "operation_token": encryption_service.decrypt_token(op.token_encrypted),
            "status": op.status, "stage": op.stage, "message": op.message or "",
            "kind": op.kind, "old_released": op.old_released, "created_at": to_app_timezone_iso(op.created_at),
            "invite_phase": op.invite_phase, "old_binding_id": op.old_binding_id,
            "reason": diagnostic["reason"] if op.status in SETTLED_OPERATIONS else None,
            "retryable": diagnostic["retryable"] if op.status in SETTLED_OPERATIONS else None,
            # 明确让前台识别上游 429，展示“未扣次数、稍后重试”而不是模糊错误。
            "upstream_status_code": 429 if op.status == "failed"
                and diagnostic["error_code"] == "UPSTREAM_RATE_LIMITED" else None,
            "can_cancel": bool(op.kind != "close" and op.status == "queued" and op.stage == "queued"
                and op.team_id is None and op.invite_phase == "none" and not op.old_released and not op.cancel_requested),
            "binding_id": op.binding_id, "email": op.email, "team_id": op.team_id,
            "finished_at": to_app_timezone_iso(op.finished_at)}

    async def _queue_operation_view(self, db, op):
        value = self._operation_view(op)
        if op.kind != "close" and op.status in ACTIVE_OPERATIONS:
            from app.services.redemption_dispatch import queue_details
            value.update(await queue_details(db, "warranty", op.id))
        return value

    @staticmethod
    def _self_service_view(view):
        """面向持卡人的自助指引；把"待人工核查"改写成用户自己能完成的动作。"""
        status, invite_phase = view.get("status"), view.get("invite_phase")
        if status == WAITING_USER:
            return {"action": "continue", "waiting_for": "old_exit",
                "title": "需要你手动移出旧账号",
                "message": view.get("message") or "系统未能自动移出旧账号，请用旧账号登录后退出该工作区。",
                "buttons": [{"key": "continue", "label": "我已退出，继续"},
                            {"key": "recheck", "label": "重新核查"}]}
        if status in ACTIVE_OPERATIONS and invite_phase in ("sending", "uncertain"):
            return {"action": "recheck", "waiting_for": "invite",
                "title": "正在核实邀请是否已进入工作区",
                "message": "系统会自动核实；你也可以点“重新核查”立即确认。",
                "buttons": [{"key": "recheck", "label": "重新核查"}]}
        return None

    async def submit(self, db, session_token, confirmation_token, accepted, *, http_request=None):
        if accepted is not True:
            raise HTTPException(409, "请确认旧账号、新账号及提示内容")
        try:
            claim = _serializer("multi-warranty-confirm-v1").loads(str(confirmation_token), max_age=600)
            subject = claim["subject"]
        except (BadSignature, KeyError, TypeError):
            raise HTTPException(409, "确认已失效，请重新核对账号") from None
        _email(subject.get("email"))
        card = await self._session_card(db, session_token)
        if subject["card_id"] != card.id:
            raise HTTPException(409, "确认与卡码不匹配")
        async with write_transaction(db):
            existing = await db.scalar(select(WarrantyOperation).where(WarrantyOperation.nonce == subject["nonce"]))
            if existing:
                if existing.card_id != card.id or existing.confirmation_json != canonical(claim):
                    raise HTTPException(409, "确认与原任务不一致")
                op = existing
            else:
                if http_request is not None:
                    from app.services.redemption_terms import require_verified
                    require_verified(http_request, card.code)
                await db.refresh(card)
                await self._assert_usable(db, card)
                from app.services.redemption_email_policy import require_unused_redemption_email
                await require_unused_redemption_email(db, subject["email"])
                if card.warranty_version != subject["card_version"]:
                    raise HTTPException(409, "卡码规则已变更，请重新确认")
                state = await self.snapshot(db, card)
                if state["busy"] or [[b["id"], b["version"]] for b in state["bindings"]] != subject["binding_versions"]:
                    raise HTTPException(409, "当前绑定或任务已变化，请重新确认")
                if state["remaining_redemptions"] == 0:
                    raise HTTPException(409, "可兑换次数不足")
                old = await db.get(WarrantyBinding, subject["old_binding_id"]) if subject["old_binding_id"] else None
                if old:
                    if old.card_id != card.id or old.version != subject["old_version"] or old.state not in ("invited", "joined"):
                        raise HTTPException(409, "所选旧绑定已变化")
                    shared = await _protected(db, old.team_id, old.email, exclude_card_id=card.id)
                    if shared != subject["shared_old"]:
                        raise HTTPException(409, "旧账号的其他授权发生变化，请重新确认")
                    slot = old.slot_no
                else:
                    used_slots = {b["slot_no"] for b in state["bindings"]}
                    slot = next((s for s in range(1, card.max_bindings + 1) if s not in used_slots), None)
                    if slot is None:
                        raise HTTPException(409, "绑定名额已满")
                quota = await db.execute(update(RedemptionCode).where(
                    RedemptionCode.id == card.id, RedemptionCode.warranty_version == subject["card_version"],
                    RedemptionCode.warranty_state.in_(("inactive", "active")),
                    or_(RedemptionCode.max_redemptions.is_(None),
                        RedemptionCode.used_redemptions + RedemptionCode.reserved_redemptions < RedemptionCode.max_redemptions)
                ).values(reserved_redemptions=RedemptionCode.reserved_redemptions + 1))
                if quota.rowcount != 1:
                    raise HTTPException(409, "次数或卡码状态已变化")
                token, op_id = secrets.token_hex(32), secrets.token_hex(16)
                op = WarrantyOperation(id=op_id, card_id=card.id, nonce=subject["nonce"], token_hash=digest(token),
                    token_encrypted=encryption_service.encrypt_token(token), kind=subject["action"], card_version=card.warranty_version,
                    email=subject["email"], old_binding_id=subject["old_binding_id"], slot_no=slot, seat_type=card.seat_type,
                    shared_old=subject["shared_old"], quota_reserved=True, confirmation_json=canonical(claim),
                    message="已确认，等待处理")
                db.add(op)
                await db.flush()
                if not old:
                    binding = WarrantyBinding(card_id=card.id, slot_no=slot, email=op.email, seat_type=op.seat_type, operation_id=op.id, state="reserved")
                    db.add(binding)
                    await db.flush()
                    op.binding_id = binding.id
                await self._event(db, card.id, "confirmed", claim, op.id)
        await db.refresh(card)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}

    async def _release_guards(self, db, owner, *, include_uncertain=False):
        rows = list((await db.scalars(select(WarrantyMemberGuard).where(WarrantyMemberGuard.owner == owner))).all())
        for row in rows:
            if row.phase in ("uncertain", "confirming") and not include_uncertain:
                continue
            row.owner, row.phase, row.lease_until = None, "idle", None

    async def _finish_hold(self, db, op, consumed=False, already_counted=False):
        hold = await db.scalar(select(WarrantySeatHold).where(WarrantySeatHold.operation_id == op.id))
        if not hold or hold.state not in ("reserved", "transfer", "order_reserved"):
            return
        order_hold = hold.state == "order_reserved"
        if order_hold:
            # Failed/cancelled attempts leave the purchased seat available to this
            # card. Only confirmed success converts it to actual occupancy once.
            if not consumed:
                hold.state = "released"
                return
            reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == op.card_id))
            if not reservation or reservation.team_id != hold.team_id or reservation.status != "reserved":
                raise HTTPException(409, "订单预留无法结算，需要核对")
            claimed = await db.execute(update(SeatReservation).where(SeatReservation.id == reservation.id,
                SeatReservation.status == "reserved").values(status="redeemed", redeemed_at=get_now()))
            if claimed.rowcount != 1:
                raise HTTPException(409, "订单预留已由其他操作结算")
        if hold.seat_type == "premium":
            values = {"reserved_count": case((TeamSeatPool.reserved_count > 0, TeamSeatPool.reserved_count - 1), else_=0)}
            if consumed and not already_counted:
                values["remote_member_count"] = TeamSeatPool.remote_member_count + 1
            inventory_result = await db.execute(update(TeamSeatPool).where(TeamSeatPool.team_id == hold.team_id,
                TeamSeatPool.seat_type == "premium", TeamSeatPool.reserved_count > 0 if order_hold else True).values(**values))
        else:
            values = {"reserved_members": case((Team.reserved_members > 0, Team.reserved_members - 1), else_=0)}
            if consumed and not already_counted:
                values["current_members"] = Team.current_members + 1
            inventory_result = await db.execute(update(Team).where(Team.id == hold.team_id,
                Team.reserved_members > 0 if order_hold else True).values(**values))
        if order_hold and inventory_result.rowcount != 1:
            raise HTTPException(409, "订单预留计数无法安全结算，需要管理员核对")
        hold.state = "consumed" if consumed else "released"

    async def _release_binding(self, db, binding, reason, *, remote_removed=False):
        if binding.state == "removed":
            return
        was_bound = binding.state in ("invited", "joined", "releasing", "review")
        binding.state, binding.released_at, binding.release_reason = "removed", get_now(), reason
        binding.version += 1
        if binding.record_id:
            record = await db.get(RedemptionRecord, binding.record_id)
            if record and record.status == "active":
                record.status, record.revoked_at, record.revoke_reason = "revoked", get_now(), reason[:100]
        if remote_removed and binding.team_id:
            team = await db.get(Team, binding.team_id)
            if not team or team.account_id != binding.account_id:
                return  # The old remote identity was removed; don't mutate a re-imported Team.
            mapping = await db.scalar(select(TeamEmailMapping).where(
                TeamEmailMapping.team_id == binding.team_id, TeamEmailMapping.email == binding.email))
            counted = not mapping or mapping.status in ("invited", "joined")
            if mapping:
                mapping.status, mapping.updated_at = "removed", get_now()
            if was_bound and counted:
                if binding.seat_type == "premium":
                    await db.execute(update(TeamSeatPool).where(TeamSeatPool.team_id == binding.team_id,
                        TeamSeatPool.seat_type == "premium").values(
                        remote_member_count=case((TeamSeatPool.remote_member_count > 0, TeamSeatPool.remote_member_count - 1), else_=0)))
                else:
                    await db.execute(update(Team).where(Team.id == binding.team_id).values(
                        current_members=case((Team.current_members > 0, Team.current_members - 1), else_=0),
                        status=case((Team.status == "full", "active"), else_=Team.status)))

    async def _restore_committed_invite(self, db, binding, reason):
        """Release a committed invite that the provider proved never existed.

        The normal uncertain-invite path releases a reservation before a
        binding/record is committed.  This path handles the later race where
        a false-positive provider response already committed both, so it also
        restores one successful redemption and records the reversal explicitly.
        """
        if not binding or binding.state == "removed":
            return False
        record = await db.get(RedemptionRecord, binding.record_id) if binding.record_id else None
        was_active = bool(record and record.status == "active")
        card = await db.get(RedemptionCode, binding.card_id)
        operation = await db.get(WarrantyOperation, binding.operation_id) if binding.operation_id else None
        await self._release_binding(db, binding, reason, remote_removed=True)
        if not was_active:
            return False

        now = get_now()
        if card is not None:
            card.used_redemptions = max(0, (card.used_redemptions or 0) - 1)
            active_history = await db.scalar(select(func.count()).select_from(RedemptionRecord).where(
                RedemptionRecord.code == card.code, RedemptionRecord.status == "active"))
            if not active_history:
                card.used_by_email = None
                card.used_team_id = None
                if card.warranty_start_mode == "first_success":
                    card.warranty_started_at = None
                    card.warranty_deadline = None
                    card.warranty_expires_at = None
                    card.absolute_expires_at = None
                    card.valid_until_at = None
                    card.warranty_state = "inactive"
                elif card.warranty_state not in TERMINAL:
                    card.warranty_state = "active"
                if card.status not in ("destroyed", "expired"):
                    card.status = "unused"

        if operation and operation.status == "completed":
            operation.status = "failed"
            operation.stage = "failed_invite_unconfirmed"
            operation.message = "官方完整名单确认邀请未落入工作区，已恢复本次卡密次数"
            operation.finished_at = now
            operation.lease_owner, operation.lease_until = None, None
        await self._event(db, binding.card_id, "invite_missing_auto_released", {
            "binding_id": binding.id,
            "record_id": binding.record_id,
            "restored_redemption": True,
            "reason": reason,
        }, binding.operation_id)
        return True

    async def _failure(self, op_id, message, *, cancelled=False):
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status in ("completed", "failed", "cancelled"):
                    return
                old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
                if old and old.remove_phase in UNSETTLED_REMOVALS:
                    op.status, op.stage = "queued", "automatic_reconciliation"
                    op.message = "旧账号清退结果尚未同步，系统会自动核验并重试；无需管理员操作"
                    op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                    await self._event(db, op.card_id, "automatic_retry_scheduled", {
                        "message": op.message,
                        "remove_phase": old.remove_phase,
                    }, op.id)
                    return
                if op.invite_phase == "accepted" and op.target_was_present:
                    op.invite_phase = "settled"
                if op.invite_phase in ("sending", "uncertain", "accepted"):
                    op.status, op.stage = "queued", "awaiting_invite_visibility"
                    op.message = "邀请已发送或结果尚未确认，保留本次记录并自动核对，不重复发送、不恢复成功次数"
                    op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=60)
                    await self._event(db, op.card_id, "invite_outcome_protected", {"message": op.message}, op.id)
                    return
                card = await db.get(RedemptionCode, op.card_id)
                if op.quota_reserved:
                    card.reserved_redemptions = max(0, card.reserved_redemptions - 1)
                    op.quota_reserved = False
                binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                if binding and binding.state == "reserved":
                    await self._release_binding(db, binding, "cancelled" if cancelled else "failed")
                await self._finish_hold(db, op)
                await self._release_guards(db, op.id)
                op.status = "cancelled" if cancelled else "failed"
                op.stage = "failed_after_old_release" if op.old_released else "cancelled" if cancelled else "failed"
                op.message = ("旧账号的本卡绑定已解除，新账号未加入；本次不扣成功次数。" if op.old_released else "") + str(message)[:700]
                op.finished_at, op.lease_owner, op.lease_until = get_now(), None, None
                await self._event(db, card.id, op.stage, {"message": op.message}, op.id)

    @staticmethod
    def _apply_waiting_user(op, message=None):
        """旧账号未能自动移出：交给用户自己退出工作区，不占用名额、不进人工队列。"""
        op.status, op.stage = WAITING_USER, "waiting_user_old_exit"
        op.message = message or "系统未能自动移出旧账号，请用旧账号登录后退出该工作区，再点“我已退出，继续”。"
        op.lease_owner, op.lease_until = None, None
        op.updated_at = get_now()

    @staticmethod
    def _apply_uncertain_invite_failure(op, message=None):
        """邀请未被官方名单证实：本次不算成功，释放名额，用户可重新发起。"""
        op.status, op.stage = "failed", "failed_invite_unconfirmed"
        op.message = message or "邀请未被工作区确认，本次未扣次数、名额已释放，请重新发起兑换或换绑。"
        op.finished_at, op.lease_owner, op.lease_until = get_now(), None, None

    async def _review(self, op_id, message):
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status not in ("completed", "failed", "cancelled"):
                    op.status, op.stage = "queued", "automatic_reconciliation"
                    op.message = (
                        "系统正在自动核验并重试："
                        + str(message or "上一次处理未完成")
                    )[:1000]
                    op.lease_owner = None
                    op.lease_until = get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                    op.updated_at = get_now()
                    await self._event(db, op.card_id, "automatic_retry_scheduled", {
                        "message": op.message,
                    }, op.id)

    async def _settle_or_wait_old(self, op_id):
        """旧账号移除后：已确认缺席则继续；仍在则转入用户自助退出。"""
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if op.status in ("completed", "failed", "cancelled"):
                return None
            old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
            team_id, email, account_id = (old.team_id, old.email, old.account_id) if old else (op.team_id, op.email, op.account_id)
        observed = await self.gateway.inspect(team_id, email) if team_id and email else {"success": False}
        # 只有在官方名单被完整读到、且确认旧账号缺席时，才可视为已移出。
        # 读取失败绝不能当成缺席，否则会把"读不到"误判为"已退出"。
        verified_absent = bool(observed.get("success") and observed.get("complete") is True
            and observed.get("absence_verified") is True and observed.get("present") is False
            and observed.get("account_id") == account_id)
        present = bool(observed.get("success") and observed.get("present"))
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status in ("completed", "failed", "cancelled"):
                    return None
                old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
                team = await db.get(Team, team_id) if team_id else None
                verified_absent = bool(verified_absent and team and team.account_id == account_id
                    and (not old or (old.team_id == team_id and old.account_id == account_id and old.email == email)))
                if not verified_absent:
                    # A provider read that is incomplete or still shows the
                    # member is an automatic retry case, not a manual task.
                    op.status, op.stage = "queued", "automatic_reconciliation"
                    op.message = "旧账号仍在或官方列表暂不可用，系统会自动继续清退"
                    op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                    await self._event(db, op.card_id, "automatic_retry_scheduled",
                        {"team_id": team_id, "email": email, "present": present}, op.id)
                    return False
                # 官方名单已确认旧账号不在：视为移除成功，继续换绑。
                if old and old.state != "removed":
                    old.remove_phase = "confirmed"
                    await self._release_binding(db, old, "user_self_exit", remote_removed=True)
                op.old_released, op.stage, op.message = True, "old_released", "旧账号已确认移出，正在处理新账号"
                op.status, op.lease_owner, op.lease_until = "queued", None, None
                await self._event(db, op.card_id, "member_self_exit_confirmed", {"binding_id": op.old_binding_id}, op.id)
        return True

    async def _select_target(self, op_id):
        from app.services.team import team_service
        from app.services.product_inventory import allowed_team_ids, workspace_policy_from_code
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            card = await db.get(RedemptionCode, op.card_id)
            await self._assert_usable(db, card)
            scope = allowed_team_ids(workspace_policy_from_code(card))
            if op.team_id:
                if scope is not None and op.team_id not in scope:
                    raise HTTPException(409, "目标 Team 不在该卡密允许的母号空间范围内")
                return
            old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
            # A rejected candidate rolls its transaction back and expires ORM objects.
            # Keep only immutable request identity for inspections between candidates.
            target_email = op.email
            old_team_id, old_email = (old.team_id, old.email) if old else (None, None)
            order_reservation = await self._initial_order_reservation(db, card)
            candidates = list((await db.scalars(select(Team).where(
                *([Team.id.in_(scope)] if scope is not None else []),
                Team.pool_type == "normal", warranty_seat_enabled_clause(card.seat_type),
                Team.status.in_(("active", "full")), Team.account_id.is_not(None),
                Team.identity_status != "invalid",
                Team.redemption_enabled.is_(True),
                or_(Team.expires_at.is_(None), Team.expires_at > get_now())
            ).order_by(Team.id))).all())
            if order_reservation is not None:
                candidates = [team for team in candidates if team.id == order_reservation.team_id]
            if candidates:
                # 先按官方真实可分配席位筛选，在有余量的母号之间随机分配，
                # 避免每次都固定撞同一个（可能已满的）母号；换绑原母号仍优先。
                pools = {pool.team_id: pool for pool in (await db.scalars(select(TeamSeatPool).where(
                    TeamSeatPool.team_id.in_([team.id for team in candidates]),
                    TeamSeatPool.seat_type == "premium"))).all()}
                eligible = [team for team in candidates
                            if _seat_available(team, pools.get(team.id), card.seat_type)]
                random.shuffle(eligible)
                ordered = [team for team in candidates if team.id == old_team_id]
                ordered += [team for team in eligible if team.id != old_team_id]
                # Existing authorized membership consumes no new physical seat.
                # Only inspect its recorded Team, not every full workspace.
                known_target_teams = set((await db.scalars(select(RedemptionRecord.team_id).where(
                    func.lower(RedemptionRecord.email) == target_email,
                    RedemptionRecord.status == "active"))).all())
                for team in candidates:
                    if (team not in ordered and team.id in known_target_teams
                            and await _protected(db, team.id, target_email)):
                        ordered.append(team)
                if order_reservation is not None:
                    ordered += [team for team in candidates if team not in ordered]
                candidates = ordered
            candidate_ids = [t.id for t in candidates]
        last_error = ("高级席位库存不足：没有可用的匹配质保席位"
                      if card.seat_type == "premium" else "没有可用的匹配质保席位")
        for team_id in candidate_ids:
            observed = await self.gateway.inspect(team_id, target_email)
            from app.services.team_rate_limit import is_rate_limited
            if is_rate_limited(observed):
                raise HTTPException(429, "上游接口限流（HTTP 429），本次兑换失败，预留次数已返还，请稍后重新兑换。")
            if not observed.get("success"):
                last_error = "无法核实目标工作区成员及邀请状态"
                continue
            if observed.get("anonymous_uid_unmatched"):
                last_error = "当前工作区无法将该邮箱匹配到官方 UID，请更换邮箱后重新兑换"
                continue
            old_observed = await self.gateway.inspect(team_id, old_email) if old_team_id == team_id else None
            try:
                async with self.Session() as db:
                    async with write_transaction(db):
                        op = await db.get(WarrantyOperation, op_id)
                        card = await db.get(RedemptionCode, op.card_id)
                        await self._assert_usable(db, card)
                        if op.cancel_requested or op.card_version != card.warranty_version:
                            raise HTTPException(409, "卡码规则或状态已变化")
                        team = await db.get(Team, team_id)
                        scope = allowed_team_ids(workspace_policy_from_code(card))
                        if scope is not None and team_id not in scope:
                            raise HTTPException(409, "目标 Team 不在该卡密允许的母号空间范围内")
                        if (not team or not team_warranty_enabled(team, card.seat_type)
                                or team.pool_type != "normal" or team.status not in ("active", "full")
                                or team_service._team_seat_unavailability(team)
                                or (team.expires_at is not None and team.expires_at <= get_now())):
                            raise HTTPException(409, "目标质保工作区已不可用")
                        order_reservation = await self._initial_order_reservation(db, card)
                        owns_order_seat = order_reservation is not None
                        if owns_order_seat and (order_reservation.team_id != team_id or op.old_binding_id):
                            raise HTTPException(409, "订单预留与本次兑换目标不一致")
                        if observed.get("account_id") and observed["account_id"] != team.account_id:
                            raise HTTPException(409, "工作区上游身份已变化")
                        old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
                        shared = await _protected(db, old.team_id, old.email, exclude_card_id=card.id) if old else False
                        if old and shared != op.shared_old:
                            raise HTTPException(409, "旧账号的其他授权已变化，需要重新确认")
                        existing = bool(observed.get("present"))
                        if existing:
                            if observed.get("seat_type", "standard") != op.seat_type:
                                raise HTTPException(409, "已有成员席位类型与卡码不符")
                            if not await _protected(db, team_id, op.email):
                                raise HTTPException(409, "该邮箱已有来源不明的成员身份，需要管理员核对")
                        transfer = bool(old and old.team_id == team_id and not shared
                            and old_observed and old_observed.get("success") and old_observed.get("present")
                            and old_observed.get("seat_type", old.seat_type) == op.seat_type)
                        if not existing:
                            live_count = observed.get("premium_count" if op.seat_type == "premium" else "standard_count")
                            if op.seat_type == "premium":
                                pool = await db.scalar(select(TeamSeatPool).where(
                                    TeamSeatPool.team_id == team_id, TeamSeatPool.seat_type == "premium"))
                                if not pool or not pool.enabled:
                                    raise HTTPException(409, "高级席位尚未启用")
                                occupied = max(pool.remote_member_count, live_count or 0)
                                limit = team_service._premium_policy_limit(team, pool)
                                if owns_order_seat and pool.reserved_count < 1:
                                    raise HTTPException(409, "订单高级席位预留计数异常")
                                if limit is None or occupied + pool.reserved_count - int(transfer) - int(owns_order_seat) >= limit:
                                    raise HTTPException(409, "高级席位库存不足")
                                if live_count is not None and live_count >= limit and not transfer:
                                    raise HTTPException(409, "官方高级席位已满")
                                # manual_limit 只是本地可售上限；官方可兑换席位为 0 时绝不能发邀请。
                                if not (transfer or owns_order_seat) and not _seat_available(team, pool, "premium"):
                                    raise HTTPException(409, "官方高级席位已无真实可分配名额")
                                if not owns_order_seat:
                                    pool.reserved_count += 1
                            else:
                                occupied = max(team.current_members or 0, live_count or 0)
                                if owns_order_seat and team.reserved_members < 1:
                                    raise HTTPException(409, "订单席位预留计数异常")
                                if occupied + team.reserved_members - int(transfer) - int(owns_order_seat) >= team.max_members:
                                    raise HTTPException(409, "目标Team已满")
                                if live_count is not None and live_count >= team.max_members and not transfer:
                                    raise HTTPException(409, "官方Team席位已满")
                                if not owns_order_seat:
                                    team.reserved_members += 1
                        if not existing or owns_order_seat:
                            hold = await db.scalar(select(WarrantySeatHold).where(WarrantySeatHold.operation_id == op.id))
                            if hold is None:
                                hold = WarrantySeatHold(operation_id=op.id, team_id=team_id, seat_type=op.seat_type)
                                db.add(hold)
                            elif hold.state != "released":
                                raise HTTPException(409, "前一次席位预留尚未解除")
                            hold.team_id, hold.seat_type = team_id, op.seat_type
                            hold.state = "order_reserved" if owns_order_seat else "transfer" if transfer else "reserved"
                            hold.transfer_binding_id = old.id if transfer else None
                        await _acquire_member(db, team, op.email, op.id, "invite")
                        op.team_id, op.account_id, op.target_was_present = team_id, team.account_id, existing
                        op.stage, op.message = "preflight", "目标席位已预留，正在核对旧绑定"
                        if existing:
                            op.invite_phase, op.remote_status = "accepted", observed.get("status", "joined")
                        binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                        if binding:
                            binding.team_id, binding.account_id = team_id, team.account_id
                        await self._event(db, card.id, "seat_prepared", {"team_id": team_id, "shared_target": existing, "transfer": transfer}, op.id)
                        return
            except HTTPException as exc:
                last_error = str(exc.detail)
                if "卡码" in last_error or "重新确认" in last_error:
                    raise
        raise HTTPException(409, last_error)

    async def _confirm_removal(self, binding_id, owner):
        """Only re-read a DELETE whose completed response was durably recorded."""
        async with self.Session() as db:
            binding = await db.get(WarrantyBinding, binding_id)
            if not binding or binding.state == "removed":
                return True
            if binding.remove_phase != "confirming":
                return False
            events = (await db.scalars(select(WarrantyEvent).where(
                WarrantyEvent.operation_id == owner,
                WarrantyEvent.kind == "removal_response_completed"
            ).order_by(WarrantyEvent.id.desc()))).all()
            evidence = next((value for row in events
                if (value := json.loads(row.detail_json)).get("binding_id") == binding_id), None)
            team = await db.get(Team, binding.team_id)
            guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email))
            if (not evidence or evidence.get("status_code") not in (200, 204)
                    or evidence.get("binding_version") != binding.version
                    or evidence.get("account_id") != binding.account_id
                    or evidence.get("team_id") != binding.team_id or evidence.get("email") != binding.email
                    or not team or team.account_id != binding.account_id
                    or not guard or guard.owner != owner or guard.phase != "confirming"):
                return False
        observed = await self.gateway.verify_removal(evidence)
        if (not observed.get("success") or observed.get("complete") is not True
                or observed.get("present") is not False or observed.get("account_id") != evidence["account_id"]):
            return False
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if binding and binding.state == "removed":
                    return True
                team = await db.get(Team, evidence["team_id"])
                guard = await db.get(WarrantyMemberGuard, digest(evidence["account_id"] + "\n" + evidence["email"]))
                op = await db.get(WarrantyOperation, owner)
                if (not binding or binding.remove_phase != "confirming"
                        or binding.version != evidence["binding_version"]
                        or binding.account_id != evidence["account_id"] or binding.email != evidence["email"]
                        or binding.team_id != evidence["team_id"]
                        or not team or team.account_id != evidence["account_id"]
                        or not op or op.card_id != binding.card_id
                        or not guard or guard.owner != owner or guard.phase != "confirming"):
                    return False
                # A completed removal can settle during closure, but the normal
                # invite path still checks the card version and live entitlement.
                binding.remove_phase, binding.last_error = "confirmed", None
                await self._release_binding(db, binding, evidence["reason"], remote_removed=True)
                guard.owner, guard.phase, guard.lease_until = None, "idle", None
                if op.old_binding_id == binding.id:
                    op.old_released = True
                await self._event(db, binding.card_id, "removal_visibility_confirmed", {
                    "binding_id": binding.id, "response_evidence": evidence,
                }, owner)
                return True

    async def _reconcile_uncertain_removal(self, binding_id, owner):
        """Resolve an unknown delete without asking an administrator.

        A complete official absence means the delete already took effect and
        only local bookkeeping remains. If the member is still present, clear
        the stale fence and let the normal removal path retry once. Incomplete
        provider reads leave the operation queued for the next automatic pass.
        """
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if not binding or binding.state == "removed":
                    return True
                if binding.remove_phase not in ("uncertain", "confirming"):
                    return False
                team = await db.get(Team, binding.team_id)
                operation = await db.get(WarrantyOperation, owner)
                if (not team or team.account_id != binding.account_id or not operation
                        or operation.card_id != binding.card_id or operation.status in SETTLED_OPERATIONS):
                    return False
                try:
                    guard = await _acquire_member(db, team, binding.email, owner, "remove")
                except HTTPException:
                    return False
                guard.phase = "uncertain"
                team_id, email, account_id = binding.team_id, binding.email, binding.account_id
                snapshot = (binding.version, binding.card_id, guard.version, operation.lease_owner)
        try:
            observed = await self.gateway.inspect(team_id, email)
        except Exception:
            return False
        if not (
            observed.get("success")
            and observed.get("complete") is True
            and observed.get("account_id") == account_id
        ):
            return False
        present = observed.get("present") is True
        if not present and not (observed.get("present") is False and observed.get("absence_verified") is True):
            return False
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if not binding or binding.state == "removed":
                    return True
                team = await db.get(Team, team_id)
                guard = await db.get(WarrantyMemberGuard, digest(account_id + "\n" + email))
                op = await db.get(WarrantyOperation, owner)
                if (binding.remove_phase not in ("uncertain", "confirming")
                        or (binding.team_id, binding.email, binding.account_id) != (team_id, email, account_id)
                        or not team or team.account_id != account_id
                        or not guard or guard.owner != owner or guard.phase != "uncertain"
                        or not op or op.card_id != binding.card_id or op.status in SETTLED_OPERATIONS
                        or (binding.version, binding.card_id, guard.version, op.lease_owner) != snapshot):
                    return False
                if present:
                    binding.remove_phase = "none"
                    binding.last_error = "官方仍显示成员在场，系统将自动重试清退"
                    guard.owner, guard.phase, guard.lease_until = None, "idle", None
                    await self._event(db, binding.card_id, "automatic_retry_scheduled", {
                        "binding_id": binding.id,
                        "reason": "member_still_present_after_unknown_removal",
                    }, owner)
                    return "retry"
                binding.remove_phase, binding.last_error = "confirmed", None
                # This binding was counted locally when the invitation was
                # committed. The complete absence snapshot therefore settles
                # the remote removal and releases that local occupancy once.
                await self._release_binding(db, binding, "automatic_removal_confirmed", remote_removed=True)
                mapping = await db.scalar(select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == binding.team_id,
                    TeamEmailMapping.email == binding.email,
                ))
                if mapping:
                    mapping.status, mapping.updated_at = "removed", get_now()
                guard.owner, guard.phase, guard.lease_until = None, "idle", None
                if op and op.old_binding_id == binding.id:
                    op.old_released = True
                await self._event(db, binding.card_id, "removal_visibility_confirmed", {
                    "binding_id": binding.id,
                    "automatic": True,
                }, owner)
        return True

    async def _remove_binding(self, binding_id, owner, *, reason, expected_shared=None,
                              expected_card_version=None, expected_binding_version=None):
        """Release only this grant; remove remotely only after shared-rights check."""
        # Terminal workspaces cannot supply a removal-visibility snapshot.
        # Resolve their existing grant before dispatching confirmation retries.
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if not binding or binding.state == "removed":
                    return True
                team = await db.get(Team, binding.team_id) if binding.team_id else None
                if team is not None and team.status == "deleted":
                    op = await db.get(WarrantyOperation, owner)
                    guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email))
                    if (not team.account_id or team.account_id != binding.account_id
                            or not op or op.card_id != binding.card_id or op.status in SETTLED_OPERATIONS
                            or binding.remove_phase == "sending"
                            or (guard and guard.phase != "idle" and (guard.owner != owner or guard.phase == "sending"))):
                        return False
                    if expected_card_version is not None:
                        card = await db.get(RedemptionCode, binding.card_id)
                        await self._assert_usable(db, card)
                        if (card.warranty_version != expected_card_version or op.cancel_requested
                                or binding.version != expected_binding_version):
                            raise HTTPException(409, "卡码或旧绑定已变化，请重新确认")
                    binding.remove_phase, binding.last_error = "confirmed", None
                    await self._release_binding(db, binding, reason, remote_removed=True)
                    if guard and guard.owner == owner:
                        guard.owner, guard.phase, guard.lease_until = None, "idle", None
                    if op.old_binding_id == binding.id:
                        op.old_released = True
                    await self._event(db, binding.card_id, "member_removed_team_deleted", {
                        "binding_id": binding.id, "binding_version": binding.version,
                        "team_id": team.id, "reason": reason}, owner)
                    return True
        async with self.Session() as db:
            binding = await db.get(WarrantyBinding, binding_id)
            confirming = binding is not None and binding.remove_phase == "confirming"
            uncertain = binding is not None and binding.remove_phase == "uncertain"
        if confirming:
            if await self._confirm_removal(binding_id, owner):
                return True
            async with self.Session() as db:
                operation = await db.get(WarrantyOperation, owner)
                # Replacement must retain the exact UID/response journal
                # check. Irreversible closure can reconcile full-list absence.
                if not operation or operation.kind != "close":
                    return False
        if confirming or uncertain:
            reconciled = await self._reconcile_uncertain_removal(binding_id, owner)
            if reconciled == "retry":
                return await self._remove_binding(
                    binding_id,
                    owner,
                    reason=reason,
                    expected_shared=expected_shared,
                    expected_card_version=expected_card_version,
                    expected_binding_version=expected_binding_version,
                )
            return bool(reconciled)
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if not binding or binding.state == "removed":
                    return True
                if binding.remove_phase in UNSETTLED_REMOVALS:
                    return False
                team = await db.get(Team, binding.team_id) if binding.team_id else None
                if team is not None and team.status == "deleted":
                    return False  # Changed since the guarded terminal check; retry it.
                if not team or not team.account_id or team.account_id != binding.account_id:
                    binding.last_error = "工作区上游身份与原绑定不一致，需要管理员核对"
                    return False
                if expected_card_version is not None:
                    card = await db.get(RedemptionCode, binding.card_id)
                    operation = await db.get(WarrantyOperation, owner)
                    await self._assert_usable(db, card)
                    if (card.warranty_version != expected_card_version or not operation or operation.cancel_requested
                            or binding.version != expected_binding_version):
                        raise HTTPException(409, "卡码或旧绑定已变化，请重新确认")
                shared = await _protected(db, binding.team_id, binding.email, exclude_card_id=binding.card_id)
                if expected_shared is not None and shared != expected_shared:
                    raise HTTPException(409, "旧账号的其他授权变化，请重新确认")
                if shared:
                    binding.remove_phase = "shared_retained"
                    await self._release_binding(db, binding, reason)
                    await self._event(db, binding.card_id, "grant_released_shared", {"binding_id": binding.id}, owner)
                    return True
                team = await db.get(Team, binding.team_id) if binding.team_id else None
                if not team or not team.account_id or team.account_id != binding.account_id:
                    binding.last_error = "工作区上游身份与原绑定不一致，需要管理员核对"
                    return False
                row = await _acquire_member(db, team, binding.email, owner, "remove")
                row.phase = "sending"
                binding.remove_phase = "sending"
                binding.remove_attempts = (binding.remove_attempts or 0) + 1
                binding.last_error = None
                team_id, email, account_id, binding_version = team.id, binding.email, binding.account_id, binding.version
        try:
            with remote_action_context(owner, account_id):
                result = await self.gateway.remove(team_id, email)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            result = {"success": False, "uncertain": True}
        confirming = False
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                team = await db.get(Team, team_id)
                guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + email))
                evidence = result.get("removal_evidence")
                if (result.get("request_settled") is True and isinstance(evidence, dict)
                        and evidence.get("status_code") in (200, 204)
                        and evidence.get("account_id") == account_id and evidence.get("team_id") == team_id
                        and evidence.get("email") == email and evidence.get("target") in ("member", "invite")
                        and (evidence["target"] == "invite" or evidence.get("user_id"))
                        and binding.version == binding_version and binding.account_id == account_id
                        and binding.email == email and binding.team_id == team_id and binding.remove_phase == "sending"
                        and guard and guard.owner == owner and guard.phase == "sending"):
                    # Persist the response before any visibility read. A crash
                    # before this commit remains genuinely uncertain and fenced.
                    await self._event(db, binding.card_id, "removal_response_completed", {
                        **evidence, "binding_id": binding.id, "binding_version": binding.version, "reason": reason,
                    }, owner)
                    binding.remove_phase = guard.phase = "confirming"
                    binding.last_error = "删除请求已成功结束，等待旧账号移除结果同步"
                    confirming = True
                elif result.get("success"):
                    binding.remove_phase = "confirmed"
                    binding.last_error = None
                    await self._release_binding(db, binding, reason, remote_removed=True)
                    if guard and guard.owner == owner:
                        guard.owner, guard.phase, guard.lease_until = None, "idle", None
                    await self._event(db, binding.card_id, "member_removed", {"binding_id": binding.id}, owner)
                    return True
                elif _definite_failure(result):
                    binding.remove_phase = "none"
                    binding.last_error = str(result.get("error") or "移除未完成，系统将自动重试")[:1000]
                    await self._event(db, binding.card_id, "member_removal_failed", {
                        "binding_id": binding.id, "team_id": team_id, "email": email,
                        "error_code": result.get("error_code"), "status_code": result.get("status_code"),
                        "reason": binding.last_error, "automatic_retry": True,
                    }, owner)
                    if guard and guard.owner == owner:
                        guard.owner, guard.phase, guard.lease_until = None, "idle", None
                else:
                    binding.remove_phase = "uncertain"
                    binding.last_error = "移除请求结果未知；需核实原请求已结束及官方成员状态"
                    if guard and guard.owner == owner:
                        guard.phase = "uncertain"
        if confirming:
            return await self._confirm_removal(binding_id, owner)
        return False

    async def _release_old(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if not op.old_binding_id or op.old_released:
                return True
            card = await db.get(RedemptionCode, op.card_id)
            await self._assert_usable(db, card)
            old = await db.get(WarrantyBinding, op.old_binding_id)
            shared = await _protected(db, old.team_id, old.email, exclude_card_id=card.id)
            if shared != op.shared_old:
                raise HTTPException(409, "旧账号的其他授权变化，请重新确认")
        subject = json.loads(op.confirmation_json)["subject"]
        ok = await self._remove_binding(op.old_binding_id, op.id, reason="user_replaced",
            expected_shared=op.shared_old, expected_card_version=op.card_version,
            expected_binding_version=subject["old_version"])
        old_phase = None
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                old = await db.get(WarrantyBinding, op.old_binding_id)
                old_phase = old.remove_phase
                if ok:
                    op.old_released, op.stage, op.message = True, "old_released", "旧账号的本卡绑定已解除，正在处理新账号"
                elif old.remove_phase == "confirming":
                    # 删除请求已有明确完成响应，只差可见性同步：由后台自动复核后继续，
                    # 不需要管理员。
                    op.status, op.stage, op.message = "queued", "awaiting_removal_visibility", "等待旧账号移除结果同步，确认后自动继续换绑；未邀请新账号"
                    op.lease_owner, op.lease_until = None, None
                else:
                    # 目标邀请尚未发出；旧账号的授权变化不应阻止失败操作释放名额。
                    if op.target_was_present:
                        op.invite_phase = "none"
        if ok:
            return True
        if old_phase == "confirming":
            # 下一次 tick 会自动调用 _confirm_removal 严格复核后继续。
            return False
        if old_phase == "none":
            await self._failure(op_id, "官方未接受旧账号清退，本次换绑失败，预留次数已返还；原绑定保留，请稍后重试")
        else:
            await self._review(op_id, "旧账号清退响应尚未确认，正在自动核对；未邀请新账号")
        return False

    async def _invite_new(self, op_id):
        from app.services.team import team_service
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if op.invite_phase == "accepted":
                return True
            if op.invite_phase in ("sending", "uncertain"):
                return False
            team_id, email = op.team_id, op.email
            op_seat_type = op.seat_type
        observed = await self.gateway.inspect(team_id, email)
        if not observed.get("success"):
            from app.services.team_rate_limit import is_rate_limited
            if is_rate_limited(observed):
                async with self.Session() as db:
                    async with write_transaction(db):
                        current = await db.get(WarrantyOperation, op_id)
                        if current.status in SETTLED_OPERATIONS or current.invite_phase != "none":
                            return False
                        current.invite_phase = "rejected"
                await self._fail_rate_limited(op_id, observed)
                return False
            raise HTTPException(409, "邀请前无法核实官方席位，未发送新邀请")
        if observed.get("present"):
            raise HTTPException(409, "目标账号的成员状态发生变化，需要重新核对")
        # Live official-seat gate for NEW invites (add or replace): never invite
        # into a workspace with no genuinely free official seat — including a
        # same-team replace, because once the provider holds the freed seat
        # (``held``) a new invite silently expands (and bills) the subscription
        # and the newcomer never lands. Only an order-reserved, already-paid seat
        # is exempt.
        async with self.Session() as _db:
            _op = await _db.get(WarrantyOperation, op_id)
            owns_order_seat = (await self._initial_order_reservation(_db, await _db.get(RedemptionCode, _op.card_id))) is not None
        if not owns_order_seat:
            live_fn = getattr(self.gateway, "live_seat_available", None)
            live = await live_fn(team_id, op_seat_type) if live_fn else None
            if live is False:
                raise HTTPException(409, "官方已无真实可分配席位，未发送邀请")
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                card = await db.get(RedemptionCode, op.card_id)
                await self._assert_usable(db, card)
                if op.cancel_requested or op.card_version != card.warranty_version:
                    raise HTTPException(409, "卡码状态已变化，停止邀请")
                # Another worker may have completed its send while this worker
                # was awaiting the read above. Recheck inside the sending fence.
                if op.invite_phase == "accepted":
                    return True
                if op.invite_phase != "none" or op.status not in ACTIVE_OPERATIONS:
                    return False
                team = await db.get(Team, op.team_id)
                if not team or team.account_id != op.account_id:
                    raise HTTPException(409, "工作区上游身份已变化，停止邀请")
                unavailable = team_service._team_seat_unavailability(team)
                if (team.pool_type != "normal" or unavailable
                        or not team_warranty_enabled(team, op.seat_type)):
                    raise HTTPException(409, (unavailable or {}).get("reason") or "目标质保工作区已停止兑换")
                count = observed.get("premium_count" if op.seat_type == "premium" else "standard_count")
                if op.seat_type == "premium":
                    pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == team.id, TeamSeatPool.seat_type == "premium"))
                    limit = team_service._premium_policy_limit(team, pool)
                    if not pool or not pool.enabled or limit is None or (count is not None and count >= limit):
                        raise HTTPException(409, "官方高级席位已满，未发送邀请")
                elif count is not None and count >= team.max_members:
                    raise HTTPException(409, "官方Team已满，未发送邀请")
                if not op.binding_id:
                    binding = WarrantyBinding(card_id=card.id, slot_no=op.slot_no, email=op.email,
                        team_id=team.id, account_id=team.account_id, seat_type=op.seat_type,
                        operation_id=op.id, state="reserved")
                    db.add(binding)
                    await db.flush()
                    op.binding_id = binding.id
                guard = await db.get(WarrantyMemberGuard, digest(team.account_id + "\n" + op.email))
                if not guard or guard.owner != op.id or guard.phase != "held":
                    raise HTTPException(409, "新账号成员操作仍在核查")
                guard.phase = "sending"
                op.invite_phase, op.stage, op.message = "sending", "inviting", "正在向新账号发送邀请"
                await self._event(db, card.id, "invite_sending", {"team_id": team.id, "binding_id": op.binding_id}, op.id)
        try:
            with remote_action_context(op_id, op.account_id):
                result = await self.gateway.invite(team_id, email, op.seat_type)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            result = {"success": False, "uncertain": True}
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                team = await db.get(Team, team_id)
                guard = await db.get(WarrantyMemberGuard, digest(op.account_id + "\n" + email))
                # A read-only reconciler can settle this exact invitation while
                # its original HTTP response is still returning. A late response
                # must not reopen a committed/cancelled task or another fence.
                if op.status in ("completed", "failed", "cancelled"):
                    return op.status == "completed"
                if op.invite_phase == "accepted":
                    return True
                if (op.invite_phase not in ("sending", "uncertain")
                        or not guard or guard.owner != op.id or guard.phase not in ("sending", "uncertain")):
                    return False
                await self._event(db, op.card_id, "invite_response", {
                    "team_id": team_id, "email": email, "success": bool(result.get("success")),
                    "status_code": result.get("status_code"), "error_code": result.get("error_code"),
                    "uncertain": bool(result.get("uncertain")), "retry_after": result.get("retry_after"),
                }, op.id)
                if result.get("success"):
                    op.invite_phase, op.remote_status = "accepted", result.get("status", "invited")
                    if guard and guard.owner == op.id:
                        guard.phase = "held"
                    op.message = "官方邀请已确认，正在记录绑定"
                    return True
                if _definite_failure(result):
                    op.invite_phase = "rejected"
                    if guard and guard.owner == op.id:
                        guard.phase = "held"
                else:
                    # Unknown outcomes remain protected until complete matching evidence is available.
                    op.invite_phase, op.status, op.stage = "uncertain", "queued", "awaiting_invite_visibility"
                    op.message = "正在核实邀请是否已进入工作区；稍后自动重试，无需人工处理"
                    op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                    if guard and guard.owner == op.id:
                        guard.phase = "uncertain"
        from app.services.team_rate_limit import is_rate_limited
        if is_rate_limited(result) and not result.get("uncertain"):
            await self._fail_rate_limited(op_id, result)
        elif _definite_failure(result):
            await self._failure(op_id, "新账号邀请被明确拒绝")
        return False

    async def _fail_rate_limited(self, op_id, result):
        """An explicit rejection releases this attempt without modifying the Team."""
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status in SETTLED_OPERATIONS or op.invite_phase != "rejected":
                    return False
                await self._event(db, op.card_id, "rate_limit_failed",
                    {"team_id": op.team_id, "status_code": 429,
                     "error_code": result.get("error_code"), "team_status_changed": False}, op.id)
        await self._failure(op_id, "上游接口限流（HTTP 429），本次兑换失败，预留次数已返还，请稍后重新兑换")
        return False

    async def _commit_grant(self, op_id):
        needs_close = False
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status == "completed":
                    return True
                card = await db.get(RedemptionCode, op.card_id)
                allocation = None
                order_unavailable = False
                try:
                    allocation = await self._agent_allocation(db, card)
                except HTTPException:
                    order_unavailable = True
                if order_unavailable or card.warranty_state in TERMINAL or expired(card) or op.cancel_requested or card.status in ("destroyed", "expired"):
                    op.cancel_requested, op.stage, op.message = True, "closing", "卡码已失效，已确认的邀请转入清退"
                    needs_close = True
                elif op.card_version != card.warranty_version:
                    op.cancel_requested, op.stage = True, "closing"
                    # Policy edits invalidate old intent, not the whole card.
                elif op.invite_phase == "accepted" and op.quota_reserved:
                    team = await db.get(Team, op.team_id)
                    if not team or team.account_id != op.account_id:
                        op.status, op.stage = "queued", "automatic_reconciliation"
                        op.message = "工作区身份已变化，系统会自动重新核验；无需管理员操作"
                        op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                        return False
                    guard = await db.get(WarrantyMemberGuard, digest(op.account_id + "\n" + op.email))
                    if not guard or guard.owner != op.id or guard.phase != "held":
                        op.status, op.stage = "queued", "automatic_reconciliation"
                        op.message = "成员锁状态正在自动修复并重新核验；无需管理员操作"
                        op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                        return False
                    binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                    if not binding:
                        binding = WarrantyBinding(card_id=card.id, slot_no=op.slot_no, email=op.email,
                            team_id=team.id, account_id=team.account_id, seat_type=op.seat_type, operation_id=op.id)
                        db.add(binding)
                        await db.flush()
                        op.binding_id = binding.id
                    binding.team_id, binding.account_id = team.id, team.account_id
                    binding.state = "joined" if op.remote_status == "joined" else "invited"
                    now = get_now()
                    if not card.warranty_started_at:
                        card.warranty_started_at = now
                        card.warranty_deadline = now + timedelta(hours=card.warranty_duration_hours)
                    card.warranty_state = "active"
                    card.warranty_expires_at = card.absolute_expires_at = card.valid_until_at = card.warranty_deadline
                    card.used_redemptions = (card.used_redemptions or 0) + 1
                    card.reserved_redemptions = max(0, card.reserved_redemptions - 1)
                    card.used_at = card.used_at or now
                    card.used_by_email, card.used_team_id, card.status = op.email, team.id, "used"
                    if allocation is not None and allocation.status == "allocated":
                        allocation.status, allocation.redeemed_at = "redeemed", now
                    record = RedemptionRecord(email=op.email, code=card.code, team_id=team.id, account_id=team.account_id,
                        status="active", seat_type=op.seat_type, is_warranty_redemption=True, redeemed_at=now)
                    db.add(record)
                    await db.flush()
                    binding.record_id = record.id
                    mapping = await db.scalar(select(TeamEmailMapping).where(TeamEmailMapping.team_id == team.id, TeamEmailMapping.email == op.email))
                    already_counted = bool(mapping and mapping.status in ("invited", "joined"))
                    if not mapping:
                        mapping = TeamEmailMapping(team_id=team.id, email=op.email, source="multi_warranty", is_admin_invited=False)
                        db.add(mapping)
                    mapping.status, mapping.seat_type = binding.state, "prolite" if op.seat_type == "premium" else "default"
                    mapping.last_seen_at = now
                    await self._finish_hold(db, op, consumed=True, already_counted=already_counted)
                    await self._release_guards(db, op.id)
                    op.quota_reserved, op.status, op.stage = False, "completed", "completed"
                    op.message = "邀请已发送，待接受" if binding.state == "invited" else "新账号已绑定"
                    op.finished_at, op.lease_owner, op.lease_until = now, None, None
                    await self._event(db, card.id, "binding_committed", {"binding_id": binding.id, "used_redemptions": card.used_redemptions}, op.id)
                    return True
        if needs_close:
            async with self.Session() as db:
                card = await db.get(RedemptionCode, op.card_id)
                await self.close(db, card, "expired" if expired(card) else card.warranty_close_reason or "manual")
        await self._terminate_operation(op_id)
        return False

    async def _reconcile(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if op.invite_phase not in ("sending", "uncertain"):
                return op.invite_phase == "accepted"
            if not op.team_id:
                return False
        result = await self.gateway.inspect(op.team_id, op.email)
        # An email-only request cannot be safely attached to an anonymous
        # provider row. Release it immediately instead of waiting for the
        # generic uncertainty timeout.
        if (result.get("success") and result.get("complete") is True
                and result.get("account_id") == op.account_id
                and result.get("anonymous_uid_unmatched")):
            await self._fail_uncertain_invite(op_id, observed=result, force=True)
            return False
        # Positive matching membership can settle a lost invitation response.
        # A single absence can never prove that an invitation will not arrive.
        if (not result.get("success") or not result.get("present") or result.get("seat_type", "standard") != op.seat_type
                or (result.get("account_id") and result["account_id"] != op.account_id)):
            return False
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.invite_phase not in ("sending", "uncertain"):
                    return op.invite_phase == "accepted"
                op.invite_phase, op.remote_status = "accepted", result.get("status", "invited")
                team = await db.get(Team, op.team_id)
                guard = await db.get(WarrantyMemberGuard, digest(op.account_id + "\n" + op.email))
                if guard and guard.owner == op.id:
                    guard.phase = "held"
                await self._event(db, op.card_id, "invite_reconciled", {"present": True}, op.id)
        return True

    async def _uncertain_invite_expired(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            started = op.created_at
        return bool(started and (get_now() - started).total_seconds() >= INVITE_UNCERTAIN_MAX_SECONDS)

    async def _fail_uncertain_invite(self, op_id, *, observed=None, force=False):
        """Release an unconfirmed invite only with complete provider evidence."""
        async with self.Session() as db:
            original = await db.get(WarrantyOperation, op_id)
            if not original or original.status in SETTLED_OPERATIONS or original.invite_phase not in ("sending", "uncertain"):
                return False
            team_id, email, account_id = original.team_id, original.email, original.account_id
            aged = bool(original.created_at and
                (get_now() - original.created_at).total_seconds() >= INVITE_UNCERTAIN_MAX_SECONDS)
            # An explicit cancellation is already an operator/user decision.
            # Once the provider confirms the target is absent, waiting for the
            # normal uncertainty grace period only leaves a quota reservation
            # and queue entry stuck for no safety benefit.
            cancellation_requested = bool(original.cancel_requested)
        observed = observed or {}
        if observed == {} and (force or aged or cancellation_requested) and team_id and email:
            try:
                observed = await self.gateway.inspect(team_id, email)
            except Exception:
                pass
        anonymous_uid_unmatched = bool(
            observed.get("success")
            and observed.get("complete") is True
            and observed.get("anonymous_uid_unmatched")
        )
        verified_absent = bool(
            observed.get("success")
            and observed.get("complete") is True
            and observed.get("account_id") == account_id
            and (
                (
                    observed.get("present") is False
                    and observed.get("absence_verified") is True
                )
                or anonymous_uid_unmatched
            )
        )
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status in SETTLED_OPERATIONS or op.invite_phase not in ("sending", "uncertain"):
                    return False
                team = await db.get(Team, team_id) if team_id else None
                verified_absent = bool(verified_absent and team and team.account_id == account_id
                    and op.team_id == team_id and op.account_id == account_id and op.email == email)
                if not verified_absent:
                    op.status, op.stage = "queued", "awaiting_invite_visibility"
                    op.message = "邀请结果尚未可靠核实，系统会继续自动核查；不会重复邀请或恢复已成功的次数"
                    op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=60)
                    return False
                card = await db.get(RedemptionCode, op.card_id)
                if op.quota_reserved:
                    card.reserved_redemptions = max(0, card.reserved_redemptions - 1)
                    op.quota_reserved = False
                binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                if binding and binding.state == "reserved":
                    await self._release_binding(
                        db,
                        binding,
                        "anonymous_uid_unmatched" if anonymous_uid_unmatched else "invite_unconfirmed",
                    )
                await self._finish_hold(db, op)
                op.invite_phase = "settled"
                self._apply_uncertain_invite_failure(op)
                if anonymous_uid_unmatched:
                    op.stage = "failed_anonymous_uid_unmatched"
                    op.message = "官方成员名单未提供可匹配的 UID，本次未扣次数、名额已释放，请更换邮箱后重新兑换。"
                    event_kind = "anonymous_uid_unmatched_released"
                else:
                    op.message = "邀请未被工作区确认，本次未扣次数、名额已释放，请在页面重新发起兑换或换绑。"
                    event_kind = "invite_unconfirmed_failed"
                await self._release_guards(db, op.id, include_uncertain=True)
                await self._event(db, card.id, event_kind, {
                    "message": op.message,
                    "anonymous_uid_unmatched": anonymous_uid_unmatched,
                }, op.id)
                return True

    async def _terminate_operation(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
            confirming_id = old.id if old and old.remove_phase == "confirming" else None
        if confirming_id:
            await self._confirm_removal(confirming_id, op_id)
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if op.status in ("completed", "failed", "cancelled"):
                return True
            old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
            if old and old.remove_phase in UNSETTLED_REMOVALS:
                await self._review(op_id, "卡码已停止授权，旧成员移除结果仍待核查")
                return False
            phase = op.invite_phase
        if phase in ("sending", "uncertain") and not await self._reconcile(op_id):
            await self._fail_uncertain_invite(op_id)
            return False
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            binding_id = op.binding_id
            accepted = op.invite_phase == "accepted"
            existing = op.target_was_present
            if accepted and not binding_id and not existing:
                async with write_transaction(db):
                    op = await db.get(WarrantyOperation, op_id)
                    team = await db.get(Team, op.team_id)
                    binding = WarrantyBinding(card_id=op.card_id, slot_no=op.slot_no, email=op.email,
                        team_id=op.team_id, account_id=op.account_id, seat_type=op.seat_type, operation_id=op.id, state="reserved")
                    db.add(binding)
                    await db.flush()
                    op.binding_id, binding_id = binding.id, binding.id
        if accepted and binding_id:
            if existing:
                # Nothing was invited by this operation. Release only its new grant.
                async with self.Session() as db:
                    async with write_transaction(db):
                        binding = await db.get(WarrantyBinding, binding_id)
                        await self._release_binding(db, binding, "operation_terminated")
            elif not await self._remove_binding(binding_id, op_id, reason="operation_terminated"):
                await self._review(op_id, "已确认的新邀请清退未完成，卡码不会恢复")
                return False
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                # Clear the sending marker only after remote effect is settled.
                op.invite_phase = "settled"
        await self._failure(op_id, "操作已终止；本次未计成功次数", cancelled=True)
        return True

    async def _process_close(self, op_id):
        async with self.Session() as db:
            close_op = await db.get(WarrantyOperation, op_id)
            pending = list((await db.scalars(select(WarrantyOperation.id).where(
                WarrantyOperation.card_id == close_op.card_id, WarrantyOperation.kind != "close",
                WarrantyOperation.status.in_(OPEN_OPERATIONS)))).all())
        incomplete = []
        for pending_id in pending:
            try:
                if not await self._terminate_operation(pending_id):
                    incomplete.append(pending_id)
            except HTTPException:
                incomplete.append(pending_id)
        async with self.Session() as db:
            bindings = list((await db.scalars(select(WarrantyBinding.id).where(
                WarrantyBinding.card_id == close_op.card_id, WarrantyBinding.state != "removed"))).all())
        for binding_id in bindings:
            try:
                if not await self._remove_binding(binding_id, op_id, reason="card_destroyed"):
                    incomplete.append(binding_id)
            except HTTPException:
                incomplete.append(binding_id)
        if incomplete:
            await self._review(op_id, "卡码已失效；已处理可确认的账号，另有成员或请求待核查")
            return
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                card = await db.get(RedemptionCode, op.card_id)
                live = await db.scalar(select(WarrantyBinding.id).where(WarrantyBinding.card_id == card.id, WarrantyBinding.state != "removed").limit(1))
                unsettled = await db.scalar(select(WarrantyOperation.id).where(WarrantyOperation.card_id == card.id,
                    WarrantyOperation.kind != "close", WarrantyOperation.status.in_(OPEN_OPERATIONS)).limit(1))
                if live or unsettled:
                    return
                allocation = await self._agent_allocation(db, card, require_active=False)
                reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
                if reservation is not None:
                    if reservation.status == "reserved":
                        from app.services.seat_inventory import seat_inventory_service
                        released = await seat_inventory_service.release_reservation(db, reservation,
                            status="expired_unredeemed", reason="multi_warranty_closed")
                        if not released:
                            op.status, op.stage, op.message = "review", "needs_review", "订单预留释放仍待核对"
                            op.lease_until = get_now() + timedelta(seconds=60)
                            return
                    elif reservation.status == "redeemed":
                        # Actual member accounting was released by the verified
                        # binding cleanup above; do not decrement it a second time.
                        reservation.status, reservation.released_at = "expired_redeemed", get_now()
                        reservation.release_reason = "multi_warranty_closed"
                if allocation is not None and allocation.status in ("allocated", "redeemed"):
                    allocation.status = "expired_redeemed" if card.used_redemptions or allocation.redeemed_at else "expired_unredeemed"
                card.warranty_state, card.status, card.warranty_closed_at = "destroyed", "destroyed", get_now()
                op.status, op.stage, op.message = "completed", "destroyed", "卡码已销毁，本卡授权已全部解除"
                op.finished_at, op.lease_owner, op.lease_until = get_now(), None, None
                await self._release_guards(db, op.id)
                await self._event(db, card.id, "card_destroyed", {}, op.id)

    async def process(self, operation_id):
        lease = secrets.token_hex(16)
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, operation_id)
                if not op or op.status in ("completed", "failed", "cancelled"):
                    return
                if op.lease_until and op.lease_until > get_now():
                    return
                from app.services.redemption_dispatch import execution_available, is_next
                if op.kind != "close" and not await is_next(db, "warranty", operation_id):
                    return
                result = await db.execute(update(WarrantyOperation).where(WarrantyOperation.id == operation_id,
                    WarrantyOperation.status.in_(ACTIVE_OPERATIONS),
                    or_(WarrantyOperation.lease_until.is_(None), WarrantyOperation.lease_until <= get_now()),
                    execution_available() if op.kind != "close" else True,
                ).values(status="running", lease_owner=lease, lease_until=get_now() + timedelta(seconds=LEASE_SECONDS), updated_at=get_now()))
                if result.rowcount != 1:
                    return
                await db.refresh(op)
                kind = op.kind
        try:
            if kind == "close":
                await self._process_close(operation_id)
                return
            async with self.Session() as db:
                op = await db.get(WarrantyOperation, operation_id)
                card = await db.get(RedemptionCode, op.card_id)
                stopped = op.cancel_requested or card.warranty_state in TERMINAL or expired(card) or card.status in ("destroyed", "expired")
            if stopped:
                if card.warranty_state not in TERMINAL:
                    async with self.Session() as db:
                        await self.close(db, await db.get(RedemptionCode, card.id), "expired")
                await self._terminate_operation(operation_id)
                return
            if op.invite_phase in ("sending", "uncertain"):
                if await self._reconcile(operation_id):
                    await self._commit_grant(operation_id)
                    return
                # Grace expiry triggers an evidence check, not an unconditional refund.
                if await self._uncertain_invite_expired(operation_id):
                    await self._fail_uncertain_invite(operation_id)
                else:
                    async with self.Session() as db:
                        async with write_transaction(db):
                            op = await db.get(WarrantyOperation, operation_id)
                            # Reconciliation may already have released or completed
                            # this operation. Never reopen a settled result.
                            if op.status in SETTLED_OPERATIONS:
                                return
                            if op.invite_phase == "sending":
                                op.invite_phase = "uncertain"
                            op.status, op.stage = "queued", "awaiting_invite_visibility"
                            op.message = "正在核实邀请是否已进入工作区；稍后自动重试，无需人工处理"
                            op.lease_owner, op.lease_until = None, get_now() + timedelta(seconds=AUTO_RETRY_DELAY_SECONDS)
                            op.updated_at = get_now()
                return
            if op.invite_phase == "accepted" and (not op.old_binding_id or op.old_released):
                await self._commit_grant(operation_id)
                return
            await self._select_target(operation_id)
            if not await self._release_old(operation_id):
                return
            from app.services.redeem_flow import _team_lock_manager
            async with self.Session() as db:
                target_team_id = await db.scalar(select(WarrantyOperation.team_id).where(
                    WarrantyOperation.id == operation_id))
            async with _team_lock_manager.acquire(target_team_id):
                if await self._invite_new(operation_id):
                    await self._commit_grant(operation_id)
        except asyncio.CancelledError:
            timed_out = operation_id in self._timeout_requests
            self._timeout_requests.discard(operation_id)
            if kind == "close":
                await self._review(operation_id, (
                    "执行超过 2 分钟仍未完成，已停止本次执行并转入自动核对，不会重复移除"
                    if timed_out else "清退执行中断，稍后自动继续核验"
                ))
            else:
                await self._failure(operation_id, (
                    "执行超过 2 分钟仍未完成，已停止本次执行；未发送邀请的预留次数已返还，已发送邀请只核对不重发"
                    if timed_out else "兑换执行已中断，本次未成功的预留已释放，请重新兑换"
                ))
            raise
        except HTTPException as exc:
            if kind == "close":
                await self._review(operation_id, str(exc.detail))
            else:
                await self._failure(operation_id, str(exc.detail))
        except Exception:
            # Never turn an unknown remote effect into a clean reusable slot.
            import logging
            logging.getLogger(__name__).exception("多账号质保任务处理失败: %s", operation_id)
            await self._review(operation_id, "处理异常，已保留操作记录等待核对")

    async def recover(self):
        """Startup/local reconciliation only: never call an upstream API."""
        async with self.Session() as db:
            confirmed = list((await db.scalars(select(WarrantyMemberGuard).where(
                WarrantyMemberGuard.phase == "invite_confirmed"
            ).limit(100))).all())
            for guard in confirmed:
                await finish_external_binding(db, guard.account_id, guard.email)
        async with self.Session() as db:
            cards = list((await db.scalars(select(RedemptionCode).where(
                RedemptionCode.redemption_policy == POLICY,
                RedemptionCode.warranty_state.in_(("inactive", "active")),
                or_(RedemptionCode.warranty_deadline <= get_now(),
                    and_(RedemptionCode.warranty_started_at.is_(None), RedemptionCode.activation_deadline <= get_now()))
            ).limit(100))).all())
            for card in cards:
                await self.close(db, card, "expired")
        async with self.Session() as db:
            async with write_transaction(db):
                stale = list((await db.scalars(select(WarrantyOperation).where(
                    WarrantyOperation.status == "running",
                    or_(WarrantyOperation.lease_until.is_(None), WarrantyOperation.lease_until <= get_now())
                ).limit(100))).all())
                for op in stale:
                    old = await db.get(WarrantyBinding, op.old_binding_id) if op.old_binding_id else None
                    op.status, op.lease_owner, op.lease_until = "queued", None, None
                    if op.invite_phase == "sending":
                        op.invite_phase = "uncertain"
                    if old and old.remove_phase == "sending":
                        old.remove_phase = "uncertain"
                    if op.kind == "close":
                        bindings = (await db.scalars(select(WarrantyBinding).where(
                            WarrantyBinding.card_id == op.card_id,
                            WarrantyBinding.state != "removed",
                            WarrantyBinding.remove_phase == "sending",
                        ))).all()
                        for binding in bindings:
                            guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email))
                            if guard and guard.owner == op.id and (
                                    guard.lease_until is None or guard.lease_until <= get_now()):
                                binding.remove_phase = guard.phase = "uncertain"
                    op.message = "已恢复持久化操作；发送结果未知时只核查、不重发"
                interrupted = (await db.scalars(select(WarrantyOperation).where(
                    WarrantyOperation.status.in_(("queued", "review")),
                    WarrantyOperation.old_binding_id.is_not(None),
                    or_(WarrantyOperation.lease_until.is_(None), WarrantyOperation.lease_until <= get_now()),
                ).limit(100))).all()
                for op in interrupted:
                    old = await db.get(WarrantyBinding, op.old_binding_id)
                    if old and old.remove_phase == "sending":
                        guard = await db.get(WarrantyMemberGuard, digest(old.account_id + "\n" + old.email))
                        if guard and guard.owner == op.id and guard.lease_until and guard.lease_until <= get_now():
                            old.remove_phase = guard.phase = "uncertain"
                # Older releases persisted manual-looking ``review`` rows.
                # Bring them back into the same automatic worker path.
                legacy_reviews = list((await db.scalars(select(WarrantyOperation).where(
                    WarrantyOperation.status == "review"
                ).limit(100))).all())
                for op in legacy_reviews:
                    op.status, op.stage = "queued", "automatic_reconciliation"
                    op.lease_owner = None
                    op.lease_until = None
                    op.message = "系统已接管此前任务，正在自动核验并继续处理；无需管理员操作"
                stale_guards = list((await db.scalars(select(WarrantyMemberGuard).where(
                    WarrantyMemberGuard.owner.is_not(None),
                    WarrantyMemberGuard.lease_until.is_not(None),
                    WarrantyMemberGuard.lease_until <= get_now(),
                ).limit(200))).all())
                for guard in stale_guards:
                    if str(guard.owner).startswith("external:"):
                        guard.owner, guard.phase, guard.lease_until = None, "idle", None
                        guard.updated_at = get_now()
                        continue
                    owner = await db.get(WarrantyOperation, str(guard.owner))
                    # Active owners keep their per-member fence until the
                    # automatic reconciler settles the in-flight remote effect.
                    if owner is None or owner.status in SETTLED_OPERATIONS:
                        guard.owner, guard.phase, guard.lease_until = None, "idle", None
                        guard.updated_at = get_now()
                    elif (owner.kind == "close" and owner.status in ACTIVE_OPERATIONS
                          and (owner.lease_until is None or owner.lease_until <= get_now())
                          and guard.action == "remove" and guard.phase == "sending"):
                        bindings = (await db.scalars(select(WarrantyBinding).where(
                            WarrantyBinding.card_id == owner.card_id,
                            WarrantyBinding.account_id == guard.account_id,
                            WarrantyBinding.email == guard.email,
                            WarrantyBinding.state != "removed",
                            WarrantyBinding.remove_phase == "sending",
                        ))).all()
                        for binding in bindings:
                            binding.remove_phase = "uncertain"
                        if bindings:
                            guard.phase = "uncertain"

    async def tick(self):
        now = get_now()
        timed_out = []
        for op_id, task in list(self._tasks.items()):
            started = self._task_started.get(op_id)
            if task.done() or started is None:
                continue
            if (now - started).total_seconds() >= EXECUTION_TIMEOUT:
                self._timeout_requests.add(op_id)
                task.cancel()
                timed_out.append(task)
        if timed_out:
            # 等取消清理落库，避免 recover 抢先把同一个 running 记录重新排队。
            await asyncio.gather(*timed_out, return_exceptions=True)
        await self.recover()
        for op_id, task in list(self._tasks.items()):
            if task.done():
                self._tasks.pop(op_id)
                self._task_started.pop(op_id, None)
                self._timeout_requests.discard(op_id)
                if not task.cancelled() and task.exception():
                    import logging
                    logging.getLogger(__name__).error("质保工作任务异常: %s", op_id, exc_info=task.exception())
        async with self.Session() as db:
            from app.services.redemption_dispatch import configured_concurrency
            limit = await configured_concurrency(db)
            running_close = set((await db.scalars(select(WarrantyOperation.id).where(
                WarrantyOperation.id.in_(list(self._tasks)),
                WarrantyOperation.kind == "close"))).all())
            ids = []
            # Maintenance has its own small executor budget and never consumes redemption slots.
            for closing, available in (
                (True, max(0, 3 - len(running_close))),
                (False, max(0, limit - len(set(self._tasks) - running_close))),
            ):
                if not available:
                    continue
                ids.extend((await db.scalars(select(WarrantyOperation.id).where(
                WarrantyOperation.status.in_(ACTIVE_OPERATIONS),
                WarrantyOperation.id.not_in(list(self._tasks)),
                WarrantyOperation.kind == "close" if closing else WarrantyOperation.kind != "close",
                or_(WarrantyOperation.lease_until.is_(None), WarrantyOperation.lease_until <= get_now())
            ).order_by(func.coalesce(WarrantyOperation.lease_until, WarrantyOperation.created_at),
                WarrantyOperation.created_at).limit(available))).all())
        for op_id in ids:
            self._tasks[op_id] = asyncio.create_task(self.process(op_id), name=f"warranty:{op_id}")
            self._task_started[op_id] = get_now()
        if self._maintenance_task is None or self._maintenance_task.done():
            if self._maintenance_task and not self._maintenance_task.cancelled():
                self._maintenance_task.exception()
            self._maintenance_task = asyncio.create_task(self._maintenance(), name="warranty-reconciliation")

    async def shutdown(self):
        tasks = list(self._tasks.values())
        if self._maintenance_task:
            tasks.append(self._maintenance_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._task_started.clear()
        self._timeout_requests.clear()
        self._maintenance_task = None

    async def _maintenance(self):
        # waiting_user 不占用后台执行器，但需要自愈：用户已退出则自动继续；
        # 久未处理则释放名额，避免无限期挂着等用户。
        async with self.Session() as db:
            waiting = list((await db.scalars(select(WarrantyOperation.id).where(
                WarrantyOperation.status == WAITING_USER
            ).order_by(WarrantyOperation.updated_at).limit(3))).all())
        for op_id in waiting:
            try:
                await self._advance_waiting_user(op_id)
            except Exception:
                import logging
                logging.getLogger(__name__).exception("等待用户处理的操作推进失败: %s", op_id)
        try:
            await self._reconcile_committed_invitations()
        except Exception:
            import logging
            logging.getLogger(__name__).exception("已提交邀请的自动核对失败")

    async def _reconcile_committed_invitations(self, *, binding_id=None):
        """核对已提交邀请，仅凭完整、身份匹配的官方名单更新展示状态。"""
        now = get_now()
        async with self.Session() as db:
            due = (WarrantyBinding.id == int(binding_id) if binding_id is not None else
                   or_(WarrantyBinding.next_check_at.is_(None), WarrantyBinding.next_check_at <= now))
            rows = list((await db.scalars(select(WarrantyBinding).where(
                WarrantyBinding.state == "invited",
                WarrantyBinding.team_id.is_not(None),
                WarrantyBinding.operation_id.is_not(None),
                due,
            ).order_by(func.coalesce(WarrantyBinding.next_check_at, WarrantyBinding.created_at),
                       WarrantyBinding.id).limit(1 if binding_id is not None else 20))).all())
            for binding in rows:
                binding.next_check_at = now + timedelta(seconds=RECONCILE_THROTTLE_SECONDS)
            await db.commit()
        by_team = {}
        for binding in rows:
            by_team.setdefault(binding.team_id, []).append(binding)
        observations = {}
        for team_id, bindings in by_team.items():
            if hasattr(self.gateway, "inspect_many"):
                try:
                    observations[team_id] = await self.gateway.inspect_many(team_id, [b.email for b in bindings])
                except Exception:
                    observations[team_id] = {}
        for binding in rows:
            try:
                observed = (observations[binding.team_id].get(binding.email, {})
                            if binding.team_id in observations else await self.gateway.inspect(binding.team_id, binding.email))
            except Exception:
                continue
            if (not observed.get("success") or observed.get("complete") is not True
                    or observed.get("account_id") != binding.account_id):
                continue
            if observed.get("present"):
                if binding.last_error == INVITE_MISSING_MESSAGE:
                    async with self.Session() as db:
                        async with write_transaction(db):
                            await db.execute(update(WarrantyBinding).where(
                                WarrantyBinding.id == binding.id, WarrantyBinding.version == binding.version,
                                WarrantyBinding.state == "invited", WarrantyBinding.account_id == observed["account_id"],
                                WarrantyBinding.last_error == INVITE_MISSING_MESSAGE,
                                WarrantyBinding.account_id == select(Team.account_id).where(
                                    Team.id == binding.team_id).scalar_subquery(),
                            ).values(last_error=None, identity_checked_at=now))
                if (observed.get("status") == "joined" and observed.get("user_id")
                        and observed.get("seat_type") == binding.seat_type
                        and observed.get("member_role") in ("standard-user", "member")
                        and binding.member_user_id in (None, observed["user_id"])):
                    async with self.Session() as db:
                        async with write_transaction(db):
                            changed = await db.execute(update(WarrantyBinding).where(
                                WarrantyBinding.id == binding.id, WarrantyBinding.version == binding.version,
                                WarrantyBinding.state == "invited",
                                WarrantyBinding.account_id == observed["account_id"],
                                or_(WarrantyBinding.member_user_id.is_(None),
                                    WarrantyBinding.member_user_id == observed["user_id"]),
                                WarrantyBinding.account_id == select(Team.account_id).where(
                                    Team.id == binding.team_id).scalar_subquery(),
                            ).values(state="joined", member_user_id=observed["user_id"], identity_checked_at=now))
                            if changed.rowcount:
                                await self._event(db, binding.card_id, "member_joined_verified",
                                                  {"binding_id": binding.id, "email": binding.email}, binding.operation_id)
                continue
            if observed.get("absence_verified") is not True:
                continue
            async with self.Session() as db:
                async with write_transaction(db):
                    current = await db.get(WarrantyBinding, binding.id)
                    if (not current or current.state != "invited"
                            or current.version != binding.version
                            or current.account_id != observed["account_id"]
                            or current.team_id != binding.team_id):
                        continue
                    card = await db.get(RedemptionCode, current.card_id)
                    if card is None or card.warranty_state in TERMINAL or expired(card):
                        continue
                    team = await db.get(Team, current.team_id)
                    if not team or team.account_id != current.account_id or team.status not in ("active", "full"):
                        continue
                    record = await db.get(RedemptionRecord, current.record_id) if current.record_id else None
                    if record is None or record.status != "active":
                        continue
                    age_seconds = (
                        (now - current.created_at).total_seconds()
                        if current.created_at else 0
                    )
                    if RECONCILE_ABANDON_ENABLED and age_seconds >= RECONCILE_ABANDON_SECONDS:
                        await self._restore_committed_invite(
                            db, current, "invite_missing_after_provider_reconciliation"
                        )
                        continue
                    if current.last_error != INVITE_MISSING_MESSAGE:
                        await self._event(db, current.card_id, "invite_missing_verified", {
                            "binding_id": current.id, "email": current.email,
                        }, current.operation_id)
                    current.last_error = INVITE_MISSING_MESSAGE
                    current.identity_checked_at = now

    async def retry_invite(self, db, session_token, binding_id):
        """用户在前台明确点击后，发起一次邀请重试。

        - 官方已存在“已加入”成员：无需处理，直接返回；
        - 官方已存在“待接受邀请”：请求官方重发邀请邮件（用户收不到邮件时唯一有效的自助入口）；
        - 官方名单中没有该邮箱：重新发起一次邀请。
        """
        card = await self._session_card(db, session_token)
        _usable(card)
        binding = await db.scalar(select(WarrantyBinding).where(
            WarrantyBinding.id == int(binding_id), WarrantyBinding.card_id == card.id))
        if not binding or binding.state != "invited" or not binding.team_id:
            raise HTTPException(409, "当前邀请状态不能重试")
        if (binding.manual_resend_count or 0) >= MANUAL_RESEND_LIMIT:
            raise HTTPException(409, MANUAL_RESEND_EXHAUSTED)
        record = await db.get(RedemptionRecord, binding.record_id) if binding.record_id else None
        if not record or record.status != "active":
            raise HTTPException(409, "当前授权已失效，不能重试邀请")
        team = await db.get(Team, binding.team_id)
        if not team or team.status not in ("active", "full") or team.account_id != binding.account_id:
            raise HTTPException(409, "目标 Team 当前不可用，不能重试邀请")
        observed = await self.gateway.inspect(binding.team_id, binding.email)
        if (not observed.get("success") or observed.get("complete") is not True
                or observed.get("account_id") != binding.account_id):
            raise HTTPException(503, "暂时无法获取成员名单，请稍后再试")
        if observed.get("present") and observed.get("status") == "joined":
            return {"success": True, "already_present": True,
                    "message": "官方确认该账号已加入工作区，无需重发邀请。",
                    "warranty": await self.snapshot(db, card)}
        # 待接受的邀请 -> 请求官方重发邮件；官方缺席 -> 重新发起邀请。
        resend = bool(observed.get("present"))
        if not resend and observed.get("absence_verified") is not True:
            raise HTTPException(503, "尚未确认官方邀请状态，暂不能重发")
        # 重发邮件复用已发出的邀请，不新增席位；但官方名单里查无此人时的“重新邀请”
        # 等同于新增一个席位，必须同样经过实时席位闸门：若官方已无真实可分配席位，
        # 再发只会让订阅静默扩席（并产生费用），而用户始终进不去。
        if not resend:
            try:
                owns_order_seat = (await self._initial_order_reservation(db, card)) is not None
            except HTTPException:
                owns_order_seat = False
            if not owns_order_seat:
                live_fn = getattr(self.gateway, "live_seat_available", None)
                live = await live_fn(binding.team_id, binding.seat_type) if live_fn else None
                if live is False:
                    raise HTTPException(409, "官方已无真实可分配席位，暂不能重新邀请，请联系管理员核对母号席位")
        # Commit the attempt before transport; a timeout must not permit another send.
        expected = (binding.id, binding.version, binding.team_id, binding.account_id)
        async with write_transaction(db):
            await db.refresh(card)
            await db.refresh(record)
            await db.refresh(team)
            _usable(card)
            if (record.status != "active" or team.status not in ("active", "full")
                    or team.account_id != expected[3]):
                raise HTTPException(409, "当前授权或工作区已变化，请刷新后核对")
            pending = await db.scalar(select(WarrantyOperation.id).where(
                WarrantyOperation.card_id == card.id,
                WarrantyOperation.status.in_(OPEN_OPERATIONS),
            ).limit(1))
            if pending:
                raise HTTPException(409, "当前卡码有未完成的操作，暂不能重发邀请，请等待任务结束")
            claimed = await db.execute(update(WarrantyBinding).where(
                WarrantyBinding.id == expected[0], WarrantyBinding.card_id == card.id,
                WarrantyBinding.version == expected[1], WarrantyBinding.team_id == expected[2],
                WarrantyBinding.account_id == expected[3], WarrantyBinding.state == "invited",
                WarrantyBinding.manual_resend_count == 0,
            ).values(manual_resend_count=1, manual_resend_at=get_now()))
            if claimed.rowcount != 1:
                raise HTTPException(409, MANUAL_RESEND_EXHAUSTED)
            await self._event(db, card.id, "invite_manual_attempt", {
                "binding_id": binding.id, "attempt": 1, "limit": MANUAL_RESEND_LIMIT,
            }, binding.operation_id)
        try:
            result = await self.gateway.invite(binding.team_id, binding.email, binding.seat_type, resend=resend)
        except Exception as exc:
            raise HTTPException(502, "重发结果未确认，本次手动重发已记录，请联系管理员核对") from exc
        if not result.get("success"):
            raise HTTPException(502, "官方未确认重发成功，本次手动重发已记录，请联系管理员核对")
        # 重发/重邀都不改变成员关系，完成后释放一次性邀请锁，避免阻塞后续成员操作。
        await finish_external_binding(db, binding.account_id, binding.email)
        if binding.last_error == INVITE_MISSING_MESSAGE:
            async with write_transaction(db):
                await db.execute(update(WarrantyBinding).where(
                    WarrantyBinding.id == binding.id, WarrantyBinding.state == "invited",
                    WarrantyBinding.version == binding.version,
                    WarrantyBinding.last_error == INVITE_MISSING_MESSAGE,
                ).values(last_error=None, identity_checked_at=None, next_check_at=None))
            await db.refresh(binding)
        await self._event(db, card.id, "invite_resend" if resend else "invite_manual_retry", {
            "binding_id": binding.id, "email": binding.email,
        }, binding.operation_id)
        await db.commit()
        message = ("已请求官方重发邀请邮件，请到邮箱（含垃圾箱）查收并接受。"
                   if resend else "已重新发起邀请，请到邮箱接受。")
        return {"success": True, "message": message, "resend": resend, "result": result,
                "warranty": await self.snapshot(db, card)}

    async def _abandon_missing_invite(self, binding_id):
        """官方名单长期查无此人：释放本卡授权，停止补发（不改团队计数）。"""
        async with self.Session() as db:
            async with write_transaction(db):
                binding = await db.get(WarrantyBinding, binding_id)
                if not binding or binding.state != "invited":
                    return
                # 官方侧本就不存在该成员，团队计数已反映真实值，不能再递减。
                await self._release_binding(db, binding, "invite_abandoned_missing", remote_removed=False)
                await self._event(db, binding.card_id, "invite_abandoned_released",
                    {"binding_id": binding.id, "email": binding.email}, binding.operation_id)

    async def _advance_waiting_user(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            if not op or op.status != WAITING_USER:
                return
            created = op.created_at
        if await self._settle_or_wait_old(op_id) is True:
            await self.process(op_id)
            return
        if created and (get_now() - created).total_seconds() >= INVITE_UNCERTAIN_MAX_SECONDS:
            await self._fail_waiting_user(op_id)

    async def _fail_waiting_user(self, op_id):
        """用户迟迟未完成手动退出：释放名额，让用户重新发起，不进人工队列。"""
        async with self.Session() as db:
            async with write_transaction(db):
                op = await db.get(WarrantyOperation, op_id)
                if op.status != WAITING_USER:
                    return
                card = await db.get(RedemptionCode, op.card_id)
                if op.quota_reserved:
                    card.reserved_redemptions = max(0, card.reserved_redemptions - 1)
                    op.quota_reserved = False
                binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                if binding and binding.state == "reserved":
                    await self._release_binding(db, binding, "waiting_user_timeout")
                await self._finish_hold(db, op)
                self._apply_uncertain_invite_failure(op)
                op.message = "等待旧账号退出超时，本次名额已释放，请在页面重新发起兑换或换绑。"
                await self._release_guards(db, op.id, include_uncertain=True)
                await self._event(db, card.id, "waiting_user_timeout", {"message": op.message}, op.id)


    async def cancel(self, db, session_token, operation_token):
        card = await self._session_card(db, session_token)
        async with write_transaction(db):
            await db.refresh(card)
            op = await db.scalar(select(WarrantyOperation).where(WarrantyOperation.token_hash == digest(operation_token)))
            if not op or op.card_id != card.id:
                raise HTTPException(404, "本卡操作不存在")
            if op.status != "cancelled":
                if not self._operation_view(op)["can_cancel"]:
                    raise HTTPException(409, "操作已经开始或卡码正在关闭，不能取消；请核对当前结果")
                guard = await db.scalar(select(WarrantyMemberGuard.key).where(WarrantyMemberGuard.owner == op.id).limit(1))
                hold = await db.scalar(select(WarrantySeatHold.id).where(WarrantySeatHold.operation_id == op.id).limit(1))
                if guard or hold:
                    raise HTTPException(409, "操作已经开始预检，不能取消")
                binding = await db.get(WarrantyBinding, op.binding_id) if op.binding_id else None
                if binding:
                    if binding.operation_id != op.id or binding.state != "reserved" or binding.team_id is not None:
                        raise HTTPException(409, "绑定状态已经变化，不能取消")
                    await self._release_binding(db, binding, "user_cancelled_before_execution")
                if op.quota_reserved:
                    card.reserved_redemptions = max(0, card.reserved_redemptions - 1)
                    op.quota_reserved = False
                op.status, op.stage, op.message = "cancelled", "cancelled", "排队操作已取消，未移除旧账号或邀请新账号，本次未扣成功次数"
                op.finished_at, op.lease_owner, op.lease_until = get_now(), None, None
                await self._event(db, card.id, "user_cancelled_before_execution", {}, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}

    async def _session_operation(self, db, session_token, operation_token):
        card = await self._session_card(db, session_token)
        op = await db.scalar(select(WarrantyOperation).where(
            WarrantyOperation.token_hash == digest(operation_token)))
        if not op or op.card_id != card.id:
            raise HTTPException(404, "本卡操作不存在")
        return card, op

    async def recheck(self, db, session_token, operation_token):
        """持卡人自助重新核查：读官方名单，命中即提交，否则维持自动重试。"""
        card, op = await self._session_operation(db, session_token, operation_token)
        if op.status in SETTLED_OPERATIONS:
            return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}
        if op.status == WAITING_USER:
            await self.continue_operation(db, session_token, operation_token)
            op = await db.get(WarrantyOperation, op.id)
            return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}
        if op.invite_phase in ("sending", "uncertain"):
            await self.process(op.id)
        op = await db.get(WarrantyOperation, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}

    async def continue_operation(self, db, session_token, operation_token):
        """用户在 waiting_user 点击“我已退出，继续”：确认旧账号已不在官方名单后继续换绑。"""
        card, op = await self._session_operation(db, session_token, operation_token)
        if op.status != WAITING_USER:
            return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}
        released = await self._settle_or_wait_old(op.id)
        op = await db.get(WarrantyOperation, op.id)
        if released:
            await self.process(op.id)
            op = await db.get(WarrantyOperation, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}

    async def release_absent(self, db, session_token, operation_token):
        """用户确认未收到邀请：释放本次名额，让用户重新发起。"""
        card, op = await self._session_operation(db, session_token, operation_token)
        if op.status in SETTLED_OPERATIONS:
            return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}
        if op.status == WAITING_USER:
            return await self.continue_operation(db, session_token, operation_token)
        created = op.created_at
        if created and (get_now() - created).total_seconds() < 60:
            raise HTTPException(409, "邀请刚刚发出，请稍等一分钟后再释放，以免邀请迟到。")
        await self._fail_uncertain_invite(op.id)
        op = await db.get(WarrantyOperation, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}


    async def migration_inventory(self, db):
        rows = list((await db.scalars(select(RedemptionCode).where(
            RedemptionCode.redemption_policy == POLICY, RedemptionCode.warranty_state == "migration_required"
        ).order_by(RedemptionCode.id))).all())
        result = []
        for card in rows:
            records = list((await db.scalars(select(RedemptionRecord).where(RedemptionRecord.code == card.code).order_by(RedemptionRecord.id))).all())
            active = [r for r in records if r.status == "active"]
            conflicts = []
            if len({r.email.strip().lower() for r in active}) != len(active):
                conflicts.append("同邮箱存在多个活动记录或多个Team，不能猜测绑定名额")
            for record in active:
                team = await db.get(Team, record.team_id)
                if not team or not team.account_id or team.account_id != record.account_id:
                    conflicts.append(f"记录{record.id}的上游工作区身份无法确认")
                if record.seat_type != card.seat_type:
                    conflicts.append(f"记录{record.id}的席位类型与卡码不同")
            if card.status in ("expired", "destroyed") and active:
                conflicts.append("终止卡仍有活动记录，需人工核实权益；迁移不会清退或恢复")
            result.append({"card_id": card.id, "code": card.code, "status": card.status,
                "history_record_count": len(records), "active_record_count": len(active),
                "created_at": to_app_timezone_iso(card.created_at), "used_at": to_app_timezone_iso(card.used_at),
                "first_record_at": to_app_timezone_iso(min((r.redeemed_at for r in records if r.redeemed_at), default=None)),
                "existing_deadlines": {k: to_app_timezone_iso(getattr(card, k)) for k in (
                    "absolute_expires_at", "valid_until_at", "warranty_expires_at", "expires_at")},
                "active_records": [{"record_id": r.id, "email": r.email, "team_id": r.team_id, "seat_type": r.seat_type} for r in active],
                "conflicts": list(dict.fromkeys(conflicts)),
                "required": ["max_redemptions (null=unlimited)", "max_bindings", "used_redemptions",
                    "warranty_start_mode", "warranty_duration_hours", "warranty_started_at",
                    "warranty_deadline", "activation_deadline", "history_verified", "note"]})
        return {"success": True, "cards": result, "count": len(result)}

    async def migrate_card(self, db, card, *, max_redemptions, max_bindings, used_redemptions,
                           warranty_start_mode, warranty_duration_hours, warranty_started_at=None,
                           warranty_deadline=None, activation_deadline=None, history_verified=False, note=""):
        """Explicit local migration; no invitation, deletion or inferred quota."""
        from app.models import RedemptionQueueJob, AgentCodeAllocation
        if history_verified is not True or len(str(note).strip()) < 5:
            raise ValueError("必须明确核实完整成功历史并填写迁移依据")
        normalize = lambda v: to_app_timezone(v).replace(tzinfo=None) if v else None
        started, deadline, activation = map(normalize, (warranty_started_at, warranty_deadline, activation_deadline))
        async with write_transaction(db):
            await db.refresh(card)
            if not is_multi_account(card) or card.warranty_state != "migration_required":
                raise ValueError("只能迁移明确标记待核对的旧复用卡")
            inventory = (await self.migration_inventory(db))["cards"]
            item = next(x for x in inventory if x["card_id"] == card.id)
            if item["conflicts"]:
                raise ValueError("；".join(item["conflicts"]))
            if card.pool_type != "normal" or card.product_id or card.delivery_mode_snapshot != "invite":
                raise ValueError("仅支持普通池、无代理商品关联的邀请卡迁移")
            records = list((await db.scalars(select(RedemptionRecord).where(RedemptionRecord.code == card.code))).all())
            active = [r for r in records if r.status == "active"]
            if (not isinstance(used_redemptions, int) or isinstance(used_redemptions, bool)
                    or used_redemptions < len(records)):
                raise ValueError("已成功次数必须经过核对，不能低于现存成功历史记录数")
            if max_redemptions is not None and (not isinstance(max_redemptions, int) or isinstance(max_redemptions, bool)
                    or max_redemptions < max(1, used_redemptions)):
                raise ValueError("总次数须明确为不限或不少于已成功次数的正整数")
            if not isinstance(max_bindings, int) or isinstance(max_bindings, bool) or not max(1, len(active)) <= max_bindings <= 1000:
                raise ValueError("绑定上限不能低于现存活动账号数")
            if warranty_start_mode not in ("creation", "first_success") or not isinstance(warranty_duration_hours, int) or isinstance(warranty_duration_hours, bool) or not 1 <= warranty_duration_hours <= 87600:
                raise ValueError("必须明确合法起算方式及使用时长")
            first_record = min((r.redeemed_at for r in records if r.redeemed_at), default=None)
            expected_start = card.created_at if warranty_start_mode == "creation" else card.used_at or first_record
            if started != expected_start:
                raise ValueError("起算时间必须保留已有创建/首次成功时间，不能以迁移时间重新起算")
            if started:
                known = [v for v in (card.absolute_expires_at, card.valid_until_at, card.warranty_expires_at) if v]
                if not deadline or deadline <= started:
                    raise ValueError("已起算卡必须明确原固定截止时间")
                if known and deadline not in known:
                    raise ValueError("必须保留可核实的既有固定截止，不能在迁移中改写期限")
                if not known and deadline != started + timedelta(hours=warranty_duration_hours):
                    raise ValueError("无既有截止时，明确期限须从可信原起点计算，不能从迁移时重新赠送时长")
                if activation is not None:
                    raise ValueError("已起算卡不重新设置首次兑换截止")
            else:
                if warranty_start_mode != "first_success" or deadline is not None or not activation:
                    raise ValueError("未激活卡须明确首次兑换截止，不能填造使用截止")
                if card.expires_at and activation != card.expires_at:
                    raise ValueError("迁移必须保留既有首次兑换截止")
            terminal = card.status in ("expired", "destroyed") or bool((deadline or activation) <= get_now())
            if terminal and active:
                raise ValueError("已到期或终止卡仍有活动权益，需人工核实；迁移不自动踢人或复活")
            queued = await db.scalar(select(RedemptionQueueJob.id).where(
                RedemptionQueueJob.redemption_code_id == card.id,
                RedemptionQueueJob.status.in_(("queued", "processing", "needs_review"))).limit(1))
            allocation = await db.scalar(select(AgentCodeAllocation.id).where(AgentCodeAllocation.redemption_code_id == card.id).limit(1))
            if queued or card.redeeming_token or allocation:
                raise ValueError("存在未决兑换或代理分配，必须先核实，不可直接迁移")
            if await db.scalar(select(WarrantyBinding.id).where(WarrantyBinding.card_id == card.id).limit(1)):
                raise ValueError("已有新绑定数据，不能重复迁移")
            card.max_redemptions, card.max_bindings = max_redemptions, max_bindings
            card.used_redemptions, card.reserved_redemptions = used_redemptions, 0
            card.warranty_start_mode, card.warranty_duration_hours = warranty_start_mode, warranty_duration_hours
            card.warranty_started_at, card.warranty_deadline, card.activation_deadline = started, deadline, activation
            card.warranty_version += 1
            card.warranty_state = "destroyed" if terminal else "active" if started else "inactive"
            if terminal:
                card.status = "destroyed"
                card.warranty_closed_at = get_now()
                card.warranty_close_reason = "migrated_terminal_without_active_grants"
            for slot, record in enumerate(sorted(active, key=lambda r: r.id), 1):
                team = await db.get(Team, record.team_id)
                guard = await db.get(WarrantyMemberGuard, digest(team.account_id + "\n" + record.email.strip().lower()))
                if guard and guard.owner:
                    raise ValueError("成员仍有未决远端操作，不能迁移")
                mapping = await db.scalar(select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == team.id, TeamEmailMapping.email == record.email.strip().lower()))
                db.add(WarrantyBinding(card_id=card.id, slot_no=slot, email=record.email.strip().lower(),
                    team_id=team.id, account_id=team.account_id, seat_type=record.seat_type,
                    state="joined" if mapping and mapping.status == "joined" else "invited",
                    record_id=record.id, created_at=record.redeemed_at))
            await self._event(db, card.id, "legacy_policy_migrated", {
                "verified_used_redemptions": used_redemptions, "max_redemptions": max_redemptions,
                "max_bindings": max_bindings, "source_record_ids": [r.id for r in records],
                "note": str(note).strip()[:2000], "no_remote_actions": True})
        return {"success": True, "warranty": await self.snapshot(db, card)}


    async def retry_operation(self, db, card, operation_id):
        async with write_transaction(db):
            await db.refresh(card)
            op = await db.get(WarrantyOperation, operation_id)
            if not is_multi_account(card) or not op or op.card_id != card.id:
                raise HTTPException(404, "本卡操作不存在")
            if op.status == "completed":
                return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}
            if op.status not in OPEN_OPERATIONS:
                raise HTTPException(409, "该操作不能重试；真实失败的兑换需要用户重新确认")
            op.status, op.lease_owner, op.lease_until = "queued", None, None
            op.message = "已安排继续核查；未知请求不会重复发送"
            await self._event(db, card.id, "admin_retry_requested", {}, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}

    async def resolve_uncertain(self, db, card, operation_id, *, target, outcome,
                                binding_id=None, request_settled=False, note=""):
        """Admin-only caller must explicitly attest the original request ended."""
        if request_settled is not True or len(str(note).strip()) < 5:
            raise HTTPException(409, "请明确核实原请求已结束、不会迟到，并填写核查依据")
        if target not in ("invite", "remove") or outcome not in ("present", "absent"):
            raise HTTPException(400, "核查对象或结果无效")
        op = await db.get(WarrantyOperation, operation_id)
        if not op or not is_multi_account(card) or op.card_id != card.id:
            raise HTTPException(404, "本卡操作不存在")
        if op.status not in OPEN_OPERATIONS:
            raise HTTPException(409, "只能核查处于待核查状态的操作")
        binding = None
        if target == "remove":
            binding = await db.get(WarrantyBinding, binding_id) if binding_id else None
            if not binding or binding.card_id != card.id or binding.remove_phase not in UNSETTLED_REMOVALS:
                raise HTTPException(409, "所选本卡绑定没有未决移除请求")
            team_id, email, account_id = binding.team_id, binding.email, binding.account_id
        else:
            if op.invite_phase not in ("sending", "uncertain"):
                raise HTTPException(409, "本次操作没有未决邀请请求")
            team_id, email, account_id = op.team_id, op.email, op.account_id
        await db.commit()
        observed = await self.gateway.inspect(team_id, email)
        if (not observed.get("success") or bool(observed.get("present")) != (outcome == "present")
                or (observed.get("account_id") and observed["account_id"] != account_id)):
            raise HTTPException(409, "官方当前状态与核查结论不一致，不能解除保护")
        async with write_transaction(db):
            await db.refresh(card)
            await db.refresh(op)
            if op.status not in OPEN_OPERATIONS:
                raise HTTPException(409, "操作状态已变化，请刷新后核对")
            team = await db.get(Team, team_id)
            if not team or team.account_id != account_id:
                raise HTTPException(409, "工作区上游身份已变化，需先核对原工作区")
            guard = await db.get(WarrantyMemberGuard, digest(account_id + "\n" + email))
            if not guard or guard.owner != op.id:
                raise HTTPException(409, "成员操作保护属于其他任务或已变更，请核对原任务")
            if target == "remove":
                await db.refresh(binding)
                if binding.remove_phase not in UNSETTLED_REMOVALS or binding.state == "removed":
                    raise HTTPException(409, "移除结果已被处理")
                if guard and guard.owner != op.id:
                    raise HTTPException(409, "原成员操作属于另一个任务，请选择原任务核查")
                if outcome == "absent":
                    binding.remove_phase = "confirmed"
                    await self._release_binding(db, binding, "admin_verified_removal", remote_removed=True)
                    if op.old_binding_id == binding.id:
                        op.old_released = True
                else:
                    binding.remove_phase = "none"
                binding.last_error = None
                if guard:
                    guard.owner, guard.phase, guard.lease_until = None, "idle", None
            else:
                if op.invite_phase not in ("sending", "uncertain"):
                    raise HTTPException(409, "邀请结果已被处理")
                if outcome == "present":
                    if observed.get("seat_type", "standard") != op.seat_type:
                        raise HTTPException(409, "官方席位类型与本卡不符")
                    op.invite_phase, op.remote_status = "accepted", observed.get("status", "invited")
                    if guard and guard.owner == op.id:
                        guard.phase = "held"
                else:
                    op.invite_phase = "rejected"
                    if guard and guard.owner == op.id:
                        guard.phase = "held"
            op.status, op.lease_owner, op.lease_until = "queued", None, None
            op.message = "管理员已记录原请求终结证据，继续完成本卡操作"
            await self._event(db, card.id, "admin_remote_resolution", {
                "target": target, "outcome": outcome, "binding_id": binding_id,
                "request_settled": True, "note": str(note).strip()[:2000]}, op.id)
        if target == "invite" and outcome == "absent":
            await self._failure(op.id, "管理员已核实邀请未生效；本次不扣成功次数", cancelled=card.warranty_state in TERMINAL)
            await db.refresh(op)
            await db.refresh(card)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}


    async def operation_status(self, token):
        async with self.Session() as db:
            op = await db.scalar(select(WarrantyOperation).where(WarrantyOperation.token_hash == digest(token)))
            if not op:
                raise HTTPException(404, "操作不存在或查询凭证无效")
            return {**await self._queue_operation_view(db, op), "warranty": await self.snapshot(db, op.card_id)}

    async def edit(self, db, card, **values):
        allowed = {"max_redemptions", "max_bindings", "warranty_duration_hours", "warranty_deadline", "activation_deadline"}
        if set(values) - allowed:
            raise ValueError("已生成卡不能更改起算方式或重置首次兑换截止")
        async with write_transaction(db):
            await db.refresh(card)
            await self._assert_usable(db, card)
            before = {k: getattr(card, k) for k in allowed}
            if card.fixed_expires_at and set(values) & {"warranty_duration_hours", "warranty_deadline", "activation_deadline"}:
                raise ValueError("统一到期卡的截止时间已固定，只能修改次数和绑定上限")
            if "max_redemptions" in values:
                v = values["max_redemptions"]
                if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1 or v < (card.used_redemptions or 0) + card.reserved_redemptions):
                    raise ValueError("次数不能低于已成功与预占之和")
                card.max_redemptions = v
            if "max_bindings" in values:
                v = values["max_bindings"]
                if v != 1 and await db.scalar(select(SeatReservation.id).where(SeatReservation.redemption_code_id == card.id)):
                    raise ValueError("下单锁位卡只购买了1个同时绑定名额，不能扩大绑定上限")
                highest = await db.scalar(select(func.max(WarrantyBinding.slot_no)).where(WarrantyBinding.card_id == card.id, WarrantyBinding.state != "removed")) or 0
                if not isinstance(v, int) or isinstance(v, bool) or not max(1, highest) <= v <= 1000:
                    raise ValueError("绑定上限不能低于已占用或预占名额")
                card.max_bindings = v
            if "warranty_duration_hours" in values:
                v = values["warranty_duration_hours"]
                if card.warranty_started_at or not isinstance(v, int) or isinstance(v, bool) or not card.warranty_duration_hours <= v <= 87600:
                    raise ValueError("仅未激活卡可以明确增加使用时长")
                card.warranty_duration_hours = v
            if "warranty_deadline" in values:
                v = values["warranty_deadline"]
                v = to_app_timezone(v).replace(tzinfo=None) if v else None
                # The edit form only has second precision, while the stored
                # deadline can include microseconds from the activation time.
                # Treat the same displayed second as unchanged so a count-only
                # edit does not get rejected (or shorten the stored deadline).
                current_deadline = card.warranty_deadline
                if not current_deadline or not v or v.replace(microsecond=0) < current_deadline.replace(microsecond=0):
                    raise ValueError("已激活卡只能明确延长当前截止时间")
                if v.replace(microsecond=0) > current_deadline.replace(microsecond=0):
                    card.warranty_deadline = v
                    card.warranty_expires_at = card.absolute_expires_at = card.valid_until_at = v
            if "activation_deadline" in values:
                v = values["activation_deadline"]
                v = to_app_timezone(v).replace(tzinfo=None) if v else None
                if card.warranty_start_mode != "first_success" or card.warranty_started_at or not v or v < card.activation_deadline:
                    raise ValueError("仅未激活且未到期卡可延长首次兑换截止，不能减少或清空")
                card.activation_deadline = v
                card.expires_at = v
            card.warranty_version += 1
            await self._event(db, card.id, "policy_edited", {"before": {k:str(v) for k,v in before.items()}, "after": {k:str(getattr(card,k)) for k in allowed}})
        return {"success": True, "warranty": await self.snapshot(db, card)}

    async def close(self, db, card, reason="manual"):
        if isinstance(card, int):
            card = await db.get(RedemptionCode, card)
        if not is_multi_account(card):
            raise HTTPException(400, "不是多账号质保卡")
        async with write_transaction(db):
            await db.refresh(card)
            if card.warranty_state == "migration_required":
                raise HTTPException(409, "旧卡授权尚未核对迁移，不能自动清退")
            op = await db.scalar(select(WarrantyOperation).where(WarrantyOperation.card_id == card.id, WarrantyOperation.kind == "close"))
            if not op and card.warranty_state == "destroyed":
                return {"success": True, "status": "destroyed", "warranty": await self.snapshot(db, card)}
            if not op:
                card.warranty_state, card.warranty_close_reason = "closing", str(reason)[:255]
                card.warranty_version += 1
                card.status = "closing"  # Immediately disabled; report destroyed only after all cleanup settles.
                token = secrets.token_hex(32)
                op = WarrantyOperation(id=secrets.token_hex(16), card_id=card.id, kind="close",
                    nonce="close:" + str(card.id), token_hash=digest(token), token_encrypted=encryption_service.encrypt_token(token),
                    card_version=card.warranty_version, message="卡码已失效，正在清退本卡授权")
                db.add(op)
                await db.execute(update(WarrantyOperation).where(WarrantyOperation.card_id == card.id,
                    WarrantyOperation.kind != "close", WarrantyOperation.status.in_(OPEN_OPERATIONS)
                ).values(cancel_requested=True))
                await self._event(db, card.id, "close_requested", {"reason": reason}, op.id)
        return {**self._operation_view(op), "warranty": await self.snapshot(db, card)}


class TeamGateway:
    """Remote-only effects; card/slot/count bookkeeping belongs to the service."""
    def __init__(self, session_factory):
        self.Session = session_factory

    async def verify_removal(self, evidence):
        """Complete, read-only observation of the original workspace and identity.

        The ordinary display inventory normalizes incomplete provider payloads.
        Absence needs stricter evidence: bounded pagination, authoritative totals,
        known identities, and both the original member ID and email absent.
        """
        from app.services.member_identity import MemberIdentityService
        return await MemberIdentityService(self.Session).verify_absence(evidence)

    async def inspect_many(self, team_id, emails):
        from app.services.member_identity import MemberIdentityService
        service = MemberIdentityService(self.Session)
        snapshot = await service.read_snapshot(team_id)
        await service.remember_official(snapshot)
        return {email: await service.inspect(team_id, email, snapshot=snapshot, remember=False)
                for email in set(emails)}

    async def inspect(self, team_id, email):
        from app.services.member_identity import MemberIdentityService
        result = await MemberIdentityService(self.Session).inspect(team_id, email)
        if result.get("success") and _remote_account.get() and result.get("account_id") != _remote_account.get():
            return {"success": False, "error": "工作区上游身份已变化"}
        return result

    async def invite(self, team_id, email, seat_type, resend=False):
        from app.services.team import team_service
        async with self.Session() as db:
            team = await db.get(Team, team_id)
            if not team or team.status not in ("active", "full") or not team_warranty_enabled(team, seat_type):
                return {"success": False, "uncertain": False, "error": "目标工作区不可用"}
            if _remote_account.get() and team.account_id != _remote_account.get():
                return {"success": False, "uncertain": False, "error": "工作区上游身份已变化"}
            expected_account_id = team.account_id
            token = await team_service.ensure_access_token(team, db)
            if not token:
                return {"success": False, "uncertain": False, "error": "工作区凭证不可用"}
            result = await team_service.chatgpt_service.send_invite(
                token, team.account_id, email, db, identifier=team.email,
                seat_type="prolite" if seat_type == "premium" else "default",
                resend=bool(resend))
            if not result.get("success"):
                return result
        # A successful HTTP response is not enough: some provider responses
        # acknowledge an invite that never appears in the workspace. Confirm
        # the target in the official member/invite snapshot before accepting
        # the operation; the normal reconciliation loop handles propagation
        # delays and retries without sending a duplicate invite.
        observed = await self.inspect(team_id, email)
        if (observed.get("success") and observed.get("complete") is True
                and observed.get("account_id") == expected_account_id):
            if observed.get("present") and observed.get("seat_type") == seat_type:
                return {
                    **result,
                    **observed,
                    "success": True,
                    "status": observed.get("status") or "invited",
                    "invite_sent": True,
                    "visibility_pending": False,
                }
            return {
                **result,
                "success": False,
                "uncertain": True,
                "status": "awaiting_visibility",
                "error": "邀请已发送，但工作区名单尚未确认该邮箱及对应席位，等待再次核验",
                "visibility_pending": True,
            }
        return {
            **result,
            "success": False,
            "uncertain": True,
            "status": "awaiting_visibility",
            "error": observed.get("error") or "邀请已发送，但暂时无法完整核验工作区成员状态",
            "visibility_pending": True,
        }

    async def live_seat_available(self, team_id, seat_type):
        """Read the provider's live subscription and report whether a free seat exists.

        The stored ``remote_seat_capacity`` snapshot can be up to a minute stale; a
        seat freed by a concurrent replace (or consumed by one) is invisible within
        that window.  Authorising the invite against the provider's current
        ``available`` avoids the workspace silently expanding (and billing) seats.
        Returns ``None`` when the live read is unavailable so callers can fail open
        to the existing snapshot-based check.
        """
        from app.services.team import team_service
        async with self.Session() as db:
            team = await db.get(Team, team_id)
            if not team or not team.account_id:
                return None
            token = await team_service.ensure_access_token(team, db)
            if not token:
                return None
            result = await team_service.chatgpt_service.get_subscription_seats(
                token, team.account_id, db, identifier=team.email or "seat-gate")
        if not result.get("success"):
            return None
        provider_type = "prolite" if seat_type == "premium" else "default"
        details = (result.get("seat_capacity") or {}).get(provider_type)
        if not isinstance(details, dict):
            return None
        return bool(details.get("available", 0) > 0)

    async def remove(self, team_id, email):
        from app.services.team import team_service
        observed = await self.inspect(team_id, email)
        if not observed.get("success"):
            terminal_status = _remote_workspace_terminal_status(observed)
            if terminal_status:
                async with self.Session() as db:
                    team = await db.get(Team, team_id)
                    if team and (not _remote_account.get() or team.account_id == _remote_account.get()):
                        team.status = terminal_status
                        team.identity_error = observed.get("error_code") or "remote_workspace_unavailable"
                        if terminal_status == "deleted":
                            team.redemption_enabled = False
                            team.redemption_disabled_reason = "官方母号或工作区已删除"
                        await db.commit()
                return {
                    "success": True,
                    "already_absent": True,
                    "workspace_terminal": terminal_status,
                    "error_code": observed.get("error_code"),
                    "error": "官方母号或工作区已不存在，已按本地清退处理",
                }
            return {"success": False, "uncertain": False,
                    "status_code": observed.get("status_code"), "error_code": observed.get("error_code"),
                    "error": observed.get("error") or "移除前核查失败，未发送移除请求"}
        if not observed.get("present"):
            verified = await self.verify_removal({"team_id": team_id, "account_id": observed.get("account_id"),
                "email": email, "target": "member" if observed.get("known_user_id") else "invite",
                "user_id": observed.get("known_user_id")})
            if verified.get("success") and verified.get("complete") and not verified.get("present"):
                return {"success": True, "already_absent": True}
            return {"success": False, "uncertain": False,
                    "status_code": verified.get("status_code"),
                    "error_code": verified.get("error_code") or (
                        "anonymous_cleanup_pending" if observed.get("anonymous_uid_unmatched") else "absence_unverified"),
                    "error": "名单含无邮箱成员且本绑定没有 UID；匿名清理任务正在自动处理，随后自动核验关闭"
                    if observed.get("anonymous_uid_unmatched") else
                    verified.get("error") or "无法完整确认成员缺席，系统将自动重试"}
        async with self.Session() as db:
            from app.services.member_identity import readable_workspace
            team = await readable_workspace(db, team_id)
            if not team or team.account_id != observed.get("account_id") or (_remote_account.get() and team.account_id != _remote_account.get()):
                return {"success": False, "uncertain": False, "error": "工作区上游身份已变化"}
            token = await team_service.ensure_access_token(team, db)
            if not token:
                return {"success": False, "uncertain": False, "error": "工作区凭证不可用，未发送移除请求"}
            if observed["status"] == "joined":
                if observed.get("member_role") not in ("standard-user", "member"):
                    return {"success": False, "uncertain": False, "error": "该成员角色不允许由卡密清退，未发送移除请求"}
                if not observed.get("user_id"):
                    return {"success": False, "uncertain": False, "error": "无法确认成员身份"}
                result = await team_service.chatgpt_service.delete_member(
                    token, team.account_id, observed["user_id"], db, identifier=team.email, email=email)
            else:
                result = await team_service.chatgpt_service.delete_invite(
                    token, team.account_id, email, db, identifier=team.email)
        if not result.get("success"):
            return result
        # 202 only acknowledges asynchronous work, not its completion. Never
        # automatically settle it or a lost response from current absence.
        if result.get("status_code") not in (200, 204):
            return {"success": False, "uncertain": True, "error": "移除请求尚无明确终结响应"}
        return {"success": False, "uncertain": True, "request_settled": True,
            "removal_evidence": {"team_id": team_id, "account_id": observed["account_id"], "email": email,
                "target": "member" if observed["status"] == "joined" else "invite",
                "user_id": observed.get("user_id") if observed["status"] == "joined" else None,
                "status_code": result["status_code"]},
            "error": "删除请求已成功结束，等待成员和邀请列表同步"}


async def finish_external_binding(db, account_id, email):
    """Complete a legacy invite fence only after durable local entitlement exists."""
    email = str(email or "").strip().lower()
    key = digest(str(account_id) + "\n" + email)
    async with write_transaction(db):
        guard = await db.get(WarrantyMemberGuard, key)
        if not guard or not guard.owner or not guard.owner.startswith("external:") or guard.phase != "invite_confirmed":
            return False
        if not await _protected(db, guard.team_id, email):
            return False
        guard.owner, guard.phase, guard.lease_until = None, "idle", None
        return True


async def release_external_invite_guard(db, account_id, email):
    """Drop a one-shot invite fence when the invite provably never landed.

    ``chatgpt_service.send_invite`` resolves its lease to ``invite_confirmed``
    on any HTTP 200, including the "ghost success" where the provider returns an
    empty ``account_invites`` list and silently creates nothing.  The caller that
    detects that empty list must explicitly release the fence, otherwise the
    ``external:`` holder is never cleaned up and every later attempt for the same
    (team, email) is rejected with 409 until the lease window lapses.
    """
    email = str(email or "").strip().lower()
    key = digest(str(account_id) + "\n" + email)
    async with write_transaction(db):
        guard = await db.get(WarrantyMemberGuard, key)
        if not guard or not guard.owner or not guard.owner.startswith("external:"):
            return False
        if guard.phase not in ("invite_confirmed", "uncertain", "held", "sending"):
            return False
        guard.owner, guard.phase, guard.lease_until = None, "idle", None
        return True


async def release_member_warranty_binding(db, team_id, email, *, reason="admin_removed"):
    """Release any live multi-account warranty binding for a member an admin removed.

    ``revoke_team_invite`` / ``delete_team_member`` only reconcile *standard*
    redemption codes; a member who joined through a ``multi_account`` warranty
    card keeps their ``WarrantyBinding``/``RedemptionRecord`` otherwise, so the
    card still reports the email as bound and blocks re-binding it.  Called after
    the remote member/invite is already gone, so the mapping is marked removed.
    """
    email = str(email or "").strip().lower()
    if not team_id or not email:
        return 0
    released = 0
    async with write_transaction(db):
        bindings = list((await db.scalars(select(WarrantyBinding).where(
            WarrantyBinding.team_id == int(team_id),
            func.lower(WarrantyBinding.email) == email,
            WarrantyBinding.state.in_(("reserved", "invited", "joined", "releasing", "review")),
        ))).all())
        for binding in bindings:
            await MultiAccountWarrantyService()._release_binding(
                db, binding, reason, remote_removed=True)
            await db.flush()
            released += 1
    return released


multi_account_warranty_service = MultiAccountWarrantyService()
