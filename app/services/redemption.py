"""
兑换码管理服务
用于管理兑换码的生成、验证、使用和查询
"""
import json
import logging
import secrets
import string
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
from fastapi import HTTPException
from sqlalchemy import select, delete, and_, or_, func, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Account, AgentCodeAllocation, AgentOrderItem, CardProduct, CredentialAsset, CredentialDeliveryRecord, OperationLog, RedemptionCode, RedemptionRecord, SeatReservation, Team, TeamEmailMapping
from app.services.audit import audit_business_event
from app.services.lifecycle_lock import lock_code_lifecycle, lock_code_lifecycles
from app.services.json_delivery import json_delivery_service
from app.services.product_inventory import allowed_team_ids, workspace_policy_from_code
from app.services.settings import (
    settings_service,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
)
from app.utils.time_utils import get_now, to_app_timezone_iso
from app.utils.list_query import date_filters, ordered
from app.utils.warranty_duration import (
    compatible_warranty_days,
    normalize_warranty_days,
    normalize_warranty_hours,
    total_warranty_hours,
    warranty_duration_view,
)

logger = logging.getLogger(__name__)

# 时效卡密：兑换后有效时长(小时)的合法区间。
MIN_VALID_HOURS_AFTER_REDEEM = 1
MAX_VALID_HOURS_AFTER_REDEEM = 8760
VALIDITY_START_REDEEM = "redeem"
VALIDITY_START_GENERATION = "generation"
MAX_TIMING_BUFFER_MINUTES = 10080


