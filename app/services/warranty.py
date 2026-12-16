"""
质保服务
处理用户质保查询和验证
"""
import logging
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
from sqlalchemy import and_, select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    AgentCodeAllocation,
    AgentOrderItem,
    RedemptionCode,
    RedemptionRecord,
    StandardSeatReinvite,
    Team,
    TeamEmailMapping,
    CredentialAsset,
    CredentialDeliveryRecord,
    WarrantyBinding,
)
from app.member_identity_models import MemberIdentity
from app.services.settings import (
    settings_service,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
)
from app.services.lifecycle_lock import lock_code_lifecycle, redemption_claim_is_active
from app.utils.time_utils import get_now, to_app_timezone
from app.utils.warranty_duration import total_warranty_hours
from app.services.audit import audit_business_event
from app.services.seat_inventory import seat_inventory_service
from app.utils.redaction import fingerprint

# 自动踢人对无质保兑换码使用的默认使用期限（天）。
# 与 init_db.py / admin 设置接口的默认值保持同步。
DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS = 30
MIN_AUTO_KICK_USAGE_PERIOD_DAYS = 1
MAX_AUTO_KICK_USAGE_PERIOD_DAYS = 3650

# 标准席位"发送成功但官方未落位"的有界补发。
# 兑换时官方名单存在延迟，发送响应为空≠真的失败，所以只做有界核对补发，
# 绝不无限邀请：每条记录最多补发 STANDARD_SEAT_REINVITE_MAX_ATTEMPTS 次，
# 两次之间至少间隔 STANDARD_SEAT_REINVITE_THROTTLE_SECONDS，初始宽限期内不打扰。
STANDARD_SEAT_RECONCILE_GRACE_MINUTES = 5
STANDARD_SEAT_REINVITE_THROTTLE_SECONDS = 1800
STANDARD_SEAT_REINVITE_MAX_ATTEMPTS = 2
MEMBER_REMOVAL_RETRY_SECONDS = 300
STANDARD_SEAT_REINVITE_ACTION = "system.member.standard_seat_reinvite"
STANDARD_SEAT_REINVITE_EXHAUSTED_ACTION = "system.member.standard_seat_reinvite_exhausted"

logger = logging.getLogger(__name__)
UPSTREAM_MANUAL_REASON = "Team 母号异常或到期不自动开放质保重复兑换；原记录已保留，请联系管理员核对原订单。"


def _upstream_unavailable(team):
    return team is None or team.status in {"banned", "expired", "deleted", "error", "delinquent", "deactivated"} or bool(team.expires_at and team.expires_at < get_now())

# 全局频率限制字典: {(type, key): last_time}
# type: 'email' or 'code'
_query_rate_limit: Dict[Any, datetime] = {}
_QUERY_RATE_LIMIT_WINDOW_SECONDS = 30
_QUERY_RATE_LIMIT_MAX_ENTRIES = 10000


def _prune_query_rate_limit(now: datetime) -> None:
    """清理过期或超量的频率限制条目，避免无界内存增长。"""
    expired_keys = [
        key for key, ts in _query_rate_limit.items()
        if (now - ts).total_seconds() >= _QUERY_RATE_LIMIT_WINDOW_SECONDS
    ]
    for key in expired_keys:
        _query_rate_limit.pop(key, None)

    if len(_query_rate_limit) > _QUERY_RATE_LIMIT_MAX_ENTRIES:
        # 超额时按时间戳先进先出地裁剪
        oldest = sorted(_query_rate_limit.items(), key=lambda kv: kv[1])
        overflow = len(_query_rate_limit) - _QUERY_RATE_LIMIT_MAX_ENTRIES
        for key, _ in oldest[:overflow]:
            _query_rate_limit.pop(key, None)


