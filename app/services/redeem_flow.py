"""
兑换流程服务 (Redeem Flow Service)
协调兑换码验证, Team 选择和加入 Team 的完整流程
"""
import logging
import asyncio
import json
import random
import secrets
import traceback
from typing import Optional, Dict, Any, List, Set
from datetime import datetime, timedelta
import pytz
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import AsyncSessionLocal
from app.config import settings as app_settings

from app.models import AgentCodeAllocation, AgentOrderItem, AssetReservation, CardProduct, CredentialAsset, RedemptionCode, RedemptionRecord, Team, TeamSeatPool
from app.services.redemption import RedemptionService
from app.services.team import TeamService
from app.services.warranty import warranty_service
from app.services.notification import notification_service
from app.services.audit import audit_business_event
from app.services.lifecycle_lock import REDEMPTION_CLAIM_TIMEOUT, lock_code_lifecycle
from app.services.seat_inventory import SeatInventoryError, seat_inventory_service
from app.services.settings import (
    settings_service,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
)
from app.services.json_delivery import json_delivery_service, mask_email
from app.utils.time_utils import get_now
from app.utils.redaction import short_redemption_code
from app.utils.redaction import fingerprint
from app.utils.warranty_duration import total_warranty_hours
from app.utils.warranty_seats import team_warranty_enabled
from app.services.redemption_diagnostics import failure

logger = logging.getLogger(__name__)

ALREADY_IN_TEAM_KEYWORDS = ["already in workspace", "already in team", "already a member"]
_REDEMPTION_STATUS_SALT = "redeem-status-v1"
_REDEMPTION_STATUS_MAX_AGE_SECONDS = 180 * 24 * 60 * 60


def _is_rate_limited_result(result: Dict[str, Any]) -> bool:
    status_code = int(result.get("status_code") or 0)
    error_code = str(result.get("error_code") or "").casefold()
    error = str(result.get("error") or "").casefold()
    return (
        status_code == 429
        or error_code in {"rate_limit_exceeded", "too_many_requests", "requests_limit_reached"}
        or "429" in error
        or "too many requests" in error
        or "rate limit" in error
        or "rate_limit" in error
        or "限流" in error
    )
# 全局 Team 锁: 针对 Team 进行加锁，防止并发拉人导致的人数状态不同步
_team_locks: Dict[Any, asyncio.Lock] = {}
_team_lock_refs: Dict[Any, int] = {}
_team_locks_guard = asyncio.Lock()


class _KeyedLockManager:
    """按 key 分配 asyncio.Lock，使用引用计数在无使用者时自动释放。"""

    def __init__(self, locks: Dict[Any, asyncio.Lock], refs: Dict[Any, int], guard: asyncio.Lock):
        self._locks = locks
        self._refs = refs
        self._guard = guard

    def acquire(self, key: Any):
        return _KeyedLockContext(self, key)


class _KeyedLockContext:
    def __init__(self, manager: _KeyedLockManager, key: Any):
        self._manager = manager
        self._key = key
        self._lock: Optional[asyncio.Lock] = None

    async def __aenter__(self):
        async with self._manager._guard:
            lock = self._manager._locks.get(self._key)
            if lock is None:
                lock = asyncio.Lock()
                self._manager._locks[self._key] = lock
            self._manager._refs[self._key] = self._manager._refs.get(self._key, 0) + 1
            self._lock = lock
        try:
            await self._lock.acquire()
        except BaseException:
            await self._drop_reference()
            raise
        return self._lock

    async def __aexit__(self, exc_type, exc, tb):
        try:
            self._lock.release()
        finally:
            await self._drop_reference()

    async def _drop_reference(self):
        async with self._manager._guard:
            new_refs = self._manager._refs.get(self._key, 1) - 1
            if new_refs <= 0:
                self._manager._refs.pop(self._key, None)
                current_lock = self._manager._locks.get(self._key)
                if current_lock is self._lock and not self._lock.locked():
                    self._manager._locks.pop(self._key, None)
            else:
                self._manager._refs[self._key] = new_refs


_team_lock_manager = _KeyedLockManager(_team_locks, _team_lock_refs, _team_locks_guard)


def active_team_ids() -> Set[int]:
    return {int(key) for key, count in _team_lock_refs.items() if count > 0}