class RedemptionService:
    """兑换码管理服务类"""

    def __init__(self):
        """初始化兑换码管理服务"""
        pass

    @staticmethod
    def _usage_record_count_expression():
        """Count the existing usage fact for this card's delivery mode.

        JSON delivery has its own durable record; it never creates an invitation
        RedemptionRecord. Revoked/replaced deliveries and expired assets remain
        historical evidence, provided the delivery still links to its asset.
        """
        invite_count = (
            select(func.count(RedemptionRecord.id))
            .where(RedemptionRecord.code == RedemptionCode.code)
            .correlate(RedemptionCode).scalar_subquery()
        )
        json_count = (
            select(func.count(CredentialDeliveryRecord.id))
            .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
            .where(CredentialDeliveryRecord.redemption_code_id == RedemptionCode.id)
            .correlate(RedemptionCode).scalar_subquery()
        )
        return case((RedemptionCode.delivery_mode_snapshot == "json", json_count), else_=invite_count)

    @classmethod
    def _display_status_expression(cls):
        # Match the lifecycle projection below; this expression only queries
        # existing facts and never changes reservation or membership rules.
        reservation = select(SeatReservation.status).where(
            SeatReservation.redemption_code_id == RedemptionCode.id
        ).order_by(SeatReservation.id.desc()).limit(1).correlate(RedemptionCode).scalar_subquery()
        allocation = select(AgentCodeAllocation.status).where(
            AgentCodeAllocation.redemption_code_id == RedemptionCode.id
        ).order_by(AgentCodeAllocation.id.desc()).limit(1).correlate(RedemptionCode).scalar_subquery()
        return case(
            (cls._refunded_expression(), "refunded"),
            (RedemptionCode.redemption_policy == "multi_account", RedemptionCode.warranty_state),
            (reservation == "reserved", "reserved"),
            (and_(allocation == "allocated", RedemptionCode.used_at.is_(None)), "unused"),
            (and_(RedemptionCode.used_at.is_not(None), cls._usage_record_count_expression() == 0), "usage_missing"),
            else_=cls._effective_status_expression(),
        )

    @staticmethod
    def _refunded_expression():
        from app.utils.refund_status import refunded_allocations_query
        return RedemptionCode.id.in_(refunded_allocations_query().with_only_columns(
            AgentCodeAllocation.redemption_code_id))

    @staticmethod
    def _effective_status_expression():
        from app.services.card_listing import effective_status
        return effective_status()

    @staticmethod
    def _to_timezone_iso(value: Optional[datetime]) -> Optional[str]:
        """兼容旧调用，委托统一应用时区序列化。"""
        return to_app_timezone_iso(value)

    @staticmethod
    def _normalize_valid_hours_after_redeem(value: Any) -> Optional[int]:
        """规范化"兑换后有效时长(小时)"。

        Returns:
            - None: 未提供 (不修改/不启用)
            - 0: 显式清空时效限制
            - 1~8760: 合法小时数
        Raises:
            ValueError: 提供了但超出合法范围。
        """
        if value is None:
            return None
        try:
            hours = int(value)
        except (TypeError, ValueError):
            raise ValueError("兑换后有效时长必须是整数小时")
        if hours == 0:
            return 0
        if hours < MIN_VALID_HOURS_AFTER_REDEEM or hours > MAX_VALID_HOURS_AFTER_REDEEM:
            raise ValueError(
                f"兑换后有效时长必须在 {MIN_VALID_HOURS_AFTER_REDEEM}-{MAX_VALID_HOURS_AFTER_REDEEM} 小时之间"
            )
        return hours

    @staticmethod
    def _get_valid_hours(redemption_code: RedemptionCode) -> Optional[int]:
        """读取兑换码上的时效小时数；非法值按未启用处理。"""
        raw = getattr(redemption_code, "valid_hours_after_redeem", None)
        if raw is None:
            return None
        try:
            hours = int(raw)
        except (TypeError, ValueError):
            return None
        if hours <= 0:
            return None
        return hours

    @staticmethod
    def _normalize_validity_start_mode(value: Any) -> str:
        mode = str(value or VALIDITY_START_REDEEM).strip().lower()
        if mode not in {VALIDITY_START_REDEEM, VALIDITY_START_GENERATION}:
            raise ValueError("计时方式只能选择创建后计时或首次兑换后计时")
        return mode

    @staticmethod
    def _normalize_timing_buffer_minutes(value: Any) -> int:
        if value in (None, ""):
            return 0
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            raise ValueError("计时缓冲必须是整数分钟")
        if minutes < 0 or minutes > MAX_TIMING_BUFFER_MINUTES:
            raise ValueError(f"计时缓冲必须在 0-{MAX_TIMING_BUFFER_MINUTES} 分钟之间")
        return minutes

    @staticmethod
    def _timing_buffer_minutes(redemption_code: RedemptionCode) -> int:
        if not redemption_code.available_at or not redemption_code.created_at:
            return 0
        seconds = (redemption_code.available_at - redemption_code.created_at).total_seconds()
        return max(0, int(round(seconds / 60)))

    def _generate_random_code(self, length: int = 16) -> str:
        """
        生成随机兑换码

        Args:
            length: 兑换码长度

        Returns:
            随机兑换码字符串
        """
        # 使用大写字母和数字,排除容易混淆的字符 (0, O, I, 1)
        alphabet = string.ascii_uppercase + string.digits
        alphabet = alphabet.replace('0', '').replace('O', '').replace('I', '').replace('1', '')

        # 生成随机码
        code = ''.join(secrets.choice(alphabet) for _ in range(length))

        # 格式化为 XXXX-XXXX-XXXX-XXXX
        if length == 16:
            code = f"{code[0:4]}-{code[4:8]}-{code[8:12]}-{code[12:16]}"

        return code

    @staticmethod
    def _record_sort_key(record: RedemptionRecord) -> tuple[datetime, int]:
        """按兑换时间和记录 ID 排序，确保重建状态时顺序稳定。"""
        return (record.redeemed_at or datetime.min, record.id or 0)

    @staticmethod
    def _clear_code_usage_state(redemption_code: RedemptionCode) -> None:
        """清空普通兑换码的使用态字段；遗留福利码保持永久过期。

        注意：admin 之前给某个具体用户的人工延长（extension_days）属于该次使用的特例补偿，
        若所有兑换记录都被撤回 / 销毁回到 unused 态，剩下的 extension_days 不应再被
        下一个兑换它的用户继承，必须一并清零。
        """
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            return
        if redemption_code.pool_type == "welfare":
            redemption_code.status = "expired"
            now = get_now()
            if not redemption_code.expires_at or redemption_code.expires_at >= now:
                redemption_code.expires_at = now - timedelta(seconds=1)
        else:
            redemption_code.status = "unused"
        redemption_code.used_by_email = None
        redemption_code.used_team_id = None
        redemption_code.used_at = None
        redemption_code.warranty_expires_at = None
        redemption_code.extension_days = 0
        # 生成后立即计时的卡密拥有固定到期点，撤回使用记录不能重置计时。
        redemption_code.valid_until_at = redemption_code.absolute_expires_at
        if (
            redemption_code.status == "unused"
            and redemption_code.absolute_expires_at
            and redemption_code.absolute_expires_at <= get_now()
        ):
            redemption_code.status = "expired"

    @staticmethod
    def _effective_warranty_hours(redemption_code: RedemptionCode) -> int:
        """获取兑换码当前总质保小时数（兼容旧天数与人工延长天数）。"""
        return total_warranty_hours(redemption_code)

    @staticmethod
    def _sync_code_status_fields(redemption_code: RedemptionCode) -> bool:
        """按当前时间同步兑换码状态；明确标记为福利的遗留码永不复活。"""
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            return False
        now = get_now()
        original_status = redemption_code.status
        original_expires_at = redemption_code.expires_at

        if redemption_code.status == "destroyed":
            return False

        if redemption_code.pool_type == "welfare":
            redemption_code.status = "expired"
            if not redemption_code.expires_at or redemption_code.expires_at >= now:
                redemption_code.expires_at = now - timedelta(seconds=1)
            return (
                redemption_code.status != original_status
                or redemption_code.expires_at != original_expires_at
            )

        if redemption_code.used_at:
            dirty = False
            valid_hours = RedemptionService._get_valid_hours(redemption_code)
            if valid_hours is None and not redemption_code.absolute_expires_at:
                # 时效被取消后残留的绝对到期时间会让 UI 仍显示倒计时，要清掉。
                if getattr(redemption_code, "valid_until_at", None) is not None:
                    redemption_code.valid_until_at = None
                    dirty = True
            else:
                # 时效卡密：使用后 N 小时绝对到期，独立于质保字段判定；
                # 不修改首次兑换截止时间 expires_at。
                absolute_expiry = (
                    getattr(redemption_code, "absolute_expires_at", None)
                    or redemption_code.used_at + timedelta(hours=valid_hours)
                )
                if redemption_code.valid_until_at != absolute_expiry:
                    redemption_code.valid_until_at = absolute_expiry
                    dirty = True
                if now >= absolute_expiry:
                    redemption_code.status = "expired"
                else:
                    redemption_code.status = "used"
                # 卡密有效时长是实际使用期限；配置后不再让更早的质保截止时间
                # 抢先把状态标成已过期，避免后台显示与自动清退采用不同时间。
                return dirty or redemption_code.status != original_status

            if (
                redemption_code.has_warranty
                and redemption_code.warranty_expires_at
                and redemption_code.warranty_expires_at < now
            ):
                redemption_code.status = "expired"
            else:
                redemption_code.status = "used"
            return dirty or redemption_code.status != original_status

        first_use_candidates = [
            value
            for value in (
                getattr(redemption_code, "absolute_expires_at", None),
                redemption_code.expires_at,
            )
            if value is not None
        ]
        first_use_expiry = min(first_use_candidates) if first_use_candidates else None
        if first_use_expiry:
            redemption_code.status = "expired" if first_use_expiry <= now else "unused"
        elif redemption_code.status not in {"unused", "used"}:
            redemption_code.status = "unused"

        return redemption_code.status != original_status

    @staticmethod
    def _expired_code_reason(redemption_code: RedemptionCode) -> str:
        """Return a user-facing expiry reason without conflating two timers."""
        if redemption_code.fixed_expires_at:
            return "卡密已到统一到期时间"
        if redemption_code.used_at:
            return "兑换码已过期"
        if (
            redemption_code.absolute_expires_at
            and redemption_code.absolute_expires_at <= get_now()
            and not redemption_code.product_id
            and not redemption_code.created_by_agent_id
        ):
            return "兑换码已过期（生成后有效期已结束）"
        return "兑换码已过期（超过首次兑换截止时间）"

    async def _sync_pool_code_statuses(
        self,
        db_session: AsyncSession,
        pool_type: Optional[str] = None
    ) -> bool:
        """批量同步指定兑换池中的兑换码状态。"""
        stmt = select(RedemptionCode)
        if pool_type:
            stmt = stmt.where(RedemptionCode.pool_type == pool_type)

        result = await db_session.execute(stmt)
        all_codes = result.scalars().all()

        status_changed = False
        for code in all_codes:
            status_changed = self._sync_code_status_fields(code) or status_changed

        if status_changed:
            await db_session.commit()

        return status_changed

    async def _can_cleanup_expired_code_records(
        self,
        redemption_code: RedemptionCode,
        db_session: AsyncSession
    ) -> bool:
        """判断是否允许清理失效兑换码的历史记录并彻底删除。"""
        self._sync_code_status_fields(redemption_code)
        if redemption_code.status != "expired":
            if redemption_code.has_warranty or redemption_code.expires_at or not redemption_code.used_at:
                return False
        if not redemption_code.has_warranty and not redemption_code.expires_at and not redemption_code.used_at:
            return False

        record_team_result = await db_session.execute(
            select(RedemptionRecord.team_id).where(RedemptionRecord.code == redemption_code.code)
        )
        team_ids = {team_id for team_id in record_team_result.scalars().all() if team_id is not None}
        if not team_ids:
            return True

        teams_result = await db_session.execute(
            select(Team).where(Team.id.in_(team_ids))
        )
        teams = {team.id: team for team in teams_result.scalars().all()}

        unavailable_statuses = {"expired", "error", "banned"}
        for team_id in team_ids:
            team = teams.get(team_id)
            if not team:
                continue
            if (team.status or "").lower() not in unavailable_statuses:
                return False

        return True

    @staticmethod
    def _get_cleanup_reference_time(redemption_code: RedemptionCode) -> Optional[datetime]:
        """获取用于判断历史脏数据冷却期的参考时间。"""
        if redemption_code.warranty_expires_at:
            return redemption_code.warranty_expires_at
        if redemption_code.expires_at:
            return redemption_code.expires_at
        if redemption_code.used_at and not redemption_code.has_warranty:
            # 长期有效但无质保的兑换码，一旦被使用且关联 Team 不可用，就应按“使用时间”进入无效清理冷却期。
            return redemption_code.used_at
        return None

    async def get_invalid_code_candidates(
        self,
        db_session: AsyncSession,
        pool_type: Optional[str] = "normal"
    ) -> Dict[str, Any]:
        """扫描可安全清理的无效兑换码。"""
        try:
            await self._sync_pool_code_statuses(db_session, pool_type)

            stmt = select(RedemptionCode)
            if pool_type:
                stmt = stmt.where(RedemptionCode.pool_type == pool_type)

            result = await db_session.execute(stmt.order_by(RedemptionCode.created_at.desc()))
            codes = result.scalars().all()

            cooldown_threshold = get_now() - timedelta(days=30)
            candidates: List[Dict[str, Any]] = []

            for code in codes:
                record_count_result = await db_session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code.code)
                )
                record_count = int(record_count_result.scalar() or 0)
                is_deleted_team_orphan = (
                    record_count == 0
                    and code.used_at is not None
                    and code.used_team_id is None
                )
                if record_count <= 0 and not is_deleted_team_orphan:
                    continue

                cleanup_reference_time = self._get_cleanup_reference_time(code)
                if not cleanup_reference_time or cleanup_reference_time > cooldown_threshold:
                    continue

                if code.has_warranty or code.expires_at:
                    if code.status != "expired":
                        continue
                elif not code.used_at or code.has_warranty:
                    continue

                if record_count > 0 and not await self._can_cleanup_expired_code_records(code, db_session):
                    continue

                if record_count > 0:
                    record_team_result = await db_session.execute(
                        select(RedemptionRecord.team_id).where(RedemptionRecord.code == code.code)
                    )
                    linked_team_ids = sorted({team_id for team_id in record_team_result.scalars().all() if team_id is not None})

                    teams_result = await db_session.execute(
                        select(Team).where(Team.id.in_(linked_team_ids))
                    ) if linked_team_ids else None
                    teams = {
                        team.id: (team.status or "unknown")
                        for team in (teams_result.scalars().all() if teams_result else [])
                    }

                    team_status_summary = [
                        {
                            "team_id": team_id,
                            "status": teams.get(team_id, "deleted")
                        }
                        for team_id in linked_team_ids
                    ]
                else:
                    team_status_summary = [{"team_id": "-", "status": "deleted"}]

                candidates.append({
                    "code": code.code,
                    "status": code.status,
                    "record_count": record_count,
                    "expired_at": cleanup_reference_time.isoformat() if cleanup_reference_time else None,
                    "team_statuses": team_status_summary,
                    "reason": "无效兑换码"
                })

            return {
                "success": True,
                "codes": candidates,
                "total": len(candidates),
                "error": None
            }
        except Exception:
            logger.exception("扫描无效兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "error": "扫描无效兑换码失败，请稍后重试"
            }

    async def _destroy_codes_with_records(
        self,
        codes: List[str],
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """物理删除兑换码及其全部兑换记录。"""
        normalized_codes: List[str] = []
        seen_codes: set[str] = set()
        for raw_code in codes or []:
            code = str(raw_code or "").strip()
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            normalized_codes.append(code)

        if not normalized_codes:
            return {
                "success": False,
                "deleted_codes": [],
                "deleted_records": 0,
                "error": "请选择需要删除的兑换码",
            }

        from app.models import CustomerActionReceipt,CredentialDeliveryRecord
        protected=await db_session.scalar(select(RedemptionCode.id).where(RedemptionCode.code.in_(normalized_codes),
            or_(RedemptionCode.redemption_policy == "multi_account",
                select(CustomerActionReceipt.id).where(CustomerActionReceipt.redemption_code_id==RedemptionCode.id).exists(),
                select(CredentialDeliveryRecord.id).where(CredentialDeliveryRecord.redemption_code_id==RedemptionCode.id).exists())).limit(1))
        if protected:
            return {"success":False,"deleted_codes":[],"deleted_records":0,
                    "error":"包含交付或用户确认记录，请先销毁权益，再从卡密管理归档；不能抹掉历史凭证"}

        record_count_result = await db_session.execute(
            select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code.in_(normalized_codes))
        )
        deleted_records = int(record_count_result.scalar() or 0)

        await db_session.execute(
            delete(RedemptionRecord).where(RedemptionRecord.code.in_(normalized_codes))
        )
        await db_session.execute(
            delete(RedemptionCode).where(RedemptionCode.code.in_(normalized_codes))
        )
        await db_session.commit()

        return {
            "success": True,
            "deleted_codes": normalized_codes,
            "deleted_records": deleted_records,
            "error": None,
        }

    async def destroy_code_with_records(
        self,
        code: str,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """销毁单个兑换码及其全部兑换记录。"""
        try:
            normalized_code = str(code or "").strip()
            if not normalized_code:
                return {"success": False, "error": "兑换码不能为空"}

            existing_result = await db_session.execute(
                select(RedemptionCode).where(RedemptionCode.code == normalized_code)
            )
            redemption_code = existing_result.scalar_one_or_none()
            if not redemption_code:
                return {
                    "success": False,
                    "message": None,
                    "error": f"兑换码 {normalized_code} 不存在",
                }

            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return await self.destroy_code_and_dependencies(normalized_code, db_session)

            destroy_result = await self._destroy_codes_with_records([normalized_code], db_session)
            if not destroy_result["success"]:
                return {
                    "success": False,
                    "message": None,
                    "error": destroy_result.get("error") or "销毁兑换码失败",
                }

            logger.info(
                "销毁兑换码成功: %s, 删除记录数: %s",
                normalized_code,
                destroy_result["deleted_records"],
            )
            return {
                "success": True,
                "message": f"兑换码 {normalized_code} 已销毁",
                "deleted_codes": destroy_result["deleted_codes"],
                "deleted_records": destroy_result["deleted_records"],
                "error": None,
            }
        except Exception:
            await db_session.rollback()
            logger.exception("销毁兑换码失败")
            return {"success": False, "message": None, "error": "销毁兑换码失败，请稍后重试"}

    @staticmethod
    def _normalize_destroy_targets(
        targets: Optional[set[tuple[int, str]]] = None,
    ) -> set[tuple[int, str]]:
        normalized: set[tuple[int, str]] = set()
        for team_id, email in targets or set():
            normalized_email = str(email or "").strip().lower()
            if normalized_email:
                normalized.add((int(team_id), normalized_email))
        return normalized

    async def destroy_code_and_dependencies(
        self,
        code: str,
        db_session: AsyncSession,
        *,
        preconfirmed_targets: Optional[set[tuple[int, str]]] = None,
        reason: str = "admin_code_destroyed",
    ) -> Dict[str, Any]:
        """Destroy one code while preserving remote, order and inventory consistency."""
        normalized_code = str(code or "").strip()
        if not normalized_code:
            return {"success": False, "code": normalized_code, "error": "兑换码不能为空"}

        card = await db_session.scalar(select(RedemptionCode).where(RedemptionCode.code == normalized_code))
        if card is not None and getattr(card, "redemption_policy", "standard") == "multi_account":
            from app.services.multi_account_warranty import multi_account_warranty_service
            result = await multi_account_warranty_service.close(db_session, card, reason=reason)
            return {"success": True, "code": normalized_code, "message": "卡码已停止授权，正在清退绑定", **result}

        linkage = (await db_session.execute(
            select(
                RedemptionCode.id,
                AgentCodeAllocation.id,
                AgentOrderItem.order_id,
            )
            .outerjoin(
                AgentCodeAllocation,
                AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
            )
            .outerjoin(
                AgentOrderItem,
                AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            )
            .where(RedemptionCode.code == normalized_code)
        )).first()
        if linkage is None:
            return {
                "success": False,
                "code": normalized_code,
                "error": f"兑换码 {normalized_code} 不存在",
            }

        order_id = int(linkage.order_id) if linkage.order_id is not None else None
        if not (db_session.new or db_session.dirty or db_session.deleted):
            await db_session.rollback()
        lock_keys = [normalized_code]
        if order_id is not None:
            lock_keys.append(f"__agent_order_refund__:{order_id}")
        async with lock_code_lifecycles(lock_keys):
            if not (db_session.new or db_session.dirty or db_session.deleted):
                await db_session.rollback()
            return await self._destroy_code_and_dependencies_locked(
                normalized_code,
                db_session,
                preconfirmed_targets=self._normalize_destroy_targets(preconfirmed_targets),
                reason=reason,
                order_id=order_id,
            )

    async def _destroy_code_and_dependencies_locked(
        self,
        code: str,
        db_session: AsyncSession,
        *,
        preconfirmed_targets: set[tuple[int, str]],
        reason: str,
        order_id: Optional[int],
    ) -> Dict[str, Any]:
        try:
            redemption_code = (await db_session.execute(
                select(RedemptionCode)
                .where(RedemptionCode.code == code)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if redemption_code is None:
                return {"success": False, "code": code, "error": f"兑换码 {code} 不存在"}
            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                if reason == "admin_allocation_refund":
                    return {"success": False, "code": code,
                            "error_code": "MULTI_ACCOUNT_REFUND_REQUIRES_ATOMIC_CHECK",
                            "error": "多账号卡退款必须先完成订单和在途权益校验，不能先执行旧版销毁"}
                from app.services.multi_account_warranty import multi_account_warranty_service
                result = await multi_account_warranty_service.close(db_session, redemption_code, reason=reason)
                return {"success": True, "code": code, "message": "卡码已停止授权，正在清退绑定", **result}
            if redemption_code.redeeming_token and (
                redemption_code.redeeming_at is None
                or redemption_code.redeeming_at > get_now() - timedelta(minutes=10)
            ):
                return {
                    "success": False,
                    "code": code,
                    "error": f"兑换码 {code} 正在兑换处理中，暂不能销毁",
                }

            allocation_row = (await db_session.execute(
                select(AgentCodeAllocation, AgentOrderItem.order_id)
                .join(
                    AgentOrderItem,
                    AgentOrderItem.id == AgentCodeAllocation.order_item_id,
                )
                .where(AgentCodeAllocation.redemption_code_id == redemption_code.id)
            )).first()
            allocation = allocation_row[0] if allocation_row else None
            resolved_order_id = (
                int(allocation_row.order_id)
                if allocation_row and allocation_row.order_id is not None
                else order_id
            )
            active_records = list((await db_session.execute(
                select(RedemptionRecord)
                .where(
                    RedemptionRecord.code == code,
                    RedemptionRecord.status == "active",
                )
                .order_by(RedemptionRecord.id.asc())
            )).scalars().all())

            targets: set[tuple[int, str]] = set()
            for record in active_records:
                normalized_email = str(record.email or "").strip().lower()
                if record.team_id is not None and normalized_email:
                    targets.add((int(record.team_id), normalized_email))
            fallback_email = str(redemption_code.used_by_email or "").strip().lower()
            if not targets and redemption_code.used_team_id is not None and fallback_email:
                targets.add((int(redemption_code.used_team_id), fallback_email))

            failed_targets: List[Dict[str, Any]] = []
            removed_targets: List[Dict[str, Any]] = []
            if targets:
                from app.services.team import team_service

                for target_team_id, target_email in sorted(targets):
                    if (target_team_id, target_email) in preconfirmed_targets:
                        removed_targets.append({
                            "team_id": target_team_id,
                            "email": target_email,
                            "preconfirmed": True,
                        })
                        continue
                    target_team = await db_session.get(Team, target_team_id)
                    if target_team is None or target_team.status == "deleted":
                        removed_targets.append({
                            "team_id": target_team_id,
                            "email": target_email,
                            "team_missing": True,
                        })
                        continue
                    removal = await team_service.remove_invite_or_member(
                        target_team_id,
                        target_email,
                        db_session,
                        sync_redemption_records=False,
                    )
                    removal_message = str(removal.get("message") or "")
                    if removal.get("success") or "成员已不存在" in removal_message:
                        removed_targets.append({
                            "team_id": target_team_id,
                            "email": target_email,
                        })
                    else:
                        failed_targets.append({
                            "team_id": target_team_id,
                            "email": target_email,
                            "error": removal.get("error") or removal_message or "移除成员失败",
                        })

            if failed_targets:
                await db_session.rollback()
                return {
                    "success": False,
                    "code": code,
                    "failed_targets": failed_targets,
                    "removed_targets": removed_targets,
                    "error": "对应成员或邀请未全部移除，卡密未销毁；可修复母号后重试",
                }

            # An unredeemed paid order card must use the existing single-card
            # refund transaction so wallet, commission and reserved inventory
            # are all released together instead of silently voiding the card.
            unredeemed_order_card = bool(
                allocation is not None
                and resolved_order_id is not None
                and allocation.status == "allocated"
                and redemption_code.status == "unused"
                and redemption_code.used_at is None
                and not targets
            )
            if unredeemed_order_card:
                from app.services.agent_commerce import agent_commerce_service

                allocation_id = int(allocation.id)
                await db_session.rollback()
                refund_result = await agent_commerce_service._admin_refund_allocation_locked(
                    db_session,
                    order_id=int(resolved_order_id),
                    allocation_id=allocation_id,
                )
                if not refund_result.get("success"):
                    return {
                        "success": False,
                        "code": code,
                        "error": refund_result.get("error") or "代理订单单卡退款失败",
                        "error_code": refund_result.get("error_code"),
                    }
                audit_business_event(
                    "code.destroyed.with_refund",
                    "redemption",
                    target_type="redemption_code",
                    target_id=redemption_code.id,
                    target_label=code,
                    message="未兑换代理订单卡已退款并销毁",
                    details={
                        "order_id": int(resolved_order_id),
                        "allocation_id": allocation_id,
                        "refunded_amount": refund_result.get("refunded_amount"),
                    },
                )
                return {
                    "success": True,
                    "code": code,
                    "action": "refunded_and_destroyed",
                    "refunded": True,
                    "order_id": int(resolved_order_id),
                    "allocation_id": allocation_id,
                    "refunded_amount": refund_result.get("refunded_amount"),
                    "total_refunded_amount": refund_result.get("total_refunded_amount"),
                    "debt_amount": refund_result.get("debt_amount"),
                    "idempotent": refund_result.get("idempotent", False),
                    "removed_targets": removed_targets,
                    "message": f"兑换码 {code} 已销毁，代理订单单卡退款和席位释放已完成",
                    "error": None,
                }

            redemption_code = (await db_session.execute(
                select(RedemptionCode)
                .where(RedemptionCode.code == code)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if redemption_code is None:
                return {"success": False, "code": code, "error": f"兑换码 {code} 不存在"}
            active_records = list((await db_session.execute(
                select(RedemptionRecord).where(
                    RedemptionRecord.code == code,
                    RedemptionRecord.status == "active",
                )
            )).scalars().all())
            now = get_now()
            for record in active_records:
                record.status = "revoked"
                record.revoked_at = now
                record.revoke_reason = reason

            if redemption_code.delivery_mode_snapshot == "json":
                await json_delivery_service.release_for_code(
                    db_session,
                    redemption_code.id,
                    reason=reason,
                )

            was_destroyed = redemption_code.status == "destroyed"
            redemption_code.status = "destroyed"
            # Older JSON deliveries did not update the allocation. Reconcile
            # only this explicitly destroyed, demonstrably delivered card.
            if (allocation is not None and allocation.status == "allocated"
                    and redemption_code.delivery_mode_snapshot == "json"
                    and redemption_code.used_at is not None):
                from app.models import CredentialDeliveryRecord
                delivery = await db_session.scalar(select(CredentialDeliveryRecord.id).where(
                    CredentialDeliveryRecord.redemption_code_id == redemption_code.id))
                if delivery is not None:
                    allocation.status = "redeemed"
                    await db_session.flush()
            if allocation is not None or active_records:
                from app.services.seat_inventory import seat_inventory_service

                await seat_inventory_service.mark_redeemed_expired(db_session, code)

            audit_business_event(
                "code.destroyed.manual",
                "redemption",
                target_type="redemption_code",
                target_id=redemption_code.id,
                target_label=code,
                message="卡密及其成员关系已安全销毁",
                details={
                    "reason": reason,
                    "closed_record_ids": [int(record.id) for record in active_records],
                    "removed_targets": removed_targets,
                    "already_destroyed": was_destroyed,
                },
            )
            await db_session.commit()
            return {
                "success": True,
                "code": code,
                "action": "already_destroyed" if was_destroyed else "destroyed",
                "destroyed": not was_destroyed,
                "closed_records": len(active_records),
                "removed_targets": removed_targets,
                "message": (
                    f"兑换码 {code} 已是销毁状态，关联成员和记录已核对完成"
                    if was_destroyed
                    else f"兑换码 {code} 已销毁，对应成员和使用记录已同步关闭"
                ),
                "error": None,
            }
        except Exception:
            await db_session.rollback()
            logger.exception("安全销毁兑换码失败: %s", code)
            return {
                "success": False,
                "code": code,
                "error": "销毁兑换码失败，请稍后重试",
            }

    async def destroy_and_refund_agent_allocation(
        self,
        order_id: int,
        allocation_id: int,
        db_session: AsyncSession,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Safely remove a card's Team access before issuing its admin refund.

        force=True 允许对被订单预留锁定、但从未真正兑换的卡强制退款：
        跳过"销毁成员"前置步骤（无成员可销毁），由财务事务内部做保守校验
        并原子释放预留、作废卡密。
        """
        if force:
            from app.services.agent_commerce import agent_commerce_service, CommerceError
            if db_session.new or db_session.dirty or db_session.deleted:
                return {"success": False, "error_code": "REFUND_TRANSACTION_BUSY",
                        "error": "当前数据库事务尚未完成，请完成后再申请退款"}
            await db_session.rollback()
            try:
                refund_result = await agent_commerce_service.admin_refund_allocation(
                    db_session, order_id=int(order_id), allocation_id=int(allocation_id), force=True,
                )
            except CommerceError as exc:
                return {"success": False, "error_code": exc.code, "error": exc.message}
            return {**refund_result,
                    "destroyed": bool(refund_result.get("success")),
                    "refunded": bool(refund_result.get("success")),
                    "removed_targets": [],
                    **({"message": "被占用卡已强制作废，预留已释放，单卡退款完成"}
                       if refund_result.get("success") else {})}
        linkage = (await db_session.execute(
            select(RedemptionCode.code)
            .join(
                AgentCodeAllocation,
                AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
            )
            .join(
                AgentOrderItem,
                AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            )
            .where(
                AgentCodeAllocation.id == int(allocation_id),
                AgentOrderItem.order_id == int(order_id),
            )
        )).scalar_one_or_none()
        if linkage is None:
            return {
                "success": False,
                "error_code": "ALLOCATION_NOT_FOUND",
                "error": "订单卡密不存在",
            }

        code = str(linkage)
        if not (db_session.new or db_session.dirty or db_session.deleted):
            await db_session.rollback()
        async with lock_code_lifecycles([
            code,
            f"__agent_order_refund__:{int(order_id)}",
        ]):
            if not (db_session.new or db_session.dirty or db_session.deleted):
                await db_session.rollback()
            policy = await db_session.scalar(select(RedemptionCode.redemption_policy).where(RedemptionCode.code == code))
            if policy == "multi_account":
                from app.services.agent_commerce import agent_commerce_service
                from app.services.multi_account_warranty import multi_account_warranty_service
                from app.models import WarrantyOperation

                if db_session.new or db_session.dirty or db_session.deleted:
                    return {"success": False, "code": code, "error_code": "REFUND_TRANSACTION_BUSY",
                            "error": "当前数据库事务尚未完成，请完成后再申请退款"}

                card = await db_session.scalar(
                    select(RedemptionCode).where(RedemptionCode.code == code)
                )
                allocation = await db_session.scalar(
                    select(AgentCodeAllocation)
                    .where(AgentCodeAllocation.id == int(allocation_id))
                )
                consumed = bool(
                    allocation
                    and allocation.status in {"redeemed", "expired_redeemed"}
                    and card
                    and (
                        card.status == "used"
                        or card.used_at is not None
                        or int(card.used_redemptions or 0) > 0
                    )
                )
                closed_unredeemed = bool(
                    allocation and allocation.status == "expired_unredeemed"
                    and card and card.status == card.warranty_state == "destroyed"
                    and card.used_at is None and not card.used_redemptions
                )
                await db_session.rollback()

                # A consumed multi-account card still grants remote access.
                # Close its warranty operation first; only a completed close
                # may be converted into a financial refund.
                if consumed:
                    card = await db_session.scalar(
                        select(RedemptionCode).where(RedemptionCode.code == code)
                    )
                    close_result = await multi_account_warranty_service.close(
                        db_session,
                        card,
                        reason="admin_allocation_refund",
                    )
                    operation_id = close_result.get("operation_id")
                    if operation_id:
                        await db_session.rollback()
                        await multi_account_warranty_service.process(operation_id)
                    await db_session.rollback()
                    card = await db_session.scalar(
                        select(RedemptionCode).where(RedemptionCode.code == code)
                    )
                    close_operation = await db_session.scalar(
                        select(WarrantyOperation)
                        .where(
                            WarrantyOperation.card_id == card.id,
                            WarrantyOperation.kind == "close",
                        )
                        .order_by(WarrantyOperation.created_at.desc())
                    ) if card else None
                    cleanup_completed = bool(
                        card and close_operation and close_operation.status == "completed"
                    )
                    await db_session.rollback()
                    if not cleanup_completed:
                        return {
                            "success": False,
                            "code": code,
                            "destroyed": False,
                            "refunded": False,
                            "error_code": "REFUND_PENDING_CLEANUP",
                            "error": (
                                "卡密正在清退成员和授权，清退完成后再次点击退款；"
                                "本次未产生退款流水"
                            ),
                        }

                refund_result = await agent_commerce_service._admin_refund_allocation_locked(
                    db_session,
                    order_id=int(order_id),
                    allocation_id=int(allocation_id),
                    allow_destroyed_redeemed=consumed,
                    allow_closed_unredeemed=closed_unredeemed,
                    force=bool(force) if not consumed else False,
                )
                return {**refund_result, "code": code,
                        "destroyed": bool(refund_result.get("success")),
                        "refunded": bool(refund_result.get("success")),
                        "removed_targets": [],
                        **({"message": (
                            "已清退成员、销毁多账号卡，单卡退款完成"
                            if consumed else "未兑换多账号卡已停用，单卡退款完成"
                        )} if refund_result.get("success") else {})}
            if not (db_session.new or db_session.dirty or db_session.deleted):
                await db_session.rollback()
            destroy_result = await self._destroy_code_and_dependencies_locked(
                code,
                db_session,
                preconfirmed_targets=set(),
                reason="admin_allocation_refund",
                order_id=int(order_id),
            )
            if not destroy_result.get("success"):
                return destroy_result
            if destroy_result.get("refunded"):
                return destroy_result

            from app.services.agent_commerce import agent_commerce_service

            refund_result = await agent_commerce_service._admin_refund_allocation_locked(
                db_session,
                order_id=int(order_id),
                allocation_id=int(allocation_id),
                allow_destroyed_redeemed=True,
            )
            if not refund_result.get("success"):
                return {
                    "success": False,
                    "code": code,
                    "destroyed": True,
                    "removed_targets": destroy_result.get("removed_targets", []),
                    "error_code": refund_result.get("error_code"),
                    "error": (
                        "成员和卡密已安全关闭，但单卡退款未完成："
                        f"{refund_result.get('error') or '请重试'}"
                    ),
                }
            return {
                **refund_result,
                "code": code,
                "destroyed": True,
                "removed_targets": destroy_result.get("removed_targets", []),
                "message": "成员已移除、卡密已销毁，单张卡密退款完成",
            }

    async def bulk_destroy_codes_and_dependencies(
        self,
        codes: List[str],
        db_session: AsyncSession,
        *,
        preconfirmed_targets: Optional[set[tuple[int, str]]] = None,
        reason: str = "admin_code_destroyed",
    ) -> Dict[str, Any]:
        normalized_codes: List[str] = []
        seen_codes: set[str] = set()
        for raw_code in codes or []:
            code = str(raw_code or "").strip()
            if code and code not in seen_codes:
                seen_codes.add(code)
                normalized_codes.append(code)
        if not normalized_codes:
            return {"success": False, "error": "请选择需要销毁的兑换码"}

        item_results: List[Dict[str, Any]] = []
        for code in normalized_codes:
            item_results.append(await self.destroy_code_and_dependencies(
                code,
                db_session,
                preconfirmed_targets=preconfirmed_targets,
                reason=reason,
            ))

        success_count = sum(1 for item in item_results if item.get("success"))
        failed_items = [item for item in item_results if not item.get("success")]
        failed_count = len(failed_items)
        summary = f"批量销毁完成：成功 {success_count}，失败 {failed_count}"
        return {
            "success": failed_count == 0,
            "partial_success": success_count > 0 and failed_count > 0,
            "message": summary,
            "error": None if failed_count == 0 else summary,
            "success_count": success_count,
            "failed_count": failed_count,
            "item_results": item_results,
            "failed_items": failed_items,
        }

    async def destroy_team_email_codes(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
        *,
        reason: str,
    ) -> Dict[str, Any]:
        """Destroy every active code bound to a member already removed remotely."""
        normalized_email = str(email or "").strip().lower()
        if not normalized_email:
            return {"success": False, "error": "缺少成员邮箱，无法同步销毁绑定卡密"}
        codes = sorted(set((await db_session.execute(
            select(RedemptionRecord.code).join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code).where(
                RedemptionRecord.team_id == int(team_id),
                func.lower(RedemptionRecord.email) == normalized_email,
                RedemptionRecord.status == "active",
                RedemptionCode.redemption_policy == "standard",
            )
        )).scalars().all()))
        if not codes:
            return {
                "success": True,
                "message": "该成员没有活动中的绑定卡密",
                "success_count": 0,
                "failed_count": 0,
                "item_results": [],
                "failed_items": [],
            }
        await db_session.commit()
        return await self.bulk_destroy_codes_and_dependencies(
            codes,
            db_session,
            preconfirmed_targets={(int(team_id), normalized_email)},
            reason=reason,
        )

    async def cleanup_invalid_codes(
        self,
        codes: List[str],
        db_session: AsyncSession,
        pool_type: Optional[str] = "normal"
    ) -> Dict[str, Any]:
        """批量清理通过无效扫描的兑换码。"""
        try:
            if not codes:
                return {"success": False, "error": "请选择需要清理的兑换码"}

            scan_result = await self.get_invalid_code_candidates(db_session, pool_type=pool_type)
            if not scan_result["success"]:
                return {"success": False, "error": scan_result["error"]}

            candidate_codes = {item["code"] for item in scan_result["codes"]}
            requested_codes = [code for code in codes if code in candidate_codes]
            rejected_codes = [code for code in codes if code not in candidate_codes]

            if not requested_codes:
                return {"success": False, "error": "所选兑换码不满足无效清理条件，已拒绝删除"}

            destroy_result = await self._destroy_codes_with_records(requested_codes, db_session)
            if not destroy_result["success"]:
                return {"success": False, "error": destroy_result.get("error") or "批量清理失败"}

            message = f"已清理 {len(requested_codes)} 个无效兑换码"
            if rejected_codes:
                message += f"，另有 {len(rejected_codes)} 个因条件不满足被跳过"

            return {
                "success": True,
                "message": message,
                "deleted_codes": destroy_result["deleted_codes"],
                "deleted_records": destroy_result["deleted_records"],
                "skipped_codes": rejected_codes,
                "error": None
            }
        except Exception:
            await db_session.rollback()
            logger.exception("批量清理无效兑换码失败")
            return {"success": False, "error": "批量清理无效兑换码失败，请稍后重试"}


    async def _rebuild_code_usage_state(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        excluding_record_id: Optional[int] = None
    ) -> int:
        """根据剩余兑换记录重建兑换码状态。"""
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            raise ValueError("多账号质保绑定必须通过专用生命周期操作处理")
        stmt = select(RedemptionRecord).where(
            RedemptionRecord.code == redemption_code.code,
            RedemptionRecord.status == "active",
        )
        if excluding_record_id is not None:
            stmt = stmt.where(RedemptionRecord.id != excluding_record_id)

        stmt = stmt.order_by(RedemptionRecord.redeemed_at.asc(), RedemptionRecord.id.asc())
        result = await db_session.execute(stmt)
        remaining_records = result.scalars().all()

        if not remaining_records:
            allocation = (await db_session.execute(
                select(AgentCodeAllocation).where(
                    AgentCodeAllocation.redemption_code_id == redemption_code.id,
                ).limit(1)
            )).scalar_one_or_none()
            if allocation is not None and allocation.status in {
                "redeemed",
                "expired_redeemed",
            }:
                historical_record = (await db_session.execute(
                    select(RedemptionRecord).where(
                        RedemptionRecord.code == redemption_code.code,
                    ).order_by(
                        RedemptionRecord.redeemed_at.desc(),
                        RedemptionRecord.id.desc(),
                    ).limit(1)
                )).scalar_one_or_none()
                redeemed_at = allocation.redeemed_at or (
                    historical_record.redeemed_at if historical_record is not None else None
                )
                if redeemed_at is not None:
                    # An agent-order allocation is consumed permanently. An
                    # administrator removing its member must not turn the card
                    # back into sellable inventory or reset the original timer.
                    redemption_code.status = (
                        "destroyed"
                        if allocation.status == "expired_redeemed"
                        else "used"
                    )
                    redemption_code.used_at = redeemed_at
                    if historical_record is not None:
                        redemption_code.used_by_email = historical_record.email
                        redemption_code.used_team_id = historical_record.team_id
                    valid_hours = self._get_valid_hours(redemption_code)
                    redemption_code.valid_until_at = (
                        redemption_code.absolute_expires_at
                        or (
                            redeemed_at + timedelta(hours=valid_hours)
                            if valid_hours
                            else None
                        )
                    )
                    if redemption_code.has_warranty:
                        redemption_code.warranty_expires_at = (
                            redemption_code.absolute_expires_at
                            or redeemed_at + timedelta(
                                hours=self._effective_warranty_hours(redemption_code)
                            )
                        )
                    else:
                        redemption_code.warranty_expires_at = None
                    self._sync_code_status_fields(redemption_code)
                    return 0
            self._clear_code_usage_state(redemption_code)
            return 0

        first_record = remaining_records[0]
        latest_record = max(remaining_records, key=self._record_sort_key)

        if redemption_code.pool_type == "welfare":
            self._sync_code_status_fields(redemption_code)
            return len(remaining_records)

        redemption_code.status = "used"
        redemption_code.used_by_email = latest_record.email
        redemption_code.used_team_id = latest_record.team_id
        redemption_code.used_at = latest_record.redeemed_at or get_now()

        if redemption_code.has_warranty:
            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            base_record = (
                latest_record
                if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM
                else first_record
            )
            base_time = base_record.redeemed_at or get_now()
            hours = self._effective_warranty_hours(redemption_code)
            redemption_code.warranty_expires_at = base_time + timedelta(hours=hours)
        else:
            redemption_code.warranty_expires_at = None

        valid_hours = self._get_valid_hours(redemption_code)
        redemption_code.valid_until_at = (
            redemption_code.absolute_expires_at
            or (
                redemption_code.used_at + timedelta(hours=valid_hours)
                if valid_hours and redemption_code.used_at
                else None
            )
        )

        return len(remaining_records)

    async def bind_admin_invite_code(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        email: str,
        team: Team,
        seat_type: str,
    ) -> RedemptionRecord:
        """Bind a successfully sent admin invite to its code and Team."""
        normalized_email = str(email or "").strip().lower()
        if not normalized_email:
            raise ValueError("成员邮箱不能为空")
        if redemption_code.pool_type != "normal":
            raise ValueError("福利兑换码已退役，不能用于后台邀请")
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            raise ValueError("按席位复用兑换码不能用于后台手动邀请")
        allocated_agent_order = bool(await db_session.scalar(
            select(AgentCodeAllocation.id).where(
                AgentCodeAllocation.redemption_code_id == redemption_code.id
            ).limit(1)
        ))
        if allocated_agent_order:
            raise ValueError("代理订单卡不能用于后台手动邀请")
        reserved_order_card = bool(await db_session.scalar(
            select(SeatReservation.id).where(
                SeatReservation.redemption_code_id == redemption_code.id
            ).limit(1)
        ))
        if reserved_order_card:
            raise ValueError("代理订单预留卡不能用于后台手动邀请")
        if redemption_code.status != "unused":
            raise ValueError("兑换码已被使用或不可用")

        active_count = int((await db_session.execute(
            select(func.count(RedemptionRecord.id)).where(
                RedemptionRecord.code == redemption_code.code,
                RedemptionRecord.status == "active",
            )
        )).scalar() or 0)
        if active_count:
            raise ValueError("兑换码已有有效使用记录")

        record = RedemptionRecord(
            email=normalized_email,
            code=redemption_code.code,
            team_id=int(team.id),
            account_id=str(team.account_id),
            redeemed_at=get_now(),
            is_warranty_redemption=bool(redemption_code.has_warranty),
            status="active",
            seat_type="premium" if str(seat_type).lower() == "premium" else "standard",
        )
        db_session.add(record)
        await db_session.flush()
        await self._rebuild_code_usage_state(db_session, redemption_code)
        allocation = (await db_session.execute(
            select(AgentCodeAllocation).where(
                AgentCodeAllocation.redemption_code_id == redemption_code.id
            )
        )).scalar_one_or_none()
        if allocation is not None and allocation.status != "voided":
            allocation.status = "redeemed"
            allocation.redeemed_at = record.redeemed_at
            allocation.voided_at = None
        redemption_code.redeeming_at = None
        redemption_code.redeeming_token = None
        audit_business_event(
            "redemption.admin_invite.bound",
            "redemption",
            target_type="redemption_record",
            target_id=record.id,
            target_label=normalized_email,
            message=f"后台邀请已绑定兑换码和 Team #{team.id}",
            details={
                "team_id": int(team.id),
                "record_id": int(record.id),
                "code": redemption_code.code,
                "seat_type": record.seat_type,
            },
        )
        return record

    async def revoke_team_email_records(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Serialize explicit member removal against automatic expiry."""
        normalized_email = str(email or "").strip().lower()
        if not normalized_email:
            return {"revoked_records": 0, "restored_codes": 0, "codes": []}
        codes = sorted(set((await db_session.execute(
            select(RedemptionRecord.code).where(
                RedemptionRecord.team_id == int(team_id),
                func.lower(RedemptionRecord.email) == normalized_email,
                RedemptionRecord.status == "active",
            )
        )).scalars().all()))
        if not codes:
            return {"revoked_records": 0, "restored_codes": 0, "codes": []}

        # Persist the remote member/mapping operation before waiting. This keeps
        # the next locked read fresh on SQLite and makes a successful remote
        # removal durable even if lifecycle reconciliation later needs retry.
        await db_session.commit()
        async with lock_code_lifecycles(codes):
            await db_session.rollback()
            return await self._revoke_team_email_records_locked(
                db_session,
                team_id,
                normalized_email,
                reason,
            )

    async def _revoke_team_email_records_locked(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
        reason: str,
    ) -> Dict[str, Any]:
        """Revoke active records after an explicit admin remove/revoke action."""
        normalized_email = str(email or "").strip().lower()
        if not normalized_email:
            return {"revoked_records": 0, "restored_codes": 0, "codes": []}

        records = (await db_session.execute(
            select(RedemptionRecord).where(
                RedemptionRecord.team_id == int(team_id),
                func.lower(RedemptionRecord.email) == normalized_email,
                RedemptionRecord.status == "active",
            )
        )).scalars().all()
        if not records:
            return {"revoked_records": 0, "restored_codes": 0, "codes": []}

        now = get_now()
        codes = sorted({record.code for record in records})
        for record in records:
            record.status = "revoked"
            record.revoked_at = now
            record.revoke_reason = reason
        await db_session.flush()

        restored_codes = 0
        for code_value in codes:
            historical_redeemed_at = max(
                (
                    record.redeemed_at
                    for record in records
                    if record.code == code_value and record.redeemed_at is not None
                ),
                default=None,
            )
            redemption_code = (await db_session.execute(
                select(RedemptionCode).where(RedemptionCode.code == code_value)
            )).scalar_one_or_none()
            if redemption_code is None:
                continue
            remaining = await self._rebuild_code_usage_state(db_session, redemption_code)
            if remaining == 0:
                allocation = (await db_session.execute(
                    select(AgentCodeAllocation).where(
                        AgentCodeAllocation.redemption_code_id == redemption_code.id
                    )
                )).scalar_one_or_none()
                if allocation is not None:
                    reservation_id = await db_session.scalar(
                        select(SeatReservation.id).where(
                            SeatReservation.allocation_id == allocation.id
                        )
                    )
                    if redemption_code.status == "unused" and reservation_id is None:
                        allocation.status = "redeemed" if historical_redeemed_at else "allocated"
                        allocation.redeemed_at = historical_redeemed_at
                        allocation.voided_at = None
                    elif redemption_code.status in {"expired", "destroyed"}:
                        allocation.status = "expired_redeemed"
                        if allocation.redeemed_at is None:
                            allocation.redeemed_at = historical_redeemed_at
                        allocation.voided_at = None
            if remaining == 0 and redemption_code.status == "unused":
                restored_codes += 1

        audit_business_event(
            "redemption.admin_remove.revoked",
            "redemption",
            target_type="team_member",
            target_id=int(team_id),
            target_label=normalized_email,
            message="管理员移除成员后已同步撤销兑换记录并重建卡密状态",
            details={
                "team_id": int(team_id),
                "email": normalized_email,
                "reason": reason,
                "record_ids": [int(record.id) for record in records],
                "codes": codes,
                "restored_codes": restored_codes,
            },
        )
        return {
            "revoked_records": len(records),
            "restored_codes": restored_codes,
            "codes": codes,
        }

    async def rebind_active_record_team(
        self,
        db_session: AsyncSession,
        record: RedemptionRecord,
        redemption_code: RedemptionCode,
        target_team: Team,
    ) -> None:
        """Move one active record to the only joined Team without resetting time."""
        old_team_id = int(record.team_id)
        record.team_id = int(target_team.id)
        record.account_id = str(target_team.account_id)
        redemption_code.used_team_id = int(target_team.id)
        audit_business_event(
            "redemption.team_binding.corrected",
            "redemption",
            target_type="redemption_record",
            target_id=record.id,
            target_label=record.email,
            message=f"根据唯一已加入工作区纠正兑换绑定 · Team #{old_team_id} -> #{target_team.id}",
            details={
                "record_id": int(record.id),
                "code": record.code,
                "email": record.email,
                "old_team_id": old_team_id,
                "new_team_id": int(target_team.id),
            },
        )
        await db_session.flush()

    async def generate_code_single(
        self,
        db_session: AsyncSession,
        code: Optional[str] = None,
        expires_days: Optional[int] = None,
        has_warranty: bool = False,
        warranty_days: int = 30,
        pool_type: str = "normal",
        reusable_by_seat: bool = False,
        valid_hours_after_use: Optional[int] = None,
        warranty_hours: Optional[int] = None,
        validity_start_mode: str = VALIDITY_START_REDEEM,
        timing_buffer_minutes: int = 0,
        seat_type: str = "standard",
        product_id: Optional[int] = None,
        delivery_mode_snapshot: str = "invite",
        multi_account_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        生成单个兑换码

        Args:
            db_session: 数据库会话
            code: 自定义兑换码 (可选,如果不提供则自动生成)
            expires_days: 有效期天数 (可选,如果不提供则永久有效)
            has_warranty: 是否为质保兑换码 (默认 False)

        Returns:
            结果字典,包含 success, code, message, error
        """
        try:
            if reusable_by_seat:
                return {"success": False, "error": "旧席位复用模式已替换，请提供完整多账号质保配置"}
            linked_product = None
            if product_id is not None:
                linked_product = await db_session.get(CardProduct, product_id)
                if linked_product is not None and linked_product.redemption_policy == "multi_account":
                    return {"success": False, "error": "多账号商品必须通过代理采购发卡，不能从普通生成入口绕过订单"}
            from app.services.product_expiry import require_sale_open, apply_card_deadline
            try:
                product_deadline = require_sale_open(linked_product)
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
            if product_deadline:
                valid_hours_after_use = expires_days = None
                validity_start_mode, timing_buffer_minutes = VALIDITY_START_REDEEM, 0
                has_warranty, warranty_hours, warranty_days = bool(linked_product.has_warranty), None, 0
            if multi_account_config is not None:
                from app.services.multi_account_warranty import multi_account_warranty_service
                probe = RedemptionCode(created_at=get_now(), pool_type=pool_type,
                    seat_type=seat_type, product_id=product_id, delivery_mode_snapshot=delivery_mode_snapshot)
                try:
                    multi_account_warranty_service.configure_card(probe, **multi_account_config)
                except ValueError as exc:
                    return {"success": False, "error": str(exc)}
                has_warranty = True
                warranty_hours = multi_account_config["warranty_duration_hours"]
                valid_hours_after_use = None
                validity_start_mode = VALIDITY_START_REDEEM
                timing_buffer_minutes = 0
                expires_days = None
            seat_type = str(seat_type or "standard").strip().lower()
            if seat_type not in {"standard", "premium"}:
                return {
                    "success": False,
                    "code": None,
                    "message": None,
                    "error": "兑换席位类型必须是标准席位或高级席位",
                }

            # 0. 规范化"兑换后有效时长(小时)"
            try:
                normalized_valid_hours = self._normalize_valid_hours_after_redeem(valid_hours_after_use)
            except ValueError as exc:
                return {
                    "success": False,
                    "code": None,
                    "message": None,
                    "error": str(exc),
                }
            if normalized_valid_hours == 0:
                normalized_valid_hours = None
            try:
                normalized_start_mode = self._normalize_validity_start_mode(validity_start_mode)
                normalized_buffer_minutes = self._normalize_timing_buffer_minutes(
                    timing_buffer_minutes
                )
            except ValueError as exc:
                return {"success": False, "code": None, "message": None, "error": str(exc)}
            if normalized_start_mode == VALIDITY_START_GENERATION and not normalized_valid_hours:
                return {
                    "success": False,
                    "code": None,
                    "message": None,
                    "error": "选择创建后计时后，必须填写卡密有效时长",
                }
            normalized_warranty_hours = (
                normalize_warranty_hours(warranty_hours) if has_warranty else None
            )
            normalized_warranty_days = (
                0 if product_deadline else (compatible_warranty_days(normalized_warranty_hours)
                if normalized_warranty_hours is not None
                else normalize_warranty_days(warranty_days))
            )

            # 1. 生成或使用自定义兑换码
            if not code:
                # 生成随机码,确保唯一性
                max_attempts = 10
                for _ in range(max_attempts):
                    code = self._generate_random_code()

                    # 检查是否已存在
                    stmt = select(RedemptionCode).where(RedemptionCode.code == code)
                    result = await db_session.execute(stmt)
                    existing = result.scalar_one_or_none()

                    if not existing:
                        break
                else:
                    return {
                        "success": False,
                        "code": None,
                        "message": None,
                        "error": "生成唯一兑换码失败,请重试"
                    }
            else:
                # 检查自定义兑换码是否已存在
                stmt = select(RedemptionCode).where(RedemptionCode.code == code)
                result = await db_session.execute(stmt)
                existing = result.scalar_one_or_none()

                if existing:
                    return {
                        "success": False,
                        "code": None,
                        "message": None,
                        "error": f"兑换码 {code} 已存在"
                    }

            # 2. 计算过期时间
            created_at = get_now()
            expires_at = None
            if expires_days:
                expires_at = created_at + timedelta(days=expires_days)
            timer_starts_at = (
                created_at + timedelta(minutes=normalized_buffer_minutes)
                if normalized_start_mode == VALIDITY_START_GENERATION
                else None
            )
            fixed_expires_at = (
                timer_starts_at + timedelta(hours=normalized_valid_hours)
                if normalized_start_mode == VALIDITY_START_GENERATION
                else None
            )

            # Welfare generation is retired, but keep the normal reusable
            # service API compatible for existing callers.
            if pool_type != "normal":
                return {
                    "success": False,
                    "code": None,
                    "message": None,
                    "error": "福利兑换功能已退役，不能生成福利兑换码",
                }

            # 3. 创建兑换码记录
            redemption_code = RedemptionCode(
                code=code,
                status="unused",
                created_at=created_at,
                expires_at=expires_at,
                available_at=timer_starts_at,
                absolute_expires_at=fixed_expires_at,
                has_warranty=has_warranty,
                warranty_days=normalized_warranty_days,
                warranty_hours=normalized_warranty_hours,
                pool_type="normal",
                reusable_by_seat=False,
                valid_hours_after_redeem=normalized_valid_hours,
                valid_until_at=fixed_expires_at,
                seat_type=seat_type,
                product_id=product_id,
                workspace_policy_json=linked_product.workspace_policy_json if linked_product else None,
                delivery_mode_snapshot=("json" if str(delivery_mode_snapshot).lower() == "json" else "invite"),
            )

            if multi_account_config is not None:
                multi_account_warranty_service.configure_card(redemption_code, **multi_account_config)
                normalized_start_mode = (VALIDITY_START_GENERATION if redemption_code.warranty_start_mode == "creation" else VALIDITY_START_REDEEM)
                timer_starts_at = redemption_code.warranty_started_at
                fixed_expires_at = redemption_code.warranty_deadline
            apply_card_deadline(redemption_code, product_deadline)
            db_session.add(redemption_code)
            await db_session.commit()

            logger.info(f"生成兑换码成功: {code}")

            return {
                "success": True,
                "code": code,
                "created_cards": [{"id": redemption_code.id, "code": code}],
                "validity_start_mode": "fixed" if product_deadline else normalized_start_mode,
                "timing_buffer_minutes": normalized_buffer_minutes,
                "seat_type": seat_type,
                "timer_starts_at": to_app_timezone_iso(timer_starts_at),
                "valid_until_at": to_app_timezone_iso(product_deadline or fixed_expires_at),
                "message": f"兑换码生成成功: {code}",
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("生成兑换码失败")
            return {
                "success": False,
                "code": None,
                "message": None,
                "error": "生成兑换码失败，请稍后重试"
            }

    async def generate_code_batch(
        self,
        db_session: AsyncSession,
        count: int,
        expires_days: Optional[int] = None,
        has_warranty: bool = False,
        warranty_days: int = 30,
        pool_type: str = "normal",
        reusable_by_seat: bool = False,
        valid_hours_after_use: Optional[int] = None,
        warranty_hours: Optional[int] = None,
        validity_start_mode: str = VALIDITY_START_REDEEM,
        timing_buffer_minutes: int = 0,
        seat_type: str = "standard",
        product_id: Optional[int] = None,
        delivery_mode_snapshot: str = "invite",
        multi_account_config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        批量生成兑换码

        Args:
            db_session: 数据库会话
            count: 生成数量
            expires_days: 有效期天数 (可选)
            has_warranty: 是否为质保兑换码 (默认 False)

        Returns:
            结果字典,包含 success, codes, total, message, error
        """
        try:
            if reusable_by_seat:
                return {"success": False, "error": "旧席位复用模式已替换，请提供完整多账号质保配置"}
            linked_product = None
            if product_id is not None:
                linked_product = await db_session.get(CardProduct, product_id)
                if linked_product is not None and linked_product.redemption_policy == "multi_account":
                    return {"success": False, "error": "多账号商品必须通过代理采购发卡，不能从普通生成入口绕过订单"}
            from app.services.product_expiry import require_sale_open, apply_card_deadline
            try:
                product_deadline = require_sale_open(linked_product)
            except ValueError as exc:
                return {"success": False, "error": str(exc)}
            if product_deadline:
                valid_hours_after_use = expires_days = None
                validity_start_mode, timing_buffer_minutes = VALIDITY_START_REDEEM, 0
                has_warranty, warranty_hours, warranty_days = bool(linked_product.has_warranty), None, 0
            if multi_account_config is not None:
                from app.services.multi_account_warranty import multi_account_warranty_service
                probe = RedemptionCode(created_at=get_now(), pool_type=pool_type,
                    seat_type=seat_type, product_id=product_id, delivery_mode_snapshot=delivery_mode_snapshot)
                try:
                    multi_account_warranty_service.configure_card(probe, **multi_account_config)
                except ValueError as exc:
                    return {"success": False, "error": str(exc)}
                has_warranty = True
                warranty_hours = multi_account_config["warranty_duration_hours"]
                valid_hours_after_use = None
                validity_start_mode = VALIDITY_START_REDEEM
                timing_buffer_minutes = 0
                expires_days = None
            seat_type = str(seat_type or "standard").strip().lower()
            if seat_type not in {"standard", "premium"}:
                return {
                    "success": False,
                    "codes": [],
                    "total": 0,
                    "message": None,
                    "error": "兑换席位类型必须是标准席位或高级席位",
                }

            # 规范化"兑换后有效时长(小时)"
            try:
                normalized_valid_hours = self._normalize_valid_hours_after_redeem(valid_hours_after_use)
            except ValueError as exc:
                return {
                    "success": False,
                    "codes": [],
                    "total": 0,
                    "message": None,
                    "error": str(exc),
                }
            if normalized_valid_hours == 0:
                normalized_valid_hours = None
            try:
                normalized_start_mode = self._normalize_validity_start_mode(validity_start_mode)
                normalized_buffer_minutes = self._normalize_timing_buffer_minutes(
                    timing_buffer_minutes
                )
            except ValueError as exc:
                return {
                    "success": False, "codes": [], "total": 0,
                    "message": None, "error": str(exc),
                }
            if normalized_start_mode == VALIDITY_START_GENERATION and not normalized_valid_hours:
                return {
                    "success": False, "codes": [], "total": 0,
                    "message": None,
                    "error": "选择创建后计时后，必须填写卡密有效时长",
                }
            normalized_warranty_hours = (
                normalize_warranty_hours(warranty_hours) if has_warranty else None
            )
            normalized_warranty_days = (
                0 if product_deadline else (compatible_warranty_days(normalized_warranty_hours)
                if normalized_warranty_hours is not None
                else normalize_warranty_days(warranty_days))
            )

            if count <= 0 or count > 1000:
                return {
                    "success": False,
                    "codes": [],
                    "total": 0,
                    "message": None,
                    "error": "生成数量必须在 1-1000 之间"
                }

            if pool_type != "normal":
                return {
                    "success": False,
                    "codes": [],
                    "total": 0,
                    "message": None,
                    "error": "福利兑换功能已退役，不能生成福利兑换码",
                }

            # 计算过期时间
            created_at = get_now()
            expires_at = None
            if expires_days:
                expires_at = created_at + timedelta(days=expires_days)
            timer_starts_at = (
                created_at + timedelta(minutes=normalized_buffer_minutes)
                if normalized_start_mode == VALIDITY_START_GENERATION
                else None
            )
            fixed_expires_at = (
                timer_starts_at + timedelta(hours=normalized_valid_hours)
                if normalized_start_mode == VALIDITY_START_GENERATION
                else None
            )

            # 批量生成兑换码
            codes = []
            for i in range(count):
                # 生成唯一兑换码
                max_attempts = 10
                for _ in range(max_attempts):
                    code = self._generate_random_code()

                    # 检查是否已存在 (包括本次批量生成的)
                    if code not in codes:
                        stmt = select(RedemptionCode).where(RedemptionCode.code == code)
                        result = await db_session.execute(stmt)
                        existing = result.scalar_one_or_none()

                        if not existing:
                            codes.append(code)
                            break
                else:
                    logger.warning(f"生成第 {i+1} 个兑换码失败")
                    continue

            # 批量插入数据库
            created_cards = []
            for code in codes:
                redemption_code = RedemptionCode(
                    code=code,
                    status="unused",
                    created_at=created_at,
                    expires_at=expires_at,
                    available_at=timer_starts_at,
                    absolute_expires_at=fixed_expires_at,
                    has_warranty=has_warranty,
                    warranty_days=normalized_warranty_days,
                    warranty_hours=normalized_warranty_hours,
                    pool_type="normal",
                    reusable_by_seat=False,
                    valid_hours_after_redeem=normalized_valid_hours,
                    valid_until_at=fixed_expires_at,
                    seat_type=seat_type,
                    product_id=product_id,
                    workspace_policy_json=linked_product.workspace_policy_json if linked_product else None,
                    delivery_mode_snapshot=("json" if str(delivery_mode_snapshot).lower() == "json" else "invite"),
                )
                if multi_account_config is not None:
                    multi_account_warranty_service.configure_card(redemption_code, **multi_account_config)
                apply_card_deadline(redemption_code, product_deadline)
                db_session.add(redemption_code)
                created_cards.append(redemption_code)

            await db_session.commit()

            if multi_account_config is not None and codes:
                normalized_start_mode = (VALIDITY_START_GENERATION if redemption_code.warranty_start_mode == "creation" else VALIDITY_START_REDEEM)
                timer_starts_at = redemption_code.warranty_started_at
                fixed_expires_at = redemption_code.warranty_deadline

            logger.info(f"批量生成兑换码成功: {len(codes)} 个")

            return {
                "success": True,
                "codes": codes,
                "created_cards": [{"id": card.id, "code": card.code} for card in created_cards],
                "total": len(codes),
                "validity_start_mode": "fixed" if product_deadline else normalized_start_mode,
                "timing_buffer_minutes": normalized_buffer_minutes,
                "seat_type": seat_type,
                "timer_starts_at": to_app_timezone_iso(timer_starts_at),
                "valid_until_at": to_app_timezone_iso(product_deadline or fixed_expires_at),
                "message": f"成功生成 {len(codes)} 个兑换码",
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("批量生成兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "message": None,
                "error": "批量生成兑换码失败，请稍后重试"
            }

    async def validate_code(
        self,
        code: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        验证兑换码

        Args:
            code: 兑换码
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, valid, reason, redemption_code, error
        """
        try:
            # 福利 settings 即使迁移尚未执行也只能命中退役 guard，绝不恢复正向兑换。
            welfare_code = (await settings_service.get_setting(
                db_session,
                "welfare_common_code",
                "",
                use_cache=False,
            ) or "").strip()
            if welfare_code and code == welfare_code:
                return {
                    "success": True,
                    "valid": False,
                    "reason": "福利兑换功能已退役，该兑换码永久无效",
                    "redemption_code": None,
                    "error": None,
                }

            # 查询落库兑换码。
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            if not redemption_code:
                return {
                    "success": True,
                    "valid": False,
                    "reason": "兑换码不存在",
                    "redemption_code": None,
                    "error": None
                }

            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": True, "valid": False, "redemption_code": None,
                        "reason": "请验证卡码后使用多账号质保的新增或换绑确认入口", "error": None}

            # 旧福利码永久失效。
            if redemption_code.pool_type == "welfare":
                self._sync_code_status_fields(redemption_code)
                await db_session.flush()
                return {
                    "success": True,
                    "valid": False,
                    "reason": "福利兑换功能已退役，该兑换码永久无效",
                    "redemption_code": None,
                    "error": None,
                }

            if redemption_code.reusable_by_seat:
                return {"success": True, "valid": False, "redemption_code": None,
                        "reason": "旧席位复用码需要完成多账号规则迁移后才能兑换", "error": None}

            allocation_status = await db_session.scalar(
                select(AgentCodeAllocation.status).where(
                    AgentCodeAllocation.redemption_code_id == redemption_code.id,
                ).limit(1)
            )
            if allocation_status is not None and allocation_status != "allocated":
                if allocation_status == "expired_unredeemed":
                    reason = "代理订单卡已过期未兑换"
                elif allocation_status == "voided":
                    reason = "代理订单卡已作废"
                else:
                    reason = "代理订单卡已消费，不能重复兑换"
                return {
                    "success": True,
                    "valid": False,
                    "reason": reason,
                    "redemption_code": None,
                    "error": None,
                }

            # 先按当前时间同步状态（含时效卡密使用后到期判定），
            # 再做状态白名单校验，确保到期瞬间即被拒绝而不是依赖上一次扫描。
            warranty_already_expired = bool(
                redemption_code.has_warranty
                and redemption_code.warranty_expires_at
                and redemption_code.warranty_expires_at < get_now()
                and redemption_code.used_at
            )
            status_changed = self._sync_code_status_fields(redemption_code)
            if status_changed:
                await db_session.flush()

            allowed_statuses = ["unused", "warranty_active"]
            if redemption_code.has_warranty:
                allowed_statuses.append("used")

            if redemption_code.status not in allowed_statuses:
                status_text = "已过期" if redemption_code.status == "expired" else redemption_code.status
                if warranty_already_expired:
                    reason = "质保已过期"
                elif redemption_code.status == "used":
                    reason = "兑换码已被使用"
                elif redemption_code.status == "expired":
                    reason = self._expired_code_reason(redemption_code)
                else:
                    reason = f"兑换码{status_text}"
                return {
                    "success": True,
                    "valid": False,
                    "reason": reason,
                    "redemption_code": None,
                    "error": None
                }

            # available_at is the fixed timer start for order-reserved cards,
            # not a delivery or redemption gate. The card remains redeemable
            # throughout its configured buffer window.

            status_changed = self._sync_code_status_fields(redemption_code)
            if status_changed:
                await db_session.flush()

            # 4. 检查质保是否已过期（针对已使用的质保码）
            if redemption_code.status == "expired" and redemption_code.used_at:
                redemption_code.status = "expired"
                return {
                    "success": True,
                    "valid": False,
                    "reason": "质保已过期",
                    "redemption_code": None,
                    "error": None
                }

            # 5. 检查是否过期 (仅针对未使用的兑换码执行首次激活截止时间检查)
            if redemption_code.status == "expired" and not redemption_code.used_at:
                return {
                    "success": True,
                    "valid": False,
                    "reason": self._expired_code_reason(redemption_code),
                    "redemption_code": None,
                    "error": None
                }

            # 6. 验证通过
            return {
                "success": True,
                "valid": True,
                "reason": "兑换码有效",
                "redemption_code": {
                    "id": redemption_code.id,
                    "code": redemption_code.code,
                    "status": redemption_code.status,
                    "expires_at": redemption_code.expires_at.isoformat() if redemption_code.expires_at else None,
                    "available_at": redemption_code.available_at.isoformat() if redemption_code.available_at else None,
                    "absolute_expires_at": redemption_code.absolute_expires_at.isoformat() if redemption_code.absolute_expires_at else None,
                    "fixed_expires_at": to_app_timezone_iso(redemption_code.fixed_expires_at),
                    "valid_hours_after_redeem": redemption_code.valid_hours_after_redeem,
                    "created_at": redemption_code.created_at.isoformat() if redemption_code.created_at else None,
                    "has_warranty": redemption_code.has_warranty,
                    "warranty_days": redemption_code.warranty_days,
                    "warranty_hours": getattr(redemption_code, "warranty_hours", None),
                    "seat_type": getattr(redemption_code, "seat_type", "standard") or "standard",
                    "allowed_team_ids": allowed_team_ids(workspace_policy_from_code(redemption_code)),
                    "pool_type": redemption_code.pool_type or "normal",
                    "redemption_policy": redemption_code.redemption_policy or "standard"
                    ,"delivery_mode": getattr(redemption_code, "delivery_mode_snapshot", "invite") or "invite"
                    ,"product_id": redemption_code.product_id
                },
                "error": None
            }

        except Exception:
            logger.exception("验证兑换码失败")
            return {
                "success": False,
                "valid": False,
                "reason": None,
                "redemption_code": None,
                "error": "验证兑换码失败，请稍后重试"
            }

    async def use_code(
        self,
        code: str,
        email: str,
        team_id: int,
        account_id: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        使用兑换码

        Args:
            code: 兑换码
            email: 使用者邮箱
            team_id: Team ID
            account_id: Account ID
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 1. 验证兑换码
            validate_result = await self.validate_code(code, db_session)

            if not validate_result["success"]:
                return {
                    "success": False,
                    "message": None,
                    "error": validate_result["error"]
                }

            if not validate_result["valid"]:
                return {
                    "success": False,
                    "message": None,
                    "error": validate_result["reason"]
                }

            # 2. 更新兑换码状态
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            redemption_code.status = "used"
            redemption_code.used_by_email = email
            redemption_code.used_team_id = team_id
            redemption_code.used_at = get_now()

            # 3. 创建使用记录
            redemption_record = RedemptionRecord(
                email=email,
                code=code,
                team_id=team_id,
                account_id=account_id
            )

            db_session.add(redemption_record)
            await db_session.commit()

            logger.info(f"使用兑换码成功: {code} -> {email}")

            return {
                "success": True,
                "message": "兑换码使用成功",
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("使用兑换码失败")
            return {
                "success": False,
                "message": None,
                "error": "使用兑换码失败，请稍后重试"
            }

    async def get_all_codes(
        self,
        db_session: AsyncSession,
        page: int = 1,
        per_page: int = 50,
        search: Optional[str] = None,
        status: Optional[str] = None,
        pool_type: Optional[str] = "normal",
        *, code_id: Optional[int] = None, product_id: Optional[int] = None,
        display_status: Optional[str] = None, redemption_policy: Optional[str] = None,
        seat_type: Optional[str] = None, delivery_mode: Optional[str] = None,
        start_date: Optional[str] = None, end_date: Optional[str] = None,
        created_by_agent_id: Optional[int] = None,
        sort: Optional[str] = None, order: str = "desc",
        include_warranty_detail: bool = True,
    ) -> Dict[str, Any]:
        """
        获取所有兑换码

        Args:
            db_session: 数据库会话
            page: 页码
            per_page: 每页数量
            search: 搜索关键词 (兑换码或邮箱)
            status: 状态筛选

        Returns:
            结果字典,包含 success, codes, total, total_pages, current_page, error
        """
        try:
            # 普通池包括普通卡与新的多账号质保卡；旧福利不进入该列表。
            normal_code_filters = [RedemptionCode.pool_type == "normal"]
            count_stmt = select(func.count(RedemptionCode.id)).where(*normal_code_filters)
            stmt = (
                select(RedemptionCode)
                .where(*normal_code_filters)
                .order_by(RedemptionCode.created_at.desc())
            )

            # 2. 如果提供了筛选条件,添加过滤条件
            filters = []
            if search:
                filters.append(or_(
                    RedemptionCode.code.icontains(search.strip(), autoescape=True),
                    RedemptionCode.used_by_email.icontains(search.strip(), autoescape=True)
                ))
            
            if status:
                effective_status = self._effective_status_expression()
                if status == "refunded":
                    filters.append(self._refunded_expression())
                elif status == "destroyed":
                    filters.extend((effective_status == status, ~self._refunded_expression()))
                elif status == 'used':
                    # "已使用" 在查询中通常指窄义的 used, 但如果要包含质保中, 逻辑如下
                    filters.append(effective_status.in_(['used', 'warranty_active']))
                else:
                    filters.append(effective_status == status)
            for value, column in ((code_id, RedemptionCode.id), (product_id, RedemptionCode.product_id),
                (redemption_policy, RedemptionCode.redemption_policy), (seat_type, RedemptionCode.seat_type),
                (delivery_mode, RedemptionCode.delivery_mode_snapshot), (created_by_agent_id, RedemptionCode.created_by_agent_id)):
                if value is not None and value != "":
                    filters.append(column == value)
            if display_status:
                filters.append(self._display_status_expression() == display_status)
            filters.extend(date_filters(RedemptionCode.created_at, start_date, end_date))
            
            if filters:
                count_stmt = count_stmt.where(and_(*filters))
                stmt = stmt.where(and_(*filters))

            stmt = ordered(stmt, {"id": RedemptionCode.id, "code": RedemptionCode.code,
                "created_at": RedemptionCode.created_at, "used_at": RedemptionCode.used_at,
                "expires_at": RedemptionCode.expires_at}, sort, order)

            # 3. 获取总数
            count_result = await db_session.execute(count_stmt)
            total = count_result.scalar() or 0
            now = get_now()
            has_usage = case(
                (RedemptionCode.delivery_mode_snapshot == "json", select(CredentialDeliveryRecord.id)
                    .where(CredentialDeliveryRecord.redemption_code_id == RedemptionCode.id)
                    .correlate(RedemptionCode).exists()),
                else_=select(RedemptionRecord.id).where(RedemptionRecord.code == RedemptionCode.code)
                    .correlate(RedemptionCode).exists(),
            )
            still_valid = and_(
                self._effective_status_expression() == "unused",
                or_(RedemptionCode.fixed_expires_at.is_(None), RedemptionCode.fixed_expires_at > now),
                or_(RedemptionCode.redemption_policy != "multi_account", and_(
                    RedemptionCode.warranty_state.in_(("inactive", "active")),
                    or_(RedemptionCode.warranty_deadline.is_(None), RedemptionCode.warranty_deadline > now),
                    or_(RedemptionCode.warranty_started_at.is_not(None),
                        RedemptionCode.activation_deadline.is_(None), RedemptionCode.activation_deadline > now),
                )),
            )
            category = case(
                (self._refunded_expression(), "refunded"),
                (or_(RedemptionCode.used_at.is_not(None),
                     RedemptionCode.used_redemptions > 0, has_usage), "used"),
                (still_valid, "unused"),
                else_="invalid",
            )
            counts = dict((await db_session.execute(select(category, func.count(RedemptionCode.id))
                .where(*normal_code_filters, *filters).group_by(category))).all())
            list_stats = {key: int(counts.get(key, 0)) for key in ("used", "refunded", "unused", "invalid")}
            list_stats.update(total=int(total), scope="filtered")

            # 4. 计算分页
            import math
            total_pages = math.ceil(total / per_page) if total > 0 else 1
            if page < 1:
                page = 1
            if page > total_pages and total_pages > 0:
                page = total_pages
            
            offset = (page - 1) * per_page

            # 5. 查询分页数据
            stmt = stmt.limit(per_page).offset(offset)
            result = await db_session.execute(stmt)
            # Project only this page; GET must not mutate or commit live cards.
            codes = [
                RedemptionCode(**{column.key: getattr(row, column.key) for column in RedemptionCode.__table__.columns})
                for row in result.scalars().all()
            ]
            for code in codes:
                self._sync_code_status_fields(code)
            from app.services.card_listing import warranty_summaries
            summaries = await warranty_summaries(db_session, codes) if not include_warranty_detail else {}

            from app.utils.card_usage import ordinary_card_usage
            ordinary_usage = await ordinary_card_usage(db_session, codes)
            record_counts: Dict[str, int] = {}
            usage_starts = {}
            usage_counts: Dict[int, int] = {}
            json_delivery_ids: Dict[int, int] = {}
            allocation_statuses: Dict[int, str] = {}
            allocation_details: Dict[int, Dict[str, Any]] = {}
            reservation_statuses: Dict[int, str] = {}
            reservation_details: Dict[int, Dict[str, Any]] = {}
            record_teams: Dict[str, list[Dict[str, Any]]] = {}
            product_names: Dict[int, str] = {}
            creator_accounts: Dict[int, Dict[str, Any]] = {}
            refunded_ids = set()
            if codes:
                code_values = [code.code for code in codes]
                code_ids = [int(code.id) for code in codes]
                refunded_ids = set((await db_session.scalars(
                    select(RedemptionCode.id).where(
                        RedemptionCode.id.in_(code_ids), self._refunded_expression())
                )).all())
                record_count_result = await db_session.execute(
                    select(
                        RedemptionRecord.code, func.count(RedemptionRecord.id),
                        func.min(case((RedemptionRecord.status == "active", RedemptionRecord.redeemed_at))),
                        func.max(case((RedemptionRecord.status == "active", RedemptionRecord.redeemed_at))),
                        func.min(case((RedemptionRecord.status.in_(("active", "revoked", "expired")), RedemptionRecord.redeemed_at))),
                    )
                    .where(RedemptionRecord.code.in_(code_values))
                    .group_by(RedemptionRecord.code)
                )
                record_summaries = record_count_result.all()
                record_counts = {
                    record_code: int(record_total or 0)
                    for record_code, record_total, _first, _latest, _history in record_summaries
                }
                usage_starts = {record_code: (first, latest, history)
                                for record_code, _total, first, latest, history in record_summaries}
                record_team_rows = (
                    await db_session.execute(
                        select(
                            RedemptionRecord.code,
                            RedemptionRecord.team_id,
                            Team.team_name,
                        )
                        .outerjoin(Team, Team.id == RedemptionRecord.team_id)
                        .where(RedemptionRecord.code.in_(code_values))
                        .order_by(RedemptionRecord.redeemed_at.desc(), RedemptionRecord.id.desc())
                    )
                ).all()
                for record_code, record_team_id, team_name in record_team_rows:
                    record_teams.setdefault(str(record_code), []).append(
                        {
                            "team_id": int(record_team_id) if record_team_id is not None else None,
                            "team_name": team_name,
                        }
                    )
                json_rows = (await db_session.execute(
                    select(CredentialDeliveryRecord.redemption_code_id, func.max(CredentialDeliveryRecord.id),
                           func.count(CredentialDeliveryRecord.id))
                    .join(CredentialAsset, CredentialAsset.id == CredentialDeliveryRecord.asset_id)
                    .where(CredentialDeliveryRecord.redemption_code_id.in_(code_ids))
                    .group_by(CredentialDeliveryRecord.redemption_code_id)
                )).all()
                json_delivery_ids = {card_id: delivery_id for card_id, delivery_id, _count in json_rows}
                json_counts = {card_id: count for card_id, _delivery_id, count in json_rows}
                usage_counts = {code.id: (json_counts.get(code.id, 0) if code.delivery_mode_snapshot == "json"
                                         else record_counts.get(code.code, 0)) for code in codes}
                allocation_ids = (await db_session.execute(
                    select(
                        AgentCodeAllocation.redemption_code_id,
                        AgentCodeAllocation.status,
                        AgentCodeAllocation.id,
                        AgentOrderItem.order_id,
                    )
                    .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
                    .where(AgentCodeAllocation.redemption_code_id.in_(code_ids))
                )).all()
                allocation_statuses = {
                    int(code_id): str(status or "")
                    for code_id, status, _allocation_id, _order_id in allocation_ids
                    if code_id is not None
                }
                allocation_details = {
                    int(code_id): {
                        "status": str(status or ""),
                        "allocation_id": int(allocation_id),
                        "order_id": int(order_id),
                    }
                    for code_id, status, allocation_id, order_id in allocation_ids
                    if code_id is not None and allocation_id is not None and order_id is not None
                }
                reservation_ids = (await db_session.execute(
                    select(
                        SeatReservation.redemption_code_id,
                        SeatReservation.status,
                        SeatReservation.available_at,
                        SeatReservation.expires_at,
                        SeatReservation.reserved_at,
                        SeatReservation.team_id,
                    ).where(
                        SeatReservation.redemption_code_id.in_(code_ids)
                    )
                )).all()
                reservation_statuses = {
                    int(code_id): str(status or "")
                    for code_id, status, _available_at, _expires_at, _reserved_at, _team_id in reservation_ids
                    if code_id is not None
                }
                reservation_details = {
                    int(code_id): {
                        "status": str(status or ""),
                        "available_at": available_at,
                        "expires_at": expires_at,
                        "reserved_at": reserved_at,
                        "team_id": team_id,
                    }
                    for code_id, status, available_at, expires_at, reserved_at, team_id in reservation_ids
                    if code_id is not None
                }
                product_ids = {int(code.product_id) for code in codes if code.product_id is not None}
                if product_ids:
                    product_rows = (await db_session.execute(
                        select(CardProduct.id, CardProduct.name)
                        .where(CardProduct.id.in_(product_ids))
                    )).all()
                    product_names = {product_id: name for product_id, name in product_rows}
                creator_ids = {
                    int(code.created_by_agent_id)
                    for code in codes
                    if code.created_by_agent_id is not None
                }
                if creator_ids:
                    creator_rows = (await db_session.execute(
                        select(
                            Account.id,
                            Account.agent_no,
                            Account.username,
                            Account.email,
                            Account.display_name,
                            Account.role,
                        ).where(Account.id.in_(creator_ids))
                    )).all()
                    creator_accounts = {
                        int(account_id): {
                            "agent_no": agent_no,
                            "username": username,
                            "email": email,
                            "display_name": display_name,
                            "role": role,
                        }
                        for account_id, agent_no, username, email, display_name, role in creator_rows
                    }

            # 构建返回数据；与使用记录共用实际使用到期算法。
            from app.services.warranty import warranty_service

            usage_period_days = await warranty_service._get_auto_kick_usage_period_days(db_session)
            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            listing_now = get_now()
            code_list = []
            for code in codes:
                creator_id = (
                    int(code.created_by_agent_id)
                    if code.created_by_agent_id is not None
                    else None
                )
                creator = creator_accounts.get(creator_id) if creator_id is not None else None
                warranty_duration = warranty_duration_view(code)
                usage_expiry = getattr(code, "absolute_expires_at", None)
                reservation = reservation_details.get(int(code.id), {})
                reservation_expiry = reservation.get("expires_at")
                if usage_expiry is None and reservation_expiry is not None:
                    usage_expiry = reservation_expiry
                if usage_expiry is None and code.used_at:
                    if code.valid_until_at:
                        usage_expiry = code.valid_until_at
                    elif code.has_warranty and code.warranty_expires_at:
                        usage_expiry = code.warranty_expires_at
                    else:
                        first, latest, history = usage_starts.get(code.code, (None, None, None))
                        start = (latest if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM else first)
                        start = start or code.used_at or history
                        if start:
                            usage_expiry = start + timedelta(hours=warranty_service._get_total_usage_hours_for_code(
                                code, usage_period_days))
                if code.fixed_expires_at:
                    validity_start_mode = "fixed"
                elif reservation or (allocation_details.get(int(code.id)) and getattr(code, "absolute_expires_at", None)):
                    validity_start_mode = "order"
                elif getattr(code, "absolute_expires_at", None):
                    validity_start_mode = VALIDITY_START_GENERATION
                else:
                    validity_start_mode = VALIDITY_START_REDEEM
                record_count = int(record_counts.get(code.code, 0) or 0)
                team_history = record_teams.get(code.code, [])
                team_ids = list(dict.fromkeys(
                    item["team_id"] for item in team_history if item.get("team_id") is not None
                ))
                team_names = list(dict.fromkeys(
                    str(item["team_name"]).strip()
                    for item in team_history
                    if str(item.get("team_name") or "").strip()
                ))
                usage_count = int(usage_counts.get(int(code.id), 0) or 0)
                reservation_status = reservation_statuses.get(int(code.id), "")
                allocation_status = allocation_statuses.get(int(code.id), "")
                allocation = allocation_details.get(int(code.id), {})
                timer_start_at = (
                    getattr(code, "available_at", None)
                    or reservation.get("available_at")
                    or reservation.get("reserved_at")
                )
                if reservation_status == "reserved":
                    # 订单锁定仍显示为占用，普通交付卡则保持“未使用”。
                    display_status = "reserved"
                    display_status_label = "占用未兑换"
                elif allocation_status == "allocated" and code.used_at is None:
                    # 交付只是库存归属，不是兑换码生命周期状态；对外状态
                    # 仍应保持“未使用”，避免已交付卡被误统计为另一种状态。
                    display_status = "unused"
                    display_status_label = "未使用"
                elif code.used_at is not None and usage_count == 0:
                    # Preserve the raw code status for compatibility, but
                    # make the broken relationship explicit to administrators.
                    display_status = "usage_missing"
                    display_status_label = "使用记录缺失"
                else:
                    display_status = code.status
                    display_status_label = {
                        "unused": "未使用",
                        "used": "已使用",
                        "warranty_active": "质保中",
                        "expired": "已过期",
                        "refunded": "已退款",
                        "destroyed": "已销毁",
                    }.get(code.status, str(code.status or "未知"))
                is_terminal = code.status in {"expired", "destroyed"}
                has_order_link = bool(allocation_status or reservation_status)
                if has_order_link and is_terminal:
                    delete_action = "archive"
                    delete_action_label = "归档"
                    delete_action_reason = "订单和账本历史会保留，只从兑换码管理列表移除"
                elif has_order_link and allocation_status == "allocated" and code.used_at is None:
                    delete_action = "refund"
                    delete_action_label = "退此卡"
                    delete_action_reason = "代理订单卡需先单卡退款，系统会同步作废卡密并释放席位"
                elif record_count > 0 and not is_terminal:
                    delete_action = "withdraw"
                    delete_action_label = "撤回记录"
                    delete_action_reason = "卡密仍有关联使用记录，请先撤回或销毁使用记录"
                elif not has_order_link and (record_count == 0 or is_terminal):
                    delete_action = "delete"
                    delete_action_label = "删除"
                    delete_action_reason = "该卡密可直接删除"
                else:
                    delete_action = "blocked"
                    delete_action_label = "有关联"
                    delete_action_reason = "关联订单尚未终结，不能直接删除"
                can_destroy = code.status != "destroyed"
                if has_order_link and allocation_status == "allocated" and code.used_at is None:
                    destroy_action_reason = "销毁后自动单卡退款，并释放该订单锁定的席位"
                elif record_count > 0 or code.used_by_email:
                    destroy_action_reason = "先撤回邀请或踢出对应成员，再销毁卡密和关闭记录"
                elif is_terminal:
                    destroy_action_reason = "将卡密统一收敛为已销毁状态"
                else:
                    destroy_action_reason = "销毁后该卡密立即失效"
                multi_snapshot = None
                if getattr(code, "redemption_policy", "standard") == "multi_account":
                    from app.services.multi_account_warranty import multi_account_warranty_service
                    multi_snapshot = (
                        await multi_account_warranty_service.snapshot(db_session, code)
                        if include_warranty_detail else summaries[code.id]
                    )
                    usage_expiry = code.warranty_deadline
                    timer_start_at = code.warranty_started_at
                    validity_start_mode = ("fixed" if code.fixed_expires_at else VALIDITY_START_GENERATION if code.warranty_start_mode == "creation" else VALIDITY_START_REDEEM)
                    display_status = code.warranty_state
                    display_status_label = {"inactive": "待首次兑换", "active": "有效", "closing": "清退中", "destroyed": "已销毁", "migration_required": "待迁移配置"}.get(display_status, display_status)
                    can_destroy = code.warranty_state != "destroyed"
                    delete_action, delete_action_label = "blocked", "保留历史"
                    delete_action_reason = "多账号质保卡通过整卡销毁解除授权并保留历史"
                    destroy_action_reason = "立即停止授权，逐项解除本卡绑定并展示清退进度"
                if code.id in refunded_ids:
                    display_status, display_status_label = "refunded", "已退款"
                code_list.append({
                    **ordinary_usage.get(code.id, {}),
                    "id": code.id,
                    "code": code.code,
                    "product_id": code.product_id,
                    "fixed_expires_at": to_app_timezone_iso(code.fixed_expires_at),
                    "product_name": product_names.get(code.product_id) or (
                        f"历史商品 #{code.product_id}" if code.product_id else "独立卡密"),
                    "delivery_mode": code.delivery_mode_snapshot or "invite",
                    "status": code.status,
                    "redemption_policy": code.redemption_policy or "standard",
                    "warranty": multi_snapshot,
                    "display_status": display_status,
                    "display_status_label": display_status_label,
                    "usage_record_count": usage_count,
                    "json_delivery_id": json_delivery_ids.get(int(code.id)) if code.delivery_mode_snapshot == "json" else None,
                    "allocation_status": allocation_status or None,
                    "allocation_id": allocation.get("allocation_id"),
                    "agent_order_id": allocation.get("order_id"),
                    "reservation_status": reservation_status or None,
                    "reservation_team_id": reservation.get("team_id"),
                    "timer_status": (
                        "buffering"
                        if timer_start_at and timer_start_at > listing_now
                        else "running"
                        if usage_expiry and usage_expiry > listing_now
                        else "finished"
                        if usage_expiry
                        else "on_redeem"
                        if validity_start_mode == VALIDITY_START_REDEEM
                        else "not_configured"
                    ),
                    "timer_status_label": (
                        "缓冲中"
                        if timer_start_at and timer_start_at > listing_now
                        else "计时中"
                        if usage_expiry and usage_expiry > listing_now
                        else "已结束"
                        if usage_expiry
                        else "兑换后开始"
                        if validity_start_mode == VALIDITY_START_REDEEM
                        else "未配置计时"
                    ),
                    "created_at": to_app_timezone_iso(code.created_at),
                    "created_by_agent_id": creator_id,
                    "creator_type": "agent" if creator_id is not None else "admin",
                    "creator_label": (
                        str(
                            creator.get("display_name")
                            or creator.get("username")
                            or creator.get("email")
                        )
                        if creator
                        else "代理账号" if creator_id is not None else "管理员"
                    ),
                    "creator_reference": (
                        str(creator.get("agent_no") or creator.get("email") or f"ID {creator_id}")
                        if creator
                        else f"ID {creator_id}" if creator_id is not None else None
                    ),
                    # 新命名用于前后台统一；保留旧别名兼容导出/旧调用方。
                    "redeem_deadline_at": to_app_timezone_iso(code.expires_at),
                    "expires_at": to_app_timezone_iso(code.expires_at),
                    "used_by_email": code.used_by_email,
                    "used_team_id": code.used_team_id,
                    "used_team_name": (
                        team_names[0]
                        if team_names
                        else None
                    ),
                    "used_team_ids": team_ids,
                    "used_team_names": team_names,
                    "team_history": team_history,
                    "used_at": to_app_timezone_iso(code.used_at),
                    "has_warranty": code.has_warranty,
                    "warranty_days": code.warranty_days,
                    "warranty_hours": getattr(code, "warranty_hours", None),
                    "warranty_duration_value": warranty_duration["value"],
                    "warranty_duration_unit": warranty_duration["unit"],
                    "warranty_duration_label": warranty_duration["label"],
                    "seat_type": getattr(code, "seat_type", "standard") or "standard",
                    "seat_type_label": "高级席位" if getattr(code, "seat_type", "standard") == "premium" else "标准席位",
                    "extension_days": int(getattr(code, "extension_days", 0) or 0),
                    "warranty_expires_at": to_app_timezone_iso(code.warranty_expires_at),
                    "valid_hours_after_redeem": getattr(code, "valid_hours_after_redeem", None),
                    "validity_start_mode": validity_start_mode,
                    "timing_buffer_minutes": (
                        self._timing_buffer_minutes(code)
                        if validity_start_mode == VALIDITY_START_GENERATION
                        else 0
                    ),
                    "timer_starts_at": to_app_timezone_iso(
                        (timer_start_at or code.created_at)
                        if validity_start_mode == VALIDITY_START_GENERATION
                        else timer_start_at
                    ),
                    "usage_expires_at": to_app_timezone_iso(usage_expiry),
                    "valid_until_at": to_app_timezone_iso(usage_expiry),
                    "can_delete": delete_action in {"delete", "archive"},
                    "can_destroy": can_destroy,
                    "destroy_action_reason": destroy_action_reason,
                    "delete_action": delete_action,
                    "delete_action_label": delete_action_label,
                    "delete_action_reason": delete_action_reason,
                })

            logger.info(f"获取所有兑换码成功: 第 {page} 页, 共 {len(code_list)} 个 / 总数 {total}")

            return {
                "success": True,
                "codes": code_list,
                "total": total,
                "total_pages": total_pages,
                "current_page": page,
                "list_stats": list_stats,
                "error": None
            }

        except HTTPException:
            raise
        except Exception:
            logger.exception("获取所有兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "error": "获取所有兑换码失败，请稍后重试"
            }

    async def get_unused_count(
        self,
        db_session: AsyncSession
    ) -> int:
        """
        获取未使用的兑换码数量
        """
        try:
            stmt = select(func.count(RedemptionCode.id)).where(RedemptionCode.status == "unused")
            result = await db_session.execute(stmt)
            return result.scalar() or 0
        except Exception as e:
            logger.error(f"获取未使用兑换码数量失败: {e}")
            return 0

    async def get_code_by_code(
        self,
        code: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        根据兑换码查询

        Args:
            code: 兑换码
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, code_info, error
        """
        try:
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            if not redemption_code:
                return {
                    "success": False,
                    "code_info": None,
                    "error": f"兑换码 {code} 不存在"
                }

            code_info = {
                "id": redemption_code.id,
                "code": redemption_code.code,
                "status": redemption_code.status,
                "created_at": redemption_code.created_at.isoformat() if redemption_code.created_at else None,
                "expires_at": redemption_code.expires_at.isoformat() if redemption_code.expires_at else None,
                "used_by_email": redemption_code.used_by_email,
                "used_team_id": redemption_code.used_team_id,
                "used_at": redemption_code.used_at.isoformat() if redemption_code.used_at else None,
                "seat_type": getattr(redemption_code, "seat_type", "standard") or "standard",
            }

            return {
                "success": True,
                "code_info": code_info,
                "error": None
            }

        except Exception:
            logger.exception("查询兑换码失败")
            return {
                "success": False,
                "code_info": None,
                "error": "查询兑换码失败，请稍后重试"
            }

    async def get_unused_codes(
        self,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        获取未使用的兑换码

        Args:
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, codes, total, error
        """
        try:
            stmt = select(RedemptionCode).where(
                RedemptionCode.status == "unused"
            ).order_by(RedemptionCode.created_at.desc())

            result = await db_session.execute(stmt)
            codes = result.scalars().all()

            # 构建返回数据
            code_list = []
            for code in codes:
                code_list.append({
                    "id": code.id,
                    "code": code.code,
                    "status": code.status,
                    "created_at": code.created_at.isoformat() if code.created_at else None,
                    "expires_at": code.expires_at.isoformat() if code.expires_at else None
                })

            return {
                "success": True,
                "codes": code_list,
                "total": len(code_list),
                "error": None
            }

        except Exception:
            logger.exception("获取未使用兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "error": "获取未使用兑换码失败，请稍后重试"
            }

    async def get_all_records(
        self,
        db_session: AsyncSession,
        email: Optional[str] = None,
        code: Optional[str] = None,
        team_id: Optional[int] = None,
        *, record_id: Optional[int] = None, status: Optional[str] = None,
        redemption_code_id: Optional[int] = None,
        product_id: Optional[int] = None, seat_type: Optional[str] = None,
        start_date: Optional[str] = None, end_date: Optional[str] = None,
        sort: Optional[str] = None, order: str = "desc",
        page: Optional[int] = None, per_page: int = 25,
    ) -> Dict[str, Any]:
        """
        获取所有兑换记录 (支持筛选)

        Args:
            db_session: 数据库会话
            email: 邮箱模糊搜索
            code: 兑换码模糊搜索
            team_id: Team ID 筛选

        Returns:
            结果字典,包含 success, records, total, error
        """
        try:
            stmt = select(RedemptionRecord, RedemptionCode, Team.team_name, CardProduct.name).outerjoin(
                RedemptionCode,
                RedemptionRecord.code == RedemptionCode.code,
            ).outerjoin(Team, Team.id == RedemptionRecord.team_id).outerjoin(
                CardProduct, CardProduct.id == RedemptionCode.product_id)
            
            # 添加筛选条件
            filters = []
            if email:
                filters.append(RedemptionRecord.email.icontains(email.strip(), autoescape=True))
            if code:
                filters.append(RedemptionRecord.code.icontains(code.strip(), autoescape=True))
            if team_id:
                filters.append(RedemptionRecord.team_id == team_id)
            if record_id:
                filters.append(RedemptionRecord.id == record_id)
            if redemption_code_id:
                filters.append(RedemptionCode.id == redemption_code_id)
            if status:
                filters.append(RedemptionRecord.status == status)
            if product_id:
                filters.append(RedemptionCode.product_id == product_id)
            if seat_type:
                filters.append(RedemptionRecord.seat_type == seat_type)
            filters.extend(date_filters(RedemptionRecord.redeemed_at, start_date, end_date))
                
            if filters:
                stmt = stmt.where(and_(*filters))
                
            source = stmt.subquery()
            now = get_now()
            today = now.replace(hour=0, minute=0, second=0, microsecond=0)
            counts = (await db_session.execute(select(
                func.count(),
                *[func.coalesce(func.sum(case((and_(source.c.redeemed_at >= since, source.c.redeemed_at <= now), 1), else_=0)), 0)
                  for since in (today, today - timedelta(days=today.weekday()), today.replace(day=1))],
            ).select_from(source))).one()
            total = int(counts[0])
            current_page = max(1, min(page or 1, max(1, (total + per_page - 1) // per_page)))
            stmt = ordered(stmt, {"id": RedemptionRecord.id, "team_id": RedemptionRecord.team_id,
                "email": RedemptionRecord.email, "redeemed_at": RedemptionRecord.redeemed_at,
                "revoked_at": RedemptionRecord.revoked_at}, sort, order, default="redeemed_at")
            if page is not None:
                stmt = stmt.offset((current_page - 1) * per_page).limit(per_page)
            
            result = await db_session.execute(stmt)
            rows = result.all()
            code_ids = [card.id for _, card, _, _ in rows if card is not None]
            order_links = {}
            if code_ids:
                links = (await db_session.execute(select(AgentCodeAllocation.redemption_code_id,
                    AgentOrderItem.order_id).join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
                    .where(AgentCodeAllocation.redemption_code_id.in_(code_ids))
                    .order_by(AgentCodeAllocation.id))).all()
                order_links = dict(links)

            # 构建返回数据；到期时间统一复用质保服务的实际使用期限算法。
            from app.services.warranty import warranty_service

            usage_period_days = await warranty_service._get_auto_kick_usage_period_days(db_session)
            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            record_list = []
            for record, redemption_code, team_name, product_name in rows:
                expires_at = None
                if redemption_code is not None:
                    expires_at = await warranty_service._resolve_display_expiry_date(
                        db_session,
                        redemption_code,
                        reference_record=record,
                        expiration_mode=expiration_mode,
                        usage_period_days=usage_period_days,
                    )
                record_list.append({
                    "id": record.id,
                    "email": record.email,
                    "code": record.code,
                    "team_id": record.team_id,
                    "team_name": team_name,
                    "redemption_code_id": redemption_code.id if redemption_code else None,
                    "product_id": redemption_code.product_id if redemption_code else None,
                    "product_name": product_name,
                    "seat_type": record.seat_type,
                    "redemption_policy": redemption_code.redemption_policy if redemption_code else None,
                    "order_id": order_links.get(redemption_code.id) if redemption_code else None,
                    "account_id": record.account_id,
                    "redeemed_at": to_app_timezone_iso(record.redeemed_at),
                    "usage_expires_at": to_app_timezone_iso(expires_at),
                    "valid_until_at": to_app_timezone_iso(expires_at),
                    "expires_at": to_app_timezone_iso(expires_at),
                    "status": record.status or "active",
                    "revoked_at": to_app_timezone_iso(record.revoked_at),
                    "revoke_reason": record.revoke_reason,
                })

            logger.info(f"获取所有兑换记录成功: 共 {len(record_list)} 条")

            return {
                "success": True,
                "records": record_list,
                "total": total,
                "current_page": current_page,
                "total_pages": max(1, (total + per_page - 1) // per_page),
                "stats": dict(zip(("total", "today", "this_week", "this_month"), map(int, counts))),
                "error": None
            }

        except HTTPException:
            raise
        except Exception:
            logger.exception("获取所有兑换记录失败")
            return {
                "success": False,
                "records": [],
                "total": 0,
                "error": "获取所有兑换记录失败，请稍后重试"
            }

    async def repair_missing_usage_record(
        self,
        code: str,
        db_session: AsyncSession,
        *,
        replacement_team_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Recover a missing RedemptionRecord only from matching audit evidence."""
        normalized_code = str(code or "").strip()
        try:
            redemption_code = (await db_session.execute(
                select(RedemptionCode)
                .where(RedemptionCode.code == normalized_code)
                .with_for_update()
            )).scalar_one_or_none()
            if redemption_code is not None and getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": False, "error": "多账号质保请通过专用操作核查，不能恢复旧记录或重置期限"}
            if redemption_code is None:
                return {"success": False, "error": "兑换码不存在"}

            existing = (await db_session.execute(
                select(RedemptionRecord)
                .where(RedemptionRecord.code == normalized_code)
                .order_by(RedemptionRecord.id.desc())
            )).scalars().first()
            if existing is not None:
                return {
                    "success": True,
                    "record_id": int(existing.id),
                    "team_id": int(existing.team_id),
                    "message": "使用记录已经存在，无需恢复",
                    "idempotent": True,
                    "error": None,
                }

            if (
                redemption_code.used_at is None
                or not redemption_code.used_by_email
            ):
                return {"success": False, "error": "兑换码没有完整的已使用状态，不能自动恢复"}

            window_start = redemption_code.used_at - timedelta(minutes=20)
            window_end = redemption_code.used_at + timedelta(minutes=20)
            evidence_rows = list((await db_session.execute(
                select(OperationLog)
                .where(
                    OperationLog.action.in_(("redemption.completed", "team.member.joined")),
                    OperationLog.result == "success",
                    func.lower(OperationLog.target_label) == redemption_code.used_by_email.lower(),
                    OperationLog.created_at >= window_start,
                    OperationLog.created_at <= window_end,
                )
                .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
            )).scalars().all())

            evidence = None
            evidence_team_id = None
            candidate_team_ids: list[int] = []
            for row in evidence_rows:
                try:
                    details = json.loads(row.details_json) if row.details_json else {}
                except (TypeError, ValueError):
                    details = {}
                candidate = details.get("team_id") if isinstance(details, dict) else None
                try:
                    candidate_id = int(candidate)
                except (TypeError, ValueError):
                    continue
                candidate_team_ids.append(candidate_id)
                if (
                    redemption_code.used_team_id
                    and candidate_id != int(redemption_code.used_team_id)
                    and row.action != "team.member.joined"
                ):
                    continue
                team_candidate = await db_session.get(Team, candidate_id)
                if team_candidate is not None:
                    mapping = (await db_session.execute(
                        select(TeamEmailMapping.id).where(
                            TeamEmailMapping.team_id == candidate_id,
                            func.lower(TeamEmailMapping.email) == redemption_code.used_by_email.lower(),
                        )
                    )).scalar_one_or_none()
                    if row.action == "team.member.joined" and mapping is None:
                        continue
                    evidence = row
                    evidence_team_id = candidate_id
                    break

            used_replacement = False
            if evidence is None and candidate_team_ids and replacement_team_id is not None:
                replacement = await db_session.get(Team, int(replacement_team_id))
                if replacement is not None and replacement.status != "deleted":
                    # An explicit replacement is only accepted when the old
                    # successful audit references a Team that has since been
                    # physically deleted. This repairs history after re-import
                    # without treating the member as currently occupying a seat.
                    missing_candidates = [
                        candidate for candidate in set(candidate_team_ids)
                        if await db_session.get(Team, candidate) is None
                    ]
                    if missing_candidates:
                        evidence = evidence_rows[0]
                        evidence_team_id = int(replacement.id)
                        used_replacement = True

            if evidence is None or evidence_team_id is None:
                candidates = ", ".join(f"Team #{value}" for value in sorted(set(candidate_team_ids)))
                suffix = f"（候选：{candidates}）" if candidates else ""
                return {"success": False, "error": f"没有找到与邮箱、时间和 Team 匹配的成功兑换日志{suffix}"}

            team = await db_session.get(Team, evidence_team_id)
            if team is None:
                return {"success": False, "error": "兑换日志关联的 Team 不存在"}

            record = RedemptionRecord(
                email=redemption_code.used_by_email,
                code=redemption_code.code,
                team_id=int(team.id),
                account_id=str(team.account_id),
                redeemed_at=redemption_code.used_at,
                is_warranty_redemption=bool(redemption_code.has_warranty),
                status="revoked" if team.status == "deleted" or used_replacement else "active",
                revoked_at=get_now() if team.status == "deleted" or used_replacement else None,
                revoke_reason=(
                    "team_reimported_after_delete" if used_replacement
                    else "team_deleted" if team.status == "deleted"
                    else None
                ),
            )
            db_session.add(record)
            redemption_code.used_team_id = int(team.id)
            await db_session.flush()
            audit_business_event(
                "redemption.record.recovered",
                "redemption",
                target_type="redemption_record",
                target_id=record.id,
                target_label=record.email,
                message=f"根据成功兑换日志恢复使用记录 · Team #{team.id}",
                details={
                    "team_id": int(team.id),
                    "email": record.email,
                    "evidence_log_id": int(evidence.id),
                    "record_id": int(record.id),
                    "replacement_team_id": int(team.id) if used_replacement else None,
                },
            )
            await db_session.commit()
            return {
                "success": True,
                "record_id": int(record.id),
                "team_id": int(team.id),
                "message": (
                    f"已恢复历史使用记录，并映射到重导后的 Team #{team.id}（不计当前占位）"
                    if used_replacement
                    else f"已根据成功兑换日志恢复使用记录，并关联 Team #{team.id}"
                ),
                "idempotent": False,
                "error": None,
            }
        except Exception:
            await db_session.rollback()
            logger.exception("恢复缺失使用记录失败")
            return {"success": False, "error": "恢复使用记录失败，请稍后重试"}

    async def restore_revoked_usage_record(
        self,
        code: str,
        team_id: int,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """Restore a revoked record after an explicit replacement invite."""
        normalized_code = str(code or "").strip()
        try:
            redemption_code = (await db_session.execute(
                select(RedemptionCode).where(RedemptionCode.code == normalized_code).with_for_update()
            )).scalar_one_or_none()
            if redemption_code is not None and getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": False, "error": "多账号质保请通过专用操作核查，不能恢复旧记录或重置期限"}
            if redemption_code is None or not redemption_code.used_by_email or redemption_code.used_at is None:
                return {"success": False, "error": "兑换码没有可恢复的历史使用信息"}
            record = (await db_session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == normalized_code)
                .order_by(RedemptionRecord.id.desc()).with_for_update()
            )).scalars().first()
            if record is None:
                return {"success": False, "error": "使用记录不存在，请先恢复缺失记录"}
            if record.status == "active":
                return {"success": True, "message": "使用记录已经恢复", "record_id": record.id, "idempotent": True}
            if record.revoke_reason not in {"left_workspace", "team_reimported_after_delete"}:
                return {"success": False, "error": "该撤回原因不允许自动恢复"}
            team = await db_session.get(Team, int(team_id))
            if team is None or team.status in {"deleted", "banned", "expired"}:
                return {"success": False, "error": "目标 Team 不可用"}
            mapping = (await db_session.execute(
                select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == team.id,
                    func.lower(TeamEmailMapping.email) == redemption_code.used_by_email.lower(),
                    TeamEmailMapping.status.in_(("invited", "joined")),
                )
            )).scalar_one_or_none()
            if mapping is None:
                return {"success": False, "error": "请先重新邀请该邮箱，再恢复使用记录"}

            record.team_id = int(team.id)
            record.account_id = str(team.account_id)
            record.status = "active"
            record.revoked_at = None
            record.revoke_reason = None
            redemption_code.status = "used"
            redemption_code.used_team_id = int(team.id)
            hours = self._get_valid_hours(redemption_code)
            redemption_code.valid_until_at = (
                redemption_code.used_at + timedelta(hours=int(hours)) if hours else None
            )
            audit_business_event(
                "redemption.record.restored",
                "redemption",
                target_type="redemption_record",
                target_id=record.id,
                target_label=record.email,
                message=f"重新邀请成功后恢复使用记录 · Team #{team.id}",
                details={"team_id": int(team.id), "record_id": int(record.id), "email": record.email},
            )
            await db_session.commit()
            return {"success": True, "message": f"已恢复使用记录并关联 Team #{team.id}", "record_id": int(record.id), "idempotent": False}
        except Exception:
            await db_session.rollback()
            logger.exception("恢复已撤回使用记录失败")
            return {"success": False, "error": "恢复使用记录失败，请稍后重试"}

    async def delete_code(
        self,
        code: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        删除兑换码

        Args:
            code: 兑换码
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 查询兑换码
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            if not redemption_code:
                return {
                    "success": False,
                    "message": None,
                    "error": f"兑换码 {code} 不存在"
                }

            if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
                return {"success": False, "error": "多账号质保卡保留历史，请使用整卡销毁"}

            if redemption_code.redeeming_token and (
                redemption_code.redeeming_at is None
                or redemption_code.redeeming_at > get_now() - timedelta(minutes=10)
            ):
                return {
                    "success": False,
                    "message": None,
                    "error": f"兑换码 {code} 正在兑换处理中，暂不能删除",
                }

            self._sync_code_status_fields(redemption_code)

            # 正在使用的记录必须保留；已经到期的普通记录允许连同卡密清理。
            # 代理订单交付依赖卡密外键，必须保留订单审计链，不能从兑换码页物理删除。
            record_count_result = await db_session.execute(
                select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
            )
            record_count = int(record_count_result.scalar() or 0)
            allocation_count = int((await db_session.execute(
                select(func.count(AgentCodeAllocation.id)).where(
                    AgentCodeAllocation.redemption_code_id == redemption_code.id
                )
            )).scalar() or 0)
            reservation_count = int((await db_session.execute(
                select(func.count(SeatReservation.id)).where(
                    SeatReservation.redemption_code_id == redemption_code.id
                )
            )).scalar() or 0)
            from app.models import CustomerActionReceipt,CredentialDeliveryRecord
            evidence_count=(await db_session.scalar(select(func.count()).select_from(CustomerActionReceipt).where(CustomerActionReceipt.redemption_code_id==redemption_code.id))) or 0
            evidence_count+=(await db_session.scalar(select(func.count()).select_from(CredentialDeliveryRecord).where(CredentialDeliveryRecord.redemption_code_id==redemption_code.id))) or 0
            if allocation_count or reservation_count or evidence_count:
                if redemption_code.status in {"expired", "destroyed"}:
                    # Agent order rows retain a foreign-key audit trail.  Hide
                    # the terminal card from card management without erasing
                    # the order or its delivery history.
                    redemption_code.pool_type = "archived"
                    await db_session.commit()
                    return {
                        "success": True,
                        "message": f"兑换码 {code} 已从列表移除，代理订单记录继续保留",
                        "archived": True,
                        "error": None,
                    }
                return {
                    "success": False,
                    "message": None,
                    "error": f"兑换码 {code} 仍有关联权益，请先销毁或退款；结束后可以归档，订单和确认记录会保留",
                }
            if record_count > 0:
                if (
                    redemption_code.status in {"expired", "destroyed"}
                ):
                    destroy_result = await self._destroy_codes_with_records([code], db_session)
                    if destroy_result.get("success"):
                        return {
                            "success": True,
                            "message": f"过期兑换码 {code} 及 {record_count} 条关联记录已删除",
                            "deleted_records": record_count,
                            "error": None,
                        }

                try:
                    await db_session.commit()
                except Exception:
                    await db_session.rollback()
                return {
                    "success": False,
                    "message": None,
                    "error": f"兑换码 {code} 已有 {record_count} 条关联记录，无法直接删除：该兑换码仍在有效使用期内"
                }

            # 删除兑换码
            await db_session.delete(redemption_code)
            await db_session.commit()

            logger.info(f"删除兑换码成功: {code}")

            return {
                "success": True,
                "message": f"兑换码 {code} 已删除",
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("删除兑换码失败")
            return {
                "success": False,
                "message": None,
                "error": "删除兑换码失败，请稍后重试"
            }

    async def bulk_delete_codes(
        self,
        codes: List[str],
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """批量删除无关联兑换码，以及不属于代理订单的过期兑换码。"""
        try:
            normalized_codes: List[str] = []
            seen_codes: set[str] = set()
            for raw_code in codes or []:
                code_value = str(raw_code or "").strip()
                if not code_value or code_value in seen_codes:
                    continue
                seen_codes.add(code_value)
                normalized_codes.append(code_value)

            if not normalized_codes:
                return {
                    "success": False,
                    "message": None,
                    "error": "请选择需要删除的兑换码"
                }

            success_count = 0
            failed_count = 0
            deleted_codes: List[str] = []
            failed_items: List[Dict[str, str]] = []

            for code in normalized_codes:
                result = await self.delete_code(code, db_session)
                if result.get("success"):
                    success_count += 1
                    deleted_codes.append(code)
                    continue

                failed_count += 1
                failed_items.append({
                    "code": code,
                    "error": result.get("error") or "删除失败"
                })

            summary = f"批量删除完成: 成功 {success_count}，失败 {failed_count}"
            if success_count <= 0:
                return {
                    "success": False,
                    "message": None,
                    "error": summary,
                    "success_count": success_count,
                    "failed_count": failed_count,
                    "deleted_codes": deleted_codes,
                    "failed_items": failed_items
                }

            return {
                "success": True,
                "message": summary,
                "error": None,
                "success_count": success_count,
                "failed_count": failed_count,
                "deleted_codes": deleted_codes,
                "failed_items": failed_items
            }
        except Exception:
            await db_session.rollback()
            logger.exception("批量删除兑换码失败")
            return {
                "success": False,
                "message": None,
                "error": "批量删除兑换码失败，请稍后重试"
            }

    async def update_code(
        self,
        code: str,
        db_session: AsyncSession,
        has_warranty: Optional[bool] = None,
        warranty_days: Optional[int] = None,
        valid_hours_after_use: Optional[int] = None,
        warranty_hours: Optional[int] = None,
        validity_start_mode: Optional[str] = None,
        timing_buffer_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """更新兑换码信息。"""
        return await self.bulk_update_codes(
            [code],
            db_session,
            has_warranty=has_warranty,
            warranty_days=warranty_days,
            valid_hours_after_use=valid_hours_after_use,
            warranty_hours=warranty_hours,
            validity_start_mode=validity_start_mode,
            timing_buffer_minutes=timing_buffer_minutes,
        )

    async def withdraw_record(
        self,
        record_id: int,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """Withdraw one active record by destroying its entire bound code."""
        record = (await db_session.execute(
            select(RedemptionRecord).where(RedemptionRecord.id == int(record_id))
        )).scalar_one_or_none()
        if record is None:
            return {"success": False, "error": f"记录 ID {record_id} 不存在"}
        if (record.status or "active") != "active":
            return {"success": False, "error": "该记录已撤回或已过期，无需重复操作"}

        code_value = str(record.code)
        result = await self.destroy_code_and_dependencies(
            code_value,
            db_session,
            reason="manual",
        )
        if not result.get("success"):
            return result
        result["record_id"] = int(record_id)
        result["message"] = result.get("message") or "整卡销毁请求已处理，请查看清退进度"
        return result

    async def bulk_update_codes(
        self,
        codes: List[str],
        db_session: AsyncSession,
        has_warranty: Optional[bool] = None,
        warranty_days: Optional[int] = None,
        valid_hours_after_use: Optional[int] = None,
        warranty_hours: Optional[int] = None,
        validity_start_mode: Optional[str] = None,
        timing_buffer_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Serialize lifecycle edits for all requested codes in stable order."""
        if not (db_session.new or db_session.dirty or db_session.deleted):
            await db_session.rollback()
        async with lock_code_lifecycles(codes):
            if not (db_session.new or db_session.dirty or db_session.deleted):
                # A request dependency may have opened a SQLite read snapshot
                # before this coroutine waited for the lock. Reset it so the
                # locked edit starts from the latest committed lifecycle.
                await db_session.rollback()
            return await self._bulk_update_codes_locked(
                codes,
                db_session,
                has_warranty=has_warranty,
                warranty_days=warranty_days,
                valid_hours_after_use=valid_hours_after_use,
                warranty_hours=warranty_hours,
                validity_start_mode=validity_start_mode,
                timing_buffer_minutes=timing_buffer_minutes,
            )

    async def _bulk_update_codes_locked(
        self,
        codes: List[str],
        db_session: AsyncSession,
        has_warranty: Optional[bool] = None,
        warranty_days: Optional[int] = None,
        valid_hours_after_use: Optional[int] = None,
        warranty_hours: Optional[int] = None,
        validity_start_mode: Optional[str] = None,
        timing_buffer_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        批量更新兑换码信息

        Args:
            codes: 兑换码列表
            db_session: 数据库会话
            has_warranty: 是否为质保兑换码 (可选)
            warranty_days: 旧版质保天数 (可选)
            warranty_hours: 精确质保小时数 (可选，优先于天数)

        Returns:
            结果字典
        """
        try:
            if not codes:
                return {"success": True, "message": "没有需要更新的兑换码"}

            # 检查需要更新的字段
            normalized_hours = self._normalize_valid_hours_after_redeem(valid_hours_after_use)
            if normalized_hours == 0:
                normalized_hours = None
            normalized_warranty_hours = normalize_warranty_hours(warranty_hours)
            normalized_warranty_days = (
                normalize_warranty_days(warranty_days)
                if warranty_days is not None
                else None
            )
            normalized_start_mode = (
                self._normalize_validity_start_mode(validity_start_mode)
                if validity_start_mode is not None
                else None
            )
            normalized_buffer_minutes = (
                self._normalize_timing_buffer_minutes(timing_buffer_minutes)
                if timing_buffer_minutes is not None
                else None
            )
            need_warranty_update = has_warranty is not None
            need_days_update = warranty_days is not None
            need_warranty_hours_update = warranty_hours is not None
            need_hours_update = valid_hours_after_use is not None
            need_start_mode_update = validity_start_mode is not None
            need_buffer_update = timing_buffer_minutes is not None
            need_timing_update = any((need_hours_update, need_start_mode_update, need_buffer_update))
            need_recompute = need_warranty_update or need_days_update or need_warranty_hours_update
            if not any((need_warranty_update, need_days_update, need_warranty_hours_update, need_timing_update)):
                return {"success": True, "message": "没有提供更新内容"}

            stmt = select(RedemptionCode).where(RedemptionCode.code.in_(codes))
            result = await db_session.execute(stmt)
            target_codes = result.scalars().all()

            if not target_codes:
                return {"success": True, "message": "没有匹配的兑换码"}
            if any(getattr(item, "redemption_policy", "standard") == "multi_account" for item in target_codes):
                return {"success": False, "error": "多账号质保卡请在专用详情中修改次数、绑定上限或到期时间"}
            if any(item.fixed_expires_at for item in target_codes):
                return {"success": False, "error": "统一到期卡保留发卡时的截止时间，不能改为相对时长；请修改商品用于后续发卡"}

            active_counts: Dict[str, int] = {}
            first_active_at: Dict[str, datetime] = {}
            latest_active_at: Dict[str, datetime] = {}
            if need_timing_update or need_recompute:
                active_usage_rows = (await db_session.execute(
                    select(
                        RedemptionRecord.code,
                        func.count(RedemptionRecord.id),
                        func.min(RedemptionRecord.redeemed_at),
                        func.max(RedemptionRecord.redeemed_at),
                    )
                    .where(
                        RedemptionRecord.code.in_([item.code for item in target_codes]),
                        RedemptionRecord.status == "active",
                    )
                    .group_by(RedemptionRecord.code)
                )).all()
                active_counts = {
                    str(item_code): int(item_count or 0)
                    for item_code, item_count, _, _ in active_usage_rows
                }
                first_active_at = {
                    str(item_code): item_first_at
                    for item_code, _, item_first_at, _ in active_usage_rows
                    if item_first_at is not None
                }
                latest_active_at = {
                    str(item_code): item_latest_at
                    for item_code, _, _, item_latest_at in active_usage_rows
                    if item_latest_at is not None
                }

            reservation_result = await db_session.execute(
                select(SeatReservation).where(
                    SeatReservation.redemption_code_id.in_([item.id for item in target_codes])
                )
            )
            reservation_by_code_id: Dict[int, SeatReservation] = {
                int(item.redemption_code_id): item
                for item in reservation_result.scalars().all()
            }
            allocation_result = await db_session.execute(
                select(AgentCodeAllocation).where(
                    AgentCodeAllocation.redemption_code_id.in_([item.id for item in target_codes])
                )
            )
            allocation_by_code_id: Dict[int, AgentCodeAllocation] = {
                int(item.redemption_code_id): item
                for item in allocation_result.scalars().all()
            }

            for item in target_codes:
                reservation = reservation_by_code_id.get(int(item.id))
                allocation = allocation_by_code_id.get(int(item.id))
                if item.status == "destroyed":
                    return {
                        "success": False,
                        "error": f"兑换码 {item.code} 已销毁，不能修改生命周期配置",
                    }
                if (
                    item.used_at is not None
                    and item.status in {"used", "warranty_active", "expired"}
                    and active_counts.get(item.code, 0) <= 0
                ):
                    return {
                        "success": False,
                        "error": f"兑换码 {item.code} 的使用记录已结束，不能修改生命周期配置",
                    }
                if reservation is not None and reservation.status in {
                    "expired_unredeemed", "expired_redeemed", "voided"
                }:
                    return {
                        "success": False,
                        "error": f"订单卡 {item.code} 已进入终态，不能修改订单和席位生命周期",
                    }
                if allocation is not None and allocation.status in {
                    "expired_redeemed", "voided"
                }:
                    return {
                        "success": False,
                        "error": f"订单卡 {item.code} 已进入终态，不能修改订单生命周期",
                    }

            if need_timing_update:
                order_codes = [
                    item.code for item in target_codes
                    if int(item.id) in reservation_by_code_id
                ]
                if order_codes and (need_start_mode_update or need_buffer_update):
                    return {
                        "success": False,
                        "error": "商品订单卡的计时起点由订单规则固定，只能调整卡密有效时长",
                }
                for item in target_codes:
                    is_order_code = int(item.id) in reservation_by_code_id
                    effective_hours = (
                        normalized_hours if need_hours_update
                        else self._get_valid_hours(item)
                    )
                    effective_mode = VALIDITY_START_GENERATION if is_order_code else normalized_start_mode or (
                        VALIDITY_START_GENERATION
                        if item.absolute_expires_at
                        else VALIDITY_START_REDEEM
                    )
                    if is_order_code and not effective_hours:
                        return {
                            "success": False,
                            "error": f"订单卡 {item.code} 必须保留至少 1 小时的有效时长",
                        }
                    if effective_mode == VALIDITY_START_GENERATION and not effective_hours:
                        return {
                            "success": False,
                            "error": f"兑换码 {item.code} 选择创建后计时前必须设置卡密有效时长",
                        }

            # 改 warranty_days 时如果有已使用的码，需要重算 warranty_expires_at；
            # 否则 UI 上显示的"质保到期时间"会和定时任务实际踢人时间脱钩，
            # 客服/用户都会摸不着头脑。改 has_warranty False→True 同理。
            expiration_mode = (
                await settings_service.get_warranty_expiration_mode(db_session)
                if need_recompute
                else None
            )

            for redemption_code in target_codes:
                if need_warranty_update:
                    redemption_code.has_warranty = has_warranty
                if need_warranty_hours_update:
                    redemption_code.warranty_hours = normalized_warranty_hours
                    redemption_code.warranty_days = compatible_warranty_days(normalized_warranty_hours)
                elif need_days_update:
                    # 旧客户端只提交天数时继续按整天计算，并清除上次精确小时配置。
                    redemption_code.warranty_days = normalized_warranty_days
                    redemption_code.warranty_hours = None
                if need_timing_update:
                    reservation = reservation_by_code_id.get(int(redemption_code.id))
                    is_order_code = reservation is not None
                    effective_hours = (
                        normalized_hours if need_hours_update
                        else self._get_valid_hours(redemption_code)
                    )
                    effective_mode = VALIDITY_START_GENERATION if is_order_code else normalized_start_mode or (
                        VALIDITY_START_GENERATION
                        if redemption_code.absolute_expires_at
                        else VALIDITY_START_REDEEM
                    )
                    effective_buffer = (
                        normalized_buffer_minutes
                        if need_buffer_update
                        else self._timing_buffer_minutes(redemption_code)
                    )
                    redemption_code.valid_hours_after_redeem = effective_hours
                    if effective_mode == VALIDITY_START_GENERATION:
                        timer_start = (
                            redemption_code.available_at
                            or (reservation.available_at if reservation is not None else None)
                            or (
                                (redemption_code.created_at or get_now())
                                + timedelta(minutes=effective_buffer)
                            )
                        )
                        redemption_code.available_at = timer_start
                        redemption_code.absolute_expires_at = (
                            timer_start + timedelta(hours=effective_hours)
                        )
                        redemption_code.valid_until_at = redemption_code.absolute_expires_at
                        if reservation is not None:
                            reservation.available_at = timer_start
                            reservation.expires_at = redemption_code.absolute_expires_at
                    else:
                        redemption_code.available_at = None
                        redemption_code.absolute_expires_at = None
                        current_use_at = (
                            latest_active_at.get(redemption_code.code)
                            or redemption_code.used_at
                        )
                        if current_use_at is not None:
                            redemption_code.used_at = current_use_at
                        redemption_code.valid_until_at = (
                            current_use_at + timedelta(hours=effective_hours)
                            if current_use_at and effective_hours
                            else None
                        )

                if not redemption_code.has_warranty:
                    # 取消质保后，残留的精确时长和到期时间都要清掉。
                    redemption_code.warranty_hours = None
                    redemption_code.warranty_expires_at = None
                elif need_recompute and (
                    redemption_code.used_at
                    or active_counts.get(redemption_code.code, 0) > 0
                ):
                    current_active_use_at = latest_active_at.get(redemption_code.code)
                    if current_active_use_at is not None:
                        redemption_code.used_at = current_active_use_at
                    # 重算质保到期时间：起算点严格按当前模式取（refresh_on_redeem
                    # 用当前 active 的最近记录；first_use 用当前 active 的最早记录）。
                    if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
                        start_time = (
                            current_active_use_at
                            or redemption_code.used_at
                        )
                    else:
                        start_time = (
                            first_active_at.get(redemption_code.code)
                            or redemption_code.used_at
                        )
                    if start_time:
                        hours = self._effective_warranty_hours(redemption_code)
                        redemption_code.warranty_expires_at = start_time + timedelta(hours=hours)

                # 同步 status：如果新到期时间已过，直接置为 expired，避免下一轮扫描漏掉。
                self._sync_code_status_fields(redemption_code)

            await db_session.commit()

            logger.info(f"成功批量更新 {len(target_codes)} 个兑换码")

            return {
                "success": True,
                "message": f"成功批量更新 {len(target_codes)} 个兑换码",
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("批量更新兑换码失败")
            return {
                "success": False,
                "message": None,
                "error": "批量更新失败，请稍后重试"
            }

    async def get_stats(
        self,
        db_session: AsyncSession,
        pool_type: Optional[str] = "normal"
    ) -> Dict[str, int]:
        """
        获取兑换码统计信息
        
        Returns:
            统计字典, 包含 total, unused, used, expired
        """
        try:
            # 使用 SQL 聚合统计各状态数量
            effective_status = self._effective_status_expression()
            stmt = select(
                effective_status,
                func.count(RedemptionCode.id)
            ).group_by(effective_status)
            if pool_type:
                stmt = stmt.where(RedemptionCode.pool_type == pool_type)
            
            result = await db_session.execute(stmt)
            status_counts = dict(result.all())
            
            # 由于 "used" 和 "warranty_active" 都属于广义上的 "已使用"
            # 这里的 used 统计需要合并这两个状态
            used_count = status_counts.get("used", 0) + status_counts.get("warranty_active", 0)
            
            # 计算总数
            total = sum(status_counts.values())

            missing_stmt = (
                select(func.count(func.distinct(RedemptionCode.id)))
                .select_from(RedemptionCode)
                .where(
                    RedemptionCode.used_at.is_not(None),
                    self._usage_record_count_expression() == 0,
                    ~select(SeatReservation.id).where(
                        SeatReservation.redemption_code_id == RedemptionCode.id,
                        SeatReservation.status == "reserved",
                    ).correlate(RedemptionCode).exists(),
                )
            )
            if pool_type:
                missing_stmt = missing_stmt.where(RedemptionCode.pool_type == pool_type)
            missing_result = await db_session.execute(missing_stmt)
            usage_missing = int(missing_result.scalar() or 0)
            
            return {
                "total": total,
                "unused": status_counts.get("unused", 0),
                "used": used_count,
                "warranty_active": status_counts.get("warranty_active", 0),
                "expired": status_counts.get("expired", 0),
                "usage_missing": usage_missing,
            }
        except Exception as e:
            logger.error(f"获取兑换码统计信息失败: {e}")
            return {
                "total": 0,
                "unused": 0,
                "used": 0,
                "expired": 0,
                "usage_missing": 0,
            }


# 创建全局兑换码服务实例
redemption_service = RedemptionService()