class WarrantyService:
    """质保服务类"""

    def __init__(self):
        """初始化质保服务"""
        from app.services.team import TeamService
        self.team_service = TeamService()

    @staticmethod
    def _get_total_warranty_hours(redemption_code: RedemptionCode) -> int:
        """获取兑换码当前总质保小时数（兼容旧天数与人工延长天数）。"""
        return total_warranty_hours(redemption_code)

    @staticmethod
    def _normalize_auto_kick_usage_period_days(value: Any) -> int:
        """规范化无质保兑换码的自动踢人使用期限（天）。"""
        try:
            days = int(str(value).strip())
        except (TypeError, ValueError, AttributeError):
            days = DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS
        return max(
            MIN_AUTO_KICK_USAGE_PERIOD_DAYS,
            min(MAX_AUTO_KICK_USAGE_PERIOD_DAYS, days),
        )

    @staticmethod
    def _seat_type_details(
        redemption_code: RedemptionCode,
        record: Optional[RedemptionRecord] = None,
    ) -> tuple[str, str]:
        """优先按实际兑换记录返回席位类型，旧记录再回退到卡密配置。"""
        raw_value = getattr(record, "seat_type", None) or getattr(
            redemption_code, "seat_type", "standard"
        )
        seat_type = "premium" if str(raw_value).strip().lower() == "premium" else "standard"
        return seat_type, "高级席位" if seat_type == "premium" else "标准席位"

    async def _get_auto_kick_usage_period_days(self, db_session: AsyncSession) -> int:
        """读取并规范化无质保兑换码的自动踢人使用期限。"""
        raw_value = await settings_service.get_setting(
            db_session,
            "auto_kick_usage_period_days",
            str(DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS),
        )
        return self._normalize_auto_kick_usage_period_days(raw_value)

    def _get_total_usage_hours_for_code(
        self,
        redemption_code: RedemptionCode,
        usage_period_days: int,
    ) -> int:
        """获取兑换码用于自动踢人的总使用小时数。

        质保码使用精确小时配置；迁入的普通卡沿用旧站天数，其余普通卡
        按现网天数计算。各类卡均保留原来的人工延长语义。
        """
        if redemption_code.has_warranty:
            return total_warranty_hours(redemption_code)
        legacy_days = getattr(redemption_code, "legacy_usage_period_days", None)
        if legacy_days is not None:
            usage_period_days = self._normalize_auto_kick_usage_period_days(legacy_days)
        extension_days = max(int(getattr(redemption_code, "extension_days", 0) or 0), 0)
        return (int(usage_period_days) + extension_days) * 24

    async def _get_warranty_start_time(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None
    ) -> Optional[datetime]:
        """根据当前模式解析质保起算时间。"""
        mode = expiration_mode or await settings_service.get_warranty_expiration_mode(db_session)

        if mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
            result = await db_session.execute(
                select(func.max(RedemptionRecord.redeemed_at)).where(
                    RedemptionRecord.code == redemption_code.code,
                    RedemptionRecord.status == "active",
                )
            )
            latest_active_at = result.scalar()
            if latest_active_at:
                return latest_active_at
            if reference_record and reference_record.redeemed_at:
                return reference_record.redeemed_at
            if redemption_code.used_at:
                return redemption_code.used_at
        else:
            first_active_at = await db_session.scalar(
                select(func.min(RedemptionRecord.redeemed_at)).where(
                    RedemptionRecord.code == redemption_code.code,
                    RedemptionRecord.status == "active",
                )
            )
            if first_active_at:
                return first_active_at
            if redemption_code.used_at:
                return redemption_code.used_at

        result = await db_session.execute(
            select(func.min(RedemptionRecord.redeemed_at))
            .where(
                RedemptionRecord.code == redemption_code.code,
                RedemptionRecord.status.in_(("active", "revoked", "expired")),
            )
        )
        first_redeemed_at = result.scalar()

        return first_redeemed_at or redemption_code.used_at or (reference_record.redeemed_at if reference_record else None)

    async def _resolve_warranty_expiry_date(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None,
        force_recompute: bool = False,
    ) -> Optional[datetime]:
        """获取质保截止时间，必要时按当前模式动态回退计算。"""
        if not redemption_code.has_warranty:
            return None

        if redemption_code.warranty_expires_at and not force_recompute:
            return redemption_code.warranty_expires_at

        if redemption_code.absolute_expires_at:
            return redemption_code.absolute_expires_at
        start_time = await self._get_warranty_start_time(
            db_session,
            redemption_code,
            reference_record=reference_record,
            expiration_mode=expiration_mode
        )
        if not start_time:
            return None

        hours = self._get_total_warranty_hours(redemption_code)
        return start_time + timedelta(hours=hours)

    async def _resolve_auto_kick_expiry_date(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None,
        usage_period_days: Optional[int] = None,
    ) -> Optional[datetime]:
        """计算兑换码用于自动踢人的过期时间。

        - 起算时间统一沿用质保设置中选择的 ``warranty_expiration_mode``：
          first_use 时取首次兑换时间，refresh_on_redeem 时取最近一次激活时间。
        - 总使用天数：质保码=精确质保小时+extension_days×24；
          无质保码=auto_kick_usage_period_days+extension_days。
        """
        if redemption_code.absolute_expires_at:
            return redemption_code.absolute_expires_at

        valid_hours = getattr(redemption_code, "valid_hours_after_redeem", None)
        if valid_hours:
            try:
                valid_hours = int(valid_hours)
            except (TypeError, ValueError):
                valid_hours = 0
            if valid_hours > 0:
                active_start = await db_session.scalar(
                    select(func.max(RedemptionRecord.redeemed_at)).where(
                        RedemptionRecord.code == redemption_code.code,
                        RedemptionRecord.status == "active",
                    )
                )
                allocation_start = None
                if not active_start and not redemption_code.used_at:
                    allocation_start = await db_session.scalar(
                        select(AgentCodeAllocation.redeemed_at).where(
                            AgentCodeAllocation.redemption_code_id == redemption_code.id,
                            AgentCodeAllocation.status.in_(("redeemed", "expired_redeemed")),
                            AgentCodeAllocation.redeemed_at.is_not(None),
                        )
                    )
                start_time = (
                    active_start
                    or redemption_code.used_at
                    or allocation_start
                    or (reference_record.redeemed_at if reference_record else None)
                )
                if not start_time:
                    return None
                return start_time + timedelta(hours=valid_hours)

        start_time = await self._get_warranty_start_time(
            db_session,
            redemption_code,
            reference_record=reference_record,
            expiration_mode=expiration_mode,
        )
        if not start_time:
            # Legacy rows may only have a persisted deadline. Keep it as a
            # last-resort fallback, but do not let a stale value override the
            # current mode, active usage records, or an administrator edit.
            return (
                redemption_code.warranty_expires_at
                if redemption_code.has_warranty
                else None
            )

        if usage_period_days is None:
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)

        hours = self._get_total_usage_hours_for_code(redemption_code, usage_period_days)
        return start_time + timedelta(hours=hours)

    @staticmethod
    def _get_auto_expiry_reason(redemption_code: RedemptionCode) -> str:
        """返回稳定的自动失效原因，供记录历史和后台展示。"""
        valid_hours = getattr(redemption_code, "valid_hours_after_redeem", None)
        try:
            valid_hours = int(valid_hours) if valid_hours is not None else 0
        except (TypeError, ValueError):
            valid_hours = 0
        if valid_hours > 0:
            return "auto_hourly_expired"
        if redemption_code.has_warranty:
            return "auto_warranty_expired"
        return "auto_usage_expired"

    async def _expire_code_usage_history(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reason: str,
        record_ids: Optional[List[int]] = None,
    ) -> int:
        """关闭指定（或全部）active 使用记录，但保留完整历史行。

        ``record_ids`` 用于同一码曾在多个 Team 激活时，只关闭已经确认移除的
        记录；未确认移除的记录保留 active，交给下一轮任务重试。
        """
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            raise ValueError("多账号质保记录必须通过专用清退流程处理")
        now = get_now()
        conditions = [
            RedemptionRecord.code == redemption_code.code,
            RedemptionRecord.status == "active",
        ]
        if record_ids is not None:
            if not record_ids:
                return 0
            conditions.append(RedemptionRecord.id.in_(record_ids))
        result = await db_session.execute(select(RedemptionRecord).where(*conditions))
        active_records = result.scalars().all()
        for record in active_records:
            record.status = "revoked"
            record.revoked_at = now
            record.revoke_reason = reason
        if active_records:
            await db_session.flush()
            remaining_active = int(await db_session.scalar(
                select(func.count(RedemptionRecord.id)).where(
                    RedemptionRecord.code == redemption_code.code,
                    RedemptionRecord.status == "active",
                )
            ) or 0)
            if remaining_active > 0:
                # Keep the original lifecycle anchor while moving only the
                # display binding to a remaining record. Rebuilding the entire
                # code here would reset first-use timing to a newer record and
                # make the failed target disappear from the next retry round.
                remaining_records = list((await db_session.execute(
                    select(RedemptionRecord).where(
                        RedemptionRecord.code == redemption_code.code,
                        RedemptionRecord.status == "active",
                    ).order_by(
                        RedemptionRecord.redeemed_at.desc(),
                        RedemptionRecord.id.desc(),
                    )
                )).scalars().all())
                latest_remaining = remaining_records[0]
                redemption_code.status = "used"
                redemption_code.used_by_email = latest_remaining.email
                redemption_code.used_team_id = latest_remaining.team_id
            else:
                redemption_code.status = "destroyed"
                if redemption_code.fixed_expires_at and redemption_code.delivery_mode_snapshot == "json":
                    deliveries = list((await db_session.scalars(select(CredentialDeliveryRecord).where(
                        CredentialDeliveryRecord.redemption_code_id == redemption_code.id))).all())
                    for delivery in deliveries:
                        if delivery.status in {"pending", "delivered"}:
                            delivery.status, delivery.revoked_at, delivery.revoke_reason = "revoked", now, "fixed_expiry"
                        asset = await db_session.get(CredentialAsset, delivery.asset_id)
                        if asset and asset.status == "delivered" and asset.reserved_code_id == redemption_code.id:
                            asset.status = "expired"
                await seat_inventory_service.mark_redeemed_expired(
                    db_session, redemption_code.code,
                )
            audit_business_event(
                "code.expired.auto",
                "redemption",
                target_type="redemption_code",
                target_id=redemption_code.id,
                target_label=redemption_code.code,
                message="兑换码到期，已确认处理的使用记录标记为过期",
                details={
                    "reason": reason,
                    "closed_records": len(active_records),
                    "remaining_active_records": remaining_active,
                },
            )
            await db_session.commit()
        return len(active_records)

    @staticmethod
    def _is_warranty_valid(redemption_code: RedemptionCode, expiry_date: Optional[datetime]) -> bool:
        """根据截止时间和码状态判断质保是否有效。"""
        if expiry_date:
            return expiry_date >= get_now()

        if redemption_code.has_warranty and redemption_code.status == "unused":
            return True

        return False

    @staticmethod
    def _remaining_warranty_days(expiry_date: Optional[datetime]) -> Optional[int]:
        """计算剩余质保天数，按自然日向上取整。"""
        if not expiry_date:
            return None
        delta = expiry_date - get_now()
        if delta.total_seconds() <= 0:
            return 0
        return max(int((delta.total_seconds() + 86399) // 86400), 0)

    async def _resolve_display_expiry_date(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None,
        usage_period_days: Optional[int] = None,
    ) -> Optional[datetime]:
        """返回前台应展示的实际使用到期时间。

        时效卡密优先按使用后小时数；质保码按自身质保时长；普通码按
        自动踢人使用期限。创建期 ``expires_at`` 不是兑换后的到期时间。
        """
        if redemption_code.valid_until_at:
            return redemption_code.valid_until_at

        valid_hours = getattr(redemption_code, "valid_hours_after_redeem", None)
        try:
            valid_hours = int(valid_hours) if valid_hours is not None else 0
        except (TypeError, ValueError):
            valid_hours = 0
        used_at = redemption_code.used_at or (
            reference_record.redeemed_at if reference_record else None
        )
        if valid_hours > 0 and used_at:
            return used_at + timedelta(hours=valid_hours)

        if redemption_code.has_warranty:
            return await self._resolve_warranty_expiry_date(
                db_session,
                redemption_code,
                reference_record=reference_record,
                expiration_mode=expiration_mode,
            )

        if usage_period_days is None:
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)
        return await self._resolve_auto_kick_expiry_date(
            db_session,
            redemption_code,
            reference_record=reference_record,
            expiration_mode=expiration_mode,
            usage_period_days=usage_period_days,
        )

    async def check_warranty_status(
        self,
        db_session: AsyncSession,
        email: Optional[str] = None,
        code: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        检查用户质保状态

        Args:
            db_session: 数据库会话
            email: 用户邮箱
            code: 兑换码

        Returns:
            结果字典,包含 success, has_warranty, warranty_valid, warranty_expires_at, 
            banned_teams, can_reuse, original_code, error
        """
        try:
            if not email and not code:
                return {
                    "success": False,
                    "error": "必须提供邮箱或兑换码"
                }

            if code:
                card = await db_session.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
                if card is not None and getattr(card, "redemption_policy", "standard") == "multi_account":
                    return {"success": True, "has_warranty": True, "warranty_valid": False,
                            "warranty_expires_at": None, "banned_teams": [], "can_reuse": False,
                            "original_code": None, "records": [],
                            "message": "这是多账号质保卡，请在兑换页验证卡码后查看全部绑定与剩余权益"}

            # 入口归一化 email，限流和查询都按归一化后的值。
            if email:
                email = self.team_service._normalize_member_email(email) or email

            # 0. 频率限制 (每个邮箱或每个码 30 秒只能查一次)
            now = datetime.now()
            _prune_query_rate_limit(now)
            limit_key = ("email", email) if email else ("code", code)
            last_time = _query_rate_limit.get(limit_key)
            if last_time and (now - last_time).total_seconds() < _QUERY_RATE_LIMIT_WINDOW_SECONDS:
                wait_time = int(_QUERY_RATE_LIMIT_WINDOW_SECONDS - (now - last_time).total_seconds())
                return {
                    "success": False,
                    "error": f"查询太频繁,请 {wait_time} 秒后再试"
                }
            _query_rate_limit[limit_key] = now
            warranty_expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            auto_kick_enabled_raw = await settings_service.get_setting(
                db_session,
                "warranty_auto_kick_enabled",
                "false",
            )
            auto_kick_enabled = str(auto_kick_enabled_raw).lower() in {"1", "true", "yes", "on"}
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)

            # 1. 查找兑换记录和相关联的 Team, Code
            records_data = []

            if code:
                # 通过兑换码查找所有关联记录（含已过期/已撤回历史；Team 用外联避免删队后订单消失）
                stmt = (
                    select(RedemptionRecord, RedemptionCode, Team)
                    .options(selectinload(RedemptionRecord.redemption_code), selectinload(RedemptionRecord.team))
                    .join(RedemptionCode, RedemptionRecord.code == RedemptionCode.code)
                    .outerjoin(Team, RedemptionRecord.team_id == Team.id)
                    .where(
                        RedemptionCode.code == code,
                        RedemptionCode.pool_type == "normal",
                        RedemptionCode.redemption_policy == "standard",
                        or_(Team.id.is_(None), Team.pool_type == "normal"),
                        RedemptionRecord.status.in_(("active", "revoked", "expired")),
                    )
                    .order_by(RedemptionRecord.redeemed_at.desc())
                )
                result = await db_session.execute(stmt)
                records_data = result.all()

                # 如果没有记录，可能是码还没被使用或不存在
                if not records_data:
                    stmt = select(RedemptionCode).where(RedemptionCode.code == code)
                    result = await db_session.execute(stmt)
                    redemption_code_obj = result.scalar_one_or_none()
                    
                    if not redemption_code_obj or redemption_code_obj.pool_type == "welfare":
                        return {
                            "success": True,
                            "has_warranty": False,
                            "warranty_valid": False,
                            "warranty_expires_at": None,
                            "banned_teams": [],
                            "can_reuse": False,
                            "original_code": None,
                            "records": [],
                            "message": "兑换码不存在"
                        }

                    # JSON delivery creates a delivery record instead of a
                    # Team RedemptionRecord. Prefer the actual bound asset so
                    # warranty lookup shows the real account and claim time.
                    json_delivery = await db_session.scalar(
                        select(CredentialDeliveryRecord)
                        .where(CredentialDeliveryRecord.redemption_code_id == redemption_code_obj.id)
                        .order_by(CredentialDeliveryRecord.id.desc())
                    )
                    if json_delivery is not None:
                        json_asset = await db_session.get(CredentialAsset, json_delivery.asset_id)
                        expiry_date = await self._resolve_warranty_expiry_date(db_session, redemption_code_obj, expiration_mode=warranty_expiration_mode)
                        display_expiry = await self._resolve_display_expiry_date(db_session, redemption_code_obj, expiration_mode=warranty_expiration_mode, usage_period_days=usage_period_days)
                        is_valid = self._is_warranty_valid(redemption_code_obj, expiry_date)
                        seat_type, seat_type_label = self._seat_type_details(redemption_code_obj)
                        claim_time = json_delivery.delivered_at or json_delivery.created_at or redemption_code_obj.used_at
                        json_status = "JSON 已领取" if json_delivery.status in {"pending", "delivered"} else "JSON 已撤销"
                        return {
                            "success": True, "has_warranty": redemption_code_obj.has_warranty,
                            "warranty_valid": is_valid, "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                            "banned_teams": [], "can_reuse": False, "original_code": redemption_code_obj.code,
                            "records": [{"code": redemption_code_obj.code, "has_warranty": redemption_code_obj.has_warranty,
                                "warranty_valid": is_valid, "status": json_status, "status_label": json_status,
                                "record_status": json_delivery.status, "revoked_at": json_delivery.revoked_at,
                                "revoke_reason": None, "used_at": claim_time.isoformat() if claim_time else None,
                                "team_id": None, "team_name": "JSON 成品账号", "team_status": "json_delivered",
                                "team_expires_at": None, "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                                "expires_at": display_expiry.isoformat() if display_expiry else None,
                                "email": json_asset.email_normalized if json_asset else None,
                                "seat_type": seat_type, "seat_type_label": seat_type_label}],
                            "message": "已找到该卡密绑定的 JSON 成品账号"
                        }

                    expiry_date = await self._resolve_warranty_expiry_date(
                        db_session,
                        redemption_code_obj,
                        expiration_mode=warranty_expiration_mode
                    )
                    display_expiry = await self._resolve_display_expiry_date(
                        db_session,
                        redemption_code_obj,
                        expiration_mode=warranty_expiration_mode,
                        usage_period_days=usage_period_days,
                    )
                    is_valid = self._is_warranty_valid(redemption_code_obj, expiry_date)
                    seat_type, seat_type_label = self._seat_type_details(redemption_code_obj)

                    # 只有码没有记录的情况
                    return {
                        "success": True,
                        "has_warranty": redemption_code_obj.has_warranty,
                        "warranty_valid": is_valid,
                        "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                        "banned_teams": [],
                        "can_reuse": False,
                        "original_code": redemption_code_obj.code,
                        "records": [{
                            "code": redemption_code_obj.code,
                            "has_warranty": redemption_code_obj.has_warranty,
                            "warranty_valid": is_valid,
                            "status": redemption_code_obj.status,
                            "record_status": None,
                            "revoked_at": None,
                            "revoke_reason": None,
                            "used_at": redemption_code_obj.used_at.isoformat() if redemption_code_obj.used_at else None,
                            "team_id": redemption_code_obj.used_team_id,
                            "team_name": None,
                            "team_status": "deleted" if redemption_code_obj.status != "unused" else None,
                            "team_expires_at": None,
                            "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                            "expires_at": display_expiry.isoformat() if display_expiry else None,
                            "email": redemption_code_obj.used_by_email,
                            "seat_type": seat_type,
                            "seat_type_label": seat_type_label,
                        }],
                        "message": (
                            "兑换码曾经使用，但历史 Team 记录已不存在"
                            if redemption_code_obj.status != "unused"
                            else "兑换码尚未被使用"
                        )
                    }

            elif email:
                # 通过邮箱查找所有兑换记录（容忍历史数据里残留的大小写差异）
                stmt = (
                    select(RedemptionRecord, RedemptionCode, Team)
                    .options(selectinload(RedemptionRecord.redemption_code), selectinload(RedemptionRecord.team))
                    .join(RedemptionCode, RedemptionRecord.code == RedemptionCode.code)
                    .outerjoin(Team, RedemptionRecord.team_id == Team.id)
                    .where(
                        func.lower(RedemptionRecord.email) == email,
                        RedemptionCode.pool_type == "normal",
                        RedemptionCode.redemption_policy == "standard",
                        or_(Team.id.is_(None), Team.pool_type == "normal"),
                        RedemptionRecord.status.in_(("active", "revoked", "expired")),
                    )
                    .order_by(RedemptionRecord.redeemed_at.desc())
                )
                result = await db_session.execute(stmt)
                all_records = result.all()

                # 只保留每个兑换码的最近一条记录
                seen_codes = set()
                records_data = []
                for row in all_records:
                    # row format: (RedemptionRecord, RedemptionCode, Team)
                    record_obj = row[0]
                    if record_obj.code not in seen_codes:
                        seen_codes.add(record_obj.code)
                        records_data.append(row)

                # JSON claims are intentionally absent from RedemptionRecord;
                # include them in email lookup by the asset's normalized email.
                json_rows = (await db_session.execute(
                    select(CredentialDeliveryRecord, CredentialAsset, RedemptionCode)
                    .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
                    .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
                    .where(func.lower(CredentialAsset.email_normalized) == email,
                           RedemptionCode.pool_type == "normal")
                    .order_by(CredentialDeliveryRecord.id.desc())
                )).all()
                if not records_data and json_rows:
                    json_records = []
                    seen_json_codes = set()
                    for delivery, asset, code_obj in json_rows:
                        if code_obj.id in seen_json_codes:
                            continue
                        seen_json_codes.add(code_obj.id)
                        expiry_date = await self._resolve_warranty_expiry_date(db_session, code_obj, expiration_mode=warranty_expiration_mode)
                        display_expiry = await self._resolve_display_expiry_date(db_session, code_obj, expiration_mode=warranty_expiration_mode, usage_period_days=usage_period_days)
                        json_records.append({"code": code_obj.code, "has_warranty": code_obj.has_warranty,
                            "warranty_valid": self._is_warranty_valid(code_obj, expiry_date),
                            "status": "JSON 已领取" if delivery.status in {"pending", "delivered"} else "JSON 已撤销",
                            "status_label": "JSON 已领取" if delivery.status in {"pending", "delivered"} else "JSON 已撤销",
                            "record_status": delivery.status, "revoked_at": delivery.revoked_at, "revoke_reason": None,
                            "used_at": (delivery.delivered_at or delivery.created_at or code_obj.used_at).isoformat(),
                            "team_id": None, "team_name": "JSON 成品账号", "team_status": "json_delivered",
                            "team_expires_at": None, "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                            "expires_at": display_expiry.isoformat() if display_expiry else None,
                            "email": asset.email_normalized, "seat_type": code_obj.seat_type or "standard",
                            "seat_type_label": "高级席位" if code_obj.seat_type == "premium" else "标准席位"})
                    if json_records:
                        first = json_records[0]
                        return {"success": True, "has_warranty": bool(first["has_warranty"]), "warranty_valid": bool(first["warranty_valid"]),
                                "warranty_expires_at": first["warranty_expires_at"], "banned_teams": [], "can_reuse": False,
                                "original_code": first["code"], "records": json_records, "message": "已找到该邮箱领取的 JSON 成品账号"}

            if not records_data:
                return {
                    "success": True,
                    "has_warranty": False,
                    "warranty_valid": False,
                    "warranty_expires_at": None,
                    "banned_teams": [],
                    "can_reuse": False,
                    "original_code": None,
                    "records": [],
                    "message": "未找到兑换记录"
                }

            # 2. 处理记录并进行必要的实时同步
            final_records = []
            banned_teams_info = []
            has_any_warranty = False
            primary_warranty_valid = False
            primary_expiry = None
            primary_code = None
            can_reuse = False
            suspected_inconsistent_count = 0

            for record, code_obj, team in records_data:
                record_status = record.status or "active"
                record_is_active = record_status == "active"
                seat_type, seat_type_label = self._seat_type_details(code_obj, record)
                # Team 已退役或物理缺失时只返回历史快照，不触发远端同步。
                if team is None:
                    expiry_date = await self._resolve_warranty_expiry_date(
                        db_session,
                        code_obj,
                        reference_record=record,
                        expiration_mode=warranty_expiration_mode,
                    )
                    is_valid = self._is_warranty_valid(code_obj, expiry_date)
                    display_expiry = await self._resolve_display_expiry_date(
                        db_session,
                        code_obj,
                        reference_record=record,
                        expiration_mode=warranty_expiration_mode,
                        usage_period_days=usage_period_days,
                    )
                    if code_obj.has_warranty:
                        has_any_warranty = True
                        if primary_code is None:
                            primary_warranty_valid = is_valid
                            primary_expiry = expiry_date
                            primary_code = code_obj.code
                    final_records.append({
                        "code": code_obj.code,
                        "has_warranty": code_obj.has_warranty,
                        "warranty_valid": is_valid,
                        "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                        "expires_at": display_expiry.isoformat() if display_expiry else None,
                        "status": code_obj.status,
                        "record_status": record_status,
                        "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
                        "revoke_reason": record.revoke_reason,
                        "used_at": record.redeemed_at.isoformat() if record.redeemed_at else None,
                        "team_id": record.team_id,
                        "team_name": None,
                        "team_status": "deleted",
                        "team_expires_at": None,
                        "email": record.email,
                        "seat_type": seat_type,
                        "seat_type_label": seat_type_label,
                        "device_code_auth_enabled": False,
                        "remaining_warranty_days": self._remaining_warranty_days(expiry_date),
                        "auto_kick_enabled": auto_kick_enabled,
                    })
                    continue

                # 仅对仍活跃且存在的 Team 做实时一致性校验；历史关闭记录只读。
                if record_is_active and team.status not in {"banned", "expired", "deleted"}:
                    logger.info(f"质保查询: 正在实时测试 Team {team.id} ({team.team_name}) 的状态")
                    sync_res = await self.team_service.sync_team_info(team.id, db_session)
                    member_emails = [m.lower() for m in sync_res.get("member_emails", [])]
                    
                    if record.email.lower() not in member_emails:
                        expiry_date = await self._resolve_warranty_expiry_date(
                            db_session,
                            code_obj,
                            reference_record=record,
                            expiration_mode=warranty_expiration_mode
                        )
                        is_valid = self._is_warranty_valid(code_obj, expiry_date)
                        display_expiry = await self._resolve_display_expiry_date(
                        db_session,
                        code_obj,
                        reference_record=record,
                        expiration_mode=warranty_expiration_mode,
                        usage_period_days=usage_period_days,
                    )
                        if code_obj.has_warranty:
                            has_any_warranty = True
                            if primary_code is None:
                                primary_warranty_valid = is_valid
                                primary_expiry = expiry_date
                                primary_code = code_obj.code
                        logger.warning(
                            f"质保查询发现疑似孤儿记录 (Email: {record.email}, Team: {team.id})，"
                            "为避免误删售后证据，本次仅标记异常，不执行自动清理。"
                        )
                        suspected_inconsistent_count += 1
                        remaining_days = self._remaining_warranty_days(expiry_date)
                        final_records.append({
                            "code": code_obj.code,
                            "has_warranty": code_obj.has_warranty,
                            "warranty_valid": is_valid,
                            "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                            "expires_at": display_expiry.isoformat() if display_expiry else None,
                            "status": code_obj.status,
                            "record_status": record_status,
                            "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
                            "revoke_reason": record.revoke_reason,
                            "used_at": record.redeemed_at.isoformat() if record.redeemed_at else None,
                            "team_id": team.id,
                            "team_name": team.team_name,
                            "team_status": "suspected_inconsistent",
                            "team_expires_at": team.expires_at.isoformat() if team.expires_at else None,
                            "email": record.email,
                            "seat_type": seat_type,
                            "seat_type_label": seat_type_label,
                            "device_code_auth_enabled": team.device_code_auth_enabled,
                            "remaining_warranty_days": remaining_days,
                            "auto_kick_enabled": auto_kick_enabled,
                        })
                        continue

                # 动态计算/提取质保信息
                expiry_date = await self._resolve_warranty_expiry_date(
                    db_session,
                    code_obj,
                    reference_record=record,
                    expiration_mode=warranty_expiration_mode
                )
                is_valid = self._is_warranty_valid(code_obj, expiry_date)
                display_expiry = await self._resolve_display_expiry_date(
                    db_session,
                    code_obj,
                    reference_record=record,
                    expiration_mode=warranty_expiration_mode,
                    usage_period_days=usage_period_days,
                )

                if code_obj.has_warranty:
                    has_any_warranty = True
                    # 以最近的一个质保码作为主要质保状态参考
                    if primary_code is None:
                        primary_warranty_valid = is_valid
                        primary_expiry = expiry_date
                        primary_code = code_obj.code

                # 记录封号 Team
                if team.status == "banned":
                    banned_teams_info.append({
                        "team_id": team.id,
                        "team_name": team.team_name,
                        "email": team.email,
                        "banned_at": team.last_sync.isoformat() if team.last_sync else None
                    })

                remaining_days = self._remaining_warranty_days(expiry_date)
                final_records.append({
                    "code": code_obj.code,
                    "has_warranty": code_obj.has_warranty,
                    "warranty_valid": is_valid,
                    "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                    "expires_at": display_expiry.isoformat() if display_expiry else None,
                    "status": code_obj.status,
                    "record_status": record_status,
                    "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
                    "revoke_reason": record.revoke_reason,
                    "used_at": record.redeemed_at.isoformat() if record.redeemed_at else None,
                    "team_id": team.id,
                    "team_name": team.team_name,
                    "team_status": team.status,
                    "team_expires_at": team.expires_at.isoformat() if team.expires_at else None,
                    "email": record.email,
                    "seat_type": seat_type,
                    "seat_type_label": seat_type_label,
                    "device_code_auth_enabled": team.device_code_auth_enabled,
                    "remaining_warranty_days": remaining_days,
                    "auto_kick_enabled": auto_kick_enabled,
                })

            manual_review = any(row.get("team_status") in {"banned", "expired", "deleted", "error", "delinquent", "deactivated", "suspected_inconsistent"} for row in final_records)

            # 4. 最终状态判定
            message = "查询成功"
            if manual_review and not suspected_inconsistent_count:
                message = UPSTREAM_MANUAL_REASON
            elif suspected_inconsistent_count > 0:
                message = "检测到部分兑换记录与远端成员状态不一致；系统已保留原始记录，请联系管理员进一步核查。"

            return {
                "success": True,
                "has_warranty": has_any_warranty,
                "warranty_valid": primary_warranty_valid,
                "warranty_expires_at": primary_expiry.isoformat() if primary_expiry else None,
                "banned_teams": banned_teams_info,
                "can_reuse": can_reuse,
                "manual_review_required": manual_review,
                "original_code": primary_code,
                "records": final_records,
                "message": message
            }

        except Exception as e:
            logger.error(f"检查质保状态失败: {e}")
            return {
                "success": False,
                "error": f"检查质保状态失败: {str(e)}"
            }

    async def scan_expired_warranty_codes(
        self,
        db_session: AsyncSession,
        limit: Optional[int] = None,
        *,
        fixed_only: bool = False,
    ) -> Dict[str, Any]:
        """扫描按当前质保模式已过期、且仍有待收敛使用态的兑换码。

        覆盖范围：质保码 + 无质保码。
        - 质保码：按 精确质保小时加 ``extension_days * 24`` 计算到期。
        - 无质保码：按全局设置 ``auto_kick_usage_period_days + extension_days`` 计算到期。
        起算时间统一沿用 ``warranty_expiration_mode`` 的选择。

        所有仍为 active 使用态的过期记录统一进入扫描；不再按主开关启用时间
        永久豁免历史兑换，避免存量到期成员长期滞留工作区。
        """
        try:
            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)

            # 使用记录才是实际绑定来源。码级 used_* 字段可能因重导入或历史
            # 修复而暂时缺失，不能据此漏掉仍 active 的到期成员。
            active_agg_subq = (
                select(
                    RedemptionRecord.code.label("code"),
                    func.min(RedemptionRecord.redeemed_at).label("first_active_at"),
                    func.max(RedemptionRecord.redeemed_at).label("latest_active_at"),
                    func.count(RedemptionRecord.id).label("active_record_count"),
                )
                .where(RedemptionRecord.status == "active")
                .group_by(RedemptionRecord.code)
                .subquery()
            )
            history_agg_subq = (
                select(
                    RedemptionRecord.code.label("code"),
                    func.min(RedemptionRecord.redeemed_at).label("first_redeemed_at"),
                    func.max(RedemptionRecord.redeemed_at).label("latest_redeemed_at"),
                    func.count(RedemptionRecord.id).label("history_record_count"),
                )
                .group_by(RedemptionRecord.code)
                .subquery()
            )

            # 两类记录需要处理：仍有 active 使用记录；或已没有 active 记录，
            # 但码仍保留已使用字段且终态尚未收敛为 destroyed。未兑换订单卡
            # 没有使用记录，仍按 expired/expired_unredeemed 语义保留。
            stmt = (
                select(
                    RedemptionCode,
                    history_agg_subq.c.first_redeemed_at,
                    history_agg_subq.c.latest_redeemed_at,
                    active_agg_subq.c.first_active_at,
                    active_agg_subq.c.latest_active_at,
                    active_agg_subq.c.active_record_count,
                    history_agg_subq.c.history_record_count,
                    AgentCodeAllocation.redeemed_at.label("allocation_redeemed_at"),
                    AgentCodeAllocation.status.label("allocation_status"),
                )
                .outerjoin(
                    active_agg_subq,
                    active_agg_subq.c.code == RedemptionCode.code,
                )
                .outerjoin(
                    history_agg_subq,
                    history_agg_subq.c.code == RedemptionCode.code,
                )
                .outerjoin(
                    AgentCodeAllocation,
                    AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
                )
                .outerjoin(Team, Team.id == RedemptionCode.used_team_id)
                .where(
                    RedemptionCode.pool_type == "normal",
                    RedemptionCode.status != "destroyed",
                    RedemptionCode.redemption_policy == "standard",
                    or_(
                        active_agg_subq.c.active_record_count > 0,
                        and_(
                            active_agg_subq.c.active_record_count.is_(None),
                            history_agg_subq.c.history_record_count > 0,
                            RedemptionCode.status.in_(("used", "warranty_active", "expired")),
                            RedemptionCode.used_at.is_not(None),
                        ),
                        and_(
                            active_agg_subq.c.active_record_count.is_(None),
                            history_agg_subq.c.history_record_count > 0,
                            AgentCodeAllocation.id.is_not(None),
                            AgentCodeAllocation.status.in_(("redeemed", "expired_redeemed")),
                        ),
                        and_(
                            active_agg_subq.c.active_record_count.is_(None),
                            history_agg_subq.c.history_record_count.is_(None),
                            RedemptionCode.status.in_(("used", "warranty_active", "expired")),
                            RedemptionCode.used_at.is_not(None),
                            RedemptionCode.used_by_email.is_not(None),
                            RedemptionCode.used_team_id.is_not(None),
                            or_(Team.id.is_(None), Team.status == "deleted"),
                        ),
                    ),
                )
                .order_by(
                    func.coalesce(
                        active_agg_subq.c.first_active_at,
                        active_agg_subq.c.latest_active_at,
                        RedemptionCode.used_at,
                        AgentCodeAllocation.redeemed_at,
                        history_agg_subq.c.latest_redeemed_at,
                        history_agg_subq.c.first_redeemed_at,
                    ).asc(),
                    RedemptionCode.id.asc(),
                )
            )
            if fixed_only:
                stmt = stmt.where(RedemptionCode.fixed_expires_at <= get_now())
            if limit and limit > 0:
                stmt = stmt.limit(limit)

            result = await db_session.execute(stmt)
            rows = result.all()

            now = get_now()
            candidates: List[Dict[str, Any]] = []
            for (
                redemption_code,
                first_redeemed_at,
                latest_redeemed_at,
                first_active_at,
                latest_active_at,
                active_record_count,
                history_record_count,
                allocation_redeemed_at,
                allocation_status,
            ) in rows:
                closed_order_start = None
                if (
                    int(active_record_count or 0) == 0
                    and int(history_record_count or 0) > 0
                    and allocation_status in {"redeemed", "expired_redeemed"}
                ):
                    closed_order_start = allocation_redeemed_at or latest_redeemed_at
                if redemption_code.absolute_expires_at:
                    expiry_date = redemption_code.absolute_expires_at
                    if expiry_date > now:
                        continue
                    candidates.append({
                        "code": redemption_code.code,
                        "email": self.team_service._normalize_member_email(
                            redemption_code.used_by_email
                        ),
                        "team_id": redemption_code.used_team_id,
                        "used_at": redemption_code.used_at.isoformat() if redemption_code.used_at else None,
                        "warranty_expires_at": expiry_date.isoformat(),
                        "expires_at": expiry_date.isoformat(),
                        "has_warranty": bool(redemption_code.has_warranty),
                        "record_count": int(active_record_count or 0),
                        "history_record_count": int(history_record_count or 0),
                        "allocation_status": allocation_status,
                        "expiration_mode": "absolute_order_expiry",
                        "usage_period_days": usage_period_days,
                    })
                    continue
                valid_hours = getattr(redemption_code, "valid_hours_after_redeem", None)
                try:
                    valid_hours = int(valid_hours) if valid_hours is not None else 0
                except (TypeError, ValueError):
                    valid_hours = 0
                if valid_hours > 0:
                    # 小时卡始终按当前这次使用计时，不受质保 first_use 模式
                    # 影响；码级 used_at 缺失时以 active 记录回退。
                    start_time = (
                        latest_active_at
                        or closed_order_start
                        or redemption_code.used_at
                    )
                    if not start_time:
                        continue
                    expiry_date = start_time + timedelta(hours=valid_hours)
                else:
                    if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
                        start_time = (
                            latest_active_at
                            or closed_order_start
                            or redemption_code.used_at
                        )
                    else:
                        start_time = first_active_at or closed_order_start or redemption_code.used_at
                    if start_time:
                        hours = self._get_total_usage_hours_for_code(
                            redemption_code,
                            usage_period_days,
                        )
                        expiry_date = start_time + timedelta(hours=hours)
                    elif redemption_code.has_warranty and redemption_code.warranty_expires_at:
                        expiry_date = redemption_code.warranty_expires_at
                    else:
                        continue
                if expiry_date >= now:
                    continue

                candidates.append({
                    "code": redemption_code.code,
                    "email": self.team_service._normalize_member_email(
                        redemption_code.used_by_email
                    ),
                    "team_id": redemption_code.used_team_id,
                    "used_at": redemption_code.used_at.isoformat() if redemption_code.used_at else None,
                    "warranty_expires_at": expiry_date.isoformat(),
                    "expires_at": expiry_date.isoformat(),
                    "has_warranty": bool(redemption_code.has_warranty),
                    "record_count": int(active_record_count or 0),
                    "history_record_count": int(history_record_count or 0),
                    "allocation_status": allocation_status,
                    "expiration_mode": expiration_mode,
                    "usage_period_days": usage_period_days,
                })

            return {
                "success": True,
                "codes": candidates,
                "total": len(candidates),
                "exempted": 0,
                "enabled_since": None,
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描过期兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "error": f"扫描过期兑换码失败: {str(e)}",
            }

    async def kick_and_destroy_expired_warranty_code(
        self,
        db_session: AsyncSession,
        code: str,
    ) -> Dict[str, Any]:
        """Serialize one code's automatic expiry against admin timing edits."""
        async with lock_code_lifecycle(code):
            return await self._kick_and_destroy_expired_warranty_code_locked(
                db_session,
                code,
            )

    async def _kick_and_destroy_expired_warranty_code_locked(
        self,
        db_session: AsyncSession,
        code: str,
    ) -> Dict[str, Any]:
        """对单个已过期兑换码执行踢人并关闭使用态，保留码和记录历史。

        覆盖范围：质保码 + 无质保码。
        - 质保码：用 精确质保小时加 ``extension_days * 24`` 判定是否过期。
        - 无质保码：用全局 ``auto_kick_usage_period_days + extension_days`` 判定。

        返回值包含 ``category`` 字段：
        - ``expired``：成功踢人（或成员本就不存在）并标记历史过期
        - ``skipped``：因数据状态无需处理（如码不存在、尚未过期）
        - ``failed``：远端调用或本地写入失败
        """
        try:
            normalized_code = str(code or "").strip()
            if not normalized_code:
                return {
                    "success": False,
                    "code": code,
                    "category": "skipped",
                    "skip_reason": "empty_code",
                    "error": "兑换码不能为空",
                }

            # 用 with_for_update 锁住该行，避免并发人工延长时读到旧的
            # extension_days 后仍然误判踢人。
            try:
                stmt = (
                    select(RedemptionCode)
                    .where(RedemptionCode.code == normalized_code)
                    .with_for_update()
                )
                result = await db_session.execute(stmt)
            except Exception:
                # SQLite 不支持 SELECT ... FOR UPDATE，回退为普通查询；
                # 真正的并发收敛在仍由"重读 + 重新计算 expiry"的逻辑保证。
                result = await db_session.execute(
                    select(RedemptionCode).where(RedemptionCode.code == normalized_code)
                )
            redemption_code = result.scalar_one_or_none()
            if not redemption_code:
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "already_destroyed",
                    "action": "already_destroyed",
                    "message": "兑换码已不存在",
                    "error": None,
                }

            # 拿到行锁后强制刷新最新值，否则 ORM 可能仍命中 session 缓存里的旧对象，
            # 拿不到 admin 在中间提交的 extension_days。
            try:
                await db_session.refresh(redemption_code)
            except Exception:
                pass
            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": True, "category": "skipped", "skip_reason": "dedicated_lifecycle",
                        "message": "多账号质保由独立到期任务处理", "code": normalized_code}
            was_destroyed = redemption_code.status == "destroyed"

            if was_destroyed:
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "already_destroyed",
                    "action": "already_destroyed",
                    "message": "兑换码已经销毁",
                    "error": None,
                }

            if redemption_claim_is_active(redemption_code):
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "redemption_in_progress",
                    "action": "redemption_in_progress",
                    "message": "兑换码正在处理中，本轮暂不执行到期清退",
                    "error": None,
                }

            if redemption_code.pool_type == "welfare":
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "retired_welfare_code",
                    "error": None,
                }

            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)
            expiry_date = await self._resolve_auto_kick_expiry_date(
                db_session,
                redemption_code,
                expiration_mode=expiration_mode,
                usage_period_days=usage_period_days,
            )
            if not expiry_date or expiry_date > get_now():
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "not_expired",
                    "error": None,
                }

            # 兑换码字段只保存最近一次绑定；自动清退必须以 active 记录为准，
            # 避免同一码曾在多个 Team 使用时只移除一个远端成员却关闭全部记录。
            active_records_result = await db_session.execute(
                select(RedemptionRecord).where(
                    RedemptionRecord.code == normalized_code,
                    RedemptionRecord.status == "active",
                ).order_by(RedemptionRecord.redeemed_at.asc(), RedemptionRecord.id.asc())
            )
            active_records = list(active_records_result.scalars().all())
            if not active_records:
                active_records = []
            team_id = redemption_code.used_team_id
            email = self.team_service._normalize_member_email(redemption_code.used_by_email)
            if not active_records:
                reason = self._get_auto_expiry_reason(redemption_code)
                history_count = int(await db_session.scalar(
                    select(func.count(RedemptionRecord.id)).where(
                        RedemptionRecord.code == normalized_code,
                    )
                ) or 0)
                allocation = await db_session.scalar(
                    select(AgentCodeAllocation).where(
                        AgentCodeAllocation.redemption_code_id == redemption_code.id
                    )
                )
                closed_agent_order = bool(
                    history_count > 0
                    and allocation is not None
                    and allocation.status in {"redeemed", "expired_redeemed"}
                    and allocation.redeemed_at is not None
                )
                if (
                    history_count > 0
                    and (
                        (
                            redemption_code.used_at is not None
                            and redemption_code.status in {"used", "warranty_active", "expired"}
                        )
                        or closed_agent_order
                    )
                ):
                    redemption_code.status = "destroyed"
                    await seat_inventory_service.mark_redeemed_expired(
                        db_session, redemption_code.code,
                    )
                    audit_business_event(
                        "code.expired.auto",
                        "redemption",
                        target_type="redemption_code",
                        target_id=redemption_code.id,
                        target_label=redemption_code.code,
                        message="已兑换卡密的关闭记录与卡密终态已完成收敛",
                        details={"reason": reason, "closed_records": 0, "history_records": history_count},
                    )
                    await db_session.commit()
                    return {
                        "success": True,
                        "code": normalized_code,
                        "team_id": team_id,
                        "email": email,
                        "category": "expired",
                        "action": "terminal_state_reconciled",
                        "expired_records": 0,
                        "revoke_reason": reason,
                        "destroyed": not was_destroyed,
                        "message": "已兑换卡密的过期终态已修正为已销毁",
                        "error": None,
                    }
                bound_team = None
                if team_id is not None:
                    bound_team = await db_session.scalar(
                        select(Team).where(Team.id == team_id)
                    )
                if (
                    team_id is not None
                    and email
                    and (bound_team is None or bound_team.status == "deleted")
                    and redemption_code.used_at is not None
                    and redemption_code.status in {"used", "warranty_active", "expired"}
                ):
                    redemption_code.status = "destroyed"
                    await seat_inventory_service.mark_redeemed_expired(
                        db_session,
                        redemption_code.code,
                    )
                    await db_session.commit()
                    return {
                        "success": True,
                        "code": normalized_code,
                        "team_id": team_id,
                        "email": email,
                        "category": "expired",
                        "action": "expired_after_team_missing",
                        "expired_records": 0,
                        "revoke_reason": reason,
                        "destroyed": not was_destroyed,
                        "message": "Team 已不存在，兑换码已标记为已销毁",
                        "error": None,
                    }
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "no_active_records",
                    "error": None,
                }
            # 逐条以 active 记录的 Team/邮箱为准；同一码多 Team 时全部目标都要
            # 得到独立的移除结果，失败目标保留 active 供下一轮重试。
            active_targets = []
            for record in active_records:
                target_email = self.team_service._normalize_member_email(record.email)
                member_user_id = str(getattr(record, "member_user_id", None) or "").strip() or None
                if not member_user_id and record.team_id is not None:
                    member_user_id = await db_session.scalar(select(WarrantyBinding.member_user_id).where(
                        WarrantyBinding.record_id == record.id,
                        WarrantyBinding.member_user_id.is_not(None),
                        WarrantyBinding.state != "removed",
                    ).order_by(WarrantyBinding.id.desc()).limit(1))
                if record.team_id is not None and (target_email or member_user_id):
                    active_targets.append((record, record.team_id, target_email, member_user_id))
                elif record.team_id is not None:
                    # 记录绑定了已删除 Team 但邮箱和 UID 都缺失，仍可安全关闭该历史记录。
                    active_targets.append((record, record.team_id, None, None))
            if not active_targets:
                reason = self._get_auto_expiry_reason(redemption_code)
                expired_records = await self._expire_code_usage_history(db_session, redemption_code, reason)
                return {
                    "success": True, "code": normalized_code, "category": "expired",
                    "action": "expired_without_binding", "expired_records": expired_records,
                    "revoke_reason": reason,
                    "destroyed": not was_destroyed and redemption_code.status == "destroyed",
                    "message": "绑定信息不完整，兑换码及使用记录已标记过期", "error": None,
                }

            reason = self._get_auto_expiry_reason(redemption_code)
            confirmed_record_ids = []
            missing_team_record_ids = []
            failed_targets = []
            for record, target_team_id, target_email, member_user_id in active_targets:
                target_team_result = await db_session.execute(select(Team).where(Team.id == target_team_id))
                target_team = target_team_result.scalar_one_or_none()
                if not target_team or target_team.status == "deleted":
                    confirmed_record_ids.append(record.id)
                    missing_team_record_ids.append(record.id)
                    continue
                if not target_email and not member_user_id:
                    failed_targets.append({"team_id": target_team_id, "email": None, "error": "missing_member_identity"})
                    continue
                if target_team.pool_type != "normal":
                    failed_targets.append({"team_id": target_team_id, "email": target_email, "error": "retired_team_pool"})
                    continue
                if redemption_code.fixed_expires_at and record.account_id != target_team.account_id:
                    failed_targets.append({"team_id": target_team_id, "email": target_email, "error": "workspace_identity_changed"})
                    continue
                if redemption_code.fixed_expires_at:
                    from app.services.multi_account_warranty import _protected
                    protected = await _protected(db_session, target_team_id, target_email,
                        exclude_card_id=redemption_code.id, include_legacy=False)
                    state = await self._member_authorization_state(db_session, target_team, target_email)
                    if protected or state == "authorized":
                        confirmed_record_ids.append(record.id)
                        continue
                    if state == "identity_pending":
                        failed_targets.append({"team_id": target_team_id, "email": target_email, "error": "member_identity_pending"})
                        continue
                if member_user_id:
                    removal = await self.team_service.delete_team_member(
                        target_team_id,
                        member_user_id,
                        db_session,
                        email=target_email,
                        sync_redemption_records=False,
                    )
                else:
                    removal = await self.team_service.remove_invite_or_member(
                        target_team_id,
                        target_email,
                        db_session,
                        sync_redemption_records=False,
                    )
                removal_message = str(removal.get("message") or "")
                if removal.get("success") or "成员已不存在" in removal_message:
                    confirmed_record_ids.append(record.id)
                else:
                    failed_targets.append({"team_id": target_team_id, "email": target_email,
                                           "member_user_id": member_user_id,
                                           "error": removal.get("error") or removal_message or "移除成员失败"})

            if failed_targets:
                return {
                    "success": False,
                    "code": normalized_code,
                    "category": "failed",
                    "action": "partial_kick",
                    "expired_records": 0,
                    "failed_targets": failed_targets,
                    "revoke_reason": reason,
                    "destroyed": False,
                    "error": "部分 Team 成员移除失败，将在下一轮重试",
                }
            # Only close local records after every remote target is confirmed.
            # Successful removals are idempotent on the next round, while this
            # preserves the original lifecycle anchor if any target must retry.
            expired_records = await self._expire_code_usage_history(
                db_session, redemption_code, reason, record_ids=confirmed_record_ids
            )
            missing_only = bool(confirmed_record_ids) and set(confirmed_record_ids) == set(
                missing_team_record_ids
            )
            return {
                "success": True,
                "code": normalized_code,
                "category": "expired",
                "action": "expired_after_team_missing" if missing_only else "kicked_and_expired",
                "expired_records": expired_records,
                "revoke_reason": reason,
                "destroyed": not was_destroyed and redemption_code.status == "destroyed",
                "message": (
                    "Team 已不存在，兑换码及使用记录已标记过期"
                    if missing_only
                    else "自动踢人完成，兑换码及使用记录已标记过期"
                ),
                "error": None,
            }

        except Exception as e:
            await db_session.rollback()
            logger.exception("执行自动踢人并关闭过期记录失败")
            return {
                "success": False,
                "code": code,
                "category": "failed",
                "error": f"执行自动踢人并关闭过期记录失败: {str(e)}",
            }

    async def run_warranty_auto_kick(
        self,
        db_session: AsyncSession,
        limit: Optional[int] = None,
        *,
        fixed_only: bool = False,
    ) -> Dict[str, Any]:
        """扫描并执行整轮兑换码过期自动踢人任务（涵盖质保码与无质保码）。"""
        scan_result = await self.scan_expired_warranty_codes(
            db_session, limit=limit, **({"fixed_only": True} if fixed_only else {}))
        if not scan_result.get("success"):
            return {
                "success": False,
                "scanned": 0,
                "expired_candidates": 0,
                "processed": 0,
                "expired": 0,
                "destroyed": 0,
                "skipped": 0,
                "failed": 0,
                "error": scan_result.get("error") or "扫描失败",
                "results": [],
            }

        candidates = scan_result.get("codes", [])
        results: List[Dict[str, Any]] = []
        expired = 0
        destroyed = 0
        skipped = 0
        failed = 0
        for candidate in candidates:
            # End the scan snapshot before waiting for the per-code lock. The
            # locked query must see a duration edit committed after scanning.
            await db_session.rollback()
            item_result = await self.kick_and_destroy_expired_warranty_code(db_session, candidate.get("code", ""))
            results.append(item_result)
            category = item_result.get("category")
            if category == "expired":
                expired += 1
                if item_result.get("destroyed"):
                    destroyed += 1
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "scanned": scan_result.get("total", 0),
            "expired_candidates": len(candidates),
            "processed": expired,
            "expired": expired,
            "destroyed": destroyed,
            "skipped": skipped,
            "failed": failed,
            "error": None if failed == 0 else "部分过期兑换码处理失败",
            "results": results,
        }

    async def scan_unauthorized_team_members(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描有邮箱的非授权成员；无邮箱成员由独立清理流程负责。

        定义为：仍处于 invited / joined 状态的 TeamEmailMapping 或官方
        MemberIdentity，且全部满足：
        - 邮箱不是该 Team 的管理员邮箱（``team.email``）；
        - 不存在当前工作区、邮箱和有效卡密的授权关联。

        这是兼容诊断入口；自动执行统一使用完整官方名单清理器。
        """
        try:
            enabled = await settings_service.get_setting(
                db_session, "auto_kick_unauthorized_enabled", "false"
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": False,
                    "enabled_since": None,
                    "error": None,
                }

            since_raw = await settings_service.get_setting(
                db_session, "auto_kick_unauthorized_enabled_since", ""
            )
            enabled_since: Optional[datetime] = None
            if since_raw:
                try:
                    enabled_since = datetime.fromisoformat(str(since_raw).strip())
                    # 数据库存储的是应用时区的 naive datetime；接受带偏移
                    # 的历史配置时先转换到同一语义，避免 aware/naive 比较异常。
                    enabled_since = to_app_timezone(enabled_since).replace(tzinfo=None)
                except ValueError:
                    enabled_since = None
            # 本队列只处理有邮箱身份，避免与匿名清理器重复提交删除。
            stmt = (
                select(TeamEmailMapping, Team)
                .join(Team, Team.id == TeamEmailMapping.team_id)
                .where(
                    Team.pool_type == "normal",
                    # 已删除/失效的母号无法再核实或清退成员，跳过以免每轮空跑失败。
                    Team.status != "deleted",
                    TeamEmailMapping.status.in_(("invited", "joined")),
                )
                .order_by(TeamEmailMapping.team_id.asc(), TeamEmailMapping.id.asc())
            )
            result = await db_session.execute(stmt)
            rows = result.all()

            # 2. 过滤：Team 管理员邮箱 / 有 RedemptionRecord 的成员
            pairs = [
                (m.team_id, self.team_service._normalize_member_email(m.email))
                for m, _ in rows
            ]
            unique_emails = sorted({email for _, email in pairs if email})

            redeem_pairs: set = set()
            current_accounts = {team.id: team.account_id for _, team in rows}
            if unique_emails:
                rec_stmt = (select(RedemptionRecord, RedemptionCode)
                    .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
                    .where(
                    RedemptionRecord.email.in_(unique_emails),
                    RedemptionRecord.status == "active",
                ))
                rec_result = await db_session.execute(rec_stmt)
                for record, code in rec_result.all():
                    if await self._authorization_record_is_current(
                        db_session, record, code
                    ):
                        normalized = self.team_service._normalize_member_email(record.email)
                        if record.team_id and normalized and record.account_id == current_accounts.get(record.team_id):
                            redeem_pairs.add((int(record.team_id), normalized))

            identity_stmt = (select(MemberIdentity, Team)
                .join(Team, Team.id == MemberIdentity.team_id)
                .where(Team.pool_type == "normal",
                       # 已删除母号的残留身份无法清退，跳过以免每轮空跑失败。
                       Team.status != "deleted",
                       )
                .order_by(MemberIdentity.team_id.asc(), MemberIdentity.id.asc()))
            identity_rows = (await db_session.execute(identity_stmt)).all()
            # (team_id, user_id) 已处理过的身份，避免映射和身份缓存重复扫描。
            seen_ids = set()
            anonymous_keys = {
                (identity.team_id, identity.user_id)
                for identity, _ in identity_rows
                if getattr(identity, "provider_email_present", None) is False
                or identity.email is None
            }

            candidates: List[Dict[str, Any]] = []
            for mapping, team in rows:
                normalized = self.team_service._normalize_member_email(mapping.email)
                if not normalized:
                    continue
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and normalized == owner_email:
                    continue
                if (mapping.team_id, normalized) in redeem_pairs:
                    continue
                candidates.append({
                    "mapping_id": mapping.id,
                    "team_id": mapping.team_id,
                    "email": normalized,
                    "status": mapping.status,
                    "source": mapping.source,
                    "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
                    "member_user_id": None,
                })

                # 关联映射的官方 ID（若有）用于稳定审计。
                identity = await db_session.scalar(select(MemberIdentity).where(
                    MemberIdentity.team_id == mapping.team_id,
                    MemberIdentity.account_id == team.account_id,
                    MemberIdentity.email == normalized,
                    MemberIdentity.evidence_type.in_((
                        "official_email", "official_member_id", "unauthorized_pending", "removed_unauthorized"
                    ))).order_by(MemberIdentity.id.desc()).limit(1))
                if identity is None:
                    recorded_ids = set((await db_session.scalars(select(RedemptionRecord.member_user_id).where(
                        RedemptionRecord.team_id == team.id, RedemptionRecord.account_id == team.account_id,
                        RedemptionRecord.email == normalized, RedemptionRecord.member_user_id.is_not(None),
                        RedemptionRecord.identity_evidence_type == "official_email",
                    ))).all())
                    if len(recorded_ids) == 1:
                        identity = await db_session.scalar(select(MemberIdentity).where(
                            MemberIdentity.team_id == team.id, MemberIdentity.account_id == team.account_id,
                            MemberIdentity.user_id == next(iter(recorded_ids))))
                if identity:
                    if (mapping.team_id, identity.user_id) in anonymous_keys:
                        candidates.pop()
                        continue
                    candidates[-1]["member_user_id"] = identity.user_id
                    seen_ids.add((mapping.team_id, identity.user_id))

            # 仅存在于 member_identities 的成员（典型是匿名邮箱/直接加入）也纳入扫描。
            # 仅有效卡密/质保绑定可以豁免清退。单看 binding.state 会把
            # 已撤销、已过期卡永久当成授权，造成幽灵席位长期占用。
            bound_ids = await self._current_authorized_binding_ids(db_session)
            for identity, team in identity_rows:
                key = (identity.team_id, identity.user_id)
                # Anonymous identities belong exclusively to the live-roster
                # cleanup worker, never this historical email authorization scan.
                if key in anonymous_keys:
                    continue
                # ``unauthorized_pending`` 是上轮远端删除失败后的可重试状态，
                # 不能把它排除，否则失败一次就会永久占位。
                if key in seen_ids or identity.evidence_type not in (
                    "official_email", "official_member_id", "unauthorized_pending", "removed_unauthorized"
                ):
                    continue
                if identity.account_id != team.account_id:
                    continue
                normalized = self.team_service._normalize_member_email(identity.email)
                if identity.evidence_type == "removed_unauthorized" and (
                    identity.last_removed_at is not None and (
                    identity.verified_at <= identity.last_removed_at
                    or (get_now() - identity.last_removed_at).total_seconds() < MEMBER_REMOVAL_RETRY_SECONDS
                )):
                    continue
                if key in bound_ids:
                    continue
                owner_email = self.team_service._normalize_member_email(team.email)
                if normalized and owner_email and normalized == owner_email:
                    continue
                if normalized and (identity.team_id, normalized) in redeem_pairs:
                    continue
                candidates.append({
                    "mapping_id": None,
                    "team_id": identity.team_id,
                    "email": normalized,
                    "member_user_id": identity.user_id,
                    "display_name": identity.display_name,
                    "status": "joined",
                    "source": "member_identity",
                    "created_at": identity.created_at.isoformat() if identity.created_at else None,
                    "identity_class": "identified_email",
                })

            confirmed, pending = [], []
            for candidate in candidates:
                team = await db_session.get(Team, candidate["team_id"])
                state = await self._member_authorization_state(
                    db_session, team, candidate.get("email"), candidate.get("member_user_id"))
                if state in ("unauthorized", "anonymous_uid_without_authorization"):
                    candidate["authorization_state"] = state
                    confirmed.append(candidate)
                elif state == "identity_pending":
                    pending.append(candidate)
            return {
                "success": True,
                "candidates": confirmed,
                "total": len(confirmed),
                "anonymous_unauthorized": sum(
                    item.get("authorization_state") == "anonymous_uid_without_authorization"
                    for item in confirmed
                ),
                "identity_pending": len(pending),
                "pending_members": pending[:100],
                "enabled": True,
                "enabled_since": enabled_since.isoformat() if enabled_since else None,
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描非授权成员失败")
            return {
                "success": False,
                "candidates": [],
                "total": 0,
                "enabled": None,
                "enabled_since": None,
                "error": f"扫描非授权成员失败: {str(e)}",
            }

    async def _authorization_record_is_current(
        self,
        db_session: AsyncSession,
        record: RedemptionRecord,
        code: RedemptionCode,
    ) -> bool:
        """Return whether a redemption still grants membership authorization."""
        if not record or record.status != "active" or not code:
            return False
        now = get_now()
        if code.status in {"closing", "expired", "voided", "refunded", "revoked", "destroyed"}:
            return False
        if getattr(code, "warranty_state", None) in {"closing", "destroyed", "expired", "migration_required"}:
            return False
        # Explicit absolute deadlines take precedence for both product modes.
        deadline = getattr(code, "valid_until_at", None) or getattr(code, "absolute_expires_at", None)
        if code.has_warranty:
            deadline = (
                getattr(code, "warranty_deadline", None)
                or getattr(code, "warranty_expires_at", None)
                or deadline
            )
            if deadline:
                return deadline > now
            # Legacy warranty rows may not have a materialized deadline; use the
            # same resolver as normal expiry reconciliation.
            deadline = await self._resolve_warranty_expiry_date(
                db_session, code, reference_record=record
            )
            return deadline is None or deadline > now
        if deadline:
            return deadline > now
        # Legacy standard cards use the configured post-redeem period.
        usage_days = await self._get_auto_kick_usage_period_days(db_session)
        legacy_days = getattr(code, "legacy_usage_period_days", None)
        if legacy_days is not None:
            usage_days = self._normalize_auto_kick_usage_period_days(legacy_days)
        start = record.redeemed_at or code.used_at
        if not start:
            return True
        extension_days = max(int(getattr(code, "extension_days", 0) or 0), 0)
        return start + timedelta(days=usage_days + extension_days) > now

    async def _json_asset_authorizes_member(
        self,
        db_session: AsyncSession,
        team: Team,
        email: Optional[str],
    ) -> bool:
        """Return whether a live, team-bound JSON asset authorizes this email.

        A stock JSON file is not enough by itself. The asset must still belong
        to this Team and mother account and must be held by the registered
        account that produced it. This keeps ordinary inventory, retired
        assets, and stale source rows out of the member authorization path.
        """
        normalized = self.team_service._normalize_member_email(email)
        if not team or team.status == "deleted" or not normalized:
            return False
        from app.register.models import RegisteredAccount

        now = get_now()
        active_account = select(RegisteredAccount.id).where(
            RegisteredAccount.asset_id == CredentialAsset.id,
            func.lower(RegisteredAccount.email) == normalized,
            RegisteredAccount.team_account_id == team.account_id,
            RegisteredAccount.join_status.in_(("joined", "switched")),
            RegisteredAccount.archived_at.is_(None),
        ).exists()
        stmt = select(CredentialAsset.id).where(
            CredentialAsset.team_id == team.id,
            CredentialAsset.workspace_account_id == team.account_id,
            func.lower(CredentialAsset.email_normalized) == normalized,
            CredentialAsset.status.in_(("ready", "reserved", "delivered")),
            CredentialAsset.archived_at.is_(None),
            or_(
                CredentialAsset.credential_expires_at.is_(None),
                CredentialAsset.credential_expires_at > now,
            ),
            or_(
                CredentialAsset.status != "reserved",
                CredentialAsset.reservation_expires_at.is_(None),
                CredentialAsset.reservation_expires_at > now,
            ),
            active_account,
        ).limit(1)
        return await db_session.scalar(stmt) is not None

    async def _member_authorization_state(self, db_session, team, email=None, member_user_id=None):
        """Unknown ownership is not unauthorized; all UID evidence is workspace-scoped."""
        if not team or team.status == "deleted" or team.pool_type != "normal":
            return "identity_pending"
        normalized = self.team_service._normalize_member_email(email)
        identity = None
        if member_user_id:
            identity = await db_session.scalar(select(MemberIdentity).where(
                MemberIdentity.team_id == team.id, MemberIdentity.account_id == team.account_id,
                MemberIdentity.user_id == member_user_id).execution_options(populate_existing=True))
            if not identity or identity.evidence_type not in (
                "official_email", "official_member_id", "unauthorized_pending", "removed_unauthorized"
            ):
                return "identity_pending"
            cached_email = self.team_service._normalize_member_email(identity.email)
            if normalized and cached_email and cached_email != normalized:
                return "identity_pending"
            normalized = cached_email
            if (
                getattr(identity, "provider_email_present", True) is False
                or (
                    identity.email is None
                    and identity.evidence_type == "official_member_id"
                )
            ):
                # The current policy is explicit: an official member without
                # provider email is always anonymous and must be cleaned up,
                # even when a UID was previously attached to a valid card.
                return "anonymous_uid_without_authorization"
        if normalized == self.team_service._normalize_member_email(team.email):
            return "authorized"
        if await self._json_asset_authorizes_member(db_session, team, normalized):
            return "authorized"
        if normalized:
            related = list((await db_session.scalars(select(MemberIdentity).where(
                MemberIdentity.team_id == team.id, MemberIdentity.account_id == team.account_id,
                MemberIdentity.email == normalized))).all())
            if len(related) > 1 or any(item.evidence_type == "email_conflict" for item in related):
                return "identity_pending"
        conditions = []
        if normalized:
            conditions.append(RedemptionRecord.email == normalized)
        if member_user_id:
            conditions.append(and_(
                RedemptionRecord.member_user_id == member_user_id,
                RedemptionRecord.identity_evidence_type == "official_email"))
        trusted_uid = False
        if conditions:
            rows = (await db_session.execute(select(RedemptionRecord, RedemptionCode)
                .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
                .where(RedemptionRecord.team_id == team.id,
                       RedemptionRecord.account_id == team.account_id, or_(*conditions))
                .execution_options(populate_existing=True))).all()
            for record, code in rows:
                established = record.member_user_id if record.identity_evidence_type == "official_email" else None
                if member_user_id and established == member_user_id:
                    trusted_uid = True
                if await self._authorization_record_is_current(db_session, record, code):
                    if member_user_id and established and established != member_user_id:
                        return "identity_pending"
                    return "authorized"
        if member_user_id:
            rows = (await db_session.execute(select(WarrantyBinding, RedemptionCode, RedemptionRecord)
                .join(RedemptionCode, RedemptionCode.id == WarrantyBinding.card_id)
                .outerjoin(RedemptionRecord, RedemptionRecord.id == WarrantyBinding.record_id)
                .where(WarrantyBinding.team_id == team.id, WarrantyBinding.account_id == team.account_id,
                       WarrantyBinding.member_user_id == member_user_id)
                .execution_options(populate_existing=True))).all()
            for binding, code, record in rows:
                if record is None or record.team_id != team.id or record.account_id != team.account_id:
                    continue
                trusted_uid = True
                if (binding.state in ("reserved", "invited", "joined", "releasing", "review")
                        and await self._authorization_record_is_current(db_session, record, code)):
                    return "authorized"
        if not normalized and member_user_id:
            return "anonymous_uid_without_authorization"
        return "unauthorized" if normalized or trusted_uid else "identity_pending"

    async def _current_authorized_binding_ids(self, db_session: AsyncSession) -> set:
        """Load ``(team_id, member_user_id)`` for currently valid bindings only."""
        stmt = (
            select(WarrantyBinding, RedemptionCode, RedemptionRecord)
            .join(RedemptionCode, RedemptionCode.id == WarrantyBinding.card_id)
            .outerjoin(RedemptionRecord, RedemptionRecord.id == WarrantyBinding.record_id)
            .join(Team, Team.id == WarrantyBinding.team_id)
            .where(
                WarrantyBinding.account_id == Team.account_id,
                RedemptionRecord.account_id == Team.account_id,
                RedemptionRecord.team_id == Team.id,
                WarrantyBinding.member_user_id.is_not(None),
                WarrantyBinding.state.in_(("reserved", "invited", "joined", "releasing", "review")),
            )
        )
        rows = (await db_session.execute(stmt)).all()
        authorized = set()
        for binding, code, record in rows:
            # A binding without its original active redemption record is not an
            # authorization; it is an orphan left by a failed/partial operation.
            if record is None or not await self._authorization_record_is_current(
                db_session, record, code
            ):
                continue
            if binding.team_id and binding.member_user_id:
                authorized.add((int(binding.team_id), str(binding.member_user_id)))
        return authorized

    async def kick_unauthorized_team_member(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: Optional[str],
        member_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """对单个非授权成员执行踢人。

        匿名成员使用官方 UID 直接清退，不创建持久化成员保护锁；只有
        明确匹配到该 UID 的失效卡密记录才会一并销毁，无法精确归属的卡密
        永远不会被猜测处理。
        """
        async with lock_code_lifecycle(f"{team_id}:{member_user_id or email}", namespace="member-cleanup"):
            await db_session.rollback()
            return await self._kick_unauthorized_team_member_locked(
                db_session, team_id, email, member_user_id)

    async def _kick_unauthorized_team_member_locked(self, db_session, team_id, email, member_user_id):
        try:
            normalized_email = self.team_service._normalize_member_email(email)
            member_user_id = str(member_user_id or "").strip() or None
            if not team_id or (not normalized_email and not member_user_id):
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": email,
                    "category": "skipped",
                    "skip_reason": "invalid_target",
                    "error": "team_id 或 email 不合法",
                }
            team = await db_session.get(Team, team_id, populate_existing=True)
            observed_identity = None
            if member_user_id and team:
                observed_identity = await db_session.scalar(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id, MemberIdentity.account_id == team.account_id,
                    MemberIdentity.user_id == member_user_id))
                if observed_identity and not normalized_email:
                    normalized_email = self.team_service._normalize_member_email(
                        observed_identity.email
                    )
            observed_anonymous = bool(
                observed_identity is not None
                and (
                    getattr(observed_identity, "provider_email_present", None) is False
                    or (
                        observed_identity.email is None
                        and observed_identity.evidence_type == "official_member_id"
                    )
                )
            )
            if observed_anonymous:
                from app.services.anonymous_cleanup import anonymous_member_cleanup
                await db_session.rollback()
                result = await anonymous_member_cleanup.clean_team(team_id, only_uid=member_user_id)
                item = next((row for row in result.get("results", [])
                             if row.get("uid") == member_user_id), {})
                return {
                    **item, "success": result["success"], "team_id": team_id,
                    "member_user_id": member_user_id, "email": None,
                    "category": "kicked" if result.get("kicked") else
                                "failed" if result.get("failed") else "skipped",
                    "error": result.get("error") or item.get("error"),
                }

            # 重读 mapping 防止并发情况下 admin 刚刚把它标成白名单。
            mapping = None
            if normalized_email:
                stmt = select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == team_id,
                    TeamEmailMapping.email == normalized_email,
                )
                mapping = (await db_session.execute(stmt)).scalar_one_or_none()
            # 有官方 member_user_id 时，即使本地邮箱映射已经被同步标为
            # removed，也仍要按 ID 向上游发起删除；否则“映射已移除、远端仍在”的
            # 幽灵成员会被错误地永久跳过。没有 ID 的旧邮箱目标才可以跳过。
            if mapping is not None and mapping.status not in ("invited", "joined") and not member_user_id:
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "no_active_mapping",
                    "error": None,
                }
            # owner 邮箱二次兜底
            team = await db_session.get(Team, team_id)
            if not team or team.pool_type != "normal":
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "retired_team_pool",
                    "error": None,
                }
            if team:
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and owner_email == normalized_email and not observed_anonymous:
                    return {
                        "success": True,
                        "team_id": team_id,
                        "email": normalized_email,
                        "category": "skipped",
                        "skip_reason": "team_owner",
                        "error": None,
                    }

            authorization = await self._member_authorization_state(
                db_session, team, normalized_email, member_user_id)
            if authorization not in ("unauthorized", "anonymous_uid_without_authorization"):
                return {
                    "success": True, "team_id": team_id, "email": normalized_email,
                    "category": "pending" if authorization == "identity_pending" else "skipped",
                    "skip_reason": authorization, "member_user_id": member_user_id, "error": None,
                }
            if member_user_id:
                identity = await db_session.scalar(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id, MemberIdentity.account_id == team.account_id,
                    MemberIdentity.user_id == member_user_id))
                if identity and identity.evidence_type == "removed_unauthorized" and (
                    identity.last_removed_at is not None and (
                    identity.verified_at <= identity.last_removed_at
                    or (get_now() - identity.last_removed_at).total_seconds() < MEMBER_REMOVAL_RETRY_SECONDS
                )):
                    return {"success": True, "team_id": team_id, "category": "skipped",
                            "skip_reason": "removal_observation_pending", "error": None}

            # 兑换记录二次兜底（避免与 redeem 流程并发）
            rec_count = 0
            if normalized_email:
                rec_stmt = (select(RedemptionRecord, RedemptionCode)
                    .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
                    .where(
                        RedemptionRecord.team_id == team_id,
                        RedemptionRecord.account_id == team.account_id,
                        RedemptionRecord.email == normalized_email,
                        RedemptionRecord.status == "active",
                    ))
                for record, code in (await db_session.execute(rec_stmt)).all():
                    if await self._authorization_record_is_current(db_session, record, code):
                        rec_count += 1
            if member_user_id:
                # Repeat the same validity check used by the scanner. A stale
                # binding row alone must never protect an unlicensed member.
                binding_stmt = (
                    select(WarrantyBinding, RedemptionCode, RedemptionRecord)
                    .join(RedemptionCode, RedemptionCode.id == WarrantyBinding.card_id)
                    .outerjoin(RedemptionRecord, RedemptionRecord.id == WarrantyBinding.record_id)
                    .where(
                        WarrantyBinding.team_id == team_id,
                        WarrantyBinding.account_id == team.account_id,
                        WarrantyBinding.member_user_id == member_user_id,
                        WarrantyBinding.state.in_(("reserved", "invited", "joined", "releasing", "review")),
                    )
                )
                for binding, code, record in (await db_session.execute(binding_stmt)).all():
                    if record is not None and await self._authorization_record_is_current(
                        db_session, record, code
                    ):
                        rec_count += 1
            if rec_count > 0:
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "has_redemption_record",
                    "error": None,
                }

            expected_account_id = team.account_id
            if member_user_id:
                remove_result = await self.team_service.delete_team_member(
                    team_id, member_user_id, db_session, email=normalized_email or None,
                    sync_redemption_records=False)
            else:
                remove_result = await self.team_service.remove_invite_or_member(
                    team_id, normalized_email, db_session)
            # The transport may roll back and expire every loaded ORM object.
            # Re-read explicitly before attributing its result to a workspace.
            team = await db_session.get(Team, team_id, populate_existing=True)
            if team is None or team.account_id != expected_account_id:
                return {
                    "success": False, "team_id": team_id, "email": normalized_email,
                    "member_user_id": member_user_id, "category": "pending",
                    "skip_reason": "workspace_identity_changed",
                    "remote_removed": bool(remove_result.get("success") or remove_result.get("remote_removed")),
                    "error": "工作区身份已变化，等待重新核验后处理",
                }
            if not remove_result.get("success"):
                # Retain failed attempts for automatic retry; no operator action is required.
                if member_user_id:
                    identity = await db_session.scalar(select(MemberIdentity).where(
                        MemberIdentity.team_id == team_id,
                        MemberIdentity.account_id == expected_account_id,
                        MemberIdentity.user_id == member_user_id).limit(1))
                    if identity and identity.evidence_type in ("official_email", "official_member_id"):
                        identity.evidence_type = "unauthorized_pending"
                        await db_session.commit()
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "failed",
                    "error": remove_result.get("error") or "踢出非授权成员失败",
                    "error_code": remove_result.get("error_code"),
                    "status_code": remove_result.get("status_code"),
                }

            if normalized_email:
                await self.team_service.mark_team_email_mapping_removed(
                    team_id=team_id, email=normalized_email, db_session=db_session,
                    source="auto_kick_unauthorized")
                # A member who arrived via a multi-account warranty card must have
                # that binding released too; otherwise the card keeps reporting the
                # email as bound after the member/invite is already gone remotely.
                try:
                    from app.services.multi_account_warranty import release_member_warranty_binding
                    await release_member_warranty_binding(
                        db_session, team_id, normalized_email, reason="kick_unauthorized")
                except Exception:
                    logger.exception("清退非授权成员后释放多账号质保绑定失败: team=%s email=%s",
                                     team_id, normalized_email)
            if member_user_id:
                identity = await db_session.scalar(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id,
                    MemberIdentity.account_id == expected_account_id,
                    MemberIdentity.user_id == member_user_id).limit(1))
                if identity:
                    identity.evidence_type = "removed_unauthorized"
                    identity.last_removed_at = get_now()
            card_cleanup = {
                "destroyed_codes": 0,
                "revoked_records": 0,
                "unresolved_codes": 0,
                "code_fingerprints": [],
            }
            await db_session.commit()

            return {
                "success": True,
                "team_id": team_id,
                "email": normalized_email,
                "member_user_id": member_user_id,
                "category": "kicked",
                "action": "kicked_unauthorized",
                "authorization_state": authorization,
                "anonymous_uid": False,
                "card_cleanup": card_cleanup,
                "message": remove_result.get("message") or "已清退非授权成员",
                "error": None,
            }
        except Exception as e:
            await db_session.rollback()
            logger.exception("清退非授权成员失败")
            return {
                "success": False,
                "team_id": team_id,
                "email": email,
                "category": "failed",
                "error": f"清退非授权成员失败: {str(e)}",
            }

    async def _destroy_anonymous_member_card_records(
        self,
        db_session: AsyncSession,
        *,
        team_id: int,
        account_id: str,
        member_user_id: str,
    ) -> Dict[str, Any]:
        """收敛匿名 UID 的精确卡密关联，不按邮箱或猜测批量销毁。

        只有 RedemptionRecord.member_user_id 与当前 Team/account/UID 全部
        精确匹配的记录才会进入这里。记录保留为历史，卡密进入 destroyed
        终态；若同一卡密还有其他活动记录，则只撤销当前 UID 的权益。
        """
        rows = list((await db_session.execute(
            select(RedemptionRecord, RedemptionCode, AgentCodeAllocation, AgentOrderItem)
            .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
            .outerjoin(
                AgentCodeAllocation,
                AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
            )
            .outerjoin(
                AgentOrderItem,
                AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            )
            .where(
                RedemptionRecord.team_id == team_id,
                RedemptionRecord.account_id == account_id,
                RedemptionRecord.member_user_id == str(member_user_id),
                RedemptionRecord.status == "active",
            )
            .order_by(RedemptionRecord.id.asc())
        )).all())
        now = get_now()
        destroyed_codes = 0
        revoked_records = 0
        unresolved_codes = 0
        code_fingerprints: List[str] = []
        cards = {row[1].id: row[1] for row in rows}
        for record, redemption_code, allocation, order_item in rows:
            record.status = "revoked"
            record.revoked_at = now
            record.revoke_reason = "anonymous_member_unauthorized"
            revoked_records += 1
            code_fp = fingerprint(redemption_code.code, purpose="redemption-code")
            if code_fp and code_fp not in code_fingerprints:
                code_fingerprints.append(code_fp)

        # Bindings without a record must also settle; match all three identity
        # fields and release once through the common lifecycle implementation.
        bindings = list((await db_session.scalars(select(WarrantyBinding).where(
            WarrantyBinding.team_id == team_id,
            WarrantyBinding.account_id == account_id,
            WarrantyBinding.member_user_id == str(member_user_id),
            WarrantyBinding.state != "removed",
        ))).all())
        from app.services.multi_account_warranty import multi_account_warranty_service
        for binding in bindings:
            await multi_account_warranty_service._release_binding(
                db_session, binding, "anonymous_member_unauthorized", remote_removed=True)
            binding.remove_phase, binding.next_check_at = "confirmed", None
            card = await db_session.get(RedemptionCode, binding.card_id)
            if card:
                cards[card.id] = card
        await db_session.flush()
        for redemption_code in cards.values():
            remaining_active = int(await db_session.scalar(
                select(func.count(RedemptionRecord.id)).where(
                    RedemptionRecord.code == redemption_code.code,
                    RedemptionRecord.status == "active",
                )
            ) or 0)
            remaining_bindings = await db_session.scalar(select(func.count(WarrantyBinding.id)).where(
                WarrantyBinding.card_id == redemption_code.id, WarrantyBinding.state != "removed"))
            if remaining_active or remaining_bindings or redemption_code.reserved_redemptions:
                unresolved_codes += 1
                continue
            redemption_code.status = "destroyed"
            if redemption_code.redemption_policy == "multi_account":
                redemption_code.warranty_state = "destroyed"
                redemption_code.warranty_closed_at = now
                redemption_code.warranty_close_reason = "anonymous_member_unauthorized"
                redemption_code.warranty_version += 1
            await seat_inventory_service.mark_redeemed_expired(
                db_session, redemption_code.code,
            )
            destroyed_codes += 1
            code_fp = fingerprint(redemption_code.code, purpose="redemption-code")
            audit_business_event(
                "code.destroyed.anonymous_member",
                "redemption",
                target_type="redemption_code",
                target_id=redemption_code.id,
                target_label=code_fp,
                message="匿名 UID 成员清退后，精确关联卡密已销毁",
                details={
                    "reason": "anonymous_member_unauthorized",
                    "team_id": team_id,
                    "account_id": account_id,
                    "member_user_id": member_user_id,
                    "code_fingerprint": code_fp,
                    "record_ids": [row[0].id for row in rows if row[1].id == redemption_code.id],
                    "created_by_agent_id": redemption_code.created_by_agent_id,
                },
            )

        return {
            "destroyed_codes": destroyed_codes,
            "revoked_records": revoked_records,
            "unresolved_codes": unresolved_codes,
            "code_fingerprints": code_fingerprints,
        }

    async def run_unauthorized_member_auto_kick(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描并清退所有 Team 的非授权成员（由总开关控制）。"""
        scan_result = await self.scan_unauthorized_team_members(db_session)
        if not scan_result.get("success"):
            return {
                "success": False,
                "enabled": scan_result.get("enabled"),
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": scan_result.get("error") or "扫描失败",
            }
        if not scan_result.get("enabled"):
            return {
                "success": True,
                "enabled": False,
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": None,
            }

        # 开关打开即执行全量清理。批次大小可由管理员通过设置
        # ``auto_kick_unauthorized_batch_size`` 调整（默认 100，范围 1~1000），
        # 避免极端数据量长时间占用调度器；剩余成员会在下一轮继续处理，失败项也会重试。
        raw_batch_size = await settings_service.get_setting(
            db_session, "auto_kick_unauthorized_batch_size", "100"
        )
        try:
            batch_size = max(1, min(int(raw_batch_size), 1000))
        except (TypeError, ValueError):
            batch_size = 100
        candidates = list(scan_result.get("candidates", []))[:batch_size]
        results: List[Dict[str, Any]] = []
        kicked = 0
        skipped = 0
        failed = 0
        identity_pending = scan_result.get("identity_pending", 0)

        for candidate in candidates:
            item_result = await self.kick_unauthorized_team_member(
                db_session,
                candidate.get("team_id"),
                candidate.get("email", ""),
                member_user_id=candidate.get("member_user_id"),
            )
            results.append(item_result)
            category = item_result.get("category")
            if category == "kicked":
                kicked += 1
            elif category == "skipped":
                skipped += 1
            elif category == "pending":
                identity_pending += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "enabled": True,
            "enabled_since": scan_result.get("enabled_since"),
            "scanned": len(candidates),
            "kicked": kicked,
            "skipped": skipped,
            "failed": failed,
            "identity_pending": identity_pending,
            "pending_members": scan_result.get("pending_members", []),
            "results": results,
            "error": None if failed == 0 else "部分非授权成员处理失败",
        }

    @staticmethod
    def _normalize_admin_invited_period_days(value: Any) -> int:
        """规范化后台邀请过期踢人的期限（天）。"""
        try:
            days = int(value)
        except (TypeError, ValueError):
            days = 30
        return max(1, min(days, 3650))

    async def scan_admin_invited_expired_members(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描所有 Team 中"后台邀请且已过期"的成员。

        定义为：仍处于 invited / joined 状态、``is_admin_invited`` 为 True 的
        TeamEmailMapping，且全部满足：
        - ``mapping.created_at >= auto_kick_admin_invited_enabled_since``：仅扫
          开关启用之后新发出的邀请，开关启用前已存在的成员永远豁免；
        - ``now >= mapping.created_at + auto_kick_admin_invited_period_days``。
        """
        try:
            enabled = await settings_service.get_setting(
                db_session, "auto_kick_admin_invited_enabled", "false"
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": False,
                    "enabled_since": None,
                    "period_days": None,
                    "error": None,
                }

            since_raw = await settings_service.get_setting(
                db_session, "auto_kick_admin_invited_enabled_since", ""
            )
            enabled_since: Optional[datetime] = None
            if since_raw:
                try:
                    enabled_since = datetime.fromisoformat(str(since_raw).strip())
                except ValueError:
                    enabled_since = None
            if not enabled_since:
                # 没有有效的启用时间戳时不做任何动作，避免误判存量成员。
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": None,
                    "period_days": None,
                    "error": None,
                }

            period_raw = await settings_service.get_setting(
                db_session, "auto_kick_admin_invited_period_days", "30"
            )
            period_days = self._normalize_admin_invited_period_days(period_raw)
            now = get_now()
            cutoff = now - timedelta(days=period_days)

            # 1. 拿出所有"开启之后创建"且仍在活跃状态、且 is_admin_invited 的映射；
            #    只取 created_at <= cutoff（已经过期）的，不过期的不参与扫描。
            stmt = (
                select(TeamEmailMapping, Team)
                .join(Team, Team.id == TeamEmailMapping.team_id)
                .where(
                    Team.pool_type == "normal",
                    TeamEmailMapping.status.in_(("invited", "joined")),
                    TeamEmailMapping.is_admin_invited.is_(True),
                    TeamEmailMapping.created_at.is_not(None),
                    TeamEmailMapping.created_at >= enabled_since,
                    TeamEmailMapping.created_at <= cutoff,
                    ~select(RedemptionRecord.id).where(
                        RedemptionRecord.team_id == TeamEmailMapping.team_id,
                        func.lower(func.trim(RedemptionRecord.email))
                        == func.lower(func.trim(TeamEmailMapping.email)),
                        RedemptionRecord.status == "active",
                    ).correlate(TeamEmailMapping).exists(),
                )
                .order_by(TeamEmailMapping.team_id.asc(), TeamEmailMapping.id.asc())
            )
            result = await db_session.execute(stmt)
            rows = result.all()

            if not rows:
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": enabled_since.isoformat(),
                    "period_days": period_days,
                    "error": None,
                }

            candidates: List[Dict[str, Any]] = []
            for mapping, team in rows:
                normalized = self.team_service._normalize_member_email(mapping.email)
                if not normalized:
                    continue
                # owner 邮箱兜底：理论上不会被打 admin_invited，但防御性跳过。
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and normalized == owner_email:
                    continue
                expiry_at = mapping.created_at + timedelta(days=period_days)
                candidates.append({
                    "mapping_id": mapping.id,
                    "team_id": mapping.team_id,
                    "email": normalized,
                    "status": mapping.status,
                    "source": mapping.source,
                    "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
                    "expiry_at": expiry_at.isoformat(),
                })

            return {
                "success": True,
                "candidates": candidates,
                "total": len(candidates),
                "enabled": True,
                "enabled_since": enabled_since.isoformat(),
                "period_days": period_days,
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描后台邀请过期成员失败")
            return {
                "success": False,
                "candidates": [],
                "total": 0,
                "enabled": None,
                "enabled_since": None,
                "period_days": None,
                "error": f"扫描失败: {str(e)}",
            }

    async def kick_admin_invited_expired_member(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
    ) -> Dict[str, Any]:
        """对单个后台邀请过期成员执行踢人。

        仅清理 Team 端成员关系并把 TeamEmailMapping 标记为 removed
        (source="auto_kick_admin_invited")。`is_admin_invited` 标记保留，
        方便后续审计 / 重新邀请时识别为同一人。
        """
        try:
            normalized_email = self.team_service._normalize_member_email(email)
            if not team_id or not normalized_email:
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": email,
                    "category": "skipped",
                    "skip_reason": "invalid_target",
                    "error": "team_id 或 email 不合法",
                }

            # 重读 mapping 防止并发：admin 可能刚刚删除 / 重新邀请。
            stmt = select(TeamEmailMapping).where(
                TeamEmailMapping.team_id == team_id,
                TeamEmailMapping.email == normalized_email,
            )
            result = await db_session.execute(stmt)
            mapping = result.scalar_one_or_none()
            if not mapping or mapping.status not in ("invited", "joined"):
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "no_active_mapping",
                    "error": None,
                }
            if not mapping.is_admin_invited:
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "not_admin_invited",
                    "error": None,
                }

            # Scan and removal are separate operations. Re-read every policy
            # input so an older candidate cannot overtake a new card binding,
            # duration edit, or settings change.
            enabled = await settings_service.get_setting(
                db_session, "auto_kick_admin_invited_enabled", "false"
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "auto_kick_disabled",
                    "error": None,
                }
            since_raw = await settings_service.get_setting(
                db_session, "auto_kick_admin_invited_enabled_since", ""
            )
            try:
                enabled_since = datetime.fromisoformat(str(since_raw).strip())
            except (TypeError, ValueError):
                enabled_since = None
            period_days = self._normalize_admin_invited_period_days(
                await settings_service.get_setting(
                    db_session, "auto_kick_admin_invited_period_days", "30"
                )
            )
            if (
                enabled_since is None
                or mapping.created_at is None
                or mapping.created_at < enabled_since
                or mapping.created_at + timedelta(days=period_days) > get_now()
            ):
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "not_expired_or_grandfathered",
                    "error": None,
                }

            active_codes = list((await db_session.execute(
                select(RedemptionRecord.code).where(
                    RedemptionRecord.team_id == int(team_id),
                    func.lower(func.trim(RedemptionRecord.email)) == normalized_email,
                    RedemptionRecord.status == "active",
                )
            )).scalars().all())
            if active_codes:
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "managed_by_active_redemption",
                    "codes": sorted(set(active_codes)),
                    "error": None,
                }

            # owner 邮箱二次兜底
            team = await db_session.get(Team, team_id)
            if not team or team.pool_type != "normal":
                return {
                    "success": True,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "skipped",
                    "skip_reason": "retired_team_pool",
                    "error": None,
                }
            if team:
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and owner_email == normalized_email:
                    return {
                        "success": True,
                        "team_id": team_id,
                        "email": normalized_email,
                        "category": "skipped",
                        "skip_reason": "team_owner",
                        "error": None,
                    }

            remove_result = await self.team_service.remove_invite_or_member(
                team_id, normalized_email, db_session
            )
            if not remove_result.get("success"):
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "failed",
                    "error": remove_result.get("error") or "踢出后台邀请过期成员失败",
                }

            await self.team_service.mark_team_email_mapping_removed(
                team_id=team_id,
                email=normalized_email,
                db_session=db_session,
                source="auto_kick_admin_invited",
            )
            await db_session.commit()

            return {
                "success": True,
                "team_id": team_id,
                "email": normalized_email,
                "category": "kicked",
                "action": "kicked_admin_invited",
                "message": remove_result.get("message") or "已踢出后台邀请过期成员",
                "error": None,
            }
        except Exception as e:
            logger.exception("踢出后台邀请过期成员失败")
            return {
                "success": False,
                "team_id": team_id,
                "email": email,
                "category": "failed",
                "error": f"踢出后台邀请过期成员失败: {str(e)}",
            }

    async def run_admin_invited_member_auto_kick(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描并踢出所有 Team 的后台邀请过期成员（由总开关控制）。"""
        scan_result = await self.scan_admin_invited_expired_members(db_session)
        if not scan_result.get("success"):
            return {
                "success": False,
                "enabled": scan_result.get("enabled"),
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": scan_result.get("error") or "扫描失败",
            }
        if not scan_result.get("enabled"):
            return {
                "success": True,
                "enabled": False,
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": None,
            }

        candidates = scan_result.get("candidates", [])
        results: List[Dict[str, Any]] = []
        kicked = 0
        skipped = 0
        failed = 0

        for candidate in candidates:
            # Do not let the scan's read snapshot hide a new card binding or a
            # policy change before the remote removal is executed.
            await db_session.rollback()
            item_result = await self.kick_admin_invited_expired_member(
                db_session,
                candidate.get("team_id"),
                candidate.get("email", ""),
            )
            results.append(item_result)
            category = item_result.get("category")
            if category == "kicked":
                kicked += 1
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "enabled": True,
            "enabled_since": scan_result.get("enabled_since"),
            "period_days": scan_result.get("period_days"),
            "scanned": len(candidates),
            "kicked": kicked,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "error": None if failed == 0 else "部分后台邀请过期成员处理失败",
        }

    async def validate_warranty_reuse(
        self,
        db_session: AsyncSession,
        code: str,
        email: str
    ) -> Dict[str, Any]:
        """
        验证质保码是否可重复使用

        Args:
            db_session: 数据库会话
            code: 兑换码
            email: 用户邮箱

        Returns:
            结果字典,包含 success, can_reuse, reason, error
        """
        try:
            # 入口处归一化邮箱，与 redeem_and_join_team / TeamEmailMapping
            # 的存储语义保持一致；同时所有针对 record.email 的对比都按 .lower()
            # 容忍历史数据里残留的大小写/空白差异。
            normalized_email = self.team_service._normalize_member_email(email)
            if not normalized_email:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "邮箱不能为空",
                    "error": None
                }
            email = normalized_email

            # 1. 查询兑换码
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            if not redemption_code:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "兑换码不存在",
                    "error": None
                }
            if redemption_code.pool_type == "welfare":
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "福利兑换功能已退役，该兑换码永久无效",
                    "error": None,
                }

            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": True, "can_reuse": False, "reason": "请使用多账号质保专用确认入口", "error": None}

            # 2. 检查是否为质保码
            if not redemption_code.has_warranty:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "该兑换码不是质保兑换码",
                    "error": None
                }

            # 3. 检查质保期是否有效
            expiry_date = await self._resolve_warranty_expiry_date(db_session, redemption_code)
            if expiry_date and expiry_date < get_now():
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "质保已过期",
                    "error": None
                }

            def _record_email_matches(record: RedemptionRecord) -> bool:
                return self.team_service._normalize_member_email(record.email) == email

            # 4. 检查该兑换码当前是否已有正在使用的活跃 Team (全局检查，不限邮箱)
            # 逻辑：如果该码名下有任何一个 Team 还是 active/full 状态且未过期，则不允许新的激活
            history_stmt = select(RedemptionRecord).where(RedemptionRecord.code == code)
            history_result = await db_session.execute(history_stmt)
            all_history_for_code = history_result.scalars().all()
            had_matching_history = any(_record_email_matches(r) for r in all_history_for_code)
            for record in all_history_for_code:
                if _record_email_matches(record) and _upstream_unavailable(await db_session.get(Team, record.team_id)):
                    return {"success": True, "can_reuse": False, "manual_review_required": True,
                            "reason": UPSTREAM_MANUAL_REASON, "error": None}
            all_records_for_code = [
                record for record in all_history_for_code
                if (record.status or "active") == "active"
            ]
            cleaned_orphan_for_email = False

            for record in all_records_for_code:
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                
                if team:
                    is_expired = team.expires_at and team.expires_at < get_now()
                    if team.status in ["active", "full"] and not is_expired:
                        # --- 自愈逻辑：验证是否真的在 Team 中 ---
                        # 针对“虚假成功”导致的拉人记录残留进行清理
                        logger.info(f"验证质保重复使用: 发现活跃 record，正在同步 Team {team.id} 以校验成员是否存在")
                        sync_res = await self.team_service.sync_team_info(team.id, db_session)
                        if sync_res.get("success") is not True or _upstream_unavailable(team):
                            return {"success": True, "can_reuse": False, "manual_review_required": True,
                                    "reason": "工作区同步未确认成功，未修改原兑换记录；请联系管理员核查。", "error": None}
                        member_emails = [m.lower() for m in sync_res.get("member_emails", [])]
                        
                        if record.email.lower() not in member_emails:
                            logger.warning(f"自愈逻辑: 发现孤儿记录 (Email: {record.email}, Team: {team.id}), 但同步结果中不包含该成员。正在关闭活跃记录并保留历史。")
                            if _record_email_matches(record):
                                cleaned_orphan_for_email = True
                            record.status = "revoked"
                            record.revoked_at = get_now()
                            record.revoke_reason = "orphan_sync_mismatch"
                            if not db_session.in_transaction():
                                await db_session.commit()
                            else:
                                await db_session.flush()
                            continue # 继续检查下一个记录或结束循环

                        # 如果是同一个邮箱且确实在 Team 中，提示已在有效 Team 中
                        if _record_email_matches(record):
                            return {
                                "success": True,
                                "can_reuse": False,
                                "reason": f"您已在有效 Team 中 ({team.team_name or team.id})，不可重复兑换",
                                "error": None
                            }
                        else:
                            # 如果是不同邮箱，提示已被占用
                            return {
                                "success": True,
                                "can_reuse": False,
                                "reason": "该兑换码当前已被其他账号绑定且正在使用中。如需更换，请确保原账号已下车或原 Team 已失效。",
                                "error": None
                            }

            # 5. 刷新 active 记录列表，避免继续使用刚关闭的孤儿记录快照。
            stmt = select(RedemptionRecord).where(
                RedemptionRecord.code == code,
                RedemptionRecord.status == "active",
            )
            result = await db_session.execute(stmt)
            all_records_for_code = result.scalars().all()

            # 6. 查找当前用户仍在使用该兑换码的记录 (用于后续逻辑判断)
            records = [r for r in all_records_for_code if _record_email_matches(r)]
            
            if not records:
                if cleaned_orphan_for_email or had_matching_history:
                    return {
                        "success": True,
                        "can_reuse": True,
                        "reason": "检测到历史记录同步异常，已自动修复，可重新兑换",
                        "error": None
                    }
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "质保兑换码仅限原使用邮箱申请售后，不支持更名接手",
                    "error": None
                }

            # 7. 检查用户当前是否已在有效的 Team 中
            # 逻辑：如果最近一次加入的 Team 仍然有效（active/full 且未过期），则不允许重复使用
            for record in records:
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                
                if team:
                    # 如果有任何一个关联 Team 还是 active/full 状态，且未过期
                    is_expired = team.expires_at and team.expires_at < get_now()
                    if team.status in ["active", "full"] and not is_expired:
                        return {
                            "success": True,
                            "can_reuse": False,
                            "reason": f"您已在有效 Team 中 ({team.team_name or team.id})，不可重复兑换",
                            "error": None
                        }

            # 8. 检查是否有过被封的记录
            has_banned_team = False
            for record in records:
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                if team and team.status == "banned":
                    has_banned_team = True
                    break
            if has_banned_team:
                return {
                    "success": True,
                    "can_reuse": False,
                    "manual_review_required": True,
                    "reason": UPSTREAM_MANUAL_REASON,
                    "error": None
                }
            else:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "未找到被封号记录，且质保不支持正常过期或异常提示的重复兑换",
                    "error": None
                }

        except Exception as e:
            logger.error(f"验证质保码重复使用失败: {e}")
            return {
                "success": False,
                "can_reuse": False,
                "reason": None,
                "error": f"验证失败: {str(e)}"
            }


    async def reconcile_standard_seat_invites(self, db_session: AsyncSession, limit: int = 20) -> Dict[str, Any]:
        """Retry automatic UID verification fairly; only proven absence permits reinvites."""
        async with lock_code_lifecycle("standard-seat-reconcile", namespace="task"):
            await db_session.rollback()
            return await self._reconcile_standard_seat_invites_locked(db_session, limit)

    async def _reconcile_standard_seat_invites_locked(self, db_session, limit):
        now = get_now()
        grace_before = now - timedelta(minutes=STANDARD_SEAT_RECONCILE_GRACE_MINUTES)
        rows = list((await db_session.execute(
            select(RedemptionRecord.id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
            .outerjoin(StandardSeatReinvite, StandardSeatReinvite.record_id == RedemptionRecord.id)
            .where(
                RedemptionRecord.status == "active",
                RedemptionRecord.is_warranty_redemption.is_(False),
                RedemptionCode.redemption_policy == "standard",
                RedemptionCode.seat_type == "standard",
                RedemptionRecord.redeemed_at.is_not(None),
                RedemptionRecord.redeemed_at <= grace_before,
            )
            .order_by(StandardSeatReinvite.last_checked_at.asc().nulls_first(), RedemptionRecord.id.asc())
            .limit(limit)
        )).all())
        stats = {"scanned": len(rows), "checked": 0, "present": 0, "reinvited": 0,
                 "throttled": 0, "exhausted": 0, "skipped": 0, "failed": 0, "identity_pending": 0}
        await db_session.rollback()
        for record_id, code_value in rows:
            async with lock_code_lifecycle(code_value):
                try:
                    outcome = await self._reconcile_standard_seat_record(db_session, record_id, code_value)
                    stats[outcome] += 1
                    if outcome not in ("skipped", "failed"):
                        stats["checked"] += 1
                except Exception:
                    await db_session.rollback()
                    logger.exception("标准席位自动核验失败: record=%s", record_id)
                    tracker = await db_session.get(StandardSeatReinvite, record_id)
                    if tracker:
                        tracker.verification_state = "unavailable"
                        await db_session.commit()
                    stats["failed"] += 1
        return {"success": True, **stats}

    async def _reconcile_standard_seat_record(self, db_session, record_id, code_value):
        from app.services.member_identity import member_identity_service

        record = await db_session.get(RedemptionRecord, record_id, populate_existing=True)
        code = await db_session.scalar(select(RedemptionCode).where(
            RedemptionCode.code == code_value).execution_options(populate_existing=True))
        if not record or not code:
            return "skipped"
        tracker = await db_session.get(StandardSeatReinvite, record_id, populate_existing=True)
        if tracker is None:
            tracker = StandardSeatReinvite(record_id=record_id, attempts=0, verification_state="pending")
            db_session.add(tracker)
        previous_state = tracker.verification_state
        tracker.last_checked_at = get_now()
        tracker.verification_state = "checking"
        team = await db_session.get(Team, record.team_id, populate_existing=True)
        if (not await self._authorization_record_is_current(db_session, record, code)
                or _upstream_unavailable(team) or record.account_id != team.account_id):
            tracker.verification_state = "skipped"
            await db_session.commit()
            return "skipped"
        expected = (record.team_id, record.account_id, record.email)
        await db_session.commit()
        observed = await member_identity_service.inspect(expected[0], expected[2])
        await db_session.refresh(record)
        await db_session.refresh(code)
        await db_session.refresh(team)
        if ((record.team_id, record.account_id, record.email) != expected
                or team.account_id != expected[1] or _upstream_unavailable(team)
                or not await self._authorization_record_is_current(db_session, record, code)):
            tracker.verification_state = "skipped"
            await db_session.commit()
            return "skipped"
        if (not observed.get("success") or observed.get("complete") is not True
                or observed.get("account_id") != expected[1]):
            tracker.verification_state = "unavailable"
            await db_session.commit()
            return "failed"
        if observed.get("present"):
            matches_grant = observed.get("seat_type") == record.seat_type and (
                observed.get("status") == "invited"
                or observed.get("member_role") in ("standard-user", "member"))
            outcome = "present" if matches_grant else "identity_pending"
        elif observed.get("absence_verified") is not True:
            outcome = "identity_pending"
        elif tracker.attempts >= STANDARD_SEAT_REINVITE_MAX_ATTEMPTS:
            outcome = "exhausted"
        elif (tracker.last_attempt_at is not None and
              (get_now() - tracker.last_attempt_at).total_seconds() < STANDARD_SEAT_REINVITE_THROTTLE_SECONDS):
            outcome = "throttled"
        else:
            outcome = "reinvited"
        tracker.verification_state = outcome
        if outcome == "identity_pending" and previous_state != outcome:
            audit_business_event(
                "system.member.identity_verification_pending", "member",
                target_type="team_member", target_id=record.team_id, target_label=record.email,
                result="warning", message="成员 UID 与兑换授权尚未可靠关联，系统将继续自动核验，未清退或补邀",
                details={"record_id": record.id, "team_id": record.team_id})
        if outcome == "exhausted" and not tracker.exhausted_notified:
            tracker.exhausted_notified = True
            audit_business_event(
                STANDARD_SEAT_REINVITE_EXHAUSTED_ACTION, "member",
                target_type="team_member", target_id=record.team_id, target_label=record.email,
                result="warning", message="补邀次数已达上限，继续自动核验，不再重复发送邀请",
                details={"record_id": record.id, "team_id": record.team_id, "attempts": tracker.attempts})
        await db_session.commit()
        if outcome != "reinvited":
            return outcome
        count = observed.get("standard_count", 0) + observed.get("premium_count", 0)
        if count >= team.max_members:
            tracker.verification_state = "capacity_wait"
            await db_session.commit()
            return "throttled"
        access_token = await self.team_service.ensure_access_token(team, db_session)
        await db_session.refresh(team)
        await db_session.refresh(record)
        await db_session.refresh(code)
        if (not access_token or team.account_id != expected[1]
                or _upstream_unavailable(team)
                or (record.team_id, record.account_id, record.email) != expected
                or not await self._authorization_record_is_current(db_session, record, code)):
            tracker.verification_state = "unavailable"
            await db_session.commit()
            return "failed"
        # Reserve the attempt before transport so a lost response cannot cause an unlimited resend loop.
        tracker.attempts += 1
        tracker.last_attempt_at = get_now()
        await db_session.commit()
        invite_res = await self.team_service.chatgpt_service.send_invite(
            access_token, team.account_id, record.email, db_session,
            identifier=team.email, seat_type="default")
        outcome = "reinvited" if invite_res.get("success") else "failed"
        tracker.verification_state = outcome
        await db_session.commit()
        audit_business_event(
            STANDARD_SEAT_REINVITE_ACTION, "member",
            target_type="team_member", target_id=record.team_id, target_label=record.email,
            result="success" if invite_res.get("success") else "failure",
            message="已确认成员及邀请缺席官方名单，补发一次邀请",
            details={"record_id": record.id, "team_id": record.team_id, "email": record.email,
                     "attempt": tracker.attempts, "max_attempts": STANDARD_SEAT_REINVITE_MAX_ATTEMPTS,
                     "invite_success": bool(invite_res.get("success"))})
        return outcome


# 创建全局质保服务实例
warranty_service = WarrantyService()