class RedeemFlowService:
    """兑换流程场景服务类"""

    # OpenAI 的成员列表在邀请成功后可能延迟几十秒才更新。批量兑换时必须
    # 按 Team 合并校验，否则每张卡各自轮询会形成同步风暴。
    _REDEEM_VERIFY_WINDOW_SECONDS = 60
    _REDEEM_VERIFY_INTERVAL_SECONDS = 10

    def __init__(self):
        """初始化兑换流程服务"""
        from app.services.chatgpt import chatgpt_service
        self.redemption_service = RedemptionService()
        self.warranty_service = warranty_service
        self.team_service = TeamService()
        self.chatgpt_service = chatgpt_service
        self._verify_pending: Dict[int, Dict[str, float]] = {}
        self._verify_tasks: Dict[int, asyncio.Task] = {}
        self._verify_guard = asyncio.Lock()

    @staticmethod
    def _status_serializer() -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(
            app_settings.effective_session_secret_key,
            salt=_REDEMPTION_STATUS_SALT,
        )

    def create_status_token(self, record_id: int, email: str, team_id: int) -> str:
        return self._status_serializer().dumps({
            "record_id": int(record_id),
            "email": self.team_service._normalize_member_email(email),
            "team_id": int(team_id),
        })

    def parse_status_token(self, token: str) -> Dict[str, Any]:
        try:
            return self._status_serializer().loads(
                token,
                max_age=_REDEMPTION_STATUS_MAX_AGE_SECONDS,
            )
        except SignatureExpired as exc:
            raise ValueError("兑换状态凭证已过期") from exc
        except BadSignature as exc:
            raise ValueError("兑换状态凭证无效") from exc

    @staticmethod
    def _to_timezone_iso(value: Optional[datetime]) -> Optional[str]:
        """将数据库中的本地 naive 时间统一输出为带偏移量 ISO 8601。"""
        if value is None:
            return None
        timezone = pytz.timezone(app_settings.timezone)
        aware_value = (
            timezone.localize(value)
            if value.tzinfo is None
            else value.astimezone(timezone)
        )
        return aware_value.isoformat()

    @staticmethod
    def _remaining_seconds(value: Optional[datetime]) -> Optional[int]:
        if value is None:
            return None
        return max(int((value - get_now()).total_seconds()), 0)

    @staticmethod
    def _resolve_warranty_requirement(code_meta: Dict[str, Any]) -> bool:
        return bool(code_meta.get("has_warranty"))

    @staticmethod
    def _resolve_seat_type(code_meta: Dict[str, Any]) -> str:
        value = str(code_meta.get("seat_type") or "standard").strip().lower()
        return "premium" if value == "premium" else "standard"

    @staticmethod
    async def _claim_redemption_code(
        db_session: AsyncSession,
        code: str,
        claim_token: str,
    ) -> bool:
        claim_time = get_now()
        result = await db_session.execute(
            update(RedemptionCode)
            .where(
                RedemptionCode.code == code,
                or_(
                    RedemptionCode.redeeming_token.is_(None),
                    RedemptionCode.redeeming_at.is_(None),
                    RedemptionCode.redeeming_at < claim_time - REDEMPTION_CLAIM_TIMEOUT,
                ),
            )
            .values(redeeming_at=claim_time, redeeming_token=claim_token)
        )
        return (result.rowcount or 0) > 0

    @staticmethod
    async def _release_redemption_claim(
        db_session: AsyncSession,
        code: str,
        claim_token: str,
    ) -> None:
        await db_session.execute(
            update(RedemptionCode)
            .where(
                RedemptionCode.code == code,
                RedemptionCode.redeeming_token == claim_token,
            )
            .values(redeeming_at=None, redeeming_token=None)
        )

    @staticmethod
    def _get_team_mode_label(warranty_required: Optional[bool]) -> str:
        if warranty_required is True:
            return "质保 Team"
        if warranty_required is False:
            return "非质保 Team"
        return "Team"

    @staticmethod
    def _is_seat_full(live_count: int, max_members: int, margin: int = 0) -> bool:
        """邀请前席位判定：实测人数 >= 有效上限（max_members - 安全余量）即视为满。

        安全余量用于：真实席位上限不在 OpenAI API 中暴露（已实测确认），当管理员配置的
        上限可能略高于真实时，提前一档拒绝，杜绝超席扣费。有效上限 <= 0 时恒满
        （宁可全拒绝也不冒扣费风险）。
        """
        effective_limit = max_members - max(int(margin or 0), 0)
        return live_count >= effective_limit

    async def _precheck_team_seats(
        self,
        access_token: str,
        team: Team,
        db_session: AsyncSession,
    ) -> Optional[int]:
        """邀请前实时复查 Team 远端占席人数（成员 + 待邀请）。

        OpenAI 对"已满团队再发邀请"会静默扩席扣费，因此发邀请前必须拿到
        实测占席数再决定是否放行。

        Returns:
            实测人数（成员 total + 待邀请 total）；
            get_members/get_invites 任一失败返回 None，调用方按 fail-closed 处理。
        """
        try:
            members_res = await self.chatgpt_service.get_members(
                access_token,
                team.account_id,
                db_session,
                identifier=team.email or "redeem",
            )
            if not members_res.get("success"):
                logger.warning(f"Team {team.id} 邀请前复查成员列表失败: {members_res.get('error')}")
                return None

            invites_res = await self.chatgpt_service.get_invites(
                access_token,
                team.account_id,
                db_session,
                identifier=team.email or "redeem",
            )
            if not invites_res.get("success"):
                logger.warning(f"Team {team.id} 邀请前复查邀请列表失败: {invites_res.get('error')}")
                return None

            member_items = members_res.get("members") or []
            invite_items = invites_res.get("items") or []
            member_total = int(members_res.get("total") or len(member_items))
            # 部分 API 只返回 total，不返回完整 items；这仍可用于占席计数。
            # 只有明确 items 非空且与 total 不一致时才判定响应不完整。
            if member_items and member_total != len(member_items):
                logger.warning("Team %s 实时成员 total/items 不一致，按保守规则拒绝本次邀请", team.id)
                return None
            # 只把仍处于 pending/invited 等活动状态的邀请计入占席，
            # 避免取消/已接受邀请或重复记录把最后一个席位误判为满。
            pending_invites = self.team_service._filter_pending_invites(
                invite_items,
                joined_emails={
                    self.team_service._member_email_from_payload(item)
                    for item in member_items
                    if self.team_service._member_email_from_payload(item)
                },
            )
            invite_total = int(invites_res.get("total") or len(invite_items))
            if invite_items and invite_total != len(invite_items):
                logger.warning("Team %s 实时邀请 total/items 不一致，按保守规则拒绝本次邀请", team.id)
                return None
            standard_member_count = TeamService._count_standard_seats(
                member_items,
                member_total,
            )
            standard_invite_count = TeamService._count_standard_seats(
                pending_invites,
                len(pending_invites),
            )
            live_count = standard_member_count + standard_invite_count
            logger.info(
                "Team %s 标准席位邀请前实时复查: 标准成员=%s 标准待邀请=%s "
                "官方总成员=%s 官方总邀请=%s 标准合计=%s 上限=%s",
                team.id,
                standard_member_count,
                standard_invite_count,
                member_total,
                invite_total,
                live_count,
                team.max_members,
            )
            return live_count
        except Exception as e:
            logger.error(f"Team {team.id} 邀请前实时复查异常: {e}")
            return None

    async def _publish_live_seat_snapshot(
        self,
        team: Team,
        snapshot: Dict[str, Any],
        db_session: AsyncSession,
    ) -> None:
        """Publish a validated live seat snapshot for the public inventory."""
        raw_capacity = snapshot.get("capacity") if isinstance(snapshot, dict) else None
        if not isinstance(raw_capacity, dict):
            return
        capacity = {
            str(kind).strip().lower(): dict(details)
            for kind, details in raw_capacity.items()
            if isinstance(details, dict)
        }
        if not capacity:
            return
        now = get_now()
        capacity["_sync"] = {
            "source": "redeem-live-preflight",
            "status": "synced",
            "attempt_started_at": now.isoformat(),
            "last_attempt_at": now.isoformat(),
            "last_success_at": now.isoformat(),
            "error_code": None,
            "interval_seconds": 60,
        }
        team.remote_seat_capacity = json.dumps(
            capacity, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        )
        team.remote_seat_synced_at = now
        counts = snapshot.get("counts")
        if isinstance(counts, dict):
            team.remote_seat_type_counts = json.dumps(
                counts, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
            )
        maximum = snapshot.get("maximum")
        if isinstance(maximum, int) and maximum > 0:
            team.remote_maximum_seats = maximum
        entitled = snapshot.get("entitled")
        if isinstance(entitled, int) and entitled > 0:
            team.remote_seats_entitled = entitled

        standard = capacity.get("default") or {}
        if isinstance(standard.get("occupied"), int):
            team.current_members = max(0, int(standard["occupied"]))

        premium = capacity.get("prolite") or {}
        if isinstance(premium.get("occupied"), int):
            pool = await db_session.scalar(select(TeamSeatPool).where(
                TeamSeatPool.team_id == team.id,
                TeamSeatPool.seat_type == "premium",
            ))
            if pool is not None:
                pool.remote_member_count = max(0, int(premium["occupied"]))
                if (pool.limit_source or "official") != "manual" and isinstance(premium.get("paid"), int):
                    pool.manual_limit = max(0, int(premium["paid"]))
        await db_session.commit()

    async def _precheck_premium_seat(
        self,
        access_token: Optional[str],
        team: Team,
        db_session: AsyncSession,
    ) -> Optional[bool]:
        """Confirm official operational availability, including pending invites."""
        del access_token  # the bounded live snapshot obtains a current token itself
        try:
            pool = (await db_session.execute(
                select(TeamSeatPool).where(
                    TeamSeatPool.team_id == team.id,
                    TeamSeatPool.seat_type == "premium",
                )
            )).scalar_one_or_none()
            if pool is None or not pool.enabled:
                return False

            from app.register.workspace_allocation import free_seats, live_snapshot

            snapshot = await asyncio.wait_for(
                live_snapshot(db_session, team), timeout=45,
            )
            await self._publish_live_seat_snapshot(team, snapshot, db_session)
            capacity = snapshot.get("capacity") or {}
            provider_type = str(pool.provider_seat_type or "prolite").strip().lower()
            details = capacity.get(provider_type)
            if not isinstance(details, dict):
                return None
            provider_available = max(
                0,
                min(
                    int(details.get("available") or 0),
                    int(details.get("paid") or 0) - int(details.get("occupied") or 0),
                ),
            )
            operational_available = free_seats(snapshot, "premium")
            provider_paid = int(details.get("paid") or 0)
            provider_occupied = int(details.get("occupied") or 0)
            if (pool.limit_source or "official") == "manual":
                effective_limit = int(pool.manual_limit or 0)
                effective_occupied = int(pool.remote_member_count or 0)
            else:
                # The live provider snapshot is authoritative in automatic
                # mode. A stale cached manual_limit must not turn a positive
                # official balance into "库存不足".
                effective_limit = provider_paid
                effective_occupied = provider_occupied
            manual_available = max(
                0,
                effective_limit
                - effective_occupied
                - int(pool.reserved_count or 0),
            )
            remaining = max(0, min(provider_available, operational_available, manual_available))
            logger.info(
                "Team %s 高级席位实时复查: paid=%s available=%s occupied=%s "
                "operational_available=%s manual_remaining=%s",
                team.id,
                details.get("paid"),
                details.get("available"),
                details.get("occupied"),
                operational_available,
                manual_available,
            )
            return remaining > 0
        except Exception as exc:
            logger.warning("Team %s 高级席位实时复查失败: %s", team.id, exc)
            return None

    async def _release_provisional_seat(
        self,
        team_id: int,
        db_session: AsyncSession,
        seat_type: str,
    ) -> None:
        if seat_type == "premium":
            await self.team_service.release_premium_reserved_seat(team_id, db_session)
            return
        await self.team_service.release_reserved_seat(
            team_id=team_id,
            db_session=db_session,
            pool_type="normal",
        )

    async def _upsert_member_mapping(
        self,
        team_id: int,
        email: str,
        *,
        status: str,
        db_session: AsyncSession,
        source: str,
        seat_type: Optional[str] = None,
    ) -> Any:
        """Persist seat metadata while remaining compatible with legacy service stubs."""
        kwargs = {
            "team_id": team_id,
            "email": email,
            "status": status,
            "db_session": db_session,
            "source": source,
        }
        if seat_type is not None:
            kwargs["seat_type"] = seat_type
        try:
            return await self.team_service.upsert_team_email_mapping(**kwargs)
        except TypeError as exc:
            if "unexpected keyword argument 'seat_type'" not in str(exc):
                raise
            kwargs.pop("seat_type", None)
            return await self.team_service.upsert_team_email_mapping(**kwargs)

    async def verify_code_and_get_teams(
        self,
        code: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        验证兑换码并返回可用 Team 列表
        针对 aiosqlite 进行优化，避免 greenlet_spawn 报错
        """
        try:
            # 1. 验证兑换码
            validate_result = await self.redemption_service.validate_code(code, db_session)

            if not validate_result["success"]:
                return {
                    "success": False,
                    "valid": False,
                    "reason": None,
                    "teams": [],
                    "error": validate_result["error"]
                }

            # 如果是已经标记为过期了
            if not validate_result["valid"] and validate_result.get("reason") == "兑换码已过期 (超过首次兑换截止时间)":
                try:
                    await db_session.commit()
                except Exception:
                    pass

            if not validate_result["valid"]:
                return {
                    "success": True,
                    "valid": False,
                    "reason": validate_result["reason"],
                    "teams": [],
                    "error": None
                }

            # 2. 普通码固定从 normal Team 中按质保属性分流。
            code_meta = validate_result.get("redemption_code") or {}
            product_preview = None
            if code_meta.get("fixed_expires_at"):
                issued_product = await db_session.get(CardProduct, code_meta.get("product_id")) if code_meta.get("product_id") else None
                product_preview = {"name": issued_product.name if issued_product else "Team 商品",
                    "fixed_expires_at": code_meta["fixed_expires_at"], "has_warranty": code_meta.get("has_warranty")}
            delivery_mode = str(code_meta.get("delivery_mode") or "invite").lower()
            if delivery_mode == "json":
                reservation_result = await db_session.execute(
                    select(AssetReservation, CredentialAsset)
                    .join(CredentialAsset, CredentialAsset.id == AssetReservation.asset_id)
                    .where(
                        AssetReservation.redemption_code_id == int(code_meta.get("id")),
                        AssetReservation.status == "reserved",
                    )
                )
                reservation_pair = reservation_result.first()
                if reservation_pair is None:
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "delivery_mode": "json",
                        "product": None,
                        "error": "该卡密暂时没有可交付的 JSON 资产",
                    }
                _reservation, asset = reservation_pair
                if asset.status != "reserved" or asset.reserved_code_id != int(code_meta["id"]):
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "delivery_mode": "json",
                        "product": None,
                        "error": "绑定的 JSON 资产已不可用",
                    }
                product = await db_session.get(CardProduct, code_meta.get("product_id")) if code_meta.get("product_id") else None
                return {
                    "success": True,
                    "valid": True,
                    "reason": "兑换码有效",
                    "teams": [],
                    "delivery_mode": "json",
                    "product": {
                        "id": product.id,
                        "name": product.name,
                        "sku": product.sku,
                        "valid_hours_after_redeem": code_meta.get("valid_hours_after_redeem"),
                        "fixed_expires_at": code_meta.get("fixed_expires_at"),
                        "has_warranty": bool(code_meta.get("has_warranty")),
                        "warranty_hours": code_meta.get("warranty_hours"),
                    } if product else None,
                    "asset_preview": {"email": mask_email(asset.email_normalized), "schema_version": asset.schema_version},
                    "error": None,
                }
            warranty_required = self._resolve_warranty_requirement(code_meta)
            seat_type = self._resolve_seat_type(code_meta)

            # 下单占位卡已经拥有专属席位。验证页面必须返回这张卡绑定的
            # Team，不能再用“尚未售出的库存”条件把它排除掉。
            order_reservation = await seat_inventory_service.reservation_for_code(
                db_session, code,
            )
            if order_reservation is not None:
                now = get_now()
                if order_reservation.status != "reserved":
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": "该卡密的预留席位已失效",
                    }
                if order_reservation.expires_at and now >= order_reservation.expires_at:
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": "卡密已超期未兑换，席位正在释放",
                    }
                reserved_seat_type = self._resolve_seat_type({
                    "seat_type": getattr(order_reservation, "seat_type", "standard"),
                })
                if reserved_seat_type != seat_type:
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": "该卡密的席位类型与预留记录不匹配",
                    }

                team = await db_session.get(Team, order_reservation.team_id)
                if (
                    team is None
                    or team.pool_type != "normal"
                    or team.status not in {"active", "full"}
                    or (team.expires_at is not None and team.expires_at < now)
                    or team_warranty_enabled(team, seat_type) != bool(warranty_required)
                ):
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": (
                            "卡密有效，但预留母号订阅欠费，暂时无法发送邀请；"
                            "卡密不会被消耗，请联系管理员处理账单"
                            if team is not None and team.status == "delinquent"
                            else "预留席位对应的 Team 已不可用"
                        ),
                    }

                if seat_type == "premium":
                    premium_pool = (await db_session.execute(
                        select(TeamSeatPool).where(
                            TeamSeatPool.team_id == team.id,
                            TeamSeatPool.seat_type == "premium",
                        )
                    )).scalar_one_or_none()
                    reserved_seat_available = bool(
                        premium_pool is not None
                        and premium_pool.enabled
                        and int(premium_pool.remote_member_count or 0)
                        < int(premium_pool.manual_limit or 0)
                    )
                else:
                    reserved_seat_available = (
                        int(team.current_members or 0) < int(team.max_members or 0)
                    )
                if not reserved_seat_available:
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": "该卡密绑定的预留席位当前已满，请联系管理员处理",
                    }

                teams = [{
                    "id": team.id,
                    "team_name": team.team_name,
                    "current_members": team.current_members,
                    "max_members": team.max_members,
                    "seat_type": seat_type,
                    "seat_type_label": "高级席位" if seat_type == "premium" else "标准席位",
                    "expires_at": team.expires_at.isoformat() if team.expires_at else None,
                    "subscription_plan": team.subscription_plan,
                }]
                logger.info(
                    "验证下单占位兑换码成功: %s, 绑定 Team: %s",
                    short_redemption_code(code),
                    team.id,
                )
                return {
                    "success": True,
                    "valid": True,
                    "reason": "兑换码有效",
                    "teams": teams,
                    "delivery_mode": "invite",
                    "product": product_preview,
                    "error": None,
                }

            teams_result = await self.team_service.get_available_teams(
                db_session,
                pool_type="normal",
                warranty_required=warranty_required,
                seat_type=seat_type,
            )

            if not teams_result["success"]:
                return {
                    "success": False,
                    "valid": True,
                    "reason": "兑换码有效",
                    "teams": [],
                    "error": teams_result["error"]
                }
            teams = teams_result["teams"]
            allowed_ids = (validate_result.get("redemption_code") or {}).get("allowed_team_ids")
            if allowed_ids is not None:
                teams = [team for team in teams if team["id"] in allowed_ids]

            logger.info(f"验证兑换码成功: {code}, 可用 Team 数量: {len(teams)}")

            return {
                "success": True,
                "valid": True,
                "reason": "兑换码有效",
                "teams": teams,
                "delivery_mode": "invite",
                "product": product_preview,
                "error": None
            }

        except Exception as e:
            logger.error(f"验证兑换码并获取 Team 列表失败: {e}")
            logger.error(traceback.format_exc())
            return {
                "success": False,
                "valid": False,
                "reason": None,
                "teams": [],
                "error": f"验证失败: {str(e)}"
            }

    async def select_team_auto(
        self,
        db_session: AsyncSession,
        email: Optional[str] = None,
        exclude_team_ids: Optional[List[int]] = None,
        warranty_required: Optional[bool] = None,
        seat_type: str = "standard",
        allowed_team_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        自动选择一个可用的 Team。
        如果提供邮箱，优先使用本地 Team-邮箱映射表排除该邮箱已占用的 Team。
        """
        try:
            excluded_ids = set(exclude_team_ids or [])
            mapped_team_ids = set()
            if email:
                mapped_team_ids = set(
                    await self.team_service.get_active_team_ids_for_email(
                        email,
                        db_session,
                        pool_type="normal",
                    )
                )
                excluded_ids.update(mapped_team_ids)

            seat_type = "premium" if str(seat_type or "standard").lower() == "premium" else "standard"
            if seat_type == "premium":
                conditions = [
                    Team.identity_status != "invalid",
                    Team.status.in_(("active", "full")),
                    Team.redemption_enabled.is_(True),
                    Team.pool_type == "normal",
                    TeamSeatPool.seat_type == "premium",
                    TeamSeatPool.enabled.is_(True),
                    or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
                ]
                self.team_service._append_warranty_seat_condition(conditions, warranty_required, seat_type)
                if allowed_team_ids is not None:
                    conditions.append(Team.id.in_(allowed_team_ids))
                stmt = select(Team).join(TeamSeatPool, TeamSeatPool.team_id == Team.id).where(*conditions)
                if excluded_ids:
                    stmt = stmt.where(Team.id.not_in(sorted(excluded_ids)))
                stmt = stmt.order_by(TeamSeatPool.remote_member_count.asc(), Team.id.asc())
                result = await db_session.execute(stmt)
                candidates = result.scalars().all()
                # manual_limit 只是本地上限，不代表官方还有可分配席位；必须叠加官方
                # operational_available 判定，有真实余量的母号之间随机分配。
                team = None
                if candidates:
                    pools = {pool.team_id: pool for pool in (await db_session.scalars(
                        select(TeamSeatPool).where(
                            TeamSeatPool.team_id.in_([candidate.id for candidate in candidates]),
                            TeamSeatPool.seat_type == "premium"))).all()}
                    eligible = [candidate for candidate in candidates
                                if TeamService._premium_seat_availability(
                                    candidate, pools.get(candidate.id)).get("available")]
                    if eligible:
                        random.shuffle(eligible)
                        team = eligible[0]
                if not team:
                    reserved_only_conditions = [
                        Team.status.in_(("active", "full")),
                        Team.identity_status != "invalid",
                        Team.redemption_enabled.is_(True),
                        Team.pool_type == "normal",
                        TeamSeatPool.seat_type == "premium",
                        TeamSeatPool.enabled.is_(True),
                        TeamSeatPool.reserved_count > 0,
                        or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
                    ]
                    self.team_service._append_warranty_seat_condition(
                        reserved_only_conditions,
                        warranty_required,
                        seat_type,
                    )
                    reserved_only_stmt = (
                        select(Team.id)
                        .join(TeamSeatPool, TeamSeatPool.team_id == Team.id)
                        .where(*reserved_only_conditions)
                        .limit(1)
                    )
                    if allowed_team_ids is not None:
                        reserved_only_stmt = reserved_only_stmt.where(Team.id.in_(allowed_team_ids))
                    if excluded_ids:
                        reserved_only_stmt = reserved_only_stmt.where(
                            Team.id.not_in(sorted(excluded_ids))
                        )
                    if await db_session.scalar(reserved_only_stmt) is not None:
                        return {
                            **failure(
                                "当前高级空位均已由已付款订单卡锁定；请使用对应订单卡兑换，或先退款释放席位",
                                error_code="PREMIUM_PROVIDER_FULL",
                            ),
                            "team_id": None,
                        }
                    return {
                        **failure("没有可用的高级席位", error_code="PREMIUM_PROVIDER_FULL"),
                        "team_id": None,
                    }
                return {"success": True, "team_id": team.id, "error": None}

            # 查找所有 active 且未满的 Team
            conditions = [
                Team.identity_status != "invalid",
                Team.status.in_(("active", "full")),
                Team.redemption_enabled.is_(True),
                Team.pool_type == "normal",
                or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
            ]
            self.team_service._append_warranty_seat_condition(conditions, warranty_required, seat_type)
            if allowed_team_ids is not None:
                conditions.append(Team.id.in_(allowed_team_ids))
            stmt = select(Team).where(*conditions)

            if excluded_ids:
                stmt = stmt.where(Team.id.not_in(sorted(excluded_ids)))

            # 先选当前占用更少的 Team 做均衡分配；同等占用时优先最久没有成功
            # 兑换记录的 Team，避免可用席位相同的情况下长期固定到第一条记录。
            # 席位条件仍由上面的原子查询保证，不会绕过容量限制。
            occupancy_expression = Team.current_members + Team.reserved_members
            last_redeemed_at = (
                select(func.max(RedemptionRecord.redeemed_at))
                .where(
                    RedemptionRecord.team_id == Team.id,
                    RedemptionRecord.status == "active",
                )
                .correlate(Team)
                .scalar_subquery()
            )
            stmt = stmt.with_only_columns(
                Team,
                last_redeemed_at.label("_last_redeemed_at"),
            )
            stmt = stmt.order_by(
                occupancy_expression.asc(),
                last_redeemed_at.asc().nullsfirst(),
                Team.last_sync.asc().nullsfirst(),
                Team.id.asc(),
            )

            result = await db_session.execute(stmt)
            candidate_rows = [
                (candidate, redeemed_at)
                for candidate, redeemed_at in result.all()
                if TeamService._standard_seat_availability(candidate).get("available")
            ]
            candidates = [candidate for candidate, _ in candidate_rows]
            # Keep the existing least-used/least-recently-used ordering for
            # meaningful balancing, but randomize exact ties so equal inventory
            # does not always start with the same Team.
            team = candidates[0] if candidates else None
            if len(candidates) > 1 and team is not None:
                first_occupancy = int(team.current_members or 0) + int(team.reserved_members or 0)
                first_redeemed_at = candidate_rows[0][1]
                first_sync = team.last_sync
                same_occupancy = [
                    candidate for candidate, redeemed_at in candidate_rows
                    if int(candidate.current_members or 0) + int(candidate.reserved_members or 0)
                    == first_occupancy
                    and redeemed_at == first_redeemed_at
                    and candidate.last_sync == first_sync
                ]
                if len(same_occupancy) > 1:
                    random.shuffle(same_occupancy)
                    team = same_occupancy[0]

            if not team:
                team_mode_label = self._get_team_mode_label(warranty_required)
                reason = f"没有可用的{team_mode_label}"
                if mapped_team_ids:
                    reason = f"没有新的可用{team_mode_label}；您已加入所有当前有席位的{team_mode_label}，当前兑换码不会被消耗"
                elif exclude_team_ids:
                    reason = f"您已加入所有可用{team_mode_label}"
                return {**failure(reason, error_code="NO_ELIGIBLE_TEAM"), "team_id": None}

            logger.info(f"自动选择 Team: {team.id}")
            return {
                "success": True,
                "team_id": team.id,
                "error": None
            }

        except Exception as e:
            logger.error(f"自动选择 Team 失败: {e}")
            return {
                **failure(f"自动选择 Team 失败: {str(e)}", error_code="TEAM_SNAPSHOT_STALE"),
                "team_id": None,
            }

    async def validate_team_for_dispatch(
        self,
        db_session: AsyncSession,
        team_id: Optional[int],
        *,
        seat_type: str = "standard",
        warranty_required: Optional[bool] = None,
        allowed_team_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Validate a queued/direct target with the same local rules as auto-routing."""
        try:
            normalized_seat = (
                "premium"
                if str(seat_type or "standard").lower() == "premium"
                else "standard"
            )
            team = await db_session.get(Team, int(team_id)) if team_id is not None else None
            if team is None:
                return failure("目标 Team 不存在", error_code="TEAM_NOT_FOUND", team_id=team_id)
            if allowed_team_ids is not None and team.id not in allowed_team_ids:
                return failure("目标 Team 不在该卡密允许的母号空间范围内", error_code="TEAM_NOT_ELIGIBLE", team_id=team.id)
            if team.pool_type != "normal":
                return failure("目标 Team 不属于当前兑换池", error_code="TEAM_NOT_ELIGIBLE", team_id=team.id)
            if getattr(team, "redemption_enabled", True) is False:
                return failure(
                    getattr(team, "redemption_disabled_reason", None)
                    or "该 Team 已关闭兑换，请联系管理员",
                    error_code="TEAM_REDEMPTION_DISABLED",
                    team_id=team.id,
                )
            if getattr(team, "identity_status", "valid") == "invalid":
                return failure(
                    "目标 Team 身份核验失败，暂不可分配",
                    error_code="TEAM_IDENTITY_INVALID",
                    team_id=team.id,
                )
            if team.expires_at and team.expires_at < get_now():
                return failure("目标 Team 已过期", error_code="TEAM_EXPIRED", team_id=team.id)
            if (
                warranty_required is not None
                and team_warranty_enabled(team, normalized_seat) != bool(warranty_required)
            ):
                return failure(
                    (
                        "当前兑换码仅可加入"
                        + ("已开启质保" if warranty_required else "未开启质保")
                        + "的 Team"
                    ),
                    error_code="TEAM_WARRANTY_MISMATCH",
                    team_id=team.id,
                )

            if normalized_seat == "premium":
                pool = await db_session.scalar(
                    select(TeamSeatPool).where(
                        TeamSeatPool.team_id == team.id,
                        TeamSeatPool.seat_type == "premium",
                    )
                )
                availability = TeamService._premium_seat_availability(team, pool)
                if not availability.get("available"):
                    reason = str(
                        availability.get("reason")
                        or availability.get("label")
                        or "高级席位不可用"
                    )
                    code = (
                        "PREMIUM_MANUAL_LIMIT_REACHED"
                        if availability.get("label") == "手动限额"
                        else "PREMIUM_PROVIDER_FULL"
                    )
                    return failure(reason, error_code=code, team_id=team.id)
            else:
                availability = TeamService._standard_seat_availability(team)
                if not availability.get("available"):
                    reason = str(
                        availability.get("reason")
                        or availability.get("label")
                        or "标准席位不可用"
                    )
                    code = (
                        "TEAM_REDEMPTION_DISABLED"
                        if availability.get("label") == "兑换已关闭"
                        else "STANDARD_PROVIDER_FULL"
                    )
                    return failure(reason, error_code=code, team_id=team.id)
            return {"success": True, "team": team, "team_id": team.id, "error": None}
        except (TypeError, ValueError):
            return failure("目标 Team 编号无效", error_code="TEAM_NOT_FOUND", team_id=team_id)

    async def redeem_and_join_team(
        self,
        email: str,
        code: str,
        team_id: Optional[int],
        db_session: AsyncSession,
        *,
        dispatch_team_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        完整的兑换流程 (带事务和并发控制)
        """
        # 入口处一次性归一化 email，确保 RedemptionRecord / used_by_email
        # 与 TeamEmailMapping、validate_warranty_reuse 的判定基准一致，
        # 避免大小写或前后空格差异导致同一用户的质保被错误吞掉。
        from app.utils.invite_email import normalize_invite_email
        try:
            email = normalize_invite_email(email)
        except ValueError as exc:
            return {"success": False, "error_code": "invalid_email", "error": str(exc)}

        from app.services.redemption_email_policy import redemption_email_conflict
        email_conflict = await redemption_email_conflict(db_session, email, check_pending=False)
        if email_conflict:
            return {"success": False, "error_code": "email_already_used", "error": email_conflict}

        last_error = "未知错误"
        max_retries = 5
        current_target_team_id = team_id if team_id is not None else dispatch_team_id
        core_success = False
        success_result = None
        team_id_final = None
        selected_team_locked = team_id is not None
        excluded_team_ids: Set[int] = set()
        claim_token = secrets.token_urlsafe(24)
        from app.services import redemption_queue

        # Use the same lifecycle lock as expiry, refund, and admin edits so a
        # remote invite cannot race the local reservation into a terminal state.
        async with lock_code_lifecycle(code):
            for attempt in range(max_retries):
                logger.info(f"兑换尝试 {attempt + 1}/{max_retries} (Code: {code}, Email: {email})")
                seat_reserved = False
                claim_acquired = False
                premium_prechecked = False
                allocation = None

                try:
                    validate_result = await self.redemption_service.validate_code(code, db_session)
                    if not validate_result.get("success"):
                        return {"success": False, "error": validate_result.get("error") or "兑换码校验失败"}
                    if not validate_result.get("valid"):
                        return {"success": False, "error": validate_result.get("reason") or "兑换码无效"}
                    code_meta = validate_result.get("redemption_code") or {}
                    allowed_team_ids = code_meta.get("allowed_team_ids")
                    warranty_required = self._resolve_warranty_requirement(code_meta)
                    seat_type = self._resolve_seat_type(code_meta)
                    provider_seat_type = "default"
                    is_virtual_welfare_code = bool(code_meta.get("virtual_welfare_code"))
                    if is_virtual_welfare_code:
                        return {"success": False, "error": "福利兑换功能已退役，该兑换码永久无效"}

                    order_reservation = await seat_inventory_service.reservation_for_code(
                        db_session, code,
                    )
                    if order_reservation is not None:
                        now = get_now()
                        if order_reservation.status != "reserved":
                            return {"success": False, "error": "该卡密的预留席位已失效"}
                        # available_at is the fixed timer start.  The card is
                        # delivered and redeemable immediately during the
                        # configured buffer window.
                        if order_reservation.expires_at and now >= order_reservation.expires_at:
                            return {"success": False, "error": "卡密已超期未兑换，席位正在释放"}
                        if selected_team_locked and team_id != order_reservation.team_id:
                            return {"success": False, "error": "该卡密已绑定库存席位，不能选择其他 Team"}
                        if self._resolve_seat_type({"seat_type": getattr(order_reservation, "seat_type", "standard")}) != seat_type:
                            return {"success": False, "error": "该卡密的席位类型与预留记录不匹配"}
                        team_id = order_reservation.team_id
                        current_target_team_id = order_reservation.team_id
                        selected_team_locked = True

                    if selected_team_locked:
                        existing_team_ids = set(
                            await self.team_service.get_active_team_ids_for_email(
                                email,
                                db_session,
                                pool_type="normal",
                            )
                        )
                        if team_id in existing_team_ids:
                            return {
                                "success": False,
                                "error": (
                                    f"您已在 Team {team_id} 中，当前兑换码不会被消耗。"
                                    "如需新的工作空间，请选择其他 Team。"
                                )
                            }

                    # Directly selected or queue-assigned Teams use the same
                    # current-inventory gate as automatic routing.  Order
                    # reservations are already holding a seat and therefore
                    # intentionally bypass this check.
                    if current_target_team_id and allowed_team_ids is not None and current_target_team_id not in allowed_team_ids:
                        return failure("目标 Team 不在该卡密允许的母号空间范围内", error_code="TEAM_NOT_ELIGIBLE")
                    if current_target_team_id and order_reservation is None:
                        dispatch_check = await self.validate_team_for_dispatch(
                            db_session,
                            current_target_team_id,
                            seat_type=seat_type,
                            warranty_required=warranty_required,
                            allowed_team_ids=allowed_team_ids,
                        )
                        if not dispatch_check.get("success"):
                            return dispatch_check

                    # 确定目标普通 Team（保留质保/非质保分流）。
                    team_id_final = current_target_team_id
                    if not team_id_final:
                        select_res = await self.select_team_auto(
                            db_session,
                            email=email,
                            exclude_team_ids=sorted(excluded_team_ids) if excluded_team_ids else None,
                            allowed_team_ids=allowed_team_ids,
                            warranty_required=warranty_required,
                            seat_type=seat_type,
                        )
                        if not select_res["success"]:
                            return {"success": False, "error": select_res["error"]}
                        team_id_final = select_res["team_id"]
                        current_target_team_id = team_id_final

                    # 使用 Team 锁序列化对该账户的操作，防止并发冲突
                    async with _team_lock_manager.acquire(team_id_final):
                        logger.info(f"锁定 Team {team_id_final} 执行核心兑换步骤 (尝试 {attempt+1})")

                        # 重置 Session 状态，确保没有残留事务（应对上一轮迭代可能的失败）
                        if db_session.in_transaction():
                            await db_session.rollback()
                        elif db_session.is_active:
                            await db_session.rollback()

                        # A direct premium redemption must pass the provider's
                        # live operational-availability check before the code
                        # claim or local seat hold is created.  This prevents a
                        # stale minute snapshot from creating a reservation for
                        # a workspace that has no immediately usable seat.
                        if (
                            seat_type == "premium"
                            and order_reservation is None
                            and not redemption_queue.in_queue_execution()
                        ):
                            target_team = await db_session.get(Team, team_id_final)
                            premium_ok = await asyncio.wait_for(
                                self._precheck_premium_seat(
                                    None, target_team, db_session,
                                ),
                                timeout=50,
                            ) if target_team is not None else False
                            if premium_ok is not True:
                                excluded_team_ids.add(team_id_final)
                                current_target_team_id = None
                                reason = (
                                    "高级席位实时可用数为 0，本次不派发"
                                    if premium_ok is False
                                    else "高级席位实时校验失败，本次不派发"
                                )
                                if selected_team_locked:
                                    raise Exception(
                                        reason + "，请刷新后重试或选择其他 Team"
                                    )
                                raise Exception(reason + "，自动切换其他 Team")
                            premium_prechecked = True

                        # 2. 核心校验 (开启短事务)
                        if not db_session.in_transaction():
                            await db_session.begin()

                        try:
                            # 1. 验证和锁定兑换码；只有明确标记为 welfare 的旧码退役。
                            rc = None
                            if not is_virtual_welfare_code:
                                if not await self._claim_redemption_code(
                                    db_session, code, claim_token,
                                ):
                                    raise Exception("兑换码正在处理中，请勿重复提交")
                                claim_acquired = True
                                await redemption_queue.remember_claim(db_session,claim_token,team_id_final)
                                stmt = select(RedemptionCode).where(RedemptionCode.code == code).with_for_update()
                                res = await db_session.execute(stmt)
                                rc = res.scalar_one_or_none()

                                if not rc:
                                    await db_session.rollback()
                                    return {"success": False, "error": "兑换码不存在"}
                                if rc.pool_type == "welfare":
                                    await db_session.rollback()
                                    return {"success": False, "error": "福利兑换功能已退役，该兑换码永久无效"}

                                allocation_status = await db_session.scalar(
                                    select(AgentCodeAllocation.status).where(
                                        AgentCodeAllocation.redemption_code_id == rc.id,
                                    ).with_for_update().limit(1)
                                )
                                if allocation_status is not None and allocation_status != "allocated":
                                    await db_session.rollback()
                                    return {
                                        "success": False,
                                        "error": "代理订单卡已消费或已结束，不能重复兑换",
                                    }

                                prior_warranty_use = rc.status == "warranty_active" and (rc.used_at or await db_session.scalar(
                                    select(RedemptionRecord.id).where(RedemptionRecord.code == code).limit(1)))
                                if rc.status not in ["unused", "warranty_active"] or prior_warranty_use:
                                    if rc.status in {"used", "warranty_active"}:
                                        warranty_check = await self.warranty_service.validate_warranty_reuse(
                                            db_session, code, email
                                        )
                                        if not warranty_check.get("can_reuse"):
                                            await db_session.rollback()
                                            return {"success": False, "error": warranty_check.get("reason") or "兑换码已使用"}
                                    else:
                                        await db_session.rollback()
                                        return {"success": False, "error": f"兑换码状态无效: {rc.status}"}

                            # 2. 以数据库原子更新的方式预留席位，避免多实例并发时超拉
                            if order_reservation is not None:
                                target_team = await db_session.get(Team, team_id_final)
                                if target_team is None or target_team.pool_type != "normal":
                                    raise Exception("预留席位对应的 Team 已不可用")
                                if target_team.status == "delinquent":
                                    raise Exception(
                                        "卡密有效，但预留母号订阅欠费，暂时无法发送邀请；"
                                        "卡密不会被消耗，请联系管理员处理账单"
                                    )
                                if target_team.status not in {"active", "full"}:
                                    raise Exception("预留席位对应的 Team 已不可用")
                                if team_warranty_enabled(target_team, seat_type) != bool(warranty_required):
                                    raise Exception("预留席位类型与卡密质保类型不匹配")
                                if seat_type == "premium":
                                    premium_pool = (await db_session.execute(
                                        select(TeamSeatPool).where(
                                            TeamSeatPool.team_id == team_id_final,
                                            TeamSeatPool.seat_type == "premium",
                                        )
                                    )).scalar_one_or_none()
                                    if premium_pool is None:
                                        raise Exception("高级席位池不存在")
                                    provider_seat_type = premium_pool.provider_seat_type or provider_seat_type
                            elif redemption_queue.in_queue_execution():
                                # The Team lock covers official preflight through
                                # invitation/commit. Queue jobs never create a
                                # persistent local seat hold.
                                target_team = await db_session.get(Team,team_id_final)
                                if not target_team or target_team.pool_type != "normal" or target_team.status not in {"active","full"}:
                                    raise Exception("工作区当前不可用")
                                if team_warranty_enabled(target_team, seat_type) != bool(warranty_required):
                                    raise Exception("工作区质保类型与卡密不匹配")
                                if target_team.expires_at and target_team.expires_at <= get_now():
                                    raise Exception("工作区已过期")
                                if seat_type == "premium":
                                    premium_pool = await db_session.scalar(select(TeamSeatPool).where(
                                        TeamSeatPool.team_id == team_id_final,TeamSeatPool.seat_type == "premium"))
                                    if premium_pool is None:
                                        raise Exception("高级席位池不存在")
                                    provider_seat_type = premium_pool.provider_seat_type or "prolite"
                            else:
                                if seat_type == "premium":
                                    reserve_result = await self.team_service.reserve_premium_seat_if_available(
                                        team_id=team_id_final,
                                        db_session=db_session,
                                        warranty_required=warranty_required,
                                    )
                                    if reserve_result.get("pool") is not None:
                                        provider_seat_type = reserve_result["pool"].provider_seat_type or provider_seat_type
                                else:
                                    reserve_result = await self.team_service.reserve_seat_if_available(
                                        team_id=team_id_final,
                                        db_session=db_session,
                                        pool_type="normal",
                                        warranty_required=warranty_required,
                                    )
                                if not reserve_result["success"]:
                                    raise Exception(reserve_result["error"])
                                target_team = reserve_result["team"]
                                seat_reserved = True

                            # 提取必要信息后立即提交，释放 DB 锁以进行耗时的 API 调用
                            account_id_to_use = target_team.account_id
                            team_email_to_use = target_team.email
                            await db_session.commit()
                        except Exception as e:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            raise e

                        # 3. 执行 API 邀请 (耗时操作，放事务外)
                        # 必须重新加载 target_team
                        res = await db_session.execute(select(Team).where(Team.id == team_id_final))
                        target_team = res.scalar_one_or_none()
                        target_max_members = int(target_team.max_members or 0)

                        access_token = await self.team_service.ensure_access_token(target_team, db_session)
                        if not access_token:
                            raise Exception("获取 Team 访问权限失败，账户状态异常")

                        # 3.5 邀请前实时复查席位（防止 OpenAI 对已满团队静默扩席扣费）
                        precheck_enabled = str(
                            await settings_service.get_setting(
                                db_session, "invite_precheck_seats_enabled", "true"
                            )
                        ).lower() in {"1", "true", "yes", "on"}
                        if redemption_queue.in_queue_execution():
                            from app.register.workspace_allocation import live_snapshot, free_seats
                            snapshot = await asyncio.wait_for(live_snapshot(db_session,target_team),timeout=45)
                            await self._publish_live_seat_snapshot(
                                target_team, snapshot, db_session,
                            )
                            if free_seats(snapshot,seat_type) <= 0:
                                excluded_team_ids.add(team_id_final)
                                if not selected_team_locked:
                                    current_target_team_id = None
                                raise Exception("工作区对应席位已满，请稍后重试")
                        elif seat_type == "premium":
                            premium_ok = (
                                True
                                if premium_prechecked
                                else await self._precheck_premium_seat(
                                    access_token, target_team, db_session,
                                )
                            )
                            if premium_ok is not True:
                                excluded_team_ids.add(team_id_final)
                                current_target_team_id = None
                                raise Exception(
                                    "高级席位实时校验失败或库存已满，已切换其他 Team；请稍后重试"
                                )
                        elif precheck_enabled or redemption_queue.in_queue_execution():
                            margin = 0
                            try:
                                margin = int(str(
                                    await settings_service.get_setting(
                                        db_session, "seat_capacity_margin", "0"
                                    )
                                ).strip() or 0)
                            except (TypeError, ValueError):
                                margin = 0
                            if margin < 0:
                                margin = 0
                            live_count = await self._precheck_team_seats(
                                access_token, target_team, db_session,
                            )
                            if live_count is None:
                                # fail-closed：无法验证实时席位，切换下一个候选 Team。
                                excluded_team_ids.add(team_id_final)
                                current_target_team_id = None
                                raise Exception("无法验证 Team 实时席位，已切换其他 Team；请稍后重试")
                            if self._is_seat_full(live_count, target_max_members, margin):
                                # 用实测人数覆盖本地预留的 +1（预留并未真实消耗），
                                # 并置 seat_reserved=False 避免外层 except 二次释放
                                if db_session.in_transaction():
                                    await db_session.rollback()
                                await db_session.begin()
                                target_team.current_members = min(
                                    live_count, target_max_members
                                )
                                target_team.status = "full"
                                await db_session.commit()
                                seat_reserved = False
                                excluded_team_ids.add(team_id_final)
                                raise Exception("该 Team 实时席位已满，自动切换其他 Team")

                        from app.services import redemption_queue
                        await redemption_queue.before_invite(db_session,code,team_id_final,claim_token)
                        invite_res = await self.chatgpt_service.send_invite(
                            access_token,
                            account_id_to_use,
                            email,
                            db_session,
                            identifier=team_email_to_use,
                            seat_type=provider_seat_type,
                        )
                        await redemption_queue.after_invite(db_session,invite_res)

                        # 4. 后置处理与状态持久化 (第二次短事务)
                        if not db_session.in_transaction():
                            await db_session.begin()

                        try:
                            # 重新载入，确保普通码和普通 Team 状态最新。
                            rc = None
                            if not is_virtual_welfare_code:
                                res = await db_session.execute(
                                    select(RedemptionCode).where(RedemptionCode.code == code).with_for_update()
                                )
                                rc = res.scalar_one_or_none()
                                if not rc or rc.pool_type == "welfare":
                                    raise Exception("福利兑换功能已退役，该兑换码永久无效")
                            res = await db_session.execute(
                                select(Team).where(
                                    Team.id == team_id_final,
                                    Team.pool_type == "normal",
                                ).with_for_update()
                            )
                            target_team = res.scalar_one_or_none()

                            if not invite_res["success"]:
                                err = invite_res.get("error", "邀请失败")
                                err_str = str(err).lower()

                                if _is_rate_limited_result(invite_res):
                                    if seat_reserved:
                                        await self._release_provisional_seat(
                                            team_id_final, db_session, seat_type
                                        )
                                        seat_reserved = False
                                    from app.services.team_rate_limit import is_rate_limited
                                    if is_rate_limited(invite_res) and not invite_res.get("uncertain"):
                                        await redemption_queue.mark_invite_not_sent(db_session)
                                    await db_session.commit()
                                    raise Exception(
                                        "上游接口限流（HTTP 429），本次兑换失败，未消耗卡密次数，请稍后重新兑换"
                                    )

                                if "restricted to only emails from verified domains" in err_str:
                                    if seat_reserved:
                                        await self._release_provisional_seat(
                                            team_id_final, db_session, seat_type
                                        )
                                        seat_reserved = False
                                    target_team.status = "error"
                                    await db_session.commit()
                                    raise Exception(
                                        "目标母号禁止外部域名邀请，当前兑换码不会被消耗；"
                                        "请管理员开启外部域名邀请后重试"
                                    )

                                if any(kw in err_str for kw in ALREADY_IN_TEAM_KEYWORDS):
                                    logger.info(f"用户 {email} 已经在 Team {team_id_final} 中，本次兑不消耗兑换码")

                                    if seat_reserved:
                                        await self._release_provisional_seat(
                                            team_id_final, db_session, seat_type
                                        )
                                        seat_reserved = False

                                    if target_team.current_members >= target_team.max_members:
                                        target_team.status = "full"
                                    elif target_team.expires_at and target_team.expires_at < get_now():
                                        target_team.status = "expired"
                                    else:
                                        target_team.status = "active"

                                    await self._upsert_member_mapping(
                                        team_id_final,
                                        email,
                                        status="joined",
                                        db_session=db_session,
                                        source="api",
                                    )
                                    await db_session.commit()

                                    message = (
                                        f"您已在 Team {team_id_final} 中，当前兑换码不会被消耗。"
                                        "如需新的工作空间，请选择其他 Team。"
                                    )

                                    if selected_team_locked:
                                        raise Exception(message)

                                    excluded_team_ids.add(team_id_final)
                                    current_target_team_id = None
                                    raise Exception(
                                        f"该邮箱已在 Team {team_id_final} 中，自动切换其他 Team"
                                    )

                                else:
                                    if any(kw in err_str for kw in ["maximum number of seats", "full", "no seats"]):
                                        if seat_reserved:
                                            await self._release_provisional_seat(
                                                team_id_final, db_session, seat_type
                                            )
                                            seat_reserved = False
                                        if target_team.current_members >= target_team.max_members:
                                            target_team.status = "full"
                                        elif target_team.expires_at and target_team.expires_at < get_now():
                                            target_team.status = "expired"
                                        else:
                                            target_team.status = "active"
                                        await db_session.commit()
                                        raise Exception(f"该 Team 席位已满 (API Error: {err})")

                                    if seat_reserved:
                                        await self._release_provisional_seat(
                                            team_id_final, db_session, seat_type
                                        )
                                        seat_reserved = False

                                    if target_team.current_members >= target_team.max_members:
                                        target_team.status = "full"
                                    elif target_team.expires_at and target_team.expires_at < get_now():
                                        target_team.status = "expired"
                                    else:
                                        target_team.status = "active"

                                    await self.team_service._handle_api_error(
                                        {
                                            "success": False,
                                            "error": err,
                                            "error_code": invite_res.get("error_code"),
                                            "status_code": invite_res.get("status_code"),
                                        },
                                        target_team,
                                        db_session,
                                    )

                                    if db_session.in_transaction():
                                        await db_session.commit()

                                    if target_team.status in {"banned", "expired", "delinquent", "error"}:
                                        unavailable_msg = (
                                            "卡密有效，但预留母号订阅欠费，暂时无法发送邀请；"
                                            "卡密不会被消耗，请联系管理员处理账单"
                                            if target_team.status == "delinquent"
                                            else (
                                                f"Team {team_id_final} 登录状态已失效({target_team.status})，"
                                                "请刷新后重试或选择其他 Team"
                                            )
                                        )
                                        if selected_team_locked:
                                            raise Exception(unavailable_msg)

                                        excluded_team_ids.add(team_id_final)
                                        current_target_team_id = None
                                        raise Exception(
                                            f"Team {team_id_final} 状态已更新为 {target_team.status}，自动切换其他 Team"
                                        )

                                    raise Exception(err)

                            # 普通卡成功记账；多账号卡由专用生命周期执行。
                            if rc:
                                warranty_expiration_mode = None
                                if rc.has_warranty:
                                    warranty_expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)

                                previous_used_at = rc.used_at
                                current_use_time = get_now()
                                rc.status = "used"
                                rc.used_by_email = email
                                rc.used_team_id = team_id_final
                                should_refresh_warranty_window = bool(
                                    rc.has_warranty and (
                                        previous_used_at is None
                                        or warranty_expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM
                                    )
                                )

                                if (not rc.has_warranty) or should_refresh_warranty_window:
                                    rc.used_at = current_use_time
                                if rc.has_warranty:
                                    warranty_hours = total_warranty_hours(rc)
                                    if should_refresh_warranty_window:
                                        rc.warranty_expires_at = current_use_time + timedelta(hours=warranty_hours)
                                        rc.extension_days = 0
                                    elif not rc.warranty_expires_at:
                                        base_time = previous_used_at or current_use_time
                                        first_use_result = await db_session.execute(
                                            select(func.min(RedemptionRecord.redeemed_at))
                                            .where(
                                                RedemptionRecord.code == code,
                                                RedemptionRecord.status == "active",
                                            )
                                        )
                                        first_use_time = first_use_result.scalar()
                                        if first_use_time:
                                            base_time = first_use_time
                                        rc.warranty_expires_at = base_time + timedelta(hours=warranty_hours)

                                valid_hours = getattr(rc, "valid_hours_after_redeem", None)
                                if rc.absolute_expires_at or (valid_hours and rc.used_at):
                                    rc.valid_until_at = (
                                        rc.absolute_expires_at
                                        or rc.used_at + timedelta(hours=int(valid_hours))
                                    )
                                if rc.absolute_expires_at and rc.has_warranty:
                                    rc.warranty_expires_at = rc.absolute_expires_at

                            if rc is not None:
                                rc.redeeming_at = None
                                rc.redeeming_token = None

                            record = RedemptionRecord(
                                email=email,
                                code=code,
                                team_id=team_id_final,
                                account_id=target_team.account_id,
                                is_warranty_redemption=bool(rc and rc.has_warranty),
                                seat_type=seat_type,
                            )
                            db_session.add(record)
                            await db_session.flush()
                            await redemption_queue.link_record(db_session,record)

                            if order_reservation is not None:
                                locked_reservation = await seat_inventory_service.reservation_for_code(
                                    db_session, code, lock=True,
                                )
                                if locked_reservation is None:
                                    raise SeatInventoryError("卡密席位预留记录不存在")
                                await seat_inventory_service.consume_reservation(
                                    db_session, locked_reservation,
                                )
                            elif rc is not None:
                                allocation = (await db_session.execute(
                                    select(AgentCodeAllocation).where(
                                        AgentCodeAllocation.redemption_code_id == rc.id,
                                    )
                                )).scalar_one_or_none()
                                if allocation is not None and allocation.status == "allocated":
                                    allocation.status = "redeemed"
                                    allocation.redeemed_at = get_now()

                            await self._upsert_member_mapping(
                                team_id_final,
                                email,
                                status="invited",
                                db_session=db_session,
                                source="redeem",
                                seat_type=provider_seat_type,
                            )

                            if seat_type == "premium" and redemption_queue.in_queue_execution():
                                self.team_service._bump_premium_snapshot_after_invite(target_team)

                            # 非订单兑换的高级席位先做了池内预留，邀请成功后转为已占用；
                            # 订单兑换则由 SeatInventoryService.consume_reservation 处理。
                            if seat_type == "premium" and order_reservation is None and not redemption_queue.in_queue_execution():
                                await self.team_service.consume_premium_reserved_seat(
                                    team_id_final, db_session,
                                )

                            seat_reserved = False

                            await db_session.commit()

                            # 核心步骤成功，统一输出带时区偏移的 ISO 8601 时间。
                            from app.services.multi_account_warranty import finish_external_binding
                            await finish_external_binding(db_session, account_id_to_use, email)
                            team_expires_at = self._to_timezone_iso(target_team.expires_at)
                            code_redeem_deadline = self._to_timezone_iso(
                                rc.expires_at if rc else None
                            )
                            code_expiry_at = None
                            if rc:
                                code_expiry_at = rc.valid_until_at or (
                                    rc.warranty_expires_at if rc.has_warranty else None
                                )
                            code_valid_until = self._to_timezone_iso(code_expiry_at)
                            remaining_seconds = self._remaining_seconds(code_expiry_at)
                            time_meta = {
                                "team_expires_at": team_expires_at,
                                "code_redeem_deadline": code_redeem_deadline,
                                "code_valid_until": code_valid_until,
                                "remaining_seconds": remaining_seconds,
                                "timezone": app_settings.timezone,
                            }
                            success_result = {
                                "success": True,
                                "message": "兑换成功！邀请链接已发送至您的邮箱，请及时查收。",
                                "status_token": self.create_status_token(record.id, email, team_id_final),
                                **time_meta,
                                "team_info": {
                                    "id": team_id_final,
                                    "team_name": target_team.team_name,
                                    "email": target_team.email,
                                    "redeemed_email": email,
                                    "seat_type": seat_type,
                                    "seat_type_label": "高级席位" if seat_type == "premium" else "标准席位",
                                    "expires_at": team_expires_at,
                                    **time_meta,
                                }
                            }
                            trace_details = {
                                "team_id": team_id_final,
                                "account_id": target_team.account_id,
                                "email": email,
                                "code_fingerprint": fingerprint(code, purpose="redemption-code"),
                                "created_by_agent_id": getattr(rc, "created_by_agent_id", None) if rc else None,
                                "allocation_id": getattr(allocation, "id", None),
                                "allocation_agent_id": getattr(allocation, "agent_id", None),
                                "agent_order_item_id": getattr(allocation, "order_item_id", None),
                                "agent_order_id": None,
                            }
                            if allocation is not None and allocation.order_item_id:
                                trace_details["agent_order_id"] = await db_session.scalar(
                                    select(AgentOrderItem.order_id).where(
                                        AgentOrderItem.id == allocation.order_item_id
                                    )
                                )
                            audit_business_event(
                                "redemption.completed",
                                "redemption",
                                target_type="team_member",
                                target_id=team_id_final,
                                target_label=email,
                                message="兑换码已使用，成员邀请已发送",
                                actor_type="anonymous",
                                actor_name="兑换用户",
                                details=trace_details,
                            )
                            core_success = True
                        except Exception as e:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            raise e

                    # 如果核心步骤成功，跳出重试循环
                    if core_success:
                        break

                except Exception as e:
                    last_error = str(e)
                    # The ghost-success / auto-switch path is an expected, handled
                    # retry, not a failure worth an ERROR line; keep it at WARNING
                    # so genuine iteration failures still stand out.
                    if "自动切换其他 Team" in last_error:
                        logger.warning(f"兑换迭代重试 ({attempt+1}): {last_error}")
                    else:
                        logger.error(f"兑换迭代失败 ({attempt+1}): {last_error}")

                    try:
                        if db_session.in_transaction():
                            await db_session.rollback()
                    except Exception:
                        pass

                    from app.services import redemption_queue
                    uncertain_remote = redemption_queue.uncertain_invite()
                    if seat_reserved and not uncertain_remote:
                        try:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            await db_session.begin()
                            reserved_team = (
                                await db_session.get(Team, team_id_final)
                                if team_id_final else None
                            )
                            if seat_reserved and reserved_team:
                                await self._release_provisional_seat(
                                    team_id_final,
                                    db_session,
                                    seat_type,
                                )
                            await db_session.commit()
                        except Exception:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            logger.exception("释放兑换席位预留失败: team_id=%s code=%s", team_id_final, code)

                    # 卡密 claim 必须独立清理，不能因席位回滚或 Team 查询失败而遗留十分钟锁。
                    if claim_acquired and not uncertain_remote:
                        try:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            await db_session.begin()
                            await self._release_redemption_claim(
                                db_session, code, claim_token,
                            )
                            await db_session.commit()
                        except Exception:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            logger.exception("释放兑换码处理中锁失败: code=%s", code)

                    if _is_rate_limited_result({"error": last_error}):
                        return {
                            **failure(
                                "上游接口限流（HTTP 429），本次兑换未完成，卡密未消耗，请稍后重新兑换",
                                error_code="UPSTREAM_RATE_LIMITED",
                                team_id=team_id_final,
                                stage="failed",
                            ),
                            "card_released": True,
                            "retry_after_redeem": True,
                        }

                    # A queued invitation is sent at most once. Lost responses or
                    # local commit failures require reconciliation, never replay.
                    if redemption_queue.forbid_invite_retry():
                        if uncertain_remote:
                            raise redemption_queue.OutcomeUncertain("邀请结果尚未确认，已保留任务等待核对；不会重复发送") from e
                        return {"success":False,"error":last_error}

                    # 判读是否中断重试
                    if any(kw in last_error for kw in ["不存在", "已使用", "已有正在使用", "质保已过期", "当前兑换码不会被消耗", "正在处理中", "请刷新后重试或选择其他 Team"]):
                        return {"success": False, "error": last_error}

                    if "已过期" in last_error and not selected_team_locked and team_id_final:
                        excluded_team_ids.add(team_id_final)
                        current_target_team_id = None

                    # 判定是否需要永久标记为“满员”
                    if any(kw in last_error.lower() for kw in ["已满", "seats", "full"]):
                        if selected_team_locked:
                            return {"success": False, "error": last_error}
                        try:
                            if not team_id:
                                from sqlalchemy import update as sqlalchemy_update
                                await db_session.execute(
                                    sqlalchemy_update(Team).where(Team.id == team_id_final).values(status="full")
                                )
                                await db_session.commit()
                            current_target_team_id = None
                        except Exception:
                            pass

                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue

            if core_success:
                # 同一个 Team 的待确认邮箱合并到单个后台任务，避免批量兑换时
                # 每张卡都单独触发完整 Team 同步并把官方接口打到限流。
                await self._queue_background_verify(team_id_final, email)

                # 补货通知任务 (异步)
                asyncio.create_task(notification_service.check_and_notify_low_stock())

                return success_result
            else:
                return {
                    "success": False,
                    "error": f"兑换失败次数过多。最后报错: {last_error}"
                }

    async def _queue_background_verify(self, team_id: int, email: str) -> None:
        normalized_email = str(email or "").strip().lower()
        if not normalized_email:
            return
        loop = asyncio.get_running_loop()
        async with self._verify_guard:
            self._verify_pending.setdefault(int(team_id), {})[normalized_email] = loop.time()
            task = self._verify_tasks.get(int(team_id))
            if task is None or task.done():
                self._verify_tasks[int(team_id)] = asyncio.create_task(
                    self._background_verify_team(int(team_id))
                )

    async def _background_verify_team(self, team_id: int) -> None:
        """Verify all recent invites for one Team with one shared sync loop."""
        current_task = asyncio.current_task()
        try:
            async with AsyncSessionLocal() as db_session:
                team = await db_session.get(Team, team_id)
                if not team or team.pool_type != "normal":
                    logger.info("跳过非普通 Team %s 的后台邀请校验", team_id)
                    async with self._verify_guard:
                        self._verify_pending.pop(team_id, None)
                    return

                while True:
                    await asyncio.sleep(self._REDEEM_VERIFY_INTERVAL_SECONDS)
                    async with self._verify_guard:
                        pending = dict(self._verify_pending.get(team_id, {}))
                    if not pending:
                        return

                    try:
                        sync_res = await self.team_service.sync_team_info(team_id, db_session)
                        member_emails = {
                            str(member).strip().lower()
                            for member in sync_res.get("member_emails", [])
                            if str(member).strip()
                        }
                    except Exception as exc:
                        logger.error("Team %s 合并后台校验同步异常: %s", team_id, exc)
                        member_emails = set()

                    now_monotonic = asyncio.get_running_loop().time()
                    expired: list[str] = []
                    verified: list[str] = []
                    async with self._verify_guard:
                        current_pending = self._verify_pending.get(team_id, {})
                        for pending_email, queued_at in list(current_pending.items()):
                            if pending_email in member_emails:
                                verified.append(pending_email)
                                current_pending.pop(pending_email, None)
                            elif now_monotonic - queued_at >= self._REDEEM_VERIFY_WINDOW_SECONDS:
                                expired.append(pending_email)
                                current_pending.pop(pending_email, None)
                        if not current_pending:
                            self._verify_pending.pop(team_id, None)

                    if verified:
                        logger.info(
                            "Team %s [redeem_bg] 一次确认 %s 个邀请",
                            team_id,
                            len(verified),
                        )
                    for pending_email in expired:
                        logger.error(
                            "Team %s [redeem_bg] %ss 内仍未在成员列表中看到 %s；"
                            "保留当前 Team 状态，等待后续同步或人工核查",
                            team_id,
                            self._REDEEM_VERIFY_WINDOW_SECONDS,
                            pending_email,
                        )
        finally:
            async with self._verify_guard:
                if self._verify_tasks.get(team_id) is current_task:
                    self._verify_tasks.pop(team_id, None)
                    if self._verify_pending.get(team_id):
                        self._verify_tasks[team_id] = asyncio.create_task(
                            self._background_verify_team(team_id)
                        )


# 创建全局实例
redeem_flow_service = RedeemFlowService()
