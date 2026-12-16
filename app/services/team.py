"""
Team 管理服务
用于管理 Team 账号的导入、同步、成员管理等功能
"""
import logging
import json
import asyncio
import hashlib
import secrets
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
import pytz
from fastapi import HTTPException
from sqlalchemy import select, update, delete, func, or_, case, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    AgentCodeAllocation,
    Team,
    TeamAccount,
    RedemptionCode,
    RedemptionRecord,
    SeatReservation,
    TeamSeatPool,
    TeamEmailMapping,
)
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.audit import audit_business_event
from app.services.lifecycle_lock import (
    lock_code_lifecycle,
    lock_code_lifecycles,
    redemption_claim_is_active,
)
from app.utils.token_parser import TokenParser
from app.utils.jwt_parser import JWTParser
from app.utils.time_utils import get_now
from app.utils.team_identity import is_usable_account_id
from app.utils.warranty_seats import (
    team_warranty_enabled, warranty_seat_enabled_clause,
    team_warranty_fields, set_team_warranty_fields,
)
from app.config import settings

logger = logging.getLogger(__name__)

TEAM_EMAIL_STATUS_INVITED = "invited"
TEAM_EMAIL_STATUS_JOINED = "joined"
TEAM_EMAIL_STATUS_REMOVED = "removed"
TEAM_EMAIL_SYNC_MISS_THRESHOLD = 3
ACTIVE_TEAM_EMAIL_STATUSES = (
    TEAM_EMAIL_STATUS_INVITED,
    TEAM_EMAIL_STATUS_JOINED,
)


class TeamService:
    """Team 管理服务类"""

    PROACTIVE_REFRESH_WINDOW_HOURS = 2
    # 公开首页只展示脱敏后的近期、已占用卡密动态；上限足够覆盖常见
    # 批量开卡，同时避免把历史记录无限制地带入匿名接口。
    PUBLIC_CODE_ACTIVITY_LIMIT = 120
    PREMIUM_PROVIDER_SEAT_TYPE = "prolite"
    DEFAULT_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
    SEAT_TYPE_LABELS = {
        "standard": "标准席位",
        "default": "标准席位",
        "premium": "高级席位",
        "prolite": "高级席位",
        "usage_based": "用量席位",
        "automation": "自动化席位",
    }

    @classmethod
    def _normalize_provider_seat_type(cls, value: Any) -> str:
        normalized = str(value or "default").strip().lower()
        return normalized or "default"

    @classmethod
    def _seat_type_label(cls, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        return cls.SEAT_TYPE_LABELS.get(normalized, str(value or "未知席位"))

    @staticmethod
    def _seat_type_counts_json(value: Any) -> Optional[str]:
        if not isinstance(value, dict):
            return None
        cleaned = {}
        for key, raw_count in value.items():
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if count >= 0:
                cleaned[str(key).strip().lower()] = count
        return json.dumps(cleaned, ensure_ascii=False, sort_keys=True) if cleaned else None

    @staticmethod
    def _decode_seat_type_counts(raw_value: Optional[str]) -> Dict[str, int]:
        if not raw_value:
            return {}
        try:
            value = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(value, dict):
            return {}
        result = {}
        for key, raw_count in value.items():
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if count >= 0:
                result[str(key).strip().lower()] = count
        return result

    @classmethod
    def _merge_seat_type_counts(
        cls,
        seat_type_counts: Any,
        assigned: Any,
    ) -> Optional[Dict[str, int]]:
        """Prefer the user count endpoint and fill only missing keys from billing."""
        merged: Dict[str, int] = {}
        for source in (seat_type_counts, assigned):
            if not isinstance(source, dict):
                continue
            for key, raw_count in source.items():
                normalized_key = str(key or "").strip().lower()
                if not normalized_key or normalized_key in merged:
                    continue
                try:
                    merged[normalized_key] = max(0, int(raw_count or 0))
                except (TypeError, ValueError):
                    continue
        return merged or None

    @classmethod
    def _metadata_seat_count(
        cls,
        seat_metadata: Any,
        provider_type: str,
    ) -> Optional[int]:
        if not isinstance(seat_metadata, dict):
            return None
        counts = seat_metadata.get("seat_type_counts")
        key = cls._normalize_provider_seat_type(provider_type)
        if not isinstance(counts, dict) or key not in counts:
            return None
        try:
            return max(0, int(counts.get(key) or 0))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _seat_type_summary(cls, counts: Any) -> str:
        if isinstance(counts, str):
            counts = cls._decode_seat_type_counts(counts)
        if not isinstance(counts, dict) or not counts:
            return ""
        order = ("default", "prolite", "usage_based", "automation")
        keys = [key for key in order if key in counts]
        keys.extend(key for key in counts if key not in keys)
        return " · ".join(f"{cls._seat_type_label(key)} {int(counts[key])}" for key in keys)

    @staticmethod
    def _seat_capacity_json(value: Any) -> Optional[str]:
        if not isinstance(value, dict):
            return None
        cleaned = {}
        for seat_type, raw in value.items():
            if not isinstance(raw, dict):
                continue
            item = {}
            for key in ("paid", "held", "available", "renewal_requested", "pending_unoccupied_removal"):
                try:
                    item[key] = max(0, int(raw.get(key) or 0))
                except (TypeError, ValueError):
                    item[key] = 0
            cleaned[str(seat_type).strip().lower()] = item
        return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"), sort_keys=True) if cleaned else None

    @staticmethod
    def _decode_seat_capacity(raw_value: Optional[str]) -> Dict[str, Dict[str, int]]:
        if not raw_value:
            return {}
        try:
            value = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _seat_integer(value: Any) -> Optional[int]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number >= 0 and str(number) == str(value).strip() else None

    @classmethod
    def _complete_seat_snapshot(cls, team: Team, provider_type: str) -> Optional[Dict[str, int]]:
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        details = capacity.get(provider_type)
        if not isinstance(details, dict):
            return None
        values = {key: cls._seat_integer(details.get(key))
                  for key in ("paid", "available", "joined", "pending_invites", "occupied", "operational_available")}
        if (any(value is None for value in values.values()) or values["available"] > values["paid"]
                or values["occupied"] != values["joined"] + values["pending_invites"]
                or values["operational_available"] > max(0, min(values["available"], values["paid"] - values["occupied"]))):
            return None
        values["operational_available"] = max(0, min(
            values["operational_available"], values["available"], values["paid"] - values["occupied"]))
        return values

    @classmethod
    def _has_complete_seat_snapshot(cls, team: Team) -> bool:
        return all(cls._complete_seat_snapshot(team, kind) is not None for kind in ("default", "prolite"))

    @classmethod
    def _seat_inventory_values(
        cls,
        team: Team,
        provider_type: str,
        pool=None,
        *,
        apply_pool_policy: bool = True,
        include_reserved: bool = True,
    ) -> Dict[str, int]:
        """Return one consistent seat-inventory calculation.

        ``occupied`` in the upstream snapshot already includes joined members
        and pending invitations.  A premium pool's ``reserved_count`` is a
        separate local hold and must be deducted exactly once when deciding
        whether a *new* redemption can be routed.  Public inventory summaries
        can pass ``include_reserved=False`` because they report held seats in a
        separate ``reserved`` bucket.
        """
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        details = capacity.get(provider_type)
        details = details if isinstance(details, dict) else {}
        premium = provider_type == cls.PREMIUM_PROVIDER_SEAT_TYPE
        paid = cls._seat_integer(details.get("paid"))
        occupied = cls._seat_integer(details.get("occupied"))
        if paid is None:
            paid = max(0, int((getattr(pool, "manual_limit", 0) if premium else getattr(team, "max_members", 0)) or 0))
        if occupied is None:
            occupied = max(0, int((getattr(pool, "remote_member_count", 0) if premium else getattr(team, "current_members", 0)) or 0))
        # Pending invitations occupy a seat on acceptance and provider-held seats
        # belong to former members, so both are excluded from what we may offer
        # again. Without this a workspace with a waiting invite reads one seat
        # too free and the next redemption is sent into a full workspace.
        held = cls._seat_integer(details.get("held")) or 0
        remaining = max(0, paid - occupied - held)
        for key in ("available", "operational_available"):
            observed = cls._seat_integer(details.get(key))
            if observed is not None:
                remaining = min(remaining, observed)
        reserved = 0
        if premium and pool is not None and include_reserved:
            # This is a local order/card hold.  It is intentionally separate
            # from ``occupied`` so provider pending invitations are not
            # subtracted a second time.
            reserved = max(0, int(getattr(pool, "reserved_count", 0) or 0))
            remaining = max(0, remaining - reserved)
        if premium and apply_pool_policy:
            if pool is None or not bool(pool.enabled):
                remaining = 0
            else:
                policy_occupied = max(occupied, max(0, int(getattr(pool, "remote_member_count", 0) or 0)))
                # In automatic mode the provider snapshot is authoritative.
                # ``manual_limit`` is a cached compatibility field and may be
                # zero/stale after a seat sync; treating it as a second hard
                # limit incorrectly reports premium stock as exhausted.
                policy_limit = cls._premium_policy_limit(team, pool, paid)
                if policy_limit is not None:
                    if (getattr(pool, "limit_source", "official") or "official") == "manual":
                        policy_occupied = max(0, int(getattr(pool, "remote_member_count", 0) or 0))
                    else:
                        # An official snapshot supersedes a stale local count.
                        policy_occupied = occupied
                    remaining = min(remaining, max(0, policy_limit - policy_occupied - reserved))
        elif not premium:
            # ``max_members`` is the official observed capacity.  A manual
            # standard limit is a local sales ceiling and must never increase
            # what the provider says is available.
            source = str(getattr(team, "standard_seat_limit_source", "official") or "official").lower()
            configured = getattr(team, "standard_seat_limit", None)
            if source == "manual" and configured is not None:
                try:
                    remaining = min(remaining, max(0, int(configured) - occupied))
                except (TypeError, ValueError):
                    pass
        return {"capacity": paid, "occupied": occupied, "available": remaining}

    @classmethod
    def _standard_seat_limit(cls, team: Team, official_limit: Optional[int] = None) -> int:
        """Return the effective standard-seat ceiling used for new sales."""
        if official_limit is None:
            capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
            details = capacity.get("default") if isinstance(capacity.get("default"), dict) else {}
            official_limit = cls._seat_integer(details.get("paid"))
        if official_limit is None:
            try:
                official_limit = max(0, int(getattr(team, "max_members", 0) or 0))
            except (TypeError, ValueError):
                official_limit = 0
        source = str(getattr(team, "standard_seat_limit_source", "official") or "official").lower()
        configured = getattr(team, "standard_seat_limit", None)
        if source == "manual" and configured is not None:
            try:
                return max(0, min(int(configured), official_limit))
            except (TypeError, ValueError):
                pass
        return max(0, int(official_limit))

    @classmethod
    def _standard_seat_capacity_condition(cls):
        """SQL predicate matching the Python standard-seat inventory policy."""
        occupancy = Team.current_members + Team.reserved_members
        manual = and_(
            Team.standard_seat_limit_source == "manual",
            Team.standard_seat_limit.is_not(None),
            occupancy < Team.standard_seat_limit,
        )
        official = and_(
            or_(
                Team.standard_seat_limit_source != "manual",
                Team.standard_seat_limit.is_(None),
                Team.standard_seat_limit_source.is_(None),
            ),
            occupancy < Team.max_members,
        )
        return or_(manual, official)

    @classmethod
    def _public_seat_sync_state(cls, team: Team, now: datetime) -> Dict[str, Any]:
        from app.services.team_seat_snapshot import timestamp
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        sync = capacity.get("_sync") if isinstance(capacity.get("_sync"), dict) else {}
        last = timestamp(sync.get("last_success_at") or getattr(team, "remote_seat_synced_at", None))
        current = timestamp(now)
        status = str(sync.get("status") or "unknown")
        if getattr(team, "identity_status", None) == "invalid" or status in {"failed", "throttled", "timeout", "invalid_identity"}:
            status = "failed"
        elif not cls._has_complete_seat_snapshot(team) or not last or status != "synced":
            status = "unverified"
        elif (current - last).total_seconds() > 180:
            status = "stale"
        elif (last - current).total_seconds() > 30:
            status = "unverified"
        else:
            status = "synced"
        return {"status": status, "verified": status == "synced", "last_success_at": last}

    @classmethod
    def _official_seat_pair(cls, team: Team, provider_type: str) -> Dict[str, Optional[int]]:
        counts = cls._decode_seat_type_counts(getattr(team, "remote_seat_type_counts", None))
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        key = str(provider_type or "default").strip().lower()
        details = capacity.get(key) if isinstance(capacity.get(key), dict) else {}
        paid = details.get("paid")
        return {
            "used": counts.get(key),
            "entitled": int(paid) if paid is not None else None,
            "remaining": int(details.get("available")) if details.get("available") is not None else None,
        }

    @staticmethod
    def _seat_availability(remaining: int) -> Dict[str, Any]:
        normalized_remaining = max(0, int(remaining or 0))
        available = normalized_remaining > 0
        return {
            "available": available,
            "remaining": normalized_remaining,
            "label": "可用" if available else "已满",
        }

    @classmethod
    def _team_seat_unavailability(cls, team: Team, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """Shared eligibility for public totals and admin row availability.

        Keep the provider snapshot intact: historical capacity does not imply
        that an expired or inaccessible workspace can currently accept members.
        """
        from app.utils.time_utils import to_app_timezone

        if getattr(team, "redemption_enabled", True) is False:
            reason = str(getattr(team, "redemption_disabled_reason", "") or "").strip()
            return {
                "available": False,
                "remaining": 0,
                "label": "兑换已关闭",
                "reason": reason or "管理员已关闭该工作区兑换",
            }
        if getattr(team, "identity_status", None) == "invalid":
            return {"available": False, "remaining": 0, "label": "身份无效",
                    "reason": "工作区身份是无效占位符，已停止自动请求，请重新导入真实 Team"}
        expiry = to_app_timezone(getattr(team, "expires_at", None))
        if expiry is not None and expiry < to_app_timezone(now or get_now()):
            return {"available": False, "remaining": 0, "label": "已过期", "reason": "工作区订阅已到期，暂不可分配席位"}
        status = str(getattr(team, "status", "") or "")
        if status in {"active", "full"}:
            return None
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        sync = capacity.get("_sync") if isinstance(capacity.get("_sync"), dict) else {}
        if sync.get("error_code") == "CREDENTIAL_REFRESH_FAILED":
            reason = "工作区凭据刷新失败，需更新凭据后重新核验席位"
        else:
            reason = "工作区当前状态不可分配席位，需恢复正常后重新核验"
        return {"available": False, "remaining": 0, "label": "暂不可用", "reason": reason}

    @classmethod
    def _standard_seat_availability(cls, team: Team) -> Dict[str, Any]:
        unavailable = cls._team_seat_unavailability(team)
        if unavailable:
            return unavailable
        values = cls._seat_inventory_values(team, "default")
        availability = cls._seat_availability(values["available"])
        if not availability["available"]:
            source = str(getattr(team, "standard_seat_limit_source", "official") or "official").lower()
            configured = getattr(team, "standard_seat_limit", None)
            if source == "manual" and configured is not None:
                try:
                    if int(configured) <= int(values["occupied"]):
                        return {
                            **availability,
                            "label": "手动限额",
                            "reason": "标准席位手动限额已用尽，当前不可分配",
                        }
                except (TypeError, ValueError):
                    pass
        return availability

    @classmethod
    def _premium_seat_availability(
        cls,
        team: Team,
        pool: Optional[TeamSeatPool],
    ) -> Dict[str, Any]:
        unavailable = cls._team_seat_unavailability(team)
        if unavailable:
            return unavailable
        if pool is None or not bool(pool.enabled):
            return {"available": False, "remaining": 0, "label": "未启用", "reason": "该工作区未启用高级席位分配"}
        values = cls._seat_inventory_values(team, cls.PREMIUM_PROVIDER_SEAT_TYPE, pool)
        availability = cls._seat_availability(values["available"])
        if not availability["available"]:
            upstream = cls._seat_inventory_values(
                team,
                cls.PREMIUM_PROVIDER_SEAT_TYPE,
                pool,
                apply_pool_policy=False,
                include_reserved=False,
            )
            reserved = max(0, int(getattr(pool, "reserved_count", 0) or 0))
            if upstream["available"] > 0 and reserved >= upstream["available"]:
                return {**availability, "label": "已预留", "reason": "官方可用席位已被处理中订单预留"}
            policy_limit = cls._premium_policy_limit(team, pool)
            occupied = (
                int(getattr(pool, "remote_member_count", 0) or 0)
                if (getattr(pool, "limit_source", "official") or "official") == "manual"
                else int(values["occupied"])
            )
            if upstream["available"] > 0 and policy_limit is not None and policy_limit <= occupied:
                return {**availability, "label": "手动限额", "reason": "高级席位手动限额已用尽，当前不可分配"}
        return availability

    @classmethod
    def _premium_policy_limit(
        cls,
        team: Team,
        pool: Optional[TeamSeatPool],
        provider_paid: Optional[int] = None,
    ) -> Optional[int]:
        """Return the effective premium limit for the selected limit source.

        ``manual_limit`` stores the last synchronized official value even when
        ``limit_source`` is ``official``. It must not outrank a newer provider
        snapshot, otherwise a stale zero permanently hides real inventory.
        """
        if pool is None:
            return None
        source = str(getattr(pool, "limit_source", "official") or "official").lower()
        if source == "manual":
            return max(0, int(getattr(pool, "manual_limit", 0) or 0))
        official = provider_paid
        if official is None:
            official = cls._official_premium_limit(team, getattr(pool, "provider_seat_type", None))
        if official is not None:
            return max(0, int(official))
        cached = getattr(pool, "manual_limit", None)
        return max(0, int(cached or 0)) if cached is not None else None

    @classmethod
    def _official_premium_limit(
        cls,
        team: Team,
        provider_type: Optional[str] = None,
    ) -> Optional[int]:
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        key = str(provider_type or cls.PREMIUM_PROVIDER_SEAT_TYPE).strip().lower()
        details = capacity.get(key) if isinstance(capacity.get(key), dict) else None
        if not details or "paid" not in details:
            return None
        try:
            return max(0, int(details.get("paid") or 0))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _count_standard_seats(
        cls,
        items: Any,
        reported_total: Any = 0,
        provider_premium_type: Optional[str] = None,
    ) -> int:
        """Count standard seats while keeping premium seats in their own pool.

        When the provider only reports a total and omits some item details, the
        unknown remainder is conservatively treated as standard capacity.
        """
        premium_type = str(
            provider_premium_type or cls.PREMIUM_PROVIDER_SEAT_TYPE
        ).strip().lower()
        rows = list(items or []) if isinstance(items, (list, tuple)) else []
        standard_count = sum(
            1
            for item in rows
            if not isinstance(item, dict)
            or cls._normalize_provider_seat_type(
                item.get("seat_type") or item.get("pending_seat_type")
            ) != premium_type
        )
        try:
            total = max(0, int(reported_total or 0))
        except (TypeError, ValueError):
            total = len(rows)
        return standard_count + max(0, total - len(rows))

    async def _get_seat_metadata(
        self,
        access_token: str,
        account_id: str,
        db_session: AsyncSession,
        identifier: str,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        getter = getattr(self.chatgpt_service, "get_seat_type_counts", None)
        if getter is not None:
            try:
                candidate = await getter(access_token, account_id, db_session, identifier=identifier)
                if candidate.get("success"):
                    result.update(candidate)
                else:
                    logger.warning("读取 Team %s 官方席位计数失败: %s", account_id, candidate.get("error"))
            except Exception as exc:
                logger.warning("读取 Team %s 官方席位计数失败: %s", account_id, exc)

        subscription_getter = getattr(self.chatgpt_service, "get_subscription_seats", None)
        if subscription_getter is not None:
            try:
                subscription = await subscription_getter(
                    access_token, account_id, db_session, identifier=identifier
                )
                if subscription.get("success"):
                    result.update({
                        "seats_entitled": subscription.get("seats_entitled"),
                        "seat_capacity": subscription.get("seat_capacity"),
                        "assigned": subscription.get("assigned"),
                    })
                else:
                    logger.warning("读取 Team %s 官方订阅席位失败: %s", account_id, subscription.get("error"))
            except Exception as exc:
                logger.warning("读取 Team %s 官方订阅席位失败: %s", account_id, exc)

        maximum_seats = result.get("maximum_seats")
        seats_entitled = result.get("seats_entitled")
        try:
            maximum_seats = int(maximum_seats) if maximum_seats is not None else None
        except (TypeError, ValueError):
            maximum_seats = None
        if maximum_seats is not None and maximum_seats < 0:
            maximum_seats = None
        try:
            seats_entitled = int(seats_entitled) if seats_entitled is not None else None
        except (TypeError, ValueError):
            seats_entitled = None
        if seats_entitled is not None and seats_entitled < 1:
            seats_entitled = None
        assigned = result.get("assigned") if isinstance(result.get("assigned"), dict) else None
        seat_type_counts = self._merge_seat_type_counts(
            result.get("seat_type_counts"),
            assigned,
        )
        return {
            "maximum_seats": maximum_seats,
            "seats_entitled": seats_entitled,
            "seat_type_counts": seat_type_counts,
            "seat_capacity": result.get("seat_capacity") if isinstance(result.get("seat_capacity"), dict) else None,
            "assigned": assigned,
        }

    async def _get_usage_metadata(
        self,
        access_token: str,
        account_id: str,
        db_session: AsyncSession,
        identifier: str,
    ) -> Optional[List[Dict[str, Any]]]:
        getter = getattr(self.chatgpt_service, "get_usage_limits", None)
        if getter is None:
            return None
        try:
            result = await getter(access_token, account_id, db_session, identifier=identifier)
        except Exception as exc:
            logger.warning("读取 Team %s 官方额度失败: %s", account_id, exc)
            return None
        if not result.get("success"):
            logger.warning("读取 Team %s 官方额度失败: %s", account_id, result.get("error"))
            return None
        windows = result.get("usage_limits")
        return windows if isinstance(windows, list) and windows else None

    @staticmethod
    def _usage_limits_json(value: Any) -> Optional[str]:
        if not isinstance(value, list):
            return None
        cleaned = [item for item in value if isinstance(item, dict)]
        return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _decode_usage_limits(raw_value: Optional[str]) -> List[Dict[str, Any]]:
        if not raw_value:
            return []
        try:
            value = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []

    @classmethod
    def _usage_limit_summary(cls, raw_value: Optional[str]) -> str:
        from app.utils.quota_parser import usage_limit_summary
        return usage_limit_summary(cls._decode_usage_limits(raw_value))
    INTERNAL_SEAT_TYPES = {"standard", "premium"}
    PREMIUM_PROVIDER_SEAT_TYPE = "prolite"
    SEAT_TYPE_LABELS = {
        "standard": "标准席位",
        "default": "标准席位",
        "premium": "高级席位",
        "prolite": "高级席位",
        "usage_based": "用量席位",
        "automation": "自动化席位",
    }

    @staticmethod
    def _append_warranty_seat_condition(conditions: List[Any], warranty_required: Optional[bool], seat_type: str = "standard") -> None:
        if warranty_required is None:
            return
        conditions.append(warranty_seat_enabled_clause(seat_type, warranty_required))
    PLACEHOLDER_ACCOUNT_IDS = {"default", "personal", "none", "null", "me", "self"}

    @staticmethod
    def resolve_max_seats(
        accounts: List[Dict[str, Any]],
        id_token: Optional[str] = None,
    ) -> tuple:
        """解析 Team 的真实最大席位。

        优先级：账号接口返回的 max_seats（chatgpt.get_account_info 已做候选 key 解析）
        → id_token claims（organizations.limits 等）→ 都解析不到返回 (None, None)，
        由调用方回退默认席位并标记 seat_source="default"。

        Returns:
            (max_seats, seat_source)：seat_source ∈ {"real", None}
        """
        from app.utils.seat_parser import extract_max_seats_from_id_token

        for acc in accounts or []:
            max_seats = acc.get("max_seats")
            if isinstance(max_seats, int) and max_seats > 0:
                return max_seats, "real"
        if id_token:
            max_seats = extract_max_seats_from_id_token(id_token)
            if max_seats:
                return max_seats, "real"
        return None, None

    @staticmethod
    def _clamp_max_members(max_members: Optional[int]) -> int:
        """把席位上限钳制到合法范围 1~100，非法回退 6。"""
        try:
            value = int(max_members)
        except (TypeError, ValueError):
            return 6
        if value < 1 or value > 100:
            return 6
        return value

    @classmethod
    def _normalize_seat_type(cls, value: Any) -> str:
        normalized = str(value or "standard").strip().lower()
        return "premium" if normalized in {"premium", "prolite"} else "standard"

    async def _get_premium_pool(
        self,
        db_session: AsyncSession,
        team_id: int,
        *,
        create: bool = False,
    ) -> Optional[TeamSeatPool]:
        pool = (await db_session.execute(
            select(TeamSeatPool).where(
                TeamSeatPool.team_id == team_id,
                TeamSeatPool.seat_type == "premium",
            )
        )).scalar_one_or_none()
        if pool is None and create:
            pool = TeamSeatPool(
                team_id=team_id,
                seat_type="premium",
                provider_seat_type=self.PREMIUM_PROVIDER_SEAT_TYPE,
                manual_limit=0,
                enabled=True,
                limit_source="official",
            )
            db_session.add(pool)
            await db_session.flush()
        return pool

    @staticmethod
    def _apply_official_premium_limit(
        pool: TeamSeatPool,
        official_limit: Optional[int],
    ) -> bool:
        """Refresh auto-mode capacity without overwriting a manual override."""
        if official_limit is None:
            return False
        if (pool.limit_source or "official") == "manual":
            created_at = getattr(pool, "created_at", None)
            updated_at = getattr(pool, "updated_at", None)
            legacy_untouched_zero_pool = (
                created_at is not None
                and updated_at is not None
                and created_at == updated_at
                and int(pool.manual_limit or 0) == 0
                and int(pool.remote_member_count or 0) == 0
                and int(pool.reserved_count or 0) == 0
            )
            if not legacy_untouched_zero_pool:
                return False
        pool.manual_limit = max(0, int(official_limit))
        pool.limit_source = "official"
        return True

    @classmethod
    def _premium_pool_has_available_seat(
        cls,
        pool: Optional[TeamSeatPool],
        team: Optional[Team] = None,
    ) -> bool:
        if pool is None or not bool(pool.enabled):
            return False
        if team is not None:
            return cls._premium_seat_availability(team, pool).get("available", False)
        return (
            int(pool.manual_limit or 0)
            > int(pool.remote_member_count or 0) + int(pool.reserved_count or 0)
        )

    async def update_premium_seat_pool(
        self,
        team_id: int,
        db_session: AsyncSession,
        *,
        enabled: Optional[bool] = None,
        manual_limit: Optional[int] = None,
        provider_seat_type: Optional[str] = None,
        limit_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        team = await db_session.get(Team, team_id)
        if team is None or team.pool_type != "normal":
            return {"success": False, "error": "Team 不存在"}
        pool = await self._get_premium_pool(db_session, team_id, create=True)
        normalized_source = str(limit_source or "").strip().lower() or None
        if normalized_source not in {None, "official", "manual"}:
            return {"success": False, "error": "高级席位上限来源只能选择自动读取或手动设置"}
        if provider_seat_type is not None:
            provider_seat_type = str(provider_seat_type).strip()
            if not provider_seat_type or len(provider_seat_type) > 64:
                return {"success": False, "error": "高级席位类型标识无效"}
            pool.provider_seat_type = provider_seat_type
        # 兼容旧调用方：只传上限时仍视为手动设置。
        if manual_limit is not None and normalized_source is None:
            normalized_source = "manual"
        if normalized_source == "official":
            official_limit = self._official_premium_limit(team, pool.provider_seat_type)
            if official_limit is None:
                return {"success": False, "error": "尚未读取到官方高级席位上限，请先刷新 Team"}
            pool.manual_limit = official_limit
            pool.limit_source = "official"
        elif manual_limit is not None:
            try:
                manual_limit = int(manual_limit)
            except (TypeError, ValueError):
                return {"success": False, "error": "高级席位上限必须是整数"}
            if manual_limit < 0 or manual_limit > 1000:
                return {"success": False, "error": "高级席位上限必须在 0 到 1000 之间"}
            if manual_limit < int(pool.remote_member_count or 0) + int(pool.reserved_count or 0):
                return {"success": False, "error": "高级席位上限不能低于当前已用或已锁定席位"}
            pool.manual_limit = manual_limit
            pool.limit_source = "manual"
        elif normalized_source == "manual":
            pool.limit_source = "manual"
        if enabled is not None:
            pool.enabled = bool(enabled)
        await db_session.commit()
        return {
            "success": True,
            "pool": {
                "team_id": team_id,
                "seat_type": "premium",
                "provider_seat_type": pool.provider_seat_type,
                "manual_limit": int(pool.manual_limit or 0),
                "official_limit": self._official_premium_limit(team, pool.provider_seat_type),
                "limit_source": pool.limit_source or "official",
                "remote_member_count": int(pool.remote_member_count or 0),
                "reserved_count": int(pool.reserved_count or 0),
                "enabled": bool(pool.enabled),
                "available": max(
                    int(pool.manual_limit or 0)
                    - int(pool.remote_member_count or 0)
                    - int(pool.reserved_count or 0),
                    0,
                ),
            },
        }

    @staticmethod
    def _find_account_by_identifier(
        accounts: List[Dict[str, Any]],
        identifier: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """用真实 account_id 或其 organization_id 定位 Team 工作区。"""
        normalized = str(identifier or "").strip().lower()
        if not normalized:
            return None
        for account in accounts or []:
            if str(account.get("account_id") or "").strip().lower() == normalized:
                return account
        for account in accounts or []:
            if str(account.get("organization_id") or "").strip().lower() == normalized:
                return account
        return None

    def __init__(self):
        """初始化 Team 管理服务"""
        from app.services.chatgpt import chatgpt_service
        self.chatgpt_service = chatgpt_service
        self.token_parser = TokenParser()
        self.jwt_parser = JWTParser()
        # asyncio.create_task 仅持弱引用，需要一个 set 把后台任务挂住，
        # 否则 GC 可能在任务跑完前回收 Task 对象，导致后台校验静默丢失。
        self._background_tasks: set = set()

    def _parse_remote_expires_at(self, expires_at_raw: Optional[str]) -> Optional[datetime]:
        """将 OpenAI 返回的 expires_at 解析为本地时区语义的 naive datetime。"""
        if not expires_at_raw:
            return None

        try:
            normalized = str(expires_at_raw).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is not None:
                local_tz = pytz.timezone(settings.timezone)
                return dt.astimezone(local_tz).replace(tzinfo=None)
            return dt
        except Exception as e:
            logger.warning(f"解析过期时间失败: {e}")
            return None

    def _normalize_account_id(self, account_id: Optional[str]) -> Optional[str]:
        """清理 OAuth 回调中常见的占位 account_id（如 default）。"""
        value = str(account_id or "").strip()
        if not value:
            return None
        if value.lower() in self.PLACEHOLDER_ACCOUNT_IDS:
            return None
        return value

    async def _hydrate_missing_id_token(
        self,
        *,
        db_session: AsyncSession,
        access_token: Optional[str],
        refresh_token: Optional[str],
        session_token: Optional[str],
        client_id: Optional[str],
        account_id: Optional[str],
        identifier: str,
        id_token: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        """
        在 code flow 未直接返回 id_token 时，优先通过 RT/ST 补刷一次，把 id_token 持久化所需数据补全。
        失败时不阻断导入/更新，仅返回当前可用数据。
        """
        hydrated = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "session_token": session_token,
            "id_token": id_token,
        }

        if hydrated["id_token"]:
            return hydrated

        normalized_client_id = str(client_id or "").strip()
        normalized_account_id = self._normalize_account_id(account_id)

        if refresh_token and normalized_client_id:
            refresh_result = await self.chatgpt_service.refresh_access_token_with_refresh_token(
                refresh_token,
                normalized_client_id,
                db_session,
                identifier=identifier,
            )
            if refresh_result.get("success"):
                hydrated["access_token"] = refresh_result.get("access_token") or hydrated["access_token"]
                hydrated["refresh_token"] = refresh_result.get("refresh_token") or hydrated["refresh_token"]
                hydrated["id_token"] = refresh_result.get("id_token") or hydrated["id_token"]
                if hydrated["id_token"]:
                    logger.info("通过 refresh_token 成功补齐 id_token")
                    return hydrated
            else:
                logger.warning("通过 refresh_token 补齐 id_token 失败: %s", refresh_result.get("error"))

        if session_token:
            refresh_result = await self.chatgpt_service.refresh_access_token_with_session_token(
                session_token,
                db_session,
                account_id=normalized_account_id,
                identifier=identifier,
            )
            if refresh_result.get("success"):
                hydrated["access_token"] = refresh_result.get("access_token") or hydrated["access_token"]
                hydrated["session_token"] = refresh_result.get("session_token") or hydrated["session_token"]
                hydrated["id_token"] = refresh_result.get("id_token") or hydrated["id_token"]
                if hydrated["id_token"]:
                    logger.info("通过 session_token 成功补齐 id_token")
                    return hydrated
            else:
                logger.warning("通过 session_token 补齐 id_token 失败: %s", refresh_result.get("error"))

        return hydrated

    async def reserve_seat_if_available(
        self,
        team_id: int,
        db_session: AsyncSession,
        pool_type: str = "normal",
        warranty_required: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        以数据库原子更新的方式预留一个席位。

        这样即使在多 worker / 多实例环境中，也不会仅依赖进程内锁导致超拉。
        """
        current_time = get_now()
        team_snapshot = await db_session.get(Team, team_id)
        if team_snapshot is None:
            return {"success": False, "error": f"目标 Team {team_id} 不存在"}
        availability = self._standard_seat_availability(team_snapshot)
        if not availability["available"]:
            return {"success": False, "error": "工作区当前没有可分配的标准席位，请稍后重试"}

        # A Team can remain in ``full`` after a provider refresh because the
        # legacy local max_members value was lower than the official paid
        # capacity.  Reconcile the local standard counters from the complete
        # official snapshot before applying the atomic reservation predicate.
        # Local order holds remain in reserved_members and are therefore not
        # lost by this refresh.
        official = self._complete_seat_snapshot(team_snapshot, "default")
        if official is not None:
            try:
                team_snapshot.current_members = max(0, int(official["occupied"]))
                team_snapshot.max_members = max(0, int(official["paid"]))
                await db_session.flush()
            except (KeyError, TypeError, ValueError):
                # The Python availability check above remains authoritative
                # when an older or partial snapshot cannot be normalized.
                pass

        reserve_conditions = [
            Team.id == team_id,
            Team.pool_type == pool_type,
            Team.redemption_enabled.is_(True),
            Team.identity_status != "invalid",
            Team.status.in_(("active", "full")),
            self._standard_seat_capacity_condition(),
            or_(Team.expires_at.is_(None), Team.expires_at >= current_time),
        ]
        self._append_warranty_seat_condition(reserve_conditions, warranty_required)
        reserve_stmt = (
            update(Team)
            .where(*reserve_conditions)
            .values(
                current_members=Team.current_members + 1,
            )
        )
        reserve_result = await db_session.execute(reserve_stmt)
        if (reserve_result.rowcount or 0) <= 0:
            team = await db_session.get(Team, team_id)
            if not team:
                return {"success": False, "error": f"目标 Team {team_id} 不存在"}
            if team.pool_type != pool_type:
                return {"success": False, "error": f"目标 Team {team_id} 不属于当前兑换池"}
            if warranty_required is not None and team_warranty_enabled(team, "standard") != bool(warranty_required):
                mode_label = "已开启质保的 Team" if warranty_required else "未开启质保的 Team"
                return {"success": False, "error": f"当前兑换码仅可加入{mode_label}"}
            if team.expires_at and team.expires_at < current_time:
                team.status = "expired"
                await db_session.flush()
                return {"success": False, "error": f"目标 Team {team_id} 已过期"}
            if (
                getattr(team, "redemption_enabled", True) is not False
                and int(team.current_members or 0) + int(team.reserved_members or 0)
                >= self._standard_seat_limit(team)
            ):
                team.status = "full"
            elif getattr(team, "redemption_enabled", True) is False:
                team.status = "error"
                await db_session.flush()
                return {"success": False, "error": "该 Team 已关闭兑换，请联系管理员"}
            if team.status == "full":
                await db_session.flush()
                return {"success": False, "error": "该 Team 已满, 请选择其他 Team 尝试"}
            return {
                "success": False,
                "error": f"目标 Team {team_id} 不可用 ({team.status})"
            }

        team = await db_session.get(Team, team_id)
        if not team:
            return {"success": False, "error": f"目标 Team {team_id} 不存在"}
        if (
            getattr(team, "redemption_enabled", True) is not False
            and int(team.current_members or 0) + int(team.reserved_members or 0)
            >= self._standard_seat_limit(team)
        ):
            team.status = "full"
        elif team.status == "full":
            # The provider still reports a usable seat, so do not leave the
            # stale full marker blocking the next routing pass.
            team.status = "active"

        return {"success": True, "team": team, "error": None}

    async def reserve_premium_seat_if_available(
        self,
        team_id: int,
        db_session: AsyncSession,
        warranty_required: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Reserve one manually configured premium seat without touching standard counters."""
        now = get_now()
        team = await db_session.get(Team, team_id)
        if team is None or team.pool_type != "normal":
            return {"success": False, "error": "目标 Team 不存在"}
        if getattr(team, "redemption_enabled", True) is False:
            return {"success": False, "error": "该 Team 已关闭兑换，请联系管理员"}
        if team.expires_at and team.expires_at < now:
            return {"success": False, "error": "目标 Team 已过期"}
        pool = await self._get_premium_pool(db_session, team_id)
        if pool is None or not bool(pool.enabled):
            return {"success": False, "error": "高级席位未启用，请稍后重试"}
        provider_values = self._seat_inventory_values(
            team,
            self.PREMIUM_PROVIDER_SEAT_TYPE,
            pool,
            apply_pool_policy=False,
            include_reserved=False,
        )
        provider_available = int(provider_values["available"])
        provider_occupied = int(provider_values["occupied"])
        if provider_available <= 0:
            return {"success": False, "error": "工作区当前没有可分配的高级席位，请稍后重试"}
        if warranty_required is not None and team_warranty_enabled(team, "premium") != bool(warranty_required):
            return {"success": False, "error": "当前兑换码仅可加入匹配质保类型的 Team"}
        eligible_conditions = [Team.id == team_id, Team.pool_type == "normal",
            Team.identity_status != "invalid",
            Team.redemption_enabled.is_(True),
            Team.status.in_(("active", "full")), or_(Team.expires_at.is_(None), Team.expires_at >= now)]
        self._append_warranty_seat_condition(eligible_conditions, warranty_required, "premium")
        policy_limit = self._premium_policy_limit(team, pool, provider_values["capacity"])
        if policy_limit is None:
            return {"success": False, "error": "尚未读取到高级席位上限，请先刷新 Team"}
        source = str(getattr(pool, "limit_source", "official") or "official").lower()
        local_occupied = (
            int(pool.remote_member_count or 0)
            if source == "manual"
            else provider_occupied
        )
        result = await db_session.execute(
            update(TeamSeatPool)
            .where(
                TeamSeatPool.team_id == team_id,
                TeamSeatPool.team_id.in_(select(Team.id).where(*eligible_conditions)),
                TeamSeatPool.seat_type == "premium",
                TeamSeatPool.enabled.is_(True),
                # Keep the atomic update aligned with the Python candidate
                # calculation.  ``provider_available`` is the unadjusted
                # operational free count; local reservations consume it once.
                TeamSeatPool.reserved_count < provider_available,
                # Official mode uses the current provider count. Manual mode
                # continues to enforce the administrator's local ceiling.
                TeamSeatPool.reserved_count + local_occupied < policy_limit,
            )
            .values(reserved_count=TeamSeatPool.reserved_count + 1)
        )
        if (result.rowcount or 0) <= 0:
            return {"success": False, "error": "高级席位库存不足或尚未启用"}
        return {"success": True, "team": team, "pool": pool, "error": None}

    async def release_premium_reserved_seat(
        self,
        team_id: int,
        db_session: AsyncSession,
    ) -> None:
        await db_session.execute(
            update(TeamSeatPool)
            .where(
                TeamSeatPool.team_id == team_id,
                TeamSeatPool.seat_type == "premium",
                TeamSeatPool.reserved_count > 0,
            )
            .values(reserved_count=TeamSeatPool.reserved_count - 1)
        )

    @classmethod
    def _bump_premium_snapshot_after_invite(cls, team: Team) -> None:
        """Reflect a successful premium invite immediately in local inventory."""
        capacity = cls._decode_seat_capacity(getattr(team, "remote_seat_capacity", None))
        details = capacity.get(cls.PREMIUM_PROVIDER_SEAT_TYPE)
        if not isinstance(details, dict):
            return
        try:
            existing_occupied = max(0, int(details.get("occupied") or 0))
            pending = max(0, int(details.get("pending_invites") or 0))
            joined_raw = details.get("joined")
            joined = max(
                0,
                int(joined_raw) if joined_raw is not None else existing_occupied - pending,
            )
            paid = max(0, int(details.get("paid") or 0))
            available = max(0, int(details.get("available") or 0))
        except (TypeError, ValueError):
            return
        pending += 1
        occupied = max(existing_occupied, joined + pending)
        details.update({
            "joined": joined,
            "pending_invites": pending,
            "occupied": occupied,
            "operational_available": max(0, min(available, paid - occupied)),
        })
        capacity[cls.PREMIUM_PROVIDER_SEAT_TYPE] = details
        team.remote_seat_capacity = json.dumps(
            capacity, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        )

    async def consume_premium_reserved_seat(
        self,
        team_id: int,
        db_session: AsyncSession,
    ) -> None:
        result = await db_session.execute(
            update(TeamSeatPool)
            .where(
                TeamSeatPool.team_id == team_id,
                TeamSeatPool.seat_type == "premium",
                TeamSeatPool.reserved_count > 0,
            )
            .values(
                reserved_count=TeamSeatPool.reserved_count - 1,
                remote_member_count=TeamSeatPool.remote_member_count + 1,
            )
        )
        if (result.rowcount or 0) <= 0:
            raise ValueError("高级席位预留计数异常")
        team = await db_session.get(Team, team_id)
        if team is not None:
            self._bump_premium_snapshot_after_invite(team)

    async def release_reserved_seat(
        self,
        team_id: int,
        db_session: AsyncSession,
        pool_type: str = "normal"
    ) -> None:
        """释放一次已预留的席位，并回写 Team 状态。"""
        team = await db_session.get(Team, team_id)
        if not team or team.pool_type != pool_type:
            return

        if team.current_members > 0:
            team.current_members -= 1

        if team.status == "deactivated":
            return
        if (
            getattr(team, "redemption_enabled", True) is not False
            and int(team.current_members or 0) + int(team.reserved_members or 0)
            >= self._standard_seat_limit(team)
        ):
            team.status = "full"
        elif getattr(team, "redemption_enabled", True) is False:
            team.status = "error"
        elif team.expires_at and team.expires_at < get_now():
            team.status = "expired"
        else:
            team.status = "active"

    async def _handle_api_error(self, result: Dict[str, Any], team: Team, db_session: AsyncSession) -> bool:
        """
        检查结果是否表示账号被封禁、Token 失效或 Team 已满,如果是则更新状态
        
        Returns:
            bool: 是否已处理致命错误
        """
        error_code = str(result.get("error_code") or "").lower()
        status_code = int(result.get("status_code") or 0)
        error_msg = str(result.get("error", "")).lower()

        # A rejected request is not an account state transition.
        rate_limit_codes = {"rate_limit_exceeded", "too_many_requests", "requests_limit_reached"}
        is_rate_limited = (
            status_code == 429
            or error_code in rate_limit_codes
            or "429" in error_msg
            or "too many requests" in error_msg
            or "rate limit" in error_msg
            or "rate_limit" in error_msg
        )
        if is_rate_limited:
            logger.warning(
                "Team %s (%s) 请求被上游限流，本次请求失败，母号状态保持 (code=%s, msg=%s)",
                team.id,
                team.email,
                error_code,
                error_msg,
            )
            return True

        delinquent_codes = {"subscription_delinquent", "billing_delinquent", "payment_required"}
        delinquent_keywords = (
            "delinquent subscription",
            "subscription is delinquent",
            "account is delinquent",
            "billing delinquent",
            "payment required",
        )
        is_delinquent = (
            error_code in delinquent_codes
            or any(keyword in error_msg for keyword in delinquent_keywords)
        )
        if is_delinquent:
            logger.warning(
                "检测到 Team 订阅欠费 (status=%s, code=%s, msg=%s)，更新 Team %s (%s) 状态为 delinquent",
                status_code,
                error_code,
                error_msg,
                team.id,
                team.email,
            )
            team.status = "delinquent"
            team.error_count = 0
            try:
                from app.services.seat_inventory import seat_inventory_service
                _released = await seat_inventory_service.release_dead_team_reservations(
                    db_session, team.id)
                if _released:
                    logger.warning("Team %s 转为 delinquent，已释放 %d 个遗留预留", team.id, _released)
            except Exception as _exc:
                logger.warning("Team %s delinquent 释放遗留预留失败: %s", team.id, _exc)
            await db_session.commit()
            return True
        
        # 1. 工作区停用与账号封禁是不同状态，后台必须明确区分。
        deactivated_codes = {"account_deactivated", "deactivated_workspace"}
        deactivated_keywords = [
            "account_deactivated",
            "account has been deactivated",
            "account is deactivated",
            "this account is deactivated",
            "deactivated_workspace",
        ]
        is_deactivated = (
            error_code in deactivated_codes
            or any(keyword in error_msg for keyword in deactivated_keywords)
        )
        if is_deactivated:
            logger.warning(
                "检测到工作区已停用 (code=%s, msg=%s)，更新 Team %s (%s) 状态为 deactivated",
                error_code,
                error_msg,
                team.id,
                team.email,
            )
            team.status = "deactivated"
            await db_session.commit()
            return True

        # 1.1 判定是否为“封号/永久失效”类致命错误
        # 明确的错误码匹配
        ban_codes = {
            "account_suspended",
            "account_not_found",
            "user_not_found",
        }
        is_banned = error_code in ban_codes

        # 关键词匹配 (针对不同接口返回的文本差异，尤其是刷新 Token 时 description 里的信息)
        if not is_banned:
            ban_keywords = [
                "account_suspended",
                "account is suspended",
                "account was deleted",
                "user_not_found",
            ]
            if any(kw in error_msg for kw in ban_keywords):
                is_banned = True

        # session_token 失效不等于账号封禁，允许后续走 refresh_token 刷新。
        if "session_invalidated" in error_msg:
            logger.info(f"Team {team.id} session_token 已失效，继续尝试其他刷新方式")
            return False

        expired_codes = {
            "token_invalidated",
            "token_expired",
            "invalid_token",
            "invalid_authentication",
            "workspace_not_found",
        }
        expired_keywords = (
            "token has been invalidated",
            "token_invalidated",
            "token is expired",
            "token_expired",
            "invalid authentication",
            "invalid access token",
            "authentication required",
            "workspace not found",
        )
        full_keywords = [
            "maximum number of seats",
            "reached maximum number of seats",
            "no seats available",
        ]
        is_expired = not any(keyword in error_msg for keyword in full_keywords) and (
            error_code in expired_codes
            or status_code == 401
            or any(keyword in error_msg for keyword in expired_keywords)
        )

        # 1.2 判定是否为“虚假成功” (Ghost Success)
        if error_code == "ghost_success":
            logger.error(f"检测到 Team {team.id} ({team.email}) 存在“虚假成功”现象 (邀请返回 200 但列表无成员)，标记为 error")
            team.status = "error"
            await db_session.commit()
            return True

        if is_banned:
            # 简化状态描述判断
            if any(x in error_msg for x in ["suspended", "not found", "deleted"]):
                status_desc = "封禁"
            else:
                status_desc = "失效"
                
            logger.warning(f"检测到账号{status_desc} (code={error_code}, msg={error_msg}), 更新 Team {team.id} ({team.email}) 状态为 banned")
            team.status = "banned"
            await db_session.commit()
            return True

        if is_expired:
            logger.warning(
                "检测到 Team 凭证或工作区已失效 (status=%s, code=%s, msg=%s)，更新 Team %s 为 expired",
                status_code,
                error_code,
                error_msg,
                team.id,
            )
            team.status = "expired"
            team.error_count = (team.error_count or 0) + 1
            await db_session.commit()
            return True

        # 2. 判定是否为“席位已满”错误
        if any(kw in error_msg for kw in full_keywords):
            logger.warning(f"检测到 Team 席位已满 (msg={error_msg}), 更新 Team {team.id} ({team.email}) 状态为 full")
            team.status = "full"
            # 学习真实的席位上限: 如果当前探测到的成员数小于预设的最大值，说明该团队实际容量较小
            if team.current_members > 0 and team.current_members < team.max_members:
                logger.info(f"修正 Team {team.id} 的最大成员数: {team.max_members} -> {team.current_members}")
                team.max_members = team.current_members
            elif team.current_members >= team.max_members:
                # 进位修正，确保逻辑闭环
                team.current_members = team.max_members

            await db_session.commit()
            return True

        # 2.5 判定是否为“已在团队中” (这通常被视为成功的变种)
        already_in_keywords = ["already in workspace", "already in team", "already a member"]
        if any(kw in error_msg for kw in already_in_keywords):
            logger.info(f"Team {team.id} 提示用户已在团队中: {error_msg}")
            # 虽然提示错误，但在业务逻辑上应视为加入成功
            return False # 返回 False 表示不是致命故障，允许后续逻辑（如下车/同步）继续

        # 3. 判定是否为 Token 过期 (需刷新)
        is_token_expired = error_code == "token_expired" or "token_expired" in error_msg or "token is expired" in error_msg
        
        # 4. 处理其他所有非致命错误 (累加错误次数)
        # 只要走到这里，说明不是封号也不是满员，统统记录错误
        logger.warning(f"Team {team.id} ({team.email}) 请求出错 (code={error_code}, msg={error_msg})")
        
        team.error_count = (team.error_count or 0) + 1
        if team.error_count >= 3:
            # 如果错误次数达标且是 Token 问题，标记为 expired 提高可读性
            if is_token_expired:
                logger.error(f"Team {team.id} 连续 Token 错误，标记为 expired")
                team.status = "expired"
            else:
                logger.error(f"Team {team.id} 连续错误 {team.error_count} 次，标记为 error")
                team.status = "error"
        
        # 如果是 Token 过期，标记状态等待后台调度任务去刷新。
        # 注意：以前这里会同步调用 self.ensure_access_token，而 ensure_access_token 在
        # 刷新失败时又会回调 _handle_api_error，形成 _handle_api_error ↔ ensure_access_token
        # 互相递归的风险；这里改为仅更新状态，刷新交给上层（手动刷新接口、调度任务）统一触发。
        if is_token_expired and team.status not in {"banned", "expired", "deactivated"}:
            logger.error(f"Team {team.id} Token 过期，标记为 expired 并等待下一次刷新")
            team.status = "expired"

        await db_session.commit()
        return True
        
    @staticmethod
    def _admin_error(error_code: str, error: str, message: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
        """为管理员页面构造结构化错误响应。"""
        payload: Dict[str, Any] = {
            "success": False,
            "message": message,
            "error_code": error_code,
            "error": error,
        }
        payload.update(extra)
        return payload

    async def _reset_error_status(self, team: Team, db_session: AsyncSession) -> None:
        """
        成功执行请求后重置错误计数并尝试从 error 状态恢复
        """
        # Remote calls may commit or refresh the session before this method is
        # reached. Read a fresh row instead of touching an expired ORM object
        # from an async context, which can raise MissingGreenlet.
        from sqlalchemy import inspect
        identity = inspect(team).identity
        if not identity:
            return
        current = await db_session.get(Team, identity[0], populate_existing=True)
        if current is None:
            return
        current.error_count = 0
        if current.status == "error" and getattr(current, "redemption_enabled", True) is not False:
            # 恢复时也要校验是否满员或到期
            if current.current_members >= current.max_members:
                logger.info(f"Team {current.id} ({current.email}) 请求成功, 将状态从 error 恢复为 full")
                current.status = "full"
            elif current.expires_at and current.expires_at < get_now():
                logger.info(f"Team {current.id} ({current.email}) 请求成功, 将状态从 error 恢复为 expired")
                current.status = "expired"
            else:
                logger.info(f"Team {current.id} ({current.email}) 请求成功, 将状态从 error 恢复为 active")
                current.status = "active"
        await db_session.commit()

    @staticmethod
    def _normalize_member_email(email: Optional[str]) -> Optional[str]:
        """统一邮箱格式，避免大小写和空白差异导致重复记录。"""
        if not email:
            return None
        normalized = str(email).strip().lower()
        return normalized or None

    @staticmethod
    def _normalize_redemption_code(code: Optional[str]) -> Optional[str]:
        normalized = str(code or "").strip().upper()
        return normalized or None

    async def _prepare_admin_invite_code(
        self,
        code: str,
        db_session: AsyncSession,
        *,
        team_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Validate and atomically claim an unused code for one admin invite."""
        normalized_code = self._normalize_redemption_code(code)
        if not normalized_code:
            return self._admin_error("code_required", "后台邀请必须填写兑换码")

        from app.services.redemption import redemption_service

        validation = await redemption_service.validate_code(normalized_code, db_session)
        if not validation.get("success"):
            return self._admin_error(
                "code_validation_failed",
                validation.get("error") or "兑换码校验失败",
            )
        if not validation.get("valid"):
            return self._admin_error(
                "code_unavailable",
                validation.get("reason") or "兑换码不可用",
            )

        redemption_code = (await db_session.execute(
            select(RedemptionCode).where(RedemptionCode.code == normalized_code)
        )).scalar_one_or_none()
        if redemption_code is None:
            return self._admin_error("code_not_found", "兑换码不存在")
        from app.services.product_inventory import allowed_team_ids, workspace_policy_from_code
        allowed = allowed_team_ids(workspace_policy_from_code(redemption_code))
        if allowed is not None and (team_id is None or int(team_id) not in allowed):
            return self._admin_error("workspace_not_allowed", "此卡密不能加入所选母号空间")
        if redemption_code.pool_type != "normal":
            return self._admin_error("retired_code_pool", "福利兑换码已退役，不能用于后台邀请")
        if getattr(redemption_code, "redemption_policy", "standard") == "multi_account":
            return self._admin_error(
                "multi_account_confirmation_required",
                "多账号质保码请通过专用新增或换绑确认入口使用",
            )
        allocated_agent_order = bool(await db_session.scalar(
            select(AgentCodeAllocation.id).where(
                AgentCodeAllocation.redemption_code_id == redemption_code.id
            ).limit(1)
        ))
        if allocated_agent_order:
            return self._admin_error(
                "agent_order_code_not_allowed",
                "代理订单卡已有独立订单生命周期，不能用于后台手动邀请",
            )
        reserved_order_card = bool(await db_session.scalar(
            select(SeatReservation.id).where(
                SeatReservation.redemption_code_id == redemption_code.id
            ).limit(1)
        ))
        if reserved_order_card:
            return self._admin_error(
                "order_reserved_code_not_allowed",
                "代理订单预留卡已绑定固定工作区，不能用于后台手动邀请",
            )
        if redemption_code.status != "unused":
            return self._admin_error("code_unavailable", "兑换码已被使用或不可用")

        claim_token = f"admin-{secrets.token_hex(16)}"
        stale_before = get_now() - timedelta(minutes=5)
        claim_result = await db_session.execute(
            update(RedemptionCode)
            .where(
                RedemptionCode.id == redemption_code.id,
                RedemptionCode.status == "unused",
                or_(
                    RedemptionCode.redeeming_token.is_(None),
                    RedemptionCode.redeeming_at.is_(None),
                    RedemptionCode.redeeming_at < stale_before,
                ),
            )
            .values(redeeming_token=claim_token, redeeming_at=get_now())
        )
        if (claim_result.rowcount or 0) != 1:
            await db_session.rollback()
            return self._admin_error("code_in_progress", "兑换码正在被其他请求使用，请稍后重试")
        await db_session.commit()

        redemption_code = (await db_session.execute(
            select(RedemptionCode).where(RedemptionCode.id == redemption_code.id)
        )).scalar_one()
        seat_type = (
            "premium"
            if str(redemption_code.seat_type or "standard").strip().lower() == "premium"
            else "standard"
        )
        return {
            "success": True,
            "redemption_code": redemption_code,
            "claim_token": claim_token,
            "seat_type": seat_type,
        }

    async def _release_admin_invite_code_claim(
        self,
        code_id: Optional[int],
        claim_token: Optional[str],
        db_session: AsyncSession,
    ) -> None:
        if not code_id or not claim_token:
            return
        await db_session.execute(
            update(RedemptionCode)
            .where(
                RedemptionCode.id == int(code_id),
                RedemptionCode.redeeming_token == claim_token,
            )
            .values(redeeming_token=None, redeeming_at=None)
        )
        await db_session.commit()

    async def _reconcile_redemption_binding_for_email(
        self,
        email: str,
        db_session: AsyncSession,
    ) -> bool:
        """Correct a stale record only when one joined Team is unambiguous."""
        normalized_email = self._normalize_member_email(email)
        if not normalized_email:
            return False
        await db_session.flush()

        joined_mappings = (await db_session.execute(
            select(TeamEmailMapping).where(
                TeamEmailMapping.email == normalized_email,
                TeamEmailMapping.status == TEAM_EMAIL_STATUS_JOINED,
            )
        )).scalars().all()
        if len(joined_mappings) != 1:
            return False

        active_records = (await db_session.execute(
            select(RedemptionRecord).where(
                func.lower(RedemptionRecord.email) == normalized_email,
                RedemptionRecord.status == "active",
            )
        )).scalars().all()
        if len(active_records) != 1:
            return False

        target_team_id = int(joined_mappings[0].team_id)
        record = active_records[0]
        if int(record.team_id) == target_team_id:
            return False

        old_mapping = (await db_session.execute(
            select(TeamEmailMapping).where(
                TeamEmailMapping.team_id == int(record.team_id),
                TeamEmailMapping.email == normalized_email,
            )
        )).scalar_one_or_none()
        if old_mapping is None or old_mapping.status != TEAM_EMAIL_STATUS_REMOVED:
            return False

        redemption_code = (await db_session.execute(
            select(RedemptionCode).where(RedemptionCode.code == record.code)
        )).scalar_one_or_none()
        if (
            redemption_code is None
            or self._normalize_member_email(redemption_code.used_by_email) != normalized_email
            or int(redemption_code.used_team_id or 0) != int(record.team_id)
        ):
            return False

        target_team = await db_session.get(Team, target_team_id)
        if target_team is None or target_team.status == "deleted":
            return False

        # An order-reserved card owns inventory on a specific Team. Moving only
        # the record/code would split the visible mother account from the actual
        # reservation and corrupt both seat counts, so leave it for explicit
        # inventory-aware repair instead of silently rebinding half the state.
        reservation_id = await db_session.scalar(
            select(SeatReservation.id).where(
                SeatReservation.redemption_code_id == redemption_code.id
            ).limit(1)
        )
        if reservation_id is not None:
            logger.warning(
                "跳过订单预留卡 %s 的自动跨 Team 纠正: reservation=%s, %s -> %s",
                redemption_code.code,
                reservation_id,
                record.team_id,
                target_team_id,
            )
            return False

        from app.services.redemption import redemption_service

        await redemption_service.rebind_active_record_team(
            db_session,
            record,
            redemption_code,
            target_team,
        )
        logger.info(
            "已纠正邮箱 %s 的兑换绑定: Team %s -> Team %s",
            normalized_email,
            old_mapping.team_id,
            target_team_id,
        )
        return True

    @staticmethod
    def _member_email_from_payload(member: Dict[str, Any]) -> Optional[str]:
        """兼容成员接口的 email/email_address/profile.email 字段。"""
        if not isinstance(member, dict):
            return None
        profile = member.get("profile")
        profile_email = profile.get("email") if isinstance(profile, dict) else None
        return TeamService._normalize_member_email(
            member.get("email")
            or member.get("email_address")
            or member.get("user_email")
            or profile_email
        )

    @staticmethod
    def _normalize_invite_status(invite: Dict[str, Any]) -> str:
        """统一邀请状态字段，优先使用语义更明确的 state/invite_status。"""
        for key in ("invite_status", "state"):
            value = invite.get(key)
            if value is None:
                continue
            normalized = str(value).strip().lower()
            if normalized:
                return normalized

        raw_status = invite.get("status")
        if raw_status is None:
            return ""

        normalized = str(raw_status).strip().lower()
        if normalized == "2":
            return "pending"
        return normalized

    def _filter_pending_invites(
        self,
        invite_items: Optional[List[Dict[str, Any]]],
        joined_emails: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """过滤仍占位的待加入邀请，并剔除与已加入成员重复的邮箱。"""
        normalized_joined = {
            email for email in (joined_emails or set()) if email
        }
        active_invite_statuses = {"pending", "invited", "sent", "open", "active"}
        pending_items: List[Dict[str, Any]] = []

        for invite in invite_items or []:
            email = self._member_email_from_payload(invite)
            if not email or email in normalized_joined:
                continue

            raw_status = self._normalize_invite_status(invite)
            if raw_status and raw_status not in active_invite_statuses:
                continue

            pending_items.append({**invite, "email_address": email})

        return pending_items

    async def _get_active_mapping_count(self, team_id: int, db_session: AsyncSession) -> int:
        """统计本地仍占位的成员/邀请数量，用作同步时的人数下限。"""
        result = await db_session.execute(
            select(func.count(TeamEmailMapping.id)).where(
                TeamEmailMapping.team_id == team_id,
                TeamEmailMapping.status.in_(ACTIVE_TEAM_EMAIL_STATUSES),
                or_(
                    TeamEmailMapping.seat_type.is_(None),
                    func.lower(TeamEmailMapping.seat_type) != self.PREMIUM_PROVIDER_SEAT_TYPE,
                ),
            )
        )
        return int(result.scalar() or 0)

    async def _apply_member_count_floor(
        self,
        team: Team,
        observed_member_count: int,
        db_session: AsyncSession,
        subscription_active: Optional[bool] = None,
        workspace_deactivated: Optional[bool] = None,
        subscription_delinquent: Optional[bool] = None,
    ) -> int:
        """将远端同步人数与本地仍活跃占位合并，避免短暂同步延迟把人数回写变小。"""
        await db_session.flush()
        snapshot = self._complete_seat_snapshot(team, "default")
        if snapshot is not None:
            # A complete snapshot already includes every pending invite. Mixing
            # it with historical mappings creates a different, invented count.
            effective_members = snapshot["occupied"]
            team.max_members = snapshot["paid"]
        else:
            active_mapping_count = await self._get_active_mapping_count(team.id, db_session)
            official_standard_count = self._decode_seat_type_counts(
                getattr(team, "remote_seat_type_counts", None)
            ).get("default")
            observed_count = (
                int(official_standard_count)
                if official_standard_count is not None
                else int(observed_member_count or 0)
            )
            effective_members = max(observed_count, active_mapping_count)
            if team.max_members and team.max_members > 0:
                effective_members = min(effective_members, team.max_members)

        team.current_members = effective_members
        premium_pool = await self._get_premium_pool(db_session, team.id)
        premium_available = self._premium_pool_has_available_seat(premium_pool, team)
        if workspace_deactivated is True:
            team.status = "deactivated"
        elif subscription_delinquent is True:
            team.status = "delinquent"
        elif subscription_active is False:
            team.status = "expired"
        elif team.expires_at and team.expires_at < get_now():
            team.status = "expired"
        elif (
            team.current_members + team.reserved_members >= self._standard_seat_limit(team)
            and not premium_available
        ):
            team.status = "full"
        else:
            team.status = "active"
        if (getattr(team, "redemption_enabled", True) is False and not getattr(team, "redemption_retry_at", None)
                and team.status in {"active", "full"}):
            team.status = "error"

        return effective_members

    async def get_active_team_ids_for_email(
        self,
        email: str,
        db_session: AsyncSession,
        pool_type: Optional[str] = None
    ) -> List[int]:
        """
        获取某邮箱当前仍占用中的 Team 列表。
        基于本地映射表判定，不访问远端接口。
        """
        normalized_email = self._normalize_member_email(email)
        if not normalized_email:
            return []

        stmt = (
            select(TeamEmailMapping.team_id)
            .join(Team, TeamEmailMapping.team_id == Team.id)
            .where(
                TeamEmailMapping.email == normalized_email,
                TeamEmailMapping.status.in_(ACTIVE_TEAM_EMAIL_STATUSES),
                Team.status.in_(["active", "full"]),
                Team.redemption_enabled.is_(True),
                or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
            )
            .order_by(TeamEmailMapping.team_id.asc())
        )
        if pool_type:
            stmt = stmt.where(Team.pool_type == pool_type)

        result = await db_session.execute(stmt)
        team_ids = result.scalars().all()
        return list(dict.fromkeys(team_ids))

    async def upsert_team_email_mapping(
        self,
        team_id: int,
        email: str,
        status: str,
        db_session: AsyncSession,
        source: str = "sync",
        seen_at: Optional[datetime] = None,
        is_admin_invited: Optional[bool] = None,
        seat_type: Optional[str] = None,
    ) -> Optional[TeamEmailMapping]:
        """创建或更新 Team-邮箱映射。

        ``is_admin_invited`` 仅在显式传 ``True`` 时打标；不传或 ``False`` 时**不会**
        清掉历史标记，避免后续同步等流程把"后台手工邀请"的白名单标记洗掉。
        """
        normalized_email = self._normalize_member_email(email)
        if not normalized_email:
            return None

        current_time = seen_at or get_now()
        stmt = select(TeamEmailMapping).where(
            TeamEmailMapping.team_id == team_id,
            TeamEmailMapping.email == normalized_email
        )
        result = await db_session.execute(stmt)
        mapping = result.scalar_one_or_none()

        if not mapping:
            mapping = TeamEmailMapping(
                team_id=team_id,
                email=normalized_email,
                status=status,
                source=source,
                last_seen_at=current_time,
                missing_sync_count=0,
                is_admin_invited=bool(is_admin_invited) if is_admin_invited else False,
                seat_type=self._normalize_provider_seat_type(seat_type),
            )
            db_session.add(mapping)
            return mapping

        mapping.status = status
        mapping.source = source
        mapping.last_seen_at = current_time
        mapping.missing_sync_count = 0
        if is_admin_invited:
            mapping.is_admin_invited = True
        if seat_type:
            mapping.seat_type = self._normalize_provider_seat_type(seat_type)
        return mapping

    async def mark_team_email_mapping_removed(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        source: str = "sync",
        seen_at: Optional[datetime] = None
    ) -> Optional[TeamEmailMapping]:
        """将 Team-邮箱映射标记为已移除。"""
        return await self.upsert_team_email_mapping(
            team_id=team_id,
            email=email,
            status=TEAM_EMAIL_STATUS_REMOVED,
            db_session=db_session,
            source=source,
            seen_at=seen_at,
        )

    async def _reconcile_team_email_mappings(
        self,
        team_id: int,
        joined_emails: set[str],
        invited_emails: set[str],
        db_session: AsyncSession,
        joined_seat_types: Optional[Dict[str, str]] = None,
        invited_seat_types: Optional[Dict[str, str]] = None,
    ) -> None:
        """
        根据一次完整同步结果，重建某个 Team 的邮箱状态映射。
        """
        seen_at = get_now()
        normalized_joined = {
            email for email in (self._normalize_member_email(item) for item in joined_emails) if email
        }
        normalized_invited = {
            email for email in (self._normalize_member_email(item) for item in invited_emails) if email
        } - normalized_joined
        joined_seat_types = joined_seat_types or {}
        invited_seat_types = invited_seat_types or {}

        stmt = select(TeamEmailMapping).where(TeamEmailMapping.team_id == team_id)
        result = await db_session.execute(stmt)
        existing_mappings = {
            mapping.email: mapping
            for mapping in result.scalars().all()
            if mapping.email
        }

        for email in normalized_joined:
            mapping = existing_mappings.get(email)
            if mapping:
                was_joined = mapping.status == TEAM_EMAIL_STATUS_JOINED
                mapping.status = TEAM_EMAIL_STATUS_JOINED
                mapping.source = "sync"
                mapping.last_seen_at = seen_at
                mapping.missing_sync_count = 0
                mapping.seat_type = self._normalize_provider_seat_type(
                    joined_seat_types.get(email, mapping.seat_type)
                )
                if not was_joined:
                    audit_business_event(
                        "team.member.joined", "member",
                        target_type="team_member", target_id=team_id, target_label=email,
                        message="成员已加入工作区", details={"team_id": team_id, "email": email},
                    )
            else:
                audit_business_event(
                    "team.member.joined", "member",
                    target_type="team_member", target_id=team_id, target_label=email,
                    message="成员已加入工作区", details={"team_id": team_id, "email": email},
                )
                db_session.add(
                    TeamEmailMapping(
                        team_id=team_id,
                        email=email,
                        status=TEAM_EMAIL_STATUS_JOINED,
                        source="sync",
                        last_seen_at=seen_at,
                        missing_sync_count=0,
                        seat_type=self._normalize_provider_seat_type(joined_seat_types.get(email)),
                    )
                )

        for email in normalized_invited:
            mapping = existing_mappings.get(email)
            if mapping:
                mapping.status = TEAM_EMAIL_STATUS_INVITED
                mapping.source = "sync"
                mapping.last_seen_at = seen_at
                mapping.missing_sync_count = 0
                mapping.seat_type = self._normalize_provider_seat_type(
                    invited_seat_types.get(email, mapping.seat_type)
                )
            else:
                db_session.add(
                    TeamEmailMapping(
                        team_id=team_id,
                        email=email,
                        status=TEAM_EMAIL_STATUS_INVITED,
                        source="sync",
                        last_seen_at=seen_at,
                        missing_sync_count=0,
                        seat_type=self._normalize_provider_seat_type(invited_seat_types.get(email)),
                    )
                )

        active_emails = normalized_joined | normalized_invited
        for email, mapping in existing_mappings.items():
            if email not in active_emails and mapping.status in ACTIVE_TEAM_EMAIL_STATUSES:
                mapping.missing_sync_count = (mapping.missing_sync_count or 0) + 1
                if mapping.missing_sync_count >= TEAM_EMAIL_SYNC_MISS_THRESHOLD:
                    # Only retire the occupancy mapping. Redemption records and
                    # used codes remain intact as immutable transaction history.
                    mapping.status = TEAM_EMAIL_STATUS_REMOVED
                    mapping.source = "sync"
                    audit_business_event(
                        "team.member.missing.detected", "member",
                        target_type="team_member", target_id=team_id, target_label=email,
                        result="warning",
                        message="连续同步未发现成员，已移除失效席位映射，未撤回使用记录",
                        details={"team_id": team_id, "email": email, "missing_sync_count": mapping.missing_sync_count},
                    )

        await db_session.flush()
        for email in normalized_joined:
            await self._reconcile_redemption_binding_for_email(email, db_session)

    async def ensure_access_token(self, team: Team, db_session: AsyncSession, force_refresh: bool = False) -> Optional[str]:
        """
        确保 AT Token 有效,如果过期则尝试刷新
        
        Args:
            team: Team 对象
            db_session: 数据库会话
            force_refresh: 是否强制刷新 (忽略过期检查)
            
        Returns:
            有效的 AT Token, 刷新失败返回 None
        """
        current_valid_token: Optional[str] = None
        access_token: Optional[str] = None

        try:
            # 1. 解密当前 Token
            access_token = encryption_service.decrypt_token(team.access_token_encrypted)
            if access_token and not self.jwt_parser.is_token_expired(access_token):
                current_valid_token = access_token

            # 2. 检查是否过期 (如果不强制刷新且未过期，则返回)
            if not force_refresh and current_valid_token:
                return current_valid_token

            if force_refresh:
                logger.info(f"Team {team.id} ({team.email}) 强制刷新 Token")
            else:
                logger.info(f"Team {team.id} ({team.email}) Token 已过期, 尝试刷新")
        except Exception as e:
            logger.error(f"解密或验证 Token 失败: {e}")
            access_token = None  # 可能是解密失败，强制走刷新流程

        # 3. 优先使用 refresh_token 刷新（无 ST 场景更稳定）
        if team.refresh_token_encrypted:
            # 自动补齐 client_id（优先 Token claim，其次系统设置）
            if not team.client_id:
                try:
                    current_at = encryption_service.decrypt_token(team.access_token_encrypted)
                    token_client_id = self.jwt_parser.extract_client_id(current_at)
                    if token_client_id:
                        team.client_id = token_client_id
                        logger.info(f"Team {team.id} 从 AT 自动提取到 client_id")
                except Exception:
                    pass

                if not team.client_id:
                    from app.services.settings import settings_service
                    fallback_client_id = await settings_service.get_setting(db_session, "token_refresh_client_id", "")
                    team.client_id = (
                        fallback_client_id.strip()
                        if fallback_client_id and fallback_client_id.strip()
                        else self.DEFAULT_OAUTH_CLIENT_ID
                    )
                    logger.info(f"Team {team.id} 使用默认 OAuth client_id")

            if not team.client_id:
                logger.warning(f"Team {team.id} 存在 refresh_token 但缺少 client_id，跳过 RT 刷新")
            else:
                refresh_token = encryption_service.decrypt_token(team.refresh_token_encrypted)
                refresh_result = await self.chatgpt_service.refresh_access_token_with_refresh_token(
                    refresh_token, team.client_id, db_session, identifier=team.email
                )
                if refresh_result["success"]:
                    new_at = refresh_result["access_token"]
                    new_id_token = refresh_result.get("id_token")
                    new_rt = refresh_result.get("refresh_token")
                    logger.info(f"Team {team.id} 通过 refresh_token 成功刷新 AT")
                    team.access_token_encrypted = encryption_service.encrypt_token(new_at)
                    if new_id_token:
                        team.id_token_encrypted = encryption_service.encrypt_token(new_id_token)
                    if new_rt:
                        team.refresh_token_encrypted = encryption_service.encrypt_token(new_rt)
                    # 成功刷新，重置错误状态
                    await self._reset_error_status(team, db_session)
                    return new_at
                else:
                    # 检查是否为致命错误 (如 account_deactivated)
                    if await self._handle_api_error(refresh_result, team, db_session):
                        return None

        # 4. 兜底尝试使用 session_token 刷新
        if team.session_token_encrypted:
            session_token = encryption_service.decrypt_token(team.session_token_encrypted)
            refresh_result = await self.chatgpt_service.refresh_access_token_with_session_token(
                session_token, db_session, account_id=team.account_id, identifier=team.email
            )
            if refresh_result["success"]:
                new_at = refresh_result["access_token"]
                new_st = refresh_result.get("session_token")
                new_id_token = refresh_result.get("id_token")
                logger.info(f"Team {team.id} 通过 session_token 成功刷新 AT")
                team.access_token_encrypted = encryption_service.encrypt_token(new_at)
                if new_id_token:
                    team.id_token_encrypted = encryption_service.encrypt_token(new_id_token)

                # 如果返回了新的 session_token,予以更新
                if new_st and new_st != session_token:
                    logger.info(f"Team {team.id} Session Token 已更新")
                    team.session_token_encrypted = encryption_service.encrypt_token(new_st)

                # 成功刷新，重置错误状态
                await self._reset_error_status(team, db_session)
                return new_at
            else:
                # 检查是否为致命错误 (如 token_invalidated)
                if await self._handle_api_error(refresh_result, team, db_session):
                    return None

        # force_refresh 场景下，如果刷新链路失败但当前 AT 仍可用，则回退到当前 AT，
        # 避免“误判过期”导致状态被错误写成 expired。
        if force_refresh and current_valid_token:
            logger.warning(
                f"Team {team.id} 强制刷新失败，但现有 AT 仍有效，回退使用当前 Token"
            )
            return current_valid_token

        if team.status != "banned":
            logger.error(f"Team {team.id} Token 已过期且无法刷新，标记为 expired")
            team.status = "expired"
            team.error_count = (team.error_count or 0) + 1
        await db_session.commit()
        return None

    async def proactive_refresh_tokens(
        self,
        db_session: AsyncSession,
        refresh_window_hours: Optional[int] = None
    ) -> Dict[str, int]:
        """在 AT 过期前自动预刷新 Token。"""
        window_hours = refresh_window_hours or self.PROACTIVE_REFRESH_WINDOW_HOURS
        threshold_time = get_now() + timedelta(hours=window_hours)

        stmt = select(Team).where(Team.pool_type == "normal", Team.status != "deleted")
        result = await db_session.execute(stmt)
        teams = result.scalars().all()

        stats = {"total": len(teams), "refreshed": 0, "skipped": 0, "failed": 0}

        for team in teams:
            if team.status == "banned":
                stats["skipped"] += 1
                continue

            if not team.refresh_token_encrypted and not team.session_token_encrypted:
                stats["skipped"] += 1
                continue

            try:
                access_token = encryption_service.decrypt_token(team.access_token_encrypted)
                expire_at = self.jwt_parser.get_expiration_time(access_token)
            except Exception as e:
                logger.warning(f"Team {team.id} Token 解析失败,尝试直接刷新: {e}")
                expire_at = None

            if expire_at and expire_at > threshold_time:
                stats["skipped"] += 1
                continue

            new_token = await self.ensure_access_token(team, db_session, force_refresh=True)
            if new_token:
                stats["refreshed"] += 1
                logger.info(f"✅ Team {team.id} ({team.email}) Token 预刷新成功")
            else:
                stats["failed"] += 1
                logger.warning(f"❌ Team {team.id} ({team.email}) Token 预刷新失败")

        await db_session.commit()
        return stats

    async def check_team_token_validity(self, team: Team, db_session: AsyncSession) -> bool:
        """用真实请求探测 Team 令牌是否实际可用。

        覆盖“JWT 未过期但已被服务端吊销”的场景：预刷新只看 JWT 过期时间，
        这类 Team 会被一直跳过、状态停留在可用。这里发起轻量认证请求，
        认证失败时走刷新链，仍失败则标记为 expired。
        """
        if team.status in {"deleted", "banned"}:
            return True

        try:
            access_token = encryption_service.decrypt_token(team.access_token_encrypted)
        except Exception as e:
            logger.warning(f"Team {team.id} Token 解密失败, 走刷新流程: {e}")
            access_token = None

        if not access_token or self.jwt_parser.is_token_expired(access_token):
            return await self.ensure_access_token(team, db_session) is not None

        probe = await self.chatgpt_service.get_account_info(
            access_token, db_session, identifier=team.email
        )
        if probe.get("success"):
            accounts = probe.get("accounts") if isinstance(probe.get("accounts"), list) else []
            current_account = self._find_account_by_identifier(accounts, team.account_id)
            if current_account is None:
                logger.error(
                    "Team %s (%s) 的 account_id=%s 已不在官方工作区列表中，标记为 expired",
                    team.id,
                    team.email,
                    team.account_id,
                )
                team.status = "expired"
                team.error_count = (team.error_count or 0) + 1
                team.last_sync = get_now()
                await db_session.commit()
                return False
            remote_expiry = self._parse_remote_expires_at(current_account.get("expires_at"))
            if current_account.get("is_delinquent") is True:
                logger.warning(
                    "Team %s (%s) 官方订阅欠费，标记为 delinquent",
                    team.id,
                    team.email,
                )
                team.status = "delinquent"
                team.error_count = 0
                team.last_sync = get_now()
                await db_session.commit()
                return False
            if (
                current_account.get("has_active_subscription") is False
                or (remote_expiry and remote_expiry < get_now())
            ):
                logger.warning(
                    "Team %s (%s) 官方订阅已失效，标记为 expired",
                    team.id,
                    team.email,
                )
                team.status = "expired"
                team.expires_at = remote_expiry or team.expires_at
                team.error_count = 0
                team.last_sync = get_now()
                await db_session.commit()
                return False
            await self._reset_error_status(team, db_session)
            return True

        status_code = int(probe.get("status_code") or 0)
        error_code = str(probe.get("error_code") or "").lower()
        error_msg = str(probe.get("error") or "").lower()
        is_auth_failure = (
            status_code in (401, 403)
            or "token" in error_code
            or "token" in error_msg
            or "unauthorized" in error_msg
            or "deactivated" in error_msg
        )
        if not is_auth_failure:
            logger.warning(
                f"Team {team.id} 有效性探测遇到非认证错误 (status={status_code}, msg={error_msg}), 本轮跳过"
            )
            return False

        refreshed = await self.ensure_access_token(team, db_session, force_refresh=True)
        if refreshed:
            refreshed_probe = await self.chatgpt_service.get_account_info(
                refreshed,
                db_session,
                identifier=team.email,
            )
            if refreshed_probe.get("success"):
                refreshed_accounts = (
                    refreshed_probe.get("accounts")
                    if isinstance(refreshed_probe.get("accounts"), list)
                    else []
                )
                refreshed_account = self._find_account_by_identifier(
                    refreshed_accounts,
                    team.account_id,
                )
                refreshed_expiry = self._parse_remote_expires_at(
                    refreshed_account.get("expires_at") if refreshed_account else None
                )
                if refreshed_account is not None and refreshed_account.get("is_delinquent") is True:
                    team.status = "delinquent"
                    team.error_count = 0
                    team.last_sync = get_now()
                    await db_session.commit()
                    return False
                if (
                    refreshed_account is not None
                    and refreshed_account.get("has_active_subscription") is not False
                    and not (refreshed_expiry and refreshed_expiry < get_now())
                ):
                    await self._reset_error_status(team, db_session)
                    return True
            else:
                await self._handle_api_error(refreshed_probe, team, db_session)

        if team.status not in {"banned", "expired"}:
            logger.error(
                f"Team {team.id} ({team.email}) Token 已被服务端吊销且无法刷新, 标记为 expired"
            )
            team.status = "expired"
            team.error_count = (team.error_count or 0) + 1
            await db_session.commit()
        return False

    async def check_all_teams_token_validity(self, db_session: AsyncSession) -> Dict[str, int]:
        """对正常池全部 Team 做令牌有效性探测。"""
        stmt = select(Team).where(Team.pool_type == "normal", Team.status != "deleted")
        result = await db_session.execute(stmt)
        teams = result.scalars().all()

        stats = {"total": len(teams), "valid": 0, "invalid": 0, "skipped": 0}
        for team in teams:
            if team.status == "banned":
                stats["skipped"] += 1
                continue
            try:
                ok = await self.check_team_token_validity(team, db_session)
            except Exception as e:
                logger.error(f"Team {team.id} 令牌有效性探测异常: {e}")
                stats["skipped"] += 1
                continue
            if ok:
                stats["valid"] += 1
            else:
                stats["invalid"] += 1

        await db_session.commit()
        return stats

    async def import_team_single(
        self,
        access_token: Optional[str],
        db_session: AsyncSession,
        email: Optional[str] = None,
        account_id: Optional[str] = None,
        id_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        session_token: Optional[str] = None,
        client_id: Optional[str] = None,
        overwrite_existing: bool = False,
    ) -> Dict[str, Any]:
        """
        单个导入 Team

        Args:
            access_token: AT Token (可选,如果提供 RT/ST 可自动获取)
            db_session: 数据库会话
            email: 邮箱 (可选,如果不提供则从 Token 中提取)
            account_id: Account ID (可选,如果不提供则从 API 获取并导入所有活跃的)

        Returns:
            结果字典,包含 success, team_id (第一个导入的), message, error

        Notes:
            overwrite_existing 用于管理员单个、批量和 JSON 重导。开启后，相同 account_id
            会更新凭据和远端账号信息，但保留本地席位预留、质保分流和历史记录。
        """
        try:
            from app.services.settings import settings_service
            account_id = self._normalize_account_id(account_id)

            # 0. 如果带有 refresh_token 但未传 client_id，先尝试自动补齐
            if refresh_token and not client_id:
                if access_token:
                    client_id = self.jwt_parser.extract_client_id(access_token)
                if not client_id:
                    fallback_client_id = await settings_service.get_setting(db_session, "token_refresh_client_id", "")
                    client_id = (
                        fallback_client_id.strip()
                        if fallback_client_id and fallback_client_id.strip()
                        else self.DEFAULT_OAUTH_CLIENT_ID
                    )
                if client_id:
                    logger.info("导入时自动补齐 client_id")

            # 1. 检查并尝试刷新 Token (如果 AT 缺失或过期)
            is_at_valid = False
            if access_token:
                try:
                    if not self.jwt_parser.is_token_expired(access_token):
                        is_at_valid = True
                except:
                    pass
            
            if not is_at_valid:
                logger.info("导入时 AT 缺失或过期, 尝试使用 ST/RT 刷新")

                # 尝试 session_token
                if session_token:
                    refresh_result = await self.chatgpt_service.refresh_access_token_with_session_token(
                        session_token, db_session, account_id=account_id, identifier=email or "import"
                    )
                    if refresh_result["success"]:
                        access_token = refresh_result["access_token"]
                        if refresh_result.get("id_token"):
                            id_token = refresh_result["id_token"]
                        # 导入时如果 ST 变了,更新变量以便后续保存
                        if refresh_result.get("session_token"):
                            session_token = refresh_result["session_token"]
                        is_at_valid = True
                        logger.info("导入时通过 session_token 成功获取 AT")
                
                # 尝试 refresh_token
                if not is_at_valid and refresh_token and client_id:
                    refresh_result = await self.chatgpt_service.refresh_access_token_with_refresh_token(
                        refresh_token, client_id, db_session, identifier=email or "import"
                    )
                    if refresh_result["success"]:
                        access_token = refresh_result["access_token"]
                        if refresh_result.get("id_token"):
                            id_token = refresh_result["id_token"]
                        # RT 刷新可能会返回新的 RT
                        if refresh_result.get("refresh_token"):
                            refresh_token = refresh_result["refresh_token"]
                        is_at_valid = True
                        logger.info("导入时通过 refresh_token 成功获取 AT")

            hydrated_tokens = await self._hydrate_missing_id_token(
                db_session=db_session,
                access_token=access_token,
                refresh_token=refresh_token,
                session_token=session_token,
                client_id=client_id,
                account_id=account_id,
                identifier=email or "import",
                id_token=id_token,
            )
            access_token = hydrated_tokens["access_token"]
            refresh_token = hydrated_tokens["refresh_token"]
            session_token = hydrated_tokens["session_token"]
            id_token = hydrated_tokens["id_token"]
            if access_token:
                try:
                    is_at_valid = not self.jwt_parser.is_token_expired(access_token)
                except Exception:
                    is_at_valid = False

            if not access_token or not is_at_valid:
                return {
                    "success": False,
                    "team_id": None,
                    "email": email,
                    "message": None,
                    "error": "缺少有效的 Access Token，且无法通过 Session/Refresh Token 刷新"
                }

            # 2. 如果没有提供邮箱,从 Token 中提取; 如果提供了,则校验是否匹配 (安全兜底)
            token_email = self.jwt_parser.extract_email(access_token)
            id_token_email = self.jwt_parser.extract_email(id_token) if id_token else None
            if not email:
                email = token_email or id_token_email
                if not email:
                    return {
                        "success": False,
                        "team_id": None,
                        "email": None,
                        "message": None,
                        "error": "无法从 Token 中提取邮箱,请手动提供邮箱"
                    }
            elif token_email and token_email.lower() != email.lower():
                logger.error(f"导入时 Token 邮箱不匹配: 预期 {email}, 实际 {token_email}")
                return {
                    "success": False,
                    "team_id": None,
                    "email": email,
                    "message": None,
                    "error": f"Token 对应的账号身份 ({token_email}) 与提供的邮箱 ({email}) 不符，导入已中止。请检查是否有其他账号正在登录导致 Session 污染。"
                }

            # 2. 尝试从 API 获取账户信息
            accounts_to_import = []
            team_accounts = []
            
            account_result = await self.chatgpt_service.get_account_info(
                access_token,
                db_session,
                identifier=email
            )
            
            if account_result["success"]:
                team_accounts = [row for row in account_result["accounts"]
                                 if is_usable_account_id(row.get("account_id"))]
            else:
                logger.warning(f"导入时获取账户信息失败: {account_result['error']}")

            # 3. 确定要导入的账户列表
            if account_id and not is_usable_account_id(account_id):
                return {"success": False, "team_id": None, "email": email, "message": None,
                        "error": "工作区身份是无效占位符，未导入，请选择真实 Team"}
            if account_id:
                # 3.1 优先处理指定的 account_id 以获取其元数据
                found_account = self._find_account_by_identifier(team_accounts, account_id)
                
                if found_account:
                    accounts_to_import.append(found_account)
                    if found_account["account_id"] != account_id:
                        logger.info(
                            "导入时将 organization_id %s 解析为真实 account_id %s",
                            account_id,
                            found_account["account_id"],
                        )
                    else:
                        logger.info(f"导入时找到指定的 account_id: {account_id}, 已获取真实元数据")
                    account_id = found_account["account_id"]
                elif str(account_id).lower().startswith("org-"):
                    return {
                        "success": False,
                        "team_id": None,
                        "email": email,
                        "message": None,
                        "error": (
                            f"提供的 {account_id} 是组织 ID，但未能从官方账号接口解析到对应的"
                            " Team 空间 account_id；已停止导入，避免生成重复或不可用记录"
                        ),
                    }
                else:
                    # 如果未找到或 API 失败，保底使用占位符
                    placeholder = {
                        "account_id": account_id,
                        "name": f"Team-{account_id[:8]}",
                        "plan_type": "team",
                        "subscription_plan": "unknown",
                        "expires_at": None,
                        "has_active_subscription": True
                    }
                    accounts_to_import.append(placeholder)
                    if not team_accounts:
                        team_accounts.append(placeholder)
                    logger.info(f"导入时未找到指定的 account_id: {account_id}, 使用占位符元数据")
            
            # 3.2 自动导入 API 返回的所有其他活跃账号 (多账号支持)
            for acc in team_accounts:
                if acc["has_active_subscription"]:
                    # 避免与指定的 account_id 重复
                    if not any(a["account_id"] == acc["account_id"] for a in accounts_to_import):
                        accounts_to_import.append(acc)

            # 3.3 如果此时依然没有任何账号可导入 (且没有指定 account_id)
            if not accounts_to_import and not account_id:
                if not account_result["success"]:
                    return {
                        "success": False,
                        "team_id": None,
                        "email": email,
                        "message": None,
                        "error": f"获取账户信息失败: {account_result['error']}"
                    }
                
                if not team_accounts:
                    return {
                        "success": False,
                        "team_id": None,
                        "email": email,
                        "message": None,
                        "error": "该 Token 没有关联任何 Team 账户"
                    }
                
                # 保底使用第一个
                accounts_to_import.append(team_accounts[0])

            # 4. 循环处理这些账户
            imported_ids = []
            overwritten_ids = []
            skipped_ids = []
            team_refs = []
            existing_email_result = await db_session.execute(
                select(Team.account_id).where(
                    func.lower(Team.email) == email.lower(),
                    Team.pool_type == "normal",
                    Team.status != "deleted",
                )
            )
            existing_email_account_ids = {
                str(value).strip().lower()
                for value in existing_email_result.scalars().all()
                if value and str(value).strip()
            }
            
            for selected_account in accounts_to_import:
                # 检查是否已存在 (根据 account_id)
                stmt = select(Team).where(
                    Team.account_id == selected_account["account_id"],
                    Team.pool_type == "normal",
                    Team.status != "deleted",
                )
                result = await db_session.execute(stmt)
                existing_team = result.scalar_one_or_none()

                if existing_team and not overwrite_existing:
                    skipped_ids.append(selected_account["account_id"])
                    team_refs.append({
                        "team_id": int(existing_team.id),
                        "account_id": str(selected_account.get("account_id") or "")[:128],
                        "team_name": str(existing_team.team_name or selected_account.get("name") or "")[:160],
                        "outcome": "duplicate",
                    })
                    continue

                # 获取成员列表 (包含已加入和待加入)
                members_result = await self.chatgpt_service.get_members(
                    access_token,
                    selected_account["account_id"],
                    db_session
                )
                
                invites_result = await self.chatgpt_service.get_invites(
                    access_token,
                    selected_account["account_id"],
                    db_session
                )

                current_members = 0
                if members_result["success"]:
                    current_members += self._count_standard_seats(
                        members_result.get("members"),
                        members_result.get("total"),
                    )
                if invites_result["success"]:
                    current_members += self._count_standard_seats(
                        invites_result.get("items"),
                        invites_result.get("total"),
                    )

                # 解析过期时间
                expires_at = self._parse_remote_expires_at(selected_account.get("expires_at"))

                # 获取账户设置 (包含 beta_settings)
                device_code_auth_enabled = (
                    bool(existing_team.device_code_auth_enabled)
                    if existing_team is not None
                    else False
                )
                settings_result = await self.chatgpt_service.get_account_settings(
                    access_token,
                    selected_account["account_id"],
                    db_session,
                    identifier=email
                )
                if settings_result["success"]:
                    beta_settings = settings_result["data"].get("beta_settings", {})
                    device_code_auth_enabled = beta_settings.get("codex_device_code_auth", False)

                # Official total capacity is observational data. Keep the
                # existing local standard-seat limit independent from it.
                seat_metadata = await self._get_seat_metadata(
                    access_token,
                    selected_account["account_id"],
                    db_session,
                    email,
                )
                usage_limits = await self._get_usage_metadata(
                    access_token,
                    selected_account["account_id"],
                    db_session,
                    email,
                )
                if usage_limits is None and isinstance(selected_account.get("usage_limits"), list):
                    usage_limits = selected_account["usage_limits"]
                if seat_metadata.get("maximum_seats") is None:
                    try:
                        fallback_max = int(selected_account.get("max_seats"))
                    except (TypeError, ValueError):
                        fallback_max = None
                    if fallback_max is not None and fallback_max > 0:
                        seat_metadata["maximum_seats"] = fallback_max
                if seat_metadata.get("seats_entitled") is None:
                    try:
                        fallback_entitled = int(selected_account.get("seats_entitled"))
                    except (TypeError, ValueError):
                        fallback_entitled = None
                    if fallback_entitled is not None and fallback_entitled > 0:
                        seat_metadata["seats_entitled"] = fallback_entitled
                official_standard_count = self._metadata_seat_count(
                    seat_metadata,
                    "default",
                )
                if official_standard_count is not None:
                    current_members = official_standard_count
                default_capacity = (seat_metadata.get("seat_capacity") or {}).get("default") or {}
                try:
                    official_standard_limit = self._seat_integer(default_capacity.get("paid"))
                except (TypeError, ValueError):
                    official_standard_limit = None

                # The per-type paid capacity is authoritative. Total
                # seats_entitled includes default + prolite and must not be
                # used as the standard-seat denominator.
                # Existing/local capacity remains a fail-open compatibility
                # fallback so a transient provider failure never stops invites.
                if existing_team is not None and int(existing_team.max_members or 0) > 0:
                    if official_standard_limit is not None:
                        max_members = official_standard_limit
                        seat_source = "official"
                    else:
                        max_members = max(1, int(existing_team.max_members))
                        seat_source = existing_team.seat_source or "fallback"
                else:
                    if official_standard_limit is not None:
                        max_members = official_standard_limit
                        seat_source = "official"
                    else:
                        # Internal safety fallback only; no longer configurable
                        # in the admin UI and used solely when official reads fail.
                        max_members = max(current_members + 1, 6)
                        seat_source = "fallback"

                if existing_team is not None:
                    await db_session.refresh(existing_team, attribute_names=[
                        "remote_seat_capacity", "remote_seat_type_counts", "remote_seat_synced_at",
                        "remote_maximum_seats", "remote_seats_entitled", "current_members", "max_members",
                    ])
                preserve_seat_snapshot = (
                    existing_team is not None
                    and existing_team.account_id == selected_account["account_id"]
                    and self._has_complete_seat_snapshot(existing_team)
                )
                if preserve_seat_snapshot:
                    retained_standard = self._complete_seat_snapshot(existing_team, "default")
                    current_members = retained_standard["occupied"]
                    max_members = retained_standard["paid"]
                    seat_source = "official"
                status = "active"
                if (
                    selected_account.get("has_active_subscription") is False
                    or (expires_at and expires_at < get_now())
                ):
                    status = "expired"
                elif (
                    current_members
                    + (int(existing_team.reserved_members or 0) if existing_team else 0)
                    >= max_members
                ):
                    status = "full"

                # 加密 AT Token
                encrypted_token = encryption_service.encrypt_token(access_token)
                encrypted_id_token = encryption_service.encrypt_token(id_token) if id_token else None
                encrypted_rt = encryption_service.encrypt_token(refresh_token) if refresh_token else None
                encrypted_st = encryption_service.encrypt_token(session_token) if session_token else None
                remote_maximum_seats = seat_metadata.get("maximum_seats")
                remote_seats_entitled = seat_metadata.get("seats_entitled")
                remote_seat_type_counts = self._seat_type_counts_json(
                    seat_metadata.get("seat_type_counts")
                )
                remote_seat_capacity = self._seat_capacity_json(seat_metadata.get("seat_capacity"))
                remote_usage_limits = self._usage_limits_json(usage_limits)

                if existing_team is not None:
                    # JSON 覆盖只更新可从本次凭据和远端接口重新确认的信息。
                    # reserved_members、warranty_seat_enabled、created_at 以及
                    # 兑换/订单历史均保留，避免重导 JSON 释放已锁定席位。
                    team = existing_team
                    team.email = email
                    team.access_token_encrypted = encrypted_token
                    if encrypted_id_token is not None:
                        team.id_token_encrypted = encrypted_id_token
                    if encrypted_rt is not None:
                        team.refresh_token_encrypted = encrypted_rt
                    if encrypted_st is not None:
                        team.session_token_encrypted = encrypted_st
                    if client_id:
                        team.client_id = client_id
                    team.encryption_key_id = "default"
                    team.account_id = selected_account["account_id"]
                    team.team_name = selected_account["name"]
                    team.plan_type = selected_account["plan_type"]
                    team.subscription_plan = selected_account["subscription_plan"]
                    team.expires_at = expires_at
                    team.current_members = current_members
                    team.max_members = max_members
                    team.seat_source = seat_source
                    if remote_maximum_seats is not None and not preserve_seat_snapshot:
                        team.remote_maximum_seats = remote_maximum_seats
                    if remote_seats_entitled is not None and not preserve_seat_snapshot:
                        team.remote_seats_entitled = remote_seats_entitled
                    if remote_seat_type_counts is not None and not preserve_seat_snapshot:
                        team.remote_seat_type_counts = remote_seat_type_counts
                    if remote_seat_capacity is not None and not preserve_seat_snapshot:
                        team.remote_seat_capacity = remote_seat_capacity
                    if remote_usage_limits is not None:
                        team.remote_usage_limits = remote_usage_limits
                    if not preserve_seat_snapshot and (remote_maximum_seats is not None or remote_seats_entitled is not None or remote_seat_type_counts is not None or remote_seat_capacity is not None or remote_usage_limits is not None):
                        team.remote_seat_synced_at = get_now()
                    if (
                        getattr(team, "redemption_enabled", True) is False
                        and not getattr(team, "redemption_retry_at", None)
                        and status in {"active", "full"}
                    ):
                        team.status = "error"
                    else:
                        team.status = status
                    team.account_role = selected_account.get("account_user_role")
                    team.device_code_auth_enabled = device_code_auth_enabled
                    team.error_count = 0
                    team.last_sync = get_now()
                    await db_session.execute(
                        delete(TeamAccount).where(TeamAccount.team_id == team.id)
                    )
                    overwritten_ids.append(team.id)
                else:
                    team = Team(
                        email=email,
                        access_token_encrypted=encrypted_token,
                        id_token_encrypted=encrypted_id_token,
                        refresh_token_encrypted=encrypted_rt,
                        session_token_encrypted=encrypted_st,
                        client_id=client_id,
                        encryption_key_id="default",
                        account_id=selected_account["account_id"],
                        team_name=selected_account["name"],
                        plan_type=selected_account["plan_type"],
                        subscription_plan=selected_account["subscription_plan"],
                        expires_at=expires_at,
                        current_members=current_members,
                        max_members=max_members,
                        seat_source=seat_source,
                        remote_maximum_seats=remote_maximum_seats,
                        remote_seats_entitled=remote_seats_entitled,
                        remote_seat_type_counts=remote_seat_type_counts,
                        remote_seat_capacity=remote_seat_capacity,
                        remote_usage_limits=remote_usage_limits,
                        remote_seat_synced_at=(
                            get_now()
                            if remote_maximum_seats is not None or remote_seats_entitled is not None or remote_seat_type_counts is not None or remote_seat_capacity is not None or remote_usage_limits is not None
                            else None
                        ),
                        status=status,
                        account_role=selected_account.get("account_user_role"),
                        device_code_auth_enabled=device_code_auth_enabled,
                        last_sync=get_now(),
                        pool_type="normal",
                    )
                    db_session.add(team)
                    await db_session.flush()  # 获取 team.id
                    imported_ids.append(team.id)

                if members_result.get("success"):
                    from app.services.member_identity import member_identity_service
                    await member_identity_service.remember_member_rows(db_session, team,
                        members_result.get("members", []), expected_account_id=selected_account["account_id"])

                premium_pool = await self._get_premium_pool(db_session, team.id, create=True)
                prolite_capacity = (seat_metadata.get("seat_capacity") or {}).get(
                    premium_pool.provider_seat_type or self.PREMIUM_PROVIDER_SEAT_TYPE
                )
                try:
                    official_premium_limit = (
                        max(0, int(prolite_capacity.get("paid") or 0))
                        if isinstance(prolite_capacity, dict) and "paid" in prolite_capacity
                        else None
                    )
                except (TypeError, ValueError):
                    official_premium_limit = None
                self._apply_official_premium_limit(premium_pool, official_premium_limit)
                counts = seat_metadata.get("seat_type_counts") or {}
                try:
                    premium_pool.remote_member_count = max(
                        0,
                        int(counts.get(premium_pool.provider_seat_type or self.PREMIUM_PROVIDER_SEAT_TYPE, 0) or 0),
                    )
                except (TypeError, ValueError):
                    pass

                if preserve_seat_snapshot:
                    retained_premium = self._complete_seat_snapshot(team, self.PREMIUM_PROVIDER_SEAT_TYPE)
                    premium_pool.remote_member_count = retained_premium["occupied"]
                    self._apply_official_premium_limit(premium_pool, retained_premium["paid"])

                team_refs.append({
                    "team_id": int(team.id),
                    "account_id": str(selected_account.get("account_id") or "")[:128],
                    "team_name": str(team.team_name or selected_account.get("name") or "")[:160],
                    "outcome": "overwritten" if existing_team is not None else "imported",
                    "status": str(team.status or "unknown")[:32],
                })

                # 重建该 Team 的账号快照，按 account_id 去重，避免同一份
                # 远端响应产生重复关联。
                account_snapshot = team_accounts or [selected_account]
                linked_account_ids = set()
                for acc in account_snapshot:
                    linked_account_id = str(acc.get("account_id") or "").strip()
                    if not linked_account_id or linked_account_id in linked_account_ids:
                        continue
                    linked_account_ids.add(linked_account_id)
                    team_account = TeamAccount(
                        team_id=team.id,
                        account_id=linked_account_id,
                        account_name=acc.get("name") or f"Team-{linked_account_id[:8]}",
                        is_primary=(linked_account_id == selected_account["account_id"])
                    )
                    db_session.add(team_account)

            # 5. 返回结果总结
            if not imported_ids and not overwritten_ids and skipped_ids:
                return {
                    "success": False,
                    "team_id": None,
                    "email": email,
                    "message": None,
                    "imported_count": 0,
                    "overwritten_count": 0,
                    "duplicate_count": len(skipped_ids),
                    "team_refs": team_refs,
                    "error": f"共发现 {len(skipped_ids)} 个 Team 账号,但均已在系统中"
                }
            
            if not imported_ids and not overwritten_ids:
                return {
                    "success": False,
                    "team_id": None,
                    "email": email,
                    "message": None,
                    "imported_count": 0,
                    "overwritten_count": 0,
                    "duplicate_count": 0,
                    "team_refs": team_refs,
                    "error": "未发现可导入的 Team 账号"
                }

            await db_session.commit()

            if overwritten_ids and not imported_ids and len(overwritten_ids) == 1:
                message = (
                    f"Team #{overwritten_ids[0]} 已存在，已使用本次 JSON 凭据和"
                    "最新账号信息覆盖更新"
                )
            else:
                message = (
                    f"已新增 {len(imported_ids)} 个，"
                    f"已覆盖更新 {len(overwritten_ids)} 个 Team 账号"
                )
            if skipped_ids:
                message += f"，另有 {len(skipped_ids)} 个重复账号未处理"
            if existing_email_account_ids:
                message += (
                    f"；该邮箱此前已有 {len(existing_email_account_ids)} 个其他工作区，"
                    "已按空间 ID 独立管理"
                )

            logger.info(
                "Team 导入完成: %s, 新增 %s 个, 覆盖 %s 个, 跳过 %s 个",
                email,
                len(imported_ids),
                len(overwritten_ids),
                len(skipped_ids),
            )

            first_team_id = (imported_ids or overwritten_ids)[0]

            return {
                "success": True,
                "team_id": first_team_id,
                "email": email,
                "message": message,
                "imported_count": len(imported_ids),
                "overwritten_count": len(overwritten_ids),
                "duplicate_count": len(skipped_ids),
                "overwritten": bool(overwritten_ids),
                "same_email_workspace_count": len(existing_email_account_ids),
                "team_refs": team_refs,
                "error": None
            }

        except Exception as e:
            await db_session.rollback()
            logger.error(f"Team 导入失败: {e}")
            return {
                "success": False,
                "team_id": None,
                "email": email,
                "message": None,
                "error": f"导入失败: {str(e)}"
            }


    async def update_team(
        self,
        team_id: int,
        db_session: AsyncSession,
        access_token: Optional[str] = None,
        id_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        session_token: Optional[str] = None,
        client_id: Optional[str] = None,
        email: Optional[str] = None,
        account_id: Optional[str] = None,
        max_members: Optional[int] = None,
        standard_seat_limit: Optional[int] = None,
        standard_seat_limit_source: Optional[str] = None,
        team_name: Optional[str] = None,
        status: Optional[str] = None,
        redemption_enabled: Optional[bool] = None,
        redemption_disabled_reason: Optional[str] = None,
        premium_seat_limit: Optional[int] = None,
        premium_seat_enabled: Optional[bool] = None,
        premium_seat_limit_source: Optional[str] = None,
        warranty_standard_enabled: Optional[bool] = None,
        warranty_premium_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        更新 Team 信息

        Args:
            team_id: Team ID
            db_session: 数据库会话
            access_token: 新的 AT Token (可选)
            refresh_token: 新的 RT Token (可选)
            session_token: 新的 ST Token (可选)
            client_id: 新的 Client ID (可选)
            email: 新的邮箱 (可选)
            account_id: 新的 Account ID (可选)
            max_members: 最大成员数 (可选)
            team_name: Team 名称 (可选)
            status: 状态 (可选)

        Returns:
            结果字典
        """
        try:
            # 1. 查询 Team (包含关联的 team_accounts)
            stmt = select(Team).where(Team.id == team_id).options(
                selectinload(Team.team_accounts),
                selectinload(Team.seat_pools),
            )
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return {"success": False, "error": f"Team ID {team_id} 不存在"}
            if team.pool_type != "normal":
                return {"success": False, "error": "福利 Team 已退役，仅保留历史数据只读访问"}

            account_id = self._normalize_account_id(account_id)

            # 2. 更新属性
            if email:
                team.email = email
            
            if team_name is not None:
                team.team_name = team_name

            if account_id:
                team.account_id = account_id
                # 更新关联账户的主次状态
                for acc in team.team_accounts:
                    if acc.account_id == account_id:
                        acc.is_primary = True
                    else:
                        acc.is_primary = False

            # 3. 更新 Token（支持显式清空 ST/RT/client_id）
            if access_token is not None and access_token.strip():
                team.access_token_encrypted = encryption_service.encrypt_token(access_token.strip())

            if id_token is not None:
                id_token = id_token.strip()
                team.id_token_encrypted = encryption_service.encrypt_token(id_token) if id_token else None

            if refresh_token is not None:
                refresh_token = refresh_token.strip()
                team.refresh_token_encrypted = encryption_service.encrypt_token(refresh_token) if refresh_token else None

            if session_token is not None:
                session_token = session_token.strip()
                team.session_token_encrypted = encryption_service.encrypt_token(session_token) if session_token else None

            if client_id is not None:
                client_id = client_id.strip()
                team.client_id = client_id or None

            current_access_token = None
            current_refresh_token = None
            current_session_token = None
            if team.access_token_encrypted:
                try:
                    current_access_token = encryption_service.decrypt_token(team.access_token_encrypted)
                except Exception as e:
                    logger.warning(f"解密 Team {team_id} access_token 失败，跳过当前值复用: {e}")
            if team.refresh_token_encrypted:
                try:
                    current_refresh_token = encryption_service.decrypt_token(team.refresh_token_encrypted)
                except Exception as e:
                    logger.warning(f"解密 Team {team_id} refresh_token 失败，跳过当前值复用: {e}")
            if team.session_token_encrypted:
                try:
                    current_session_token = encryption_service.decrypt_token(team.session_token_encrypted)
                except Exception as e:
                    logger.warning(f"解密 Team {team_id} session_token 失败，跳过当前值复用: {e}")

            current_id_token = None
            if team.id_token_encrypted:
                try:
                    current_id_token = encryption_service.decrypt_token(team.id_token_encrypted)
                except Exception as e:
                    logger.warning(f"解密 Team {team_id} id_token 失败，视为缺失: {e}")

            should_hydrate_missing_id_token = id_token is None
            if should_hydrate_missing_id_token and not current_id_token:
                hydrated_tokens = await self._hydrate_missing_id_token(
                    db_session=db_session,
                    access_token=current_access_token,
                    refresh_token=current_refresh_token,
                    session_token=current_session_token,
                    client_id=team.client_id,
                    account_id=team.account_id,
                    identifier=team.email or f"team_{team_id}",
                    id_token=current_id_token,
                )
                new_access_token = hydrated_tokens["access_token"]
                new_refresh_token = hydrated_tokens["refresh_token"]
                new_session_token = hydrated_tokens["session_token"]
                new_id_token = hydrated_tokens["id_token"]

                if new_access_token and new_access_token != current_access_token:
                    team.access_token_encrypted = encryption_service.encrypt_token(new_access_token)
                if new_refresh_token and new_refresh_token != current_refresh_token:
                    team.refresh_token_encrypted = encryption_service.encrypt_token(new_refresh_token)
                if new_session_token and new_session_token != current_session_token:
                    team.session_token_encrypted = encryption_service.encrypt_token(new_session_token)
                if new_id_token:
                    team.id_token_encrypted = encryption_service.encrypt_token(new_id_token)

            # 4. 更新官方兼容字段和本地标准席位销售上限。
            if max_members is not None:
                team.max_members = max_members
            normalized_standard_source = str(standard_seat_limit_source or "").strip().lower() or None
            if normalized_standard_source not in {None, "official", "manual"}:
                return {"success": False, "error": "标准席位上限来源只能选择自动读取或手动设置"}
            if standard_seat_limit is not None and normalized_standard_source is None:
                normalized_standard_source = "manual"
            if normalized_standard_source == "official":
                team.standard_seat_limit = None
                team.standard_seat_limit_source = "official"
            elif standard_seat_limit is not None:
                try:
                    standard_seat_limit = int(standard_seat_limit)
                except (TypeError, ValueError):
                    return {"success": False, "error": "标准席位上限必须是整数"}
                if standard_seat_limit < 0 or standard_seat_limit > 1000:
                    return {"success": False, "error": "标准席位上限必须在 0 到 1000 之间"}
                team.standard_seat_limit = standard_seat_limit
                team.standard_seat_limit_source = "manual"
            elif normalized_standard_source == "manual":
                team.standard_seat_limit_source = "manual"

            if (
                premium_seat_limit is not None
                or premium_seat_enabled is not None
                or premium_seat_limit_source is not None
            ):
                pool = await self._get_premium_pool(db_session, team_id, create=True)
                normalized_source = str(premium_seat_limit_source or "").strip().lower() or None
                if normalized_source not in {None, "official", "manual"}:
                    return {"success": False, "error": "高级席位上限来源只能选择自动读取或手动设置"}
                # 兼容旧客户端：仅提交数值时按手动设置处理。
                if premium_seat_limit is not None and normalized_source is None:
                    normalized_source = "manual"
                if normalized_source == "official":
                    official_limit = self._official_premium_limit(team, pool.provider_seat_type)
                    if official_limit is None:
                        return {"success": False, "error": "尚未读取到官方高级席位上限，请先刷新 Team"}
                    pool.manual_limit = official_limit
                    pool.limit_source = "official"
                elif premium_seat_limit is not None:
                    try:
                        premium_seat_limit = int(premium_seat_limit)
                    except (TypeError, ValueError):
                        return {"success": False, "error": "高级席位上限必须是整数"}
                    if premium_seat_limit < 0 or premium_seat_limit > 1000:
                        return {"success": False, "error": "高级席位上限必须在 0 到 1000 之间"}
                    if premium_seat_limit < int(pool.remote_member_count or 0) + int(pool.reserved_count or 0):
                        return {"success": False, "error": "高级席位上限不能低于当前已用或已锁定席位"}
                    pool.manual_limit = premium_seat_limit
                    pool.limit_source = "manual"
                elif normalized_source == "manual":
                    pool.limit_source = "manual"
                if premium_seat_enabled is not None:
                    pool.enabled = bool(premium_seat_enabled)

            if warranty_standard_enabled is not None or warranty_premium_enabled is not None:
                set_team_warranty_fields(team, standard=warranty_standard_enabled, premium=warranty_premium_enabled)

            # 5. 更新兑换开关。该开关与上游健康状态分离，成功同步不会重置它。
            explicit_status = str(status or "").strip().lower() or None
            if redemption_enabled is not None or explicit_status or redemption_disabled_reason is not None:
                if team.redemption_retry_at and redemption_enabled is not True:
                    team.redemption_disabled_reason = "管理员手动关闭兑换"
                team.redemption_retry_at = None
            if redemption_enabled is not None:
                team.redemption_enabled = bool(redemption_enabled)
                if team.redemption_enabled:
                    team.redemption_disabled_reason = None
                else:
                    team.redemption_disabled_reason = (
                        str(redemption_disabled_reason or "").strip()[:255]
                        or team.redemption_disabled_reason
                        or "管理员手动关闭兑换"
                    )
                    if explicit_status is None and team.status in {"active", "full"}:
                        team.status = "error"
            elif redemption_disabled_reason is not None:
                team.redemption_disabled_reason = str(redemption_disabled_reason).strip()[:255] or None

            if status:
                team.status = explicit_status
                if explicit_status == "error" and redemption_enabled is not True:
                    team.redemption_enabled = False
                    team.redemption_disabled_reason = (
                        str(redemption_disabled_reason or "").strip()[:255]
                        or team.redemption_disabled_reason
                        or "管理员将工作区标记为异常，已关闭兑换"
                    )
                elif explicit_status in {"active", "full"} and redemption_enabled is None:
                    team.redemption_enabled = True
                    team.redemption_disabled_reason = None
                elif explicit_status == "error" and redemption_enabled is True:
                    # Re-enabling from the admin form should take effect
                    # immediately; the next sync is not required just to leave
                    # the historical error label behind.
                    team.status = (
                        "expired"
                        if team.expires_at and team.expires_at < get_now()
                        else "active"
                    )
            
            # 自动维护 active/full/expired 状态 (仅当当前处于这三者之一或刚更新了 max_members/status)
            if team.status in ["active", "full", "expired"]:
                premium_pool = await self._get_premium_pool(db_session, team.id)
                if (
                    team.current_members + team.reserved_members >= self._standard_seat_limit(team)
                    and not self._premium_pool_has_available_seat(premium_pool, team)
                ):
                    team.status = "full"
                elif team.expires_at and team.expires_at < get_now():
                    team.status = "expired"
                else:
                    team.status = "active"

            await db_session.commit()


            logger.info(f"Team {team_id} 信息更新成功")
            return {
                "success": True,
                "message": "Team 信息更新成功",
                "redemption_enabled": bool(getattr(team, "redemption_enabled", True)),
                "redemption_disabled_reason": team.redemption_disabled_reason,
                "redemption_retry_at": team.redemption_retry_at.isoformat() if team.redemption_retry_at else None,
                "standard_seat_limit": getattr(team, "standard_seat_limit", None),
                "standard_seat_limit_source": getattr(team, "standard_seat_limit_source", "official"),
            }

        except Exception:
            await db_session.rollback()
            logger.exception("更新 Team 失败")
            return {"success": False, "error": "更新失败，请稍后重试"}

    async def get_team_info(self, team_id: int, db_session: AsyncSession) -> Dict[str, Any]:
        """获取 Team 详细信息 (含解密 Token)"""
        try:
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return {"success": False, "error": "Team 不存在"}
            if team.pool_type != "normal":
                return {"success": False, "error": "福利 Team 已退役，仅保留历史数据只读访问"}

            # 解密 Token
            access_token = ""
            id_token = ""
            refresh_token = ""
            session_token = ""
            try:
                access_token = encryption_service.decrypt_token(team.access_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} access_token 失败: {e}")
            try:
                if team.id_token_encrypted:
                    id_token = encryption_service.decrypt_token(team.id_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} id_token 失败: {e}")
            try:
                if team.refresh_token_encrypted:
                    refresh_token = encryption_service.decrypt_token(team.refresh_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} refresh_token 失败: {e}")
            try:
                if team.session_token_encrypted:
                    session_token = encryption_service.decrypt_token(team.session_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} session_token 失败: {e}")

            return {
                "success": True,
                "team": {
                    "id": team.id,
                    "email": team.email,
                    "account_id": team.account_id,
                    "max_members": team.max_members,
                    "access_token": access_token,
                    "id_token": id_token,
                    "refresh_token": refresh_token,
                    "session_token": session_token,
                    "client_id": team.client_id or "",
                    "team_name": team.team_name,
                    "status": team.status,
                    "account_role": team.account_role,
                    "device_code_auth_enabled": team.device_code_auth_enabled
                }
            }
        except Exception:
            logger.exception("获取 Team 信息失败")
            return {"success": False, "error": "获取 Team 信息失败，请稍后重试"}

    async def import_team_batch(
        self,
        text: str,
        db_session: AsyncSession,
    ):
        """
        批量导入 Team (流式返回进度)

        Args:
            text: 包含 Token、邮箱、Account ID 的文本
            db_session: 数据库会话

        Yields:
            各阶段进度的 Dict
        """
        try:
            # 1. 解析文本
            parsed_data = self.token_parser.parse_team_import_text(text)

            if not parsed_data:
                yield {
                    "type": "error",
                    "error": "未能从文本中提取任何 Token"
                }
                return

            # 1.1 按空间 ID 去重；没有空间 ID 时只能按 Token 去重。
            # 同一邮箱可以拥有多个 Team 工作区，邮箱不能作为去重键。
            input_total = len(parsed_data)
            duplicate_count = 0
            seen_identities = set()
            unique_data = []
            for item in parsed_data:
                token = item.get("token")
                email = item.get("email")
                
                # 如果没有显式邮箱，尝试从 Token 中提取
                if not email and token:
                    try:
                        extracted = self.jwt_parser.extract_email(token)
                        if extracted:
                            email = extracted
                            item["email"] = email
                    except:
                        pass
                
                # 同一邮箱可能拥有多个 Team 工作区：有明确空间 ID 时必须按空间 ID
                # 去重，否则批量导入会把同邮箱的其他工作区提前丢掉。
                if item.get("account_id"):
                    dedup_key = f"account:{str(item['account_id']).strip().lower()}"
                else:
                    token_value = token or item.get("refresh_token") or item.get("session_token") or ""
                    dedup_key = "token:" + hashlib.sha256(str(token_value).encode("utf-8")).hexdigest()

                if dedup_key in seen_identities:
                    duplicate_count += 1
                    continue
                seen_identities.add(dedup_key)
                unique_data.append(item)

            parsed_data = unique_data
            total = len(parsed_data)
            yield {
                "type": "start",
                "total": total,
                "input_total": input_total,
                "duplicate_count": duplicate_count,
                "imported_count": 0,
                "overwritten_count": 0,
            }

            # 2. 逐个导入
            success_count = 0
            imported_count = 0
            overwritten_count = 0
            failed_count = 0

            for i, data in enumerate(parsed_data):
                result = await self.import_team_single(
                    access_token=data.get("token"),
                    db_session=db_session,
                    email=data.get("email"),
                    account_id=data.get("account_id"),
                    id_token=data.get("id_token"),
                    refresh_token=data.get("refresh_token"),
                    session_token=data.get("session_token"),
                    client_id=data.get("client_id"),
                    overwrite_existing=True,
                )

                error_text = str(result.get("error") or "")
                is_existing = (not result["success"]) and ("已在系统中" in error_text or "已存在" in error_text)
                if result["success"]:
                    result_imported = int(result.get("imported_count") or 0)
                    result_overwritten = int(result.get("overwritten_count") or 0)
                    if result_imported == 0 and result_overwritten == 0:
                        result_overwritten = 1 if result.get("overwritten") else 0
                        result_imported = 0 if result_overwritten else 1
                    success_count += result_imported + result_overwritten
                    imported_count += result_imported
                    overwritten_count += result_overwritten
                elif is_existing:
                    duplicate_count += 1
                else:
                    failed_count += 1

                yield {
                    "type": "progress",
                    "current": i + 1,
                    "total": total,
                    "success_count": success_count,
                    "imported_count": imported_count,
                    "overwritten_count": overwritten_count,
                    "duplicate_count": duplicate_count,
                    "failed_count": failed_count,
                    "last_result": {
                        "email": result.get("email") or data.get("email") or "未知",
                        "account_id": data.get("account_id", "未指定"),
                        "success": result["success"],
                        "duplicate": is_existing,
                        "overwritten": bool(result.get("overwritten_count")) or bool(result.get("overwritten")),
                        "team_id": result["team_id"],
                        "team_refs": result.get("team_refs") or [],
                        "message": result["message"],
                        "error": "重复，已跳过" if is_existing else result["error"]
                    }
                }

            logger.info(f"批量导入完成: 总数 {total}, 成功 {success_count}, 失败 {failed_count}")

            yield {
                "type": "finish",
                "total": total,
                "input_total": input_total,
                "success_count": success_count,
                "imported_count": imported_count,
                "overwritten_count": overwritten_count,
                "duplicate_count": duplicate_count,
                "failed_count": failed_count
            }

        except Exception as e:
            logger.error(f"批量导入失败: {e}")
            yield {
                "type": "error",
                "error": f"批量导入过程中发生异常: {str(e)}"
            }

    @staticmethod
    def _normalize_team_import_item(item: Dict[str, Any]) -> Optional[Dict[str, Optional[str]]]:
        """归一化 CLIProxyAPI 认证文件及历史 Team JSON 格式。"""
        if not isinstance(item, dict):
            return None

        # CLIProxyAPI 当前写出的 Codex 文件是扁平对象；其读取器同时兼容
        # {"token": {"access_token": ...}}，部分工具还会再包一层 metadata。
        sources: List[Dict[str, Any]] = []
        pending = [item]
        seen = set()
        while pending:
            source = pending.pop(0)
            marker = id(source)
            if marker in seen or not isinstance(source, dict):
                continue
            seen.add(marker)
            sources.append(source)
            for key in ("metadata", "token"):
                nested = source.get(key)
                if isinstance(nested, dict):
                    pending.append(nested)

        def first_value(*keys: str) -> Optional[str]:
            for source in sources:
                for key in keys:
                    value = source.get(key)
                    if value is not None and not isinstance(value, (dict, list)):
                        normalized = str(value).strip()
                        if normalized:
                            return normalized
            return None

        access_token = first_value("access_token")
        if not access_token:
            token_value = item.get("token")
            if isinstance(token_value, str) and token_value.strip():
                access_token = token_value.strip()

        normalized = {
            "access_token": access_token,
            "id_token": first_value("id_token"),
            "refresh_token": first_value("refresh_token"),
            "session_token": first_value("session_token"),
            "client_id": first_value("client_id"),
            "email": first_value("email"),
            "account_id": first_value("account_id", "chatgpt_account_id"),
        }
        if not any((normalized["access_token"], normalized["refresh_token"], normalized["session_token"])):
            return None
        return normalized

    async def import_team_json(
        self,
        json_text: Optional[str],
        db_session: AsyncSession,
    ):
        """从 JSON 文本批量导入 Team（流式返回进度）。"""
        try:
            if not json_text:
                yield {"type": "error", "error": "JSON 内容不能为空"}
                return

            try:
                payload = json.loads(json_text)
            except Exception as e:
                yield {"type": "error", "error": f"JSON 解析失败: {e}"}
                return

            raw_items = []
            if isinstance(payload, list):
                raw_items = payload
            elif isinstance(payload, dict):
                if isinstance(payload.get("teams"), list):
                    raw_items = payload.get("teams")
                else:
                    raw_items = [payload]
            else:
                yield {"type": "error", "error": "JSON 顶层必须是对象或数组"}
                return

            normalized_items = []
            seen_identities = set()
            duplicate_count = 0
            invalid_count = 0
            for item in raw_items:
                normalized = self._normalize_team_import_item(item)
                if not normalized:
                    invalid_count += 1
                    continue
                account_id = str(normalized.get("account_id") or "").strip().lower()
                token_value = normalized.get("access_token") or normalized.get("refresh_token") or normalized.get("session_token") or ""
                if account_id:
                    identity = f"account:{account_id}"
                else:
                    identity = "token:" + hashlib.sha256(str(token_value).encode("utf-8")).hexdigest()
                if identity in seen_identities:
                    duplicate_count += 1
                    continue
                seen_identities.add(identity)
                normalized_items.append(normalized)

            if not normalized_items:
                yield {"type": "error", "error": "JSON 中没有可导入的数据", "duplicate_count": duplicate_count, "invalid_count": invalid_count}
                return

            total = len(normalized_items)
            yield {
                "type": "start",
                "total": total,
                "input_total": len(raw_items),
                "duplicate_count": duplicate_count,
                "imported_count": 0,
                "overwritten_count": 0,
                "invalid_count": invalid_count,
            }

            # success_count 保持兼容，表示本轮成功处理的 Team 账号数；
            # imported_count / overwritten_count 分别给出新增和覆盖明细。
            success_count = 0
            imported_count = 0
            overwritten_count = 0
            failed_count = invalid_count
            for i, data in enumerate(normalized_items):
                result = await self.import_team_single(
                    access_token=data.get("access_token"),
                    db_session=db_session,
                    email=data.get("email"),
                    account_id=data.get("account_id"),
                    id_token=data.get("id_token"),
                    refresh_token=data.get("refresh_token"),
                    session_token=data.get("session_token"),
                    client_id=data.get("client_id"),
                    overwrite_existing=True,
                )

                error_text = str(result.get("error") or "")
                is_existing = (not result["success"]) and ("已在系统中" in error_text or "已存在" in error_text)
                if result["success"]:
                    result_imported = int(result.get("imported_count") or 0)
                    result_overwritten = int(result.get("overwritten_count") or 0)
                    # 兼容自定义实现/旧测试桩只返回 success 的情况。
                    if result_imported == 0 and result_overwritten == 0:
                        if result.get("overwritten"):
                            result_overwritten = 1
                        else:
                            result_imported = 1
                    imported_count += result_imported
                    overwritten_count += result_overwritten
                    success_count += result_imported + result_overwritten
                elif is_existing:
                    duplicate_count += 1
                else:
                    failed_count += 1

                yield {
                    "type": "progress",
                    "current": i + 1,
                    "total": total,
                    "input_total": len(raw_items),
                    "success_count": success_count,
                    "imported_count": imported_count,
                    "overwritten_count": overwritten_count,
                    "duplicate_count": duplicate_count,
                    "failed_count": failed_count,
                    "last_result": {
                        "email": result.get("email") or data.get("email") or "未知",
                        "account_id": data.get("account_id", "未指定"),
                        "success": result["success"],
                        "duplicate": is_existing,
                        "imported": bool(result.get("imported_count")) or (
                            result["success"] and not result.get("overwritten_count")
                        ),
                        "overwritten": bool(result.get("overwritten_count")),
                        "team_id": result["team_id"],
                        "team_refs": result.get("team_refs") or [],
                        "message": result["message"],
                        "error": "重复，已跳过" if is_existing else result["error"],
                    }
                }

            yield {
                "type": "finish",
                "total": total,
                "input_total": len(raw_items),
                "success_count": success_count,
                "imported_count": imported_count,
                "overwritten_count": overwritten_count,
                "duplicate_count": duplicate_count,
                "failed_count": failed_count
            }
        except Exception as e:
            logger.error(f"JSON 导入失败: {e}")
            yield {"type": "error", "error": f"JSON 导入过程中发生异常: {str(e)}"}

    async def sync_team_info(
        self,
        team_id: int,
        db_session: AsyncSession,
        force_refresh: bool = False,
        reconcile_members: bool = False,
    ) -> Dict[str, Any]:
        """
        同步单个 Team 的信息

        Args:
            team_id: Team ID
            db_session: 数据库会话
            force_refresh: 是否强制刷新 Token

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return self._admin_error(
                    "team_not_found",
                    f"未找到 ID 为 {team_id} 的 Team",
                )
            if team.status == "deleted":
                return self._admin_error(
                    "team_deleted",
                    "该 Team 已退役，仅保留历史记录",
                )
            if team.pool_type != "normal":
                return self._admin_error(
                    "retired_team_pool",
                    "福利 Team 已退役，仅保留历史数据只读访问",
                )

            # 2. 确保 AT Token 有效
            if not is_usable_account_id(team.account_id):
                team.identity_status = "invalid"
                team.identity_error = "invalid_workspace_identity"
                team.identity_checked_at = get_now()
                await db_session.commit()
                return self._admin_error("invalid_workspace_identity", "工作区身份无效，未请求上游，请重新导入真实 Team")
            access_token = await self.ensure_access_token(team, db_session, force_refresh=force_refresh)
            if not access_token:
                if team.status == "banned":
                    return self._admin_error(
                        "team_banned",
                        "该 Team 账号已被封禁或凭证已失效，请重新导入可用账号",
                    )

                if team.status != "expired":
                    team.status = "expired"
                    await db_session.commit()

                return self._admin_error(
                    "token_refresh_failed",
                    "该 Team 的登录凭证已过期，且自动刷新失败，请重新登录或重新导入",
                )

            # 2.5 校验 Token 所属用户是否正确 (安全兜底)
            token_email = self.jwt_parser.extract_email(access_token)
            if token_email and team.email and token_email.lower() != team.email.lower():
                logger.error(f"Team {team_id} Token 邮箱不匹配: 预期 {team.email}, 实际 {token_email}")
                return self._admin_error(
                    "token_identity_mismatch",
                    "刷新出的账号身份与当前 Team 绑定账号不一致，已停止同步以避免串号，请清理旧 Session 后重新导入",
                )

            # 3. 获取账户信息
            account_result = await self.chatgpt_service.get_account_info(
                access_token,
                db_session,
                identifier=team.email
            )

            if not account_result["success"]:
                # 如果是 Token 过期，尝试在此处自动重试一次
                error_msg_raw = str(account_result.get("error", "")).lower()
                is_token_expired = account_result.get("error_code") == "token_expired" or "token_expired" in error_msg_raw or "token is expired" in error_msg_raw

                # 调用通用的错误处理逻辑 (包含标记封禁、累计错误次数、后台刷新等)
                await self._handle_api_error(account_result, team, db_session)

                if is_token_expired:
                    logger.info(f"Team {team.id} 同步时发现 Token 过期，尝试立即刷新并重试...")
                    new_token = await self.ensure_access_token(team, db_session, force_refresh=True)
                    if new_token:
                        # 2.6 重试后的 AT 也需要校验身份 (安全兜底)
                        new_token_email = self.jwt_parser.extract_email(new_token)
                        if new_token_email and team.email and new_token_email.lower() != team.email.lower():
                            logger.error(f"Team {team_id} 重试刷新 Token 邮箱不匹配: 预期 {team.email}, 实际 {new_token_email}")
                            return self._admin_error(
                                "token_identity_mismatch",
                                "刷新后的账号身份与当前 Team 绑定账号不一致，已停止同步以避免串号，请重新导入该账号",
                            )

                        # 使用新 Token 再次尝试
                        account_result = await self.chatgpt_service.get_account_info(new_token, db_session, identifier=team.email)
                        if account_result["success"]:
                            logger.info(f"Team {team.id} 自动刷新 Token 后重试同步成功")
                        else:
                            # 刷新成功但请求依然失败，标记为过期/异常
                            logger.error(f"Team {team.id} Token 刷新成功但获取账户信息仍失败，标记为 expired")
                            team.status = "expired"
                            if not db_session.in_transaction():
                                await db_session.commit()
                            return self._admin_error(
                                "account_info_unavailable_after_refresh",
                                "凭证刷新成功，但仍无法拉取 Team 信息，请稍后重试；若持续失败，建议重新导入该账号",
                            )
                    else:
                        # 刷新失败，标记为过期
                        logger.error(f"Team {team.id} Token 刷新失败，标记为 expired")
                        team.status = "expired"
                        if not db_session.in_transaction():
                            await db_session.commit()
                        return self._admin_error(
                            "token_refresh_failed",
                            "该 Team 的登录凭证已过期，且自动刷新失败，请重新登录或重新导入",
                        )
                else:
                    # 其他非 Token 过期导致的错误
                    admin_error_code = "team_sync_failed"
                    error_msg = "同步 Team 信息失败，请稍后重试"
                    if account_result.get("error_code") == "account_deactivated":
                        admin_error_code = "team_banned"
                        error_msg = "该 Team 账号已被封禁，请更换账号或重新导入"
                    elif account_result.get("error_code") == "token_invalidated":
                        admin_error_code = "team_banned"
                        error_msg = "该 Team 凭证已失效，账号当前不可用，请重新导入"
                    elif team.status == "error":
                        admin_error_code = "team_marked_error"
                        error_msg = "该 Team 连续多次同步失败，已被标记为异常，请检查账号状态或代理配置"
                    elif team.status == "full":
                        admin_error_code = "team_full"
                        error_msg = "该 Team 当前席位已满，无法继续邀请新成员"

                    return self._admin_error(admin_error_code, error_msg)

            # 4. 查找当前使用的 account
            team_accounts = account_result["accounts"]
            current_account = self._find_account_by_identifier(
                team_accounts,
                team.account_id,
            )

            if not current_account:
                # 不允许静默回退到同一 Token 下的另一个工作区；否则原工作区
                # 已失效后会串号并继续显示可用。
                team.status = "expired"
                team.error_count = (team.error_count or 0) + 1
                team.last_sync = get_now()
                await db_session.commit()
                return {
                    "success": True,
                    "message": "官方工作区列表中已不存在该 Team，已标记为过期",
                    "error": None,
                    "member_emails": [],
                    "team": {
                        "id": team.id,
                        "email": team.email,
                        "account_id": team.account_id,
                        "team_name": team.team_name,
                        "status": team.status,
                        "last_sync": team.last_sync.isoformat(),
                    },
                }

            remote_subscription_expiry = self._parse_remote_expires_at(current_account.get("expires_at"))
            if (
                current_account.get("has_active_subscription") is False
                or (remote_subscription_expiry and remote_subscription_expiry < get_now())
            ):
                team.status = "expired"
                team.expires_at = remote_subscription_expiry or team.expires_at
                team.error_count = 0
                team.last_sync = get_now()
                await db_session.commit()
                return {
                    "success": True,
                    "message": "官方订阅已失效，Team 已标记为过期",
                    "error": None,
                    "member_emails": [],
                    "team": {
                        "id": team.id,
                        "email": team.email,
                        "account_id": team.account_id,
                        "team_name": team.team_name,
                        "status": team.status,
                        "last_sync": team.last_sync.isoformat(),
                    },
                }

            # 5. 小并发获取只读信息 (成员、邀请、账户设置)
            # AsyncSession 不能安全地被多个并发协程同时 execute；这里保守串行
            # 拉取成员、邀请和设置，避免首轮刷新出现事务竞态导致状态被清零。
            members_result = await self.chatgpt_service.get_members(
                access_token, current_account["account_id"], db_session, identifier=team.email
            )
            invites_result = await self.chatgpt_service.get_invites(
                access_token, current_account["account_id"], db_session, identifier=team.email
            )
            settings_result = await self.chatgpt_service.get_account_settings(
                access_token, current_account["account_id"], db_session, identifier=team.email
            )

            joined_member_emails = set()
            invited_member_emails = set()
            joined_seat_types: Dict[str, str] = {}
            invited_seat_types: Dict[str, str] = {}
            all_member_emails = set()
            current_members = 0
            members_have_usable_emails = False
            if not members_result.get("success"):
                if await self._handle_api_error(members_result, team, db_session):
                    return {"success": False, "message": None, "error": members_result.get("error", "成员同步失败")}
                team.error_count = (team.error_count or 0) + 1
                await db_session.commit()
                return {"success": False, "message": None, "error": f"获取成员列表失败: {members_result.get('error', '未知错误')}"}
            all_member_emails_known = True
            remote_member_items = []
            remote_member_total = 0
            if members_result["success"]:
                remote_member_items = list(members_result.get("members", []))
                remote_member_total = int(members_result.get("total") or 0)
                current_members += self._count_standard_seats(
                    remote_member_items,
                    remote_member_total,
                )
                for m in remote_member_items:
                    normalized_email = self._member_email_from_payload(m)
                    if normalized_email:
                        members_have_usable_emails = True
                        joined_member_emails.add(normalized_email)
                        all_member_emails.add(normalized_email)
                        joined_seat_types[normalized_email] = self._normalize_provider_seat_type(
                            m.get("seat_type")
                        )
                    else:
                        all_member_emails_known = False
                # total/items 不一致或任一成员邮箱不可识别时，不能据此判定旧映射已离开。
                if remote_member_total != len(remote_member_items):
                    all_member_emails_known = False

            remote_invite_items = []
            remote_invite_total = 0
            invites_have_complete_emails = True
            if invites_result.get("success"):
                remote_invite_items = list(invites_result.get("items", []))
                remote_invite_total = int(invites_result.get("total") or 0)
                if remote_invite_total != len(remote_invite_items):
                    invites_have_complete_emails = False
                active_invite_statuses = {"", "pending", "invited", "sent", "open", "active"}
                for invite in remote_invite_items:
                    if self._normalize_invite_status(invite) in active_invite_statuses and not self._member_email_from_payload(invite):
                        invites_have_complete_emails = False
            else:
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(invites_result, team, db_session):
                    error_msg = invites_result.get("error", "未知错误")
                    if invites_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif invites_result.get("error_code") == "token_invalidated":
                        error_msg = "账号已封禁/失效 (token_invalidated)"

                    return {
                        "success": False,
                        "message": None,
                        "error": error_msg
                    }

                # 其他错误, 累加错误次数
                team.error_count = (team.error_count or 0) + 1
                if team.error_count >= 3:
                    logger.error(f"Team {team.id} 获取邀请列表连续失败 {team.error_count} 次，更新状态为 error")
                    team.status = "error"
                await db_session.commit()
                return {
                    "success": False,
                    "message": None,
                    "error": f"获取邀请列表失败: {invites_result.get('error', '未知错误')} (错误次数: {team.error_count})"
                }

            if invites_result["success"]:
                pending_invites = self._filter_pending_invites(
                    invites_result.get("items", []),
                    joined_emails=joined_member_emails,
                )
                current_members += self._count_standard_seats(
                    pending_invites,
                    len(pending_invites),
                )
                for inv in pending_invites:
                    normalized_email = self._member_email_from_payload(inv)
                    if normalized_email:
                        invited_member_emails.add(normalized_email)
                        all_member_emails.add(normalized_email)
                        invited_seat_types[normalized_email] = self._normalize_provider_seat_type(
                            inv.get("seat_type") or inv.get("pending_seat_type")
                        )
            else:
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(invites_result, team, db_session):
                    error_msg = invites_result.get("error", "未知错误")
                    if invites_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif invites_result.get("error_code") == "token_invalidated":
                        error_msg = "账号已封禁/失效 (token_invalidated)"

                    return {
                        "success": False,
                        "message": None,
                        "error": error_msg
                    }

                # 其他错误, 累加错误次数
                team.error_count = (team.error_count or 0) + 1
                if team.error_count >= 3:
                    logger.error(f"Team {team.id} 获取邀请列表连续失败 {team.error_count} 次，更新状态为 error")
                    team.status = "error"
                await db_session.commit()
                return {
                    "success": False,
                    "message": None,
                    "error": f"获取邀请列表失败: {invites_result.get('error', '未知错误')} (错误次数: {team.error_count})"
                }

            # 6. 解析过期时间
            expires_at = self._parse_remote_expires_at(current_account.get("expires_at"))

            # 7.5 使用并发请求返回的账户设置 (包含 beta_settings)
            device_code_auth_enabled = team.device_code_auth_enabled
            if settings_result["success"]:
                beta_settings = settings_result["data"].get("beta_settings", {})
                device_code_auth_enabled = beta_settings.get("codex_device_code_auth", False)

            seat_metadata = await self._get_seat_metadata(
                access_token,
                current_account["account_id"],
                db_session,
                team.email,
            )
            usage_limits = await self._get_usage_metadata(
                access_token,
                current_account["account_id"],
                db_session,
                team.email,
            )
            if usage_limits is None and isinstance(current_account.get("usage_limits"), list):
                usage_limits = current_account["usage_limits"]
            if seat_metadata.get("maximum_seats") is None:
                try:
                    fallback_max = int(current_account.get("max_seats"))
                except (TypeError, ValueError):
                    fallback_max = None
                if fallback_max is not None and fallback_max > 0:
                    seat_metadata["maximum_seats"] = fallback_max
            if seat_metadata.get("seats_entitled") is None:
                try:
                    fallback_entitled = int(current_account.get("seats_entitled"))
                except (TypeError, ValueError):
                    fallback_entitled = None
                if fallback_entitled is not None and fallback_entitled > 0:
                    seat_metadata["seats_entitled"] = fallback_entitled
            official_standard_count = self._metadata_seat_count(
                seat_metadata,
                "default",
            )
            if official_standard_count is not None:
                current_members = official_standard_count

            # A paginated, validated minute snapshot is one indivisible set of
            # facts. Legacy metadata has only joined counters; it cannot replace
            # that set or advance its success timestamp. Refresh first because
            # another process may have completed a minute pass during our reads.
            await db_session.refresh(team, attribute_names=[
                "remote_seat_capacity", "remote_seat_type_counts", "remote_seat_synced_at",
                "remote_maximum_seats", "remote_seats_entitled", "current_members", "max_members",
            ])
            preserve_seat_snapshot = self._has_complete_seat_snapshot(team)
            resolved_max = None
            if int(team.max_members or 0) > 0:
                resolved_max = int(team.max_members)
            if seat_metadata.get("maximum_seats") is not None and not preserve_seat_snapshot:
                team.remote_maximum_seats = int(seat_metadata["maximum_seats"])
            if seat_metadata.get("seats_entitled") is not None and not preserve_seat_snapshot:
                team.remote_seats_entitled = int(seat_metadata["seats_entitled"])
            seat_capacity = seat_metadata.get("seat_capacity") or {}
            official_standard_limit = self._seat_integer((seat_capacity.get("default") or {}).get("paid"))
            if preserve_seat_snapshot:
                retained_standard = self._complete_seat_snapshot(team, "default")
                official_standard_limit = retained_standard["paid"]
                current_members = retained_standard["occupied"]
            if official_standard_limit is not None:
                team.max_members = official_standard_limit
                team.seat_source = "official"
                resolved_max = official_standard_limit
            seat_counts_json = self._seat_type_counts_json(seat_metadata.get("seat_type_counts"))
            if seat_counts_json is not None and not preserve_seat_snapshot:
                team.remote_seat_type_counts = seat_counts_json
            seat_capacity_json = self._seat_capacity_json(seat_capacity)
            if seat_capacity_json is not None and not preserve_seat_snapshot:
                team.remote_seat_capacity = seat_capacity_json
            usage_limits_json = self._usage_limits_json(usage_limits)
            if usage_limits_json is not None:
                team.remote_usage_limits = usage_limits_json
            if not preserve_seat_snapshot and (seat_metadata.get("maximum_seats") is not None or seat_metadata.get("seats_entitled") is not None or seat_counts_json is not None or seat_capacity_json is not None or usage_limits_json is not None):
                team.remote_seat_synced_at = get_now()
            premium_pool = await self._get_premium_pool(db_session, team.id, create=True)
            if premium_pool is not None:
                provider_key = str(
                    premium_pool.provider_seat_type or self.PREMIUM_PROVIDER_SEAT_TYPE
                ).strip().lower()
                observed_premium_count = sum(
                    1
                    for value in (*joined_seat_types.values(), *invited_seat_types.values())
                    if self._normalize_provider_seat_type(value) == provider_key
                )
                metadata_premium_count = self._metadata_seat_count(
                    seat_metadata,
                    provider_key,
                )
                premium_pool.remote_member_count = max(
                    observed_premium_count,
                    metadata_premium_count or 0,
                )
                try:
                    premium_capacity = seat_capacity.get(provider_key)
                    official_premium_limit = (
                        max(0, int(premium_capacity.get("paid") or 0))
                        if isinstance(premium_capacity, dict) and "paid" in premium_capacity
                        else None
                    )
                except (TypeError, ValueError):
                    official_premium_limit = None
                self._apply_official_premium_limit(premium_pool, official_premium_limit)

                if preserve_seat_snapshot:
                    retained_premium = self._complete_seat_snapshot(team, self.PREMIUM_PROVIDER_SEAT_TYPE)
                    premium_pool.remote_member_count = retained_premium["occupied"]
                    self._apply_official_premium_limit(premium_pool, retained_premium["paid"])

            # 7. 确定状态。即使远端没有 active subscription，也保留该账号的
            # 可观测数据并明确标记 expired，避免把失效订阅当作“无 Team”。
            status = "active"
            if current_account.get("is_deactivated") is True:
                status = "deactivated"
            elif current_account.get("is_delinquent") is True:
                status = "delinquent"
            elif (
                current_account.get("has_active_subscription") is False
                or (expires_at and expires_at < get_now())
            ):
                status = "expired"
            elif current_members >= team.max_members:
                status = "full"
            if (getattr(team, "redemption_enabled", True) is False and not getattr(team, "redemption_retry_at", None)
                    and status in {"active", "full"}):
                status = "error"
            
            # 8. 更新 Team 信息
            team.account_id = current_account["account_id"]
            team.team_name = current_account["name"]
            team.plan_type = current_account["plan_type"]
            team.subscription_plan = current_account["subscription_plan"]
            team.account_role = current_account.get("account_user_role")
            team.expires_at = expires_at
            team.device_code_auth_enabled = device_code_auth_enabled
            team.error_count = 0  # 同步成功，重置错误次数
            team.last_sync = get_now()
            from app.services.member_identity import member_identity_service
            await member_identity_service.remember_member_rows(db_session, team,
                remote_member_items, expected_account_id=current_account["account_id"])
            # 只有远端成员列表为空，或至少包含一个可识别邮箱时，才允许做
            # “连续缺失→离开”对账。若成员对象存在但邮箱字段不可识别，保留
            # 本地映射，避免 API schema 漂移把仍在 Team 的用户误销毁。
            can_reconcile_member_absence = (
                members_result.get("success") is True
                and invites_result.get("success") is True
                and all_member_emails_known
                and invites_have_complete_emails
                and remote_member_total == len(remote_member_items)
                and remote_invite_total == len(remote_invite_items)
                and (
                    bool(remote_member_items)
                    or bool(remote_invite_items)
                    or (remote_member_total == 0 and remote_invite_total == 0)
                )
            )
            if reconcile_members and can_reconcile_member_absence:
                await self._reconcile_team_email_mappings(
                    team.id,
                    joined_member_emails,
                    invited_member_emails,
                    db_session,
                    joined_seat_types=joined_seat_types,
                    invited_seat_types=invited_seat_types,
                )
            elif reconcile_members:
                logger.warning(
                    "Team %s 成员列表包含 %s 个对象但无可识别邮箱，跳过离开状态对账",
                    team.id,
                    len(remote_member_items),
                )
            # Binding correction only needs a trusted joined email that is already
            # present in the local mapping table. Run it even when absence
            # reconciliation is skipped because a remote total/schema is incomplete.
            for joined_email in joined_member_emails:
                await self._reconcile_redemption_binding_for_email(joined_email, db_session)
            effective_members = await self._apply_member_count_floor(
                team,
                current_members,
                db_session,
                subscription_active=current_account.get("has_active_subscription"),
                workspace_deactivated=current_account.get("is_deactivated"),
                subscription_delinquent=current_account.get("is_delinquent"),
            )

            team.identity_status = "valid"
            team.identity_error = None
            team.identity_checked_at = get_now()
            await db_session.commit()

            logger.info(f"Team 同步成功: ID {team_id}, 成员数 {effective_members}")

            observed_info = {
                "members": int(current_members),
                "max_members": int(resolved_max or team.max_members or 0),
                "official_maximum_seats": team.remote_maximum_seats,
                "seat_type_counts": self._decode_seat_type_counts(team.remote_seat_type_counts),
                "seat_type_summary": self._seat_type_summary(team.remote_seat_type_counts),
                "joined_members": len(joined_member_emails),
                "invited_members": len(invited_member_emails),
                "has_active_subscription": current_account.get("has_active_subscription"),
                "is_deactivated": current_account.get("is_deactivated"),
                "eligible_for_reactivation": current_account.get("eligible_for_reactivation"),
                "is_delinquent": current_account.get("is_delinquent"),
                "account_id": current_account.get("account_id"),
                "account_role": current_account.get("account_user_role"),
            }
            effective_info = {
                "members": int(effective_members),
                "max_members": int(team.max_members or 0),
                "official_maximum_seats": team.remote_maximum_seats,
                "seat_type_counts": self._decode_seat_type_counts(team.remote_seat_type_counts),
                "seat_type_summary": self._seat_type_summary(team.remote_seat_type_counts),
                "status": team.status,
                "seat_source": team.seat_source or "default",
                "last_sync": team.last_sync.isoformat() if team.last_sync else None,
            }
            safe_team_summary = {
                "id": team.id,
                "email": team.email,
                "account_id": team.account_id,
                "team_name": team.team_name,
                "subscription_plan": team.subscription_plan,
                "account_role": team.account_role,
                "seat_source": team.seat_source or "default",
                "status": team.status,
                "last_sync": team.last_sync.isoformat() if team.last_sync else None,
            }

            return {
                "success": True,
                "message": f"同步成功,当前成员数: {effective_members}",
                "member_emails": list(all_member_emails),
                "member_seat_types": {
                    **invited_seat_types,
                    **joined_seat_types,
                },
                "team": safe_team_summary,
                "stats": {
                    "observed": observed_info,
                    "effective": effective_info,
                },
                "observed": observed_info,
                "effective": effective_info,
                "error": None
            }

        except Exception as e:
            await db_session.rollback()
            logger.error(f"Team 同步失败: {e}")
            return {
                "success": False,
                "message": None,
                "error": f"同步失败: {str(e)}"
            }

    async def sync_teams_due_for_periodic_refresh(
        self,
        db_session: AsyncSession,
        refresh_interval_days: int = 7,
        reconcile_members: bool = True,
    ) -> Dict[str, Any]:
        """按周期（默认 7 天）自动刷新 Team 状态。"""
        try:
            stmt = select(Team).where(Team.pool_type == "normal", Team.status != "deleted")
            result = await db_session.execute(stmt)
            teams = result.scalars().all()

            if not teams:
                return {
                    "success": True,
                    "total": 0,
                    "due": 0,
                    "synced": 0,
                    "failed": 0,
                    "skipped": 0,
                    "results": [],
                    "error": None
                }

            now = get_now()
            due_teams = []
            skipped = 0

            for team in teams:
                if team.status in {"banned", "deleted"}:
                    skipped += 1
                    continue

                base_time = team.last_sync or team.created_at

                # created_at 为空时保守处理为“需要同步”
                if not base_time:
                    due_teams.append(team)
                    continue

                next_refresh_at = base_time + timedelta(days=refresh_interval_days)
                if now >= next_refresh_at:
                    due_teams.append(team)
                else:
                    skipped += 1

            synced = 0
            failed = 0
            results = []

            for team in due_teams:
                sync_result = await self.sync_team_info(team.id, db_session, reconcile_members=reconcile_members)
                if sync_result["success"]:
                    synced += 1
                else:
                    failed += 1

                results.append({
                    "team_id": team.id,
                    "email": team.email,
                    "success": sync_result["success"],
                    "message": sync_result.get("message"),
                    "error": sync_result.get("error")
                })

            logger.info(
                "周期状态同步完成: total=%s due=%s synced=%s failed=%s skipped=%s interval_days=%s",
                len(teams), len(due_teams), synced, failed, skipped, refresh_interval_days
            )

            return {
                "success": True,
                "total": len(teams),
                "due": len(due_teams),
                "synced": synced,
                "failed": failed,
                "skipped": skipped,
                "results": results,
                "error": None
            }
        except Exception as e:
            logger.error(f"周期状态同步失败: {e}")
            return {
                "success": False,
                "total": 0,
                "due": 0,
                "synced": 0,
                "failed": 0,
                "skipped": 0,
                "results": [],
                "error": f"周期状态同步失败: {str(e)}"
            }

    async def sync_all_teams(
        self,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        同步所有 Team 的信息

        Args:
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, total, success_count, failed_count, results
        """
        try:
            # 1. 查询所有 Team
            stmt = select(Team).where(Team.pool_type == "normal", Team.status != "deleted")
            result = await db_session.execute(stmt)
            teams = result.scalars().all()

            if not teams:
                return {
                    "success": True,
                    "total": 0,
                    "success_count": 0,
                    "failed_count": 0,
                    "results": [],
                    "error": None
                }

            # 2. 逐个同步
            results = []
            success_count = 0
            failed_count = 0

            for team in teams:
                result = await self.sync_team_info(
                    team.id,
                    db_session,
                    reconcile_members=True,
                )

                if result["success"]:
                    success_count += 1
                else:
                    failed_count += 1

                results.append({
                    "team_id": team.id,
                    "email": team.email,
                    "success": result["success"],
                    "message": result["message"],
                    "error": result["error"]
                })

            logger.info(f"批量同步完成: 总数 {len(teams)}, 成功 {success_count}, 失败 {failed_count}")

            return {
                "success": True,
                "total": len(teams),
                "success_count": success_count,
                "failed_count": failed_count,
                "results": results,
                "error": None
            }

        except Exception as e:
            logger.error(f"批量同步失败: {e}")
            return {
                "success": False,
                "total": 0,
                "success_count": 0,
                "failed_count": 0,
                "results": [],
                "error": f"批量同步失败: {str(e)}"
            }

    async def get_team_members(
        self,
        team_id: int,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        获取 Team 成员列表

        Args:
            team_id: Team ID
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, members, total, error
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": f"Team ID {team_id} 不存在"
                }
            if team.pool_type != "normal":
                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": "福利 Team 已退役，仅保留历史数据只读访问",
                }

            # 2. 确保 AT Token 有效
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": "Token 已过期且无法刷新"
                }

            # 3. 调用 ChatGPT API 获取成员列表
            member_snapshot_account_id = team.account_id
            members_result = await self.chatgpt_service.get_members(
                access_token,
                member_snapshot_account_id,
                db_session
            )

            if not members_result["success"]:
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(members_result, team, db_session):
                    error_msg = members_result.get("error", "未知错误")
                    if members_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif members_result.get("error_code") == "token_invalidated":
                        error_msg = "Token 已失效 (token_invalidated)"
                        
                    return {
                        "success": False,
                        "members": [],
                        "total": 0,
                        "error": error_msg
                    }

                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": f"获取成员列表失败: {members_result['error']}"
                }

            # 4. 调用 ChatGPT API 获取邀请列表
            invites_result = await self.chatgpt_service.get_invites(
                access_token,
                team.account_id,
                db_session
            )
            
            if not invites_result["success"]:
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(invites_result, team, db_session):
                    error_msg = invites_result.get("error", "未知错误")
                    if invites_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif invites_result.get("error_code") == "token_invalidated":
                        error_msg = "Token 已失效 (token_invalidated)"
                        
                    return {
                        "success": False,
                        "members": [],
                        "total": 0,
                        "error": error_msg
                    }

                # A joined-members response without the pending-invites response
                # is incomplete. Treat it as a failure so callers never conclude
                # that an invitation is absent and destroy its card by mistake.
                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": f"获取邀请列表失败: {invites_result.get('error') or '未知错误'}",
                }

            # 5. 合并列表并统一格式
            all_members = []
            joined_emails: set[str] = set()
            premium_pool = await self._get_premium_pool(db_session, team_id)
            premium_provider_type = str(
                premium_pool.provider_seat_type if premium_pool is not None
                else self.PREMIUM_PROVIDER_SEAT_TYPE
            ).strip().lower()
            observed_premium_members = 0

            # 处理已加入成员；兼容 OpenAI 成员接口不同版本的邮箱字段。
            for m in members_result["members"]:
                normalized_email = self._member_email_from_payload(m)
                provider_seat_type = self._normalize_provider_seat_type(m.get("seat_type"))
                internal_seat_type = (
                    "premium" if provider_seat_type == premium_provider_type else "standard"
                )
                if internal_seat_type == "premium":
                    observed_premium_members += 1
                if normalized_email:
                    joined_emails.add(normalized_email)
                all_members.append({
                    "user_id": m.get("id") or m.get("user_id"),
                    "email": normalized_email,
                    "name": m.get("name") or m.get("display_name"),
                    "role": m.get("role"),
                    "seat_type": internal_seat_type,
                    "provider_seat_type": provider_seat_type,
                    "seat_type_label": self._seat_type_label(provider_seat_type),
                    "added_at": m.get("created_time") or m.get("created_at"),
                    "status": "joined"
                })

            # 处理待加入成员
            if invites_result["success"]:
                pending_invites = self._filter_pending_invites(
                    invites_result.get("items", []),
                    joined_emails=joined_emails,
                )
                for inv in pending_invites:
                    provider_seat_type = self._normalize_provider_seat_type(
                        inv.get("seat_type") or inv.get("pending_seat_type")
                    )
                    internal_seat_type = (
                        "premium" if provider_seat_type == premium_provider_type else "standard"
                    )
                    if internal_seat_type == "premium":
                        observed_premium_members += 1
                    all_members.append({
                        "user_id": None, # 邀请还没有 user_id
                        "email": self._member_email_from_payload(inv),
                        "name": inv.get("name") or inv.get("display_name"),
                        "role": inv.get("role"),
                        "seat_type": internal_seat_type,
                        "provider_seat_type": provider_seat_type,
                        "seat_type_label": self._seat_type_label(provider_seat_type),
                        "added_at": inv.get("created_time") or inv.get("created_at"),
                        "status": "invited"
                    })

            logger.info(f"获取 Team {team_id} 成员列表成功: 共 {len(all_members)} 个成员 (已加入: {members_result['total']})")

            # 6. 持久化最新人数，避免“查看成员/撤回时已拿到实时列表，但数据库人数仍旧值”
            live_member_count = sum(
                1 for member in all_members if member.get("seat_type") != "premium"
            )
            team.last_sync = get_now()
            if premium_pool is not None:
                retained_premium = self._complete_seat_snapshot(team, self.PREMIUM_PROVIDER_SEAT_TYPE)
                premium_pool.remote_member_count = retained_premium["occupied"] if retained_premium else observed_premium_members
            effective_members = await self._apply_member_count_floor(team, live_member_count, db_session)

            from app.services.member_identity import member_identity_service
            await member_identity_service.remember_member_rows(db_session, team,
                members_result.get("members", []), expected_account_id=member_snapshot_account_id)

            # 7. 请求成功，重置错误状态
            await self._reset_error_status(team, db_session)

            return {
                "success": True,
                "members": all_members,
                "total": effective_members,
                "error": None
            }

        except Exception:
            logger.exception("获取成员列表失败")
            return {
                "success": False,
                "members": [],
                "total": 0,
                "error": "获取成员列表失败，请稍后重试"
            }

    async def revoke_team_invite(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """Serialize invite revocation with every other Team mutation."""
        from app.services.redeem_flow import _team_lock_manager
        async with _team_lock_manager.acquire(team_id):
            return await self._revoke_team_invite_locked(
                team_id,
                email,
                db_session,
                sync_redemption_records=sync_redemption_records,
            )

    async def _revoke_team_invite_locked(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """
        撤回 Team 邀请

        Args:
            team_id: Team ID
            email: 邀请邮箱
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return self._admin_error(
                    "team_not_found",
                    f"未找到 ID 为 {team_id} 的 Team",
                )
            if team.status == "deleted":
                return self._admin_error(
                    "team_deleted",
                    "该 Team 已退役，仅保留历史记录",
                )
            if team.pool_type != "normal":
                return self._admin_error(
                    "retired_team_pool",
                    "福利 Team 已退役，仅保留历史数据只读访问",
                )

            # 2. 确保 AT Token 有效
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return self._admin_error(
                    "token_refresh_failed",
                    "该 Team 的登录凭证已过期，且自动刷新失败，请重新登录或重新导入",
                )

            # 3. 调用 ChatGPT API 撤回邀请
            revoke_result = await self.chatgpt_service.delete_invite(
                access_token,
                team.account_id,
                email,
                db_session,
                identifier=team.email,
                allow_protected=True,
            )

            if not revoke_result["success"]:
                # The official console may have already revoked the invite.
                # A stale local invite then receives HTTP 400 from DELETE;
                # reconcile the authoritative member/invite snapshot first.
                from app.services.member_identity import member_identity_service
                observed = await member_identity_service.inspect(
                    team_id, str(email or "").strip().lower()
                )
                if (observed.get("success") and observed.get("complete") is True
                        and observed.get("present") is False
                        and observed.get("absence_verified") is True):
                    revoke_result = {
                        "success": True,
                        "status_code": 204,
                        "already_absent": True,
                    }
                else:

                    # 检查是否封号或 Token 失效
                    if await self._handle_api_error(revoke_result, team, db_session):
                        error_msg = revoke_result.get("error", "未知错误")
                        if revoke_result.get("error_code") == "account_deactivated":
                            error_msg = "工作区已停用 (account_deactivated)"
                        elif revoke_result.get("error_code") == "token_invalidated":
                            error_msg = "Token 已失效 (token_invalidated)"
                        
                        return {
                            "success": False,
                            "message": None,
                            "error": error_msg
                        }

                    return {
                        "success": False,
                        "message": None,
                        "error": f"撤回邀请失败: {revoke_result['error']}"
                    }

            await self.mark_team_email_mapping_removed(team_id, email, db_session, source="api")

            if sync_redemption_records:
                from app.services.redemption import redemption_service

                redemption_update = await redemption_service.destroy_team_email_codes(
                    db_session,
                    team_id,
                    email,
                    reason="admin_invite_revoked",
                )
            else:
                redemption_update = {
                    "revoked_records": 0,
                    "restored_codes": 0,
                    "codes": [],
                }
            if not redemption_update.get("success", True):
                return {
                    "success": False,
                    "message": None,
                    "remote_removed": True,
                    "redemption_update": redemption_update,
                    "error": redemption_update.get("error") or "邀请已撤回，但绑定卡密销毁失败，请重试",
                }

            # The official revoke already succeeded. Persist mapping and code state
            # before the best-effort remote count refresh can roll back its session.
            await db_session.commit()

            # 4. 更新成员数 (不再手动 -1，同步最新数据)
            try:
                await self.sync_team_info(team_id, db_session)
            except Exception:
                await db_session.rollback()
                logger.warning("成员已移除，席位刷新暂未完成: team=%s", team_id, exc_info=True)

            logger.info(f"撤回邀请成功: {email} from Team {team_id}")

            # 5. 请求成功，重置错误状态
            try:
                await self._reset_error_status(team, db_session)
            except Exception:
                await db_session.rollback()
                logger.warning("成员已移除，错误计数刷新暂未完成: team=%s", team_id, exc_info=True)

            destroyed_count = redemption_update.get("success_count")
            destruction_recorded = type(destroyed_count) is int and destroyed_count >= 0
            # A member who joined through a multi-account warranty card is not
            # covered by the standard-code reconciliation above; release that
            # warranty binding too, or the card keeps showing the email as bound.
            try:
                from app.services.multi_account_warranty import release_member_warranty_binding
                released = await release_member_warranty_binding(
                    db_session, team_id, email, reason="admin_invite_revoked")
                if released:
                    await db_session.commit()
            except Exception:
                await db_session.rollback()
                logger.exception("撤回邀请后释放多账号质保绑定失败")
            message = f"已撤回对 {email} 的邀请"
            if destruction_recorded and destroyed_count > 0:
                message += f"，已同步销毁 {destroyed_count} 张绑定卡密"
            elif destruction_recorded:
                message += "；没有需要销毁的活动绑定卡密"
            return {
                "success": True,
                "message": message,
                "destroyed_count": destroyed_count if destruction_recorded else None,
                "redemption_update": redemption_update,
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("撤回邀请失败")
            return {
                "success": False,
                "message": None,
                "error": "撤回邀请失败，请稍后重试"
            }

    async def add_team_member(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        redemption_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_code = self._normalize_redemption_code(redemption_code)
        if not normalized_code:
            return self._admin_error(
                "code_required",
                "后台邀请必须绑定一个兑换码",
            )
        async with lock_code_lifecycle(normalized_code):
            from app.services.redeem_flow import _team_lock_manager
            async with _team_lock_manager.acquire(team_id):
                return await self._add_team_member_locked(
                    team_id,
                    email,
                    db_session,
                    redemption_code=normalized_code,
                )

    async def _add_team_member_locked(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        redemption_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Invite one member and atomically bind the selected redemption code."""
        normalized_email = self._normalize_member_email(email)
        normalized_code = self._normalize_redemption_code(redemption_code)
        if not normalized_email:
            return self._admin_error(
                "invalid_email",
                "邮箱格式不正确",
            )
        if not normalized_code:
            return self._admin_error(
                "code_required",
                "后台邀请必须绑定一个兑换码",
            )

        claimed_code_id: Optional[int] = None
        claim_token: Optional[str] = None
        premium_reserved = False
        standard_reserved = False
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return self._admin_error(
                    "team_not_found",
                    f"未找到 ID 为 {team_id} 的 Team",
                )
            if team.status == "deleted":
                return self._admin_error(
                    "team_deleted",
                    "该 Team 已退役，仅保留历史记录",
                )
            if team.pool_type != "normal":
                return self._admin_error(
                    "retired_team_pool",
                    "福利 Team 已退役，仅保留历史数据只读访问",
                )

            if team.status in {"expired", "delinquent", "deactivated"}:
                if team.status == "delinquent":
                    return self._admin_error(
                        "team_delinquent",
                        "该 Team 订阅欠费，暂时无法添加成员，请先处理账单",
                    )
                return self._admin_error(
                    "team_deactivated" if team.status == "deactivated" else "team_expired",
                    "工作区已停用，无法添加成员" if team.status == "deactivated" else "Team 已过期,无法添加成员",
                )

            active_team_ids = await self.get_active_team_ids_for_email(
                normalized_email,
                db_session,
                pool_type="normal",
            )
            conflicting_team_ids = [item for item in active_team_ids if int(item) != int(team_id)]
            if conflicting_team_ids:
                return self._admin_error(
                    "email_bound_to_other_team",
                    f"该邮箱仍绑定 Team #{conflicting_team_ids[0]}，请先核对或撤回原席位",
                )

            # 2. 确保 AT Token 有效并同步官方成员状态。
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return self._admin_error(
                    "token_refresh_failed",
                    "该 Team 的登录凭证已过期，且自动刷新失败，请重新登录或重新导入",
                )

            sync_result = await self.sync_team_info(team_id, db_session)
            if not sync_result.get("success"):
                return self._admin_error(
                    "team_sync_failed",
                    sync_result.get("error") or "拉取 Team 最新成员状态失败，请稍后重试",
                )

            team = await db_session.get(Team, team_id)
            if not team:
                return self._admin_error("team_not_found", f"Team ID {team_id} 不存在")
            if team.status in {"expired", "delinquent", "deactivated"}:
                if team.status == "delinquent":
                    return self._admin_error(
                        "team_delinquent",
                        "该 Team 订阅欠费，暂时无法添加成员，请先处理账单",
                    )
                return self._admin_error(
                    "team_deactivated" if team.status == "deactivated" else "team_expired",
                    "工作区已停用，无法添加成员" if team.status == "deactivated" else "Team 已过期,无法添加成员",
                )

            # 3. 校验并锁定兑换码。席位类型只能由兑换码决定。
            code_result = await self._prepare_admin_invite_code(normalized_code, db_session, team_id=team.id)
            if not code_result.get("success"):
                return code_result
            code_obj = code_result["redemption_code"]
            claimed_code_id = int(code_obj.id)
            claim_token = code_result["claim_token"]
            seat_type = code_result["seat_type"]
            provider_seat_type = (
                self.PREMIUM_PROVIDER_SEAT_TYPE if seat_type == "premium" else "default"
            )

            member_emails = {
                self._normalize_member_email(item)
                for item in sync_result.get("member_emails", [])
                if self._normalize_member_email(item)
            }
            if normalized_email in member_emails:
                observed_provider_seat_type = self._normalize_provider_seat_type(
                    (sync_result.get("member_seat_types") or {}).get(normalized_email)
                )
                if observed_provider_seat_type != provider_seat_type:
                    await self._release_admin_invite_code_claim(
                        claimed_code_id,
                        claim_token,
                        db_session,
                    )
                    return self._admin_error(
                        "existing_member_seat_type_mismatch",
                        (
                            "该邮箱当前是高级席位，不能绑定标准席位兑换码"
                            if observed_provider_seat_type == self.PREMIUM_PROVIDER_SEAT_TYPE
                            else "该邮箱当前不是高级席位，不能绑定高级席位兑换码"
                        ),
                    )
                active_record_count = int((await db_session.execute(
                    select(func.count(RedemptionRecord.id)).where(
                        func.lower(RedemptionRecord.email) == normalized_email,
                        RedemptionRecord.status == "active",
                    )
                )).scalar() or 0)
                if active_record_count:
                    await self._release_admin_invite_code_claim(claimed_code_id, claim_token, db_session)
                    return self._admin_error(
                        "email_already_bound",
                        "该邮箱已有有效兑换记录，未使用新的兑换码",
                    )

                from app.services.multi_account_warranty import external_member_guard, finish_external_binding
                async with external_member_guard(db_session, team.account_id, normalized_email, action="invite") as lease:
                    await self.upsert_team_email_mapping(
                        team_id=team_id,
                        email=normalized_email,
                        status=TEAM_EMAIL_STATUS_JOINED,
                        db_session=db_session,
                        source="admin_bind",
                        is_admin_invited=True,
                        seat_type=provider_seat_type,
                    )
                    from app.services.redemption import redemption_service

                    await redemption_service.bind_admin_invite_code(
                        db_session,
                        code_obj,
                        normalized_email,
                        team,
                        seat_type,
                    )
                    await db_session.commit()
                    await lease.resolve({"success": True})
                await finish_external_binding(db_session, team.account_id, normalized_email)
                claim_token = None
                return {
                    "success": True,
                    "message": f"{normalized_email} 已在该 Team 中，兑换码已补充绑定",
                    "error": None,
                    "status": "bound_existing",
                    "email": normalized_email,
                    "redemption_code": normalized_code,
                    "seat_type": seat_type,
                }

            mapping_result = await db_session.execute(
                select(TeamEmailMapping.status).where(
                    TeamEmailMapping.team_id == team_id,
                    TeamEmailMapping.email == normalized_email,
                )
            )
            existing_mapping_status = mapping_result.scalar_one_or_none()
            had_active_mapping = existing_mapping_status in ACTIVE_TEAM_EMAIL_STATUSES

            if seat_type == "premium":
                reserve_result = await self.reserve_premium_seat_if_available(
                    team_id,
                    db_session,
                )
                if not reserve_result.get("success"):
                    await self._release_admin_invite_code_claim(claimed_code_id, claim_token, db_session)
                    return self._admin_error(
                        "premium_seat_unavailable",
                        reserve_result.get("error") or "高级席位库存不足",
                    )
                premium_reserved = True
                premium_pool = reserve_result.get("pool")
                if premium_pool is not None:
                    provider_seat_type = premium_pool.provider_seat_type or provider_seat_type
            elif not had_active_mapping:
                reserve_result = await self.reserve_seat_if_available(
                    team_id,
                    db_session,
                    pool_type="normal",
                    warranty_required=bool(code_obj.has_warranty),
                )
                if not reserve_result.get("success"):
                    await self._release_admin_invite_code_claim(
                        claimed_code_id,
                        claim_token,
                        db_session,
                    )
                    return self._admin_error(
                        "team_full",
                        reserve_result.get("error") or "Team 已满,无法添加成员",
                    )
                standard_reserved = True

            # 4. 调用 ChatGPT API 发送邀请。
            invite_result = await self.chatgpt_service.send_invite(
                access_token,
                team.account_id,
                normalized_email,
                db_session,
                identifier=team.email,
                seat_type=provider_seat_type,
            )

            if not invite_result["success"]:
                if premium_reserved:
                    await self.release_premium_reserved_seat(team_id, db_session)
                    premium_reserved = False
                if standard_reserved:
                    await self.release_reserved_seat(team_id, db_session)
                    standard_reserved = False
                await self._release_admin_invite_code_claim(claimed_code_id, claim_token, db_session)
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(invite_result, team, db_session):
                    error_msg = invite_result.get("error", "未知错误")
                    if invite_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif invite_result.get("error_code") == "token_invalidated":
                        error_msg = "Token 已失效 (token_invalidated)"

                    return self._admin_error(
                        invite_result.get("error_code") or "invite_failed",
                        error_msg,
                    )

                return self._admin_error(
                    invite_result.get("error_code") or "invite_failed",
                    f"发送邀请失败: {invite_result['error']}",
                )

            invite_data = invite_result.get("data", {})
            if "account_invites" in invite_data and not invite_data.get("account_invites"):
                if premium_reserved:
                    await self.release_premium_reserved_seat(team_id, db_session)
                    premium_reserved = False
                if standard_reserved:
                    await self.release_reserved_seat(team_id, db_session)
                    standard_reserved = False
                await self._release_admin_invite_code_claim(claimed_code_id, claim_token, db_session)
                # HTTP 200 with an empty invite list means nothing was created, but
                # chatgpt_service.send_invite already resolved its lease to
                # ``invite_confirmed``. Release that one-shot fence here too, or the
                # next invite for this (team, email) is rejected with 409.
                from app.services.multi_account_warranty import release_external_invite_guard
                await release_external_invite_guard(db_session, team.account_id, normalized_email)
                await self._handle_api_error(
                    {"success": False, "error": "官方拦截下发(响应空列表)", "error_code": "ghost_success"},
                    team,
                    db_session
                )
                return self._admin_error(
                    "ghost_success",
                    "Team账号受限: 官方拦截下发(响应空列表)，请检查账单/风控状态",
                )

            # 5. 标记为"后台手工邀请"白名单成员，自动踢人非授权成员时不会被误杀。
            # 状态用 invited 兜底，下一轮 sync 会按真实成员关系更新为 joined。
            await self.upsert_team_email_mapping(
                team_id=team_id,
                email=normalized_email,
                status=TEAM_EMAIL_STATUS_INVITED,
                db_session=db_session,
                source="admin_add",
                is_admin_invited=True,
                seat_type=provider_seat_type,
            )
            from app.services.redemption import redemption_service

            await redemption_service.bind_admin_invite_code(
                db_session,
                code_obj,
                normalized_email,
                team,
                seat_type,
            )
            if seat_type == "premium" and premium_reserved:
                await self.consume_premium_reserved_seat(team_id, db_session)
                premium_reserved = False
            elif standard_reserved:
                standard_reserved = False
            await db_session.commit()
            claim_token = None

            from app.services.multi_account_warranty import finish_external_binding
            await finish_external_binding(db_session, team.account_id, normalized_email)

            logger.info(f"添加成员成功: {normalized_email} -> Team {team_id}")

            # 6. 请求成功，重置错误状态
            await self._reset_error_status(team, db_session)

            # 7. 异步校验"虚假成功"：发邀请的接口偶尔返回 200 但成员列表不立即出现，
            # 之前是同步轮询 3 次 (最长阻塞 15s)，列表延迟时会让管理员看到“邀请发送失败”
            # 并把整个 Team 标记为 error，即便邮件实际已经发到客户邮箱。
            # 这里改成后台校验，与兑换码邀请保持同样行为：HTTP 立即返回，后台 15s 内
            # 仍未见到该邮箱才标记 ghost_success。
            try:
                bg_task = asyncio.create_task(
                    self._background_verify_admin_invite(team_id, normalized_email)
                )
                # 强引用避免 GC 提前回收 Task；任务结束后自动从集合移除。
                self._background_tasks.add(bg_task)
                bg_task.add_done_callback(self._background_tasks.discard)
            except RuntimeError:
                logger.warning(
                    f"无法调度后台校验任务 (team={team_id}, email={normalized_email})"
                )

            return {
                "success": True,
                "message": f"邀请已发送到 {normalized_email}",
                "error": None,
                "status": "invited",
                "email": normalized_email,
                "seat_type": seat_type,
                "redemption_code": normalized_code,
            }

        except Exception:
            await db_session.rollback()
            try:
                await self._release_admin_invite_code_claim(claimed_code_id, claim_token, db_session)
            except Exception:
                logger.exception("释放后台邀请兑换码锁失败")
            logger.exception("添加成员失败")
            return self._admin_error(
                "invite_failed",
                "添加成员失败，请稍后重试",
            )

    async def update_team_member_seat_type(
        self,
        team_id: int,
        user_id: str,
        seat_type: str,
        db_session: AsyncSession,
        email: Optional[str] = None,
    ) -> Dict[str, Any]:
        from app.services.redeem_flow import _team_lock_manager
        async with _team_lock_manager.acquire(team_id):
            return await self._update_team_member_seat_type_locked(
                team_id, user_id, seat_type, db_session, email=email,
            )

    async def _update_team_member_seat_type_locked(
        self,
        team_id: int,
        user_id: str,
        seat_type: str,
        db_session: AsyncSession,
        email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Switch an existing member between official default/prolite seats."""
        target_type = self._normalize_seat_type(seat_type)
        target_provider_type = (
            self.PREMIUM_PROVIDER_SEAT_TYPE if target_type == "premium" else "default"
        )
        normalized_email = self._normalize_member_email(email)
        if not str(user_id or "").strip():
            return self._admin_error("invalid_member", "成员 ID 不能为空")

        provisional_type: Optional[str] = None
        try:
            team = await db_session.get(Team, team_id)
            if team is None or team.pool_type != "normal" or team.status == "deleted":
                return self._admin_error("team_not_found", "Team 不存在或已退役")
            if team.status == "deactivated":
                return self._admin_error("team_deactivated", "工作区已停用，不能切换席位")
            if team.status == "delinquent":
                return self._admin_error("team_delinquent", "该 Team 订阅欠费，不能切换席位")
            if team.expires_at and team.expires_at < get_now():
                return self._admin_error("team_expired", "Team 已过期，不能切换席位")

            members_result = await self.get_team_members(team_id, db_session)
            if not members_result.get("success"):
                return self._admin_error(
                    "team_sync_failed",
                    members_result.get("error") or "读取官方成员失败",
                )
            target_member = next(
                (
                    item for item in members_result.get("members", [])
                    if item.get("status") == "joined"
                    and (
                        str(item.get("user_id") or "") == str(user_id)
                        or (
                            normalized_email
                            and self._normalize_member_email(item.get("email")) == normalized_email
                        )
                    )
                ),
                None,
            )
            if target_member is None:
                return self._admin_error("member_not_found", "官方成员列表中未找到该成员")

            normalized_email = self._normalize_member_email(target_member.get("email")) or normalized_email
            current_provider_type = self._normalize_provider_seat_type(
                target_member.get("provider_seat_type") or target_member.get("seat_type")
            )
            current_type = (
                "premium"
                if current_provider_type == self.PREMIUM_PROVIDER_SEAT_TYPE
                else "standard"
            )
            if current_type == target_type:
                return {
                    "success": True,
                    "message": "该成员已经是目标席位类型",
                    "seat_type": target_type,
                    "provider_seat_type": target_provider_type,
                    "idempotent": True,
                    "error": None,
                }

            team = await db_session.get(Team, team_id)
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return self._admin_error("token_refresh_failed", "Team 登录凭证不可用")

            if target_type == "premium":
                reserve_result = await self.reserve_premium_seat_if_available(
                    team_id,
                    db_session,
                )
                if not reserve_result.get("success"):
                    return self._admin_error(
                        "premium_seat_unavailable",
                        reserve_result.get("error") or "高级席位库存不足",
                    )
                provisional_type = "premium"
                pool = reserve_result.get("pool")
                if pool is not None:
                    target_provider_type = pool.provider_seat_type or target_provider_type
            else:
                reserve_result = await self.reserve_seat_if_available(
                    team_id,
                    db_session,
                    pool_type="normal",
                )
                if not reserve_result.get("success"):
                    return self._admin_error(
                        "standard_seat_unavailable",
                        reserve_result.get("error") or "标准席位库存不足",
                    )
                provisional_type = "standard"

            update_result = await self.chatgpt_service.update_member_seat_type(
                access_token,
                team.account_id,
                str(user_id),
                target_provider_type,
                db_session,
                identifier=team.email,
            )
            if not update_result.get("success"):
                if provisional_type == "premium":
                    await self.release_premium_reserved_seat(team_id, db_session)
                elif provisional_type == "standard":
                    await self.release_reserved_seat(team_id, db_session, pool_type="normal")
                provisional_type = None
                await db_session.commit()
                await self._handle_api_error(update_result, team, db_session)
                return self._admin_error(
                    update_result.get("error_code") or "seat_type_update_failed",
                    update_result.get("error") or "官方席位切换失败",
                )

            if target_type == "premium":
                await self.consume_premium_reserved_seat(team_id, db_session)
                if team.current_members > 0:
                    team.current_members -= 1
            else:
                premium_pool = await self._get_premium_pool(db_session, team_id)
                if premium_pool is not None and premium_pool.remote_member_count > 0:
                    premium_pool.remote_member_count -= 1
            provisional_type = None

            if normalized_email:
                await self.upsert_team_email_mapping(
                    team_id=team_id,
                    email=normalized_email,
                    status=TEAM_EMAIL_STATUS_JOINED,
                    db_session=db_session,
                    source="admin_seat_switch",
                    seat_type=target_provider_type,
                )
                await db_session.execute(
                    update(RedemptionRecord)
                    .where(
                        RedemptionRecord.team_id == team_id,
                        func.lower(RedemptionRecord.email) == normalized_email,
                        RedemptionRecord.status == "active",
                    )
                    .values(seat_type=target_type)
                )

            if team.expires_at and team.expires_at < get_now():
                team.status = "expired"
            elif int(team.current_members or 0) + int(team.reserved_members or 0) >= int(team.max_members or 0):
                team.status = "full"
            else:
                team.status = "active"
            await db_session.commit()

            sync_result = await self.sync_team_info(team_id, db_session)
            return {
                "success": True,
                "message": f"已切换为{'高级席位' if target_type == 'premium' else '标准席位'}",
                "seat_type": target_type,
                "provider_seat_type": target_provider_type,
                "official_synced": bool(sync_result.get("success")),
                "idempotent": False,
                "error": None,
            }
        except Exception:
            await db_session.rollback()
            logger.exception("切换成员席位类型失败")
            return self._admin_error(
                "seat_type_update_failed",
                "切换成员席位失败，请稍后重试",
            )

    # 后台邀请校验：每隔 5s 轮询一次成员列表，最多 12 次（共 60s 窗口）。
    # OpenAI 邀请列表 API 在新邀请下发后存在不可控延迟（实测可达 30s+），
    # 旧实现 15s 窗口太短导致 ghost_success 误报。
    _ADMIN_INVITE_VERIFY_ATTEMPTS = 12
    _ADMIN_INVITE_VERIFY_INTERVAL_SECONDS = 5

    async def _background_verify_admin_invite(self, team_id: int, email: str) -> None:
        """后台异步校验后台手工邀请是否真正下发。

        策略：邀请请求返回成功后，每 5s 轮询一次 Team 成员列表，最多 60s。
        - 见到该邮箱即结束
        - 60s 内未见到只 logger.error 留痕，**不再把 Team 标记为 error**：
          OpenAI 实际丢邀请的 ghost_success 是极少数情况，而列表延迟更常见。
          本地 team_email_mapping 已经记录 is_admin_invited=True 兜底，下次扫描
          仍会保护该成员；真要是邀请被丢，missing_sync_count 机制只会在多轮
          完整扫描后移除失效映射，成员稍后出现时仍会自动恢复。
        """
        # 延迟 import 防止循环引用
        from app.database import AsyncSessionLocal

        normalized_email = (email or "").lower()
        attempts = self._ADMIN_INVITE_VERIFY_ATTEMPTS
        interval = self._ADMIN_INVITE_VERIFY_INTERVAL_SECONDS
        async with AsyncSessionLocal() as db_session:
            try:
                team = await db_session.get(Team, team_id)
                if not team or team.pool_type != "normal":
                    logger.info("跳过非普通 Team %s 的后台邀请校验", team_id)
                    return

                is_verified = False
                for i in range(attempts):
                    await asyncio.sleep(interval)
                    sync_res = await self.sync_team_info(team_id, db_session)
                    member_emails = [m.lower() for m in sync_res.get("member_emails", [])]
                    if normalized_email in member_emails:
                        is_verified = True
                        logger.info(
                            f"Team {team_id} [admin_invite_bg] 同步确认成功 "
                            f"(尝试第 {i+1}/{attempts} 次, 用时 ~{(i+1)*interval}s)"
                        )
                        break
                    if i < attempts - 1:
                        logger.info(
                            f"Team {team_id} [admin_invite_bg] 尚未见到成员 {normalized_email}，"
                            f"准备第 {i+2}/{attempts} 次重试..."
                        )

                if not is_verified:
                    # 仅记录日志，不翻 Team 状态。
                    # 之前的 _handle_api_error(ghost_success) 会把 Team 标为 error，
                    # 但实际上列表延迟比真正 ghost_success 常见得多，会造成大量误报。
                    logger.error(
                        f"Team {team_id} [admin_invite_bg] {attempts*interval}s 内仍未在成员列表中"
                        f"看到 {normalized_email}。本地 mapping 已记录 admin_invited，"
                        f"等待后续同步或人工核查（不自动翻 Team 状态）"
                    )
            except Exception as exc:
                logger.error(f"后台邀请校验发生异常 (team={team_id}, email={normalized_email}): {exc}")

    async def add_team_members(
        self,
        team_id: int,
        emails: List[str],
        db_session: AsyncSession,
        redemption_codes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Batch admin invites with one independent code per email."""
        submitted = list(emails or [])
        submitted_codes = list(redemption_codes or [])
        results: List[Dict[str, Any]] = []
        summary = {
            "submitted": len(submitted),
            "unique": 0,
            "invited": 0,
            "bound": 0,
            "invalid": 0,
            "duplicate": 0,
            "already_exists": 0,
            "no_seat": 0,
            "failed": 0,
            "not_processed": 0,
        }

        if len(submitted_codes) != len(submitted):
            return self._admin_error(
                "code_count_mismatch",
                "每个邮箱都必须对应一个兑换码",
                processed=False,
                partial_success=False,
                summary=summary,
                results=results,
            )

        normalized_candidates: List[tuple[str, str]] = []
        seen_emails = set()
        seen_codes = set()
        for raw_email, raw_code in zip(submitted, submitted_codes):
            normalized_email = self._normalize_member_email(raw_email)
            normalized_code = self._normalize_redemption_code(raw_code)
            display_email = str(raw_email or "").strip()
            if not normalized_email or not self.token_parser.validate_email_format(normalized_email):
                summary["invalid"] += 1
                results.append({
                    "email": display_email or normalized_email or "",
                    "success": False,
                    "status": "invalid_email",
                    "message": None,
                    "error": "邮箱格式不正确",
                })
                continue
            if not normalized_code:
                summary["invalid"] += 1
                results.append({
                    "email": normalized_email,
                    "success": False,
                    "status": "code_required",
                    "message": None,
                    "error": "后台邀请必须绑定兑换码",
                })
                continue
            if normalized_email in seen_emails:
                summary["duplicate"] += 1
                results.append({
                    "email": normalized_email,
                    "success": False,
                    "status": "duplicate",
                    "message": None,
                    "error": "重复邮箱，已跳过",
                })
                continue
            if normalized_code in seen_codes:
                summary["duplicate"] += 1
                results.append({
                    "email": normalized_email,
                    "success": False,
                    "status": "duplicate_code",
                    "message": None,
                    "error": "重复兑换码，已跳过",
                })
                continue
            seen_emails.add(normalized_email)
            seen_codes.add(normalized_code)
            normalized_candidates.append((normalized_email, normalized_code))

        summary["unique"] = len(normalized_candidates)
        team = await db_session.get(Team, team_id)
        if team and team.pool_type != "normal":
            return self._admin_error(
                "retired_team_pool",
                "福利 Team 已退役，仅保留历史数据只读访问",
                processed=False,
                partial_success=False,
                summary=summary,
                results=results,
            )
        if not normalized_candidates:
            message = "未发现可处理的有效邮箱"
            return {
                "success": False,
                "processed": True,
                "partial_success": False,
                "message": message,
                "summary": summary,
                "results": results,
                "error": None,
            }

        stop_processing = False
        fatal_error_codes = {
            "team_not_found",
            "team_sync_failed",
            "token_refresh_failed",
            "team_banned",
            "account_deactivated",
            "token_invalidated",
            "team_deactivated",
        }

        for normalized_email, normalized_code in normalized_candidates:
            if stop_processing:
                summary["not_processed"] += 1
                results.append({
                    "email": normalized_email,
                    "success": False,
                    "status": "not_processed",
                    "message": None,
                    "error": "处理过程中 Team 状态异常，后续邮箱未继续执行",
                })
                continue

            item_result = await self.add_team_member(
                team_id,
                normalized_email,
                db_session,
                redemption_code=normalized_code,
            )
            item_status = item_result.get("status") or ("invited" if item_result.get("success") else "failed")
            item_message = item_result.get("message")
            item_error = item_result.get("error")
            item_email = item_result.get("email") or normalized_email

            if item_status == "already_exists":
                summary["already_exists"] += 1
            elif item_result.get("success") and item_status == "bound_existing":
                summary["bound"] += 1
            elif item_result.get("success") and item_status == "invited":
                summary["invited"] += 1
            elif item_result.get("error_code") in {"team_full", "premium_seat_unavailable"}:
                summary["no_seat"] += 1
                item_status = "no_seat"
                item_error = item_error or "Team 剩余席位不足"
            else:
                summary["failed"] += 1

            results.append({
                "email": item_email,
                "success": bool(item_result.get("success")),
                "status": item_status,
                "message": item_message,
                "error": item_error,
                "error_code": item_result.get("error_code"),
                "redemption_code": normalized_code,
            })

            if item_result.get("error_code") in fatal_error_codes:
                stop_processing = True

        invited_count = summary["invited"]
        success_count = invited_count + summary["bound"]
        failed_count = summary["invalid"] + summary["duplicate"] + summary["already_exists"] + summary["no_seat"] + summary["failed"] + summary["not_processed"]
        partial_success = success_count > 0 and failed_count > 0

        if success_count > 0 and failed_count > 0:
            message = f"共处理 {summary['submitted']} 个邮箱：成功 {success_count} 个，失败 {failed_count} 个"
        elif success_count > 0:
            message = f"成功处理 {success_count} 个邀请和兑换码绑定"
        elif failed_count > 0:
            message = f"共处理 {summary['submitted']} 个邮箱，均未发送成功"
        else:
            message = "没有需要处理的邮箱"

        return {
            "success": success_count > 0,
            "processed": True,
            "partial_success": partial_success,
            "message": message,
            "summary": summary,
            "results": results,
            "error": None,
        }

    async def delete_team_member(
        self,
        team_id: int,
        user_id: str,
        db_session: AsyncSession,
        email: Optional[str] = None,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """Serialize member deletion with every other Team mutation."""
        from app.services.redeem_flow import _team_lock_manager
        async with _team_lock_manager.acquire(team_id):
            return await self._delete_team_member_locked(
                team_id,
                user_id,
                db_session,
                email=email,
                sync_redemption_records=sync_redemption_records,
            )

    async def _delete_team_member_locked(
        self,
        team_id: int,
        user_id: str,
        db_session: AsyncSession,
        email: Optional[str] = None,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """
        删除 Team 成员

        Args:
            team_id: Team ID
            user_id: 用户 ID (格式: user-xxx)
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return self._admin_error(
                    "team_not_found",
                    f"未找到 ID 为 {team_id} 的 Team",
                )
            if team.status == "deleted":
                return self._admin_error(
                    "team_deleted",
                    "该 Team 已退役，仅保留历史记录",
                )
            if team.pool_type != "normal":
                return self._admin_error(
                    "retired_team_pool",
                    "福利 Team 已退役，仅保留历史数据只读访问",
                )

            # 2. 确保 AT Token 有效
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return self._admin_error(
                    "token_refresh_failed",
                    "该 Team 的登录凭证已过期，且自动刷新失败，请重新登录或重新导入",
                )

            # 3. 调用 ChatGPT API 删除成员
            if not email:
                observed = await self.get_team_members(team_id, db_session)
                if not observed.get("success"):
                    return observed
                match = next((member for member in observed.get("members", [])
                              if member.get("user_id") == user_id), None)
                if not match:
                    return self._admin_error("member_not_found", "官方成员列表中未找到该成员")
                # 供应商可能隐藏邮箱；官方 user_id 仍是不可变主键，
                # 允许受控清退流程仅凭该 ID 删除匿名成员。
                email = match.get("email") or None
            delete_result = await self.chatgpt_service.delete_member(
                access_token,
                team.account_id,
                user_id,
                db_session,
                identifier=team.email,
                email=email,
            )

            if not delete_result["success"]:
                # 检查是否封号或 Token 失效
                if await self._handle_api_error(delete_result, team, db_session):
                    error_msg = delete_result.get("error", "未知错误")
                    if delete_result.get("error_code") == "account_deactivated":
                        error_msg = "工作区已停用 (account_deactivated)"
                    elif delete_result.get("error_code") == "token_invalidated":
                        error_msg = "Token 已失效 (token_invalidated)"
                        
                    return {
                        "success": False,
                        "message": None,
                        "error": error_msg
                    }

                return {
                    "success": False,
                    "message": None,
                    "error": f"删除成员失败: {delete_result['error']}"
                }

            if email:
                await self.mark_team_email_mapping_removed(team_id, email, db_session, source="api")
                if sync_redemption_records:
                    from app.services.redemption import redemption_service

                    redemption_update = await redemption_service.destroy_team_email_codes(
                        db_session,
                        team_id,
                        email,
                        reason="admin_member_removed",
                    )
                else:
                    redemption_update = {
                        "revoked_records": 0,
                        "restored_codes": 0,
                        "codes": [],
                    }
            else:
                redemption_update = {"revoked_records": 0, "restored_codes": 0, "codes": []}

            if not redemption_update.get("success", True):
                return {
                    "success": False,
                    "message": None,
                    "remote_removed": True,
                    "redemption_update": redemption_update,
                    "error": redemption_update.get("error") or "成员已踢出，但绑定卡密销毁失败，请重试",
                }

            # The official deletion already succeeded. Persist the local lifecycle
            # update before the best-effort member-count refresh.
            await db_session.commit()

            # 4. 更新成员数 (不再手动 -1，同步最新数据)
            try:
                await self.sync_team_info(team_id, db_session)
                await self._reset_error_status(team, db_session)
            except Exception:
                await db_session.rollback()
                logger.warning("成员已移除，席位或错误计数刷新暂未完成: team=%s", team_id, exc_info=True)

            logger.info(f"删除成员成功: {user_id} from Team {team_id}")

            # Only claim a card was destroyed when one actually was. The
            # auto-kick and multi-account flows call this with
            # sync_redemption_records=False and destroy nothing, so a blanket
            # "绑定卡密已销毁" would mislead operators. Mirrors revoke_team_invite.
            destroyed_count = redemption_update.get("success_count")
            destruction_recorded = type(destroyed_count) is int and destroyed_count >= 0
            if destruction_recorded and destroyed_count > 0:
                message = f"成员已删除，已同步销毁 {destroyed_count} 张绑定卡密"
            elif destruction_recorded:
                message = "成员已删除；没有需要销毁的活动绑定卡密"
            else:
                message = "成员已删除"
            return {
                "success": True,
                "message": message,
                "destroyed_count": destroyed_count if destruction_recorded else None,
                "redemption_update": redemption_update,
                "error": None
            }

        except HTTPException as exc:
            await db_session.rollback()
            if exc.status_code == 409:
                logger.info("成员删除被操作保护阻止: team=%s", team_id)
                return self._admin_error(
                    "member_operation_conflict", str(exc.detail), status_code=409,
                )
            logger.exception("删除成员失败")
            return self._admin_error(
                "member_operation_rejected", "删除成员失败，请稍后重试",
                status_code=exc.status_code,
            )
        except Exception:
            await db_session.rollback()
            logger.exception("删除成员失败")
            return {
                "success": False,
                "message": None,
                "error": "删除成员失败，请稍后重试"
            }

    async def enable_device_code_auth(
        self,
        team_id: int,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        开启 Team 的设备代码身份验证
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return {"success": False, "error": f"Team ID {team_id} 不存在"}
            if team.pool_type != "normal":
                return {"success": False, "error": "福利 Team 已退役，仅保留历史数据只读访问"}

            # 2. 确保 AT Token 有效
            access_token = await self.ensure_access_token(team, db_session)
            if not access_token:
                return {"success": False, "error": "Token 已过期且无法刷新"}

            # 3. 调用 ChatGPT API 开启功能
            result = await self.chatgpt_service.toggle_beta_feature(
                access_token,
                team.account_id,
                "codex_device_code_auth",
                True,
                db_session,
                identifier=team.email
            )

            if not result["success"]:
                return {"success": False, "error": f"开启设备身份验证失败: {result.get('error', '未知错误')}"}

            # 更新数据库状态
            team.device_code_auth_enabled = True
            await db_session.commit()

            logger.info(f"Team {team_id} ({team.email}) 开启设备身份验证成功")
            return {"success": True, "message": "设备代码身份验证开启成功"}

        except Exception:
            logger.exception("开启设备身份验证失败")
            return {"success": False, "error": "开启设备身份验证失败，请稍后重试"}

    async def set_warranty_seat_enabled(
        self,
        team_id: int,
        enabled: bool,
        db_session: AsyncSession,
        seat_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            team = await db_session.get(Team, team_id)
            if not team:
                return {"success": False, "error": f"Team ID {team_id} 不存在"}
            if team.pool_type != "normal":
                return {"success": False, "error": "福利 Team 已退役，仅保留历史数据只读访问"}

            if seat_type not in (None, "standard", "premium"):
                return {"success": False, "error": "质保席位类型无效"}
            set_team_warranty_fields(team,
                standard=enabled if seat_type in (None, "standard") else None,
                premium=enabled if seat_type in (None, "premium") else None)
            await db_session.commit()
            return {
                "success": True,
                **team_warranty_fields(team),
                "enabled": bool(enabled),
                "seat_type": seat_type,
                "message": ("全部" if seat_type is None else "高级" if seat_type == "premium" else "标准") + "席位质保已" + ("开启" if enabled else "关闭"),
                "error": None,
            }
        except Exception:
            await db_session.rollback()
            logger.exception("更新 Team 质保车位开关失败")
            return {"success": False, "error": "更新质保车位失败，请稍后重试"}

    async def get_available_teams(
        self,
        db_session: AsyncSession,
        pool_type: str = "normal",
        warranty_required: Optional[bool] = None,
        seat_type: str = "standard",
    ) -> Dict[str, Any]:
        """
        获取可用的 Team 列表 (用于用户兑换页面)

        Args:
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, teams, error
        """
        try:
            seat_type = self._normalize_seat_type(seat_type)
            conditions = [
                Team.status.in_(("active", "full")),
                Team.identity_status != "invalid",
                Team.redemption_enabled.is_(True),
                Team.pool_type == pool_type,
                or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
            ]
            self._append_warranty_seat_condition(conditions, warranty_required, seat_type)
            if seat_type == "premium":
                stmt = (
                    select(Team)
                    .join(TeamSeatPool, TeamSeatPool.team_id == Team.id)
                    .where(
                        *conditions,
                        TeamSeatPool.seat_type == "premium",
                        TeamSeatPool.enabled.is_(True),
                    )
                )
            else:
                stmt = select(Team).where(*conditions)
            result = await db_session.execute(stmt)
            teams = result.scalars().all()
            if seat_type != "premium":
                teams = [
                    team for team in teams
                    if self._standard_seat_availability(team)["available"]
                ]
            if seat_type == "premium":
                pools = (await db_session.execute(
                    select(TeamSeatPool).where(TeamSeatPool.team_id.in_([team.id for team in teams]))
                )).scalars().all()
                pool_by_team = {pool.team_id: pool for pool in pools}
                teams = [
                    team for team in teams
                    if self._premium_seat_availability(
                        team, pool_by_team.get(team.id)
                    ).get("available")
                ]

            # 构建返回数据 (不包含敏感信息)
            team_list = []
            for team in teams:
                team_list.append({
                    "id": team.id,
                    "team_name": team.team_name,
                    "current_members": team.current_members,
                    "max_members": team.max_members,
                    "seat_type": seat_type,
                    "seat_type_label": "高级席位" if seat_type == "premium" else "标准席位",
                    "expires_at": team.expires_at.isoformat() if team.expires_at else None,
                    "subscription_plan": team.subscription_plan
                })

            logger.info(f"获取可用 Team 列表成功: 共 {len(team_list)} 个")

            return {
                "success": True,
                "teams": team_list,
                "error": None
            }

        except Exception:
            logger.exception("获取可用 Team 列表失败")
            return {
                "success": False,
                "teams": [],
                "error": "获取列表失败，请稍后重试"
            }




    async def get_team_by_id(
        self,
        team_id: int,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        根据 ID 获取 Team 详情

        Args:
            team_id: Team ID
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, team, team_accounts, error
        """
        try:
            # 查询 Team (包含关联的 team_accounts)
            stmt = select(Team).where(Team.id == team_id).options(
                selectinload(Team.team_accounts),
                selectinload(Team.seat_pools),
            )
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return {
                    "success": False,
                    "team": None,
                    "team_accounts": [],
                    "error": f"Team ID {team_id} 不存在"
                }
            if team.pool_type != "normal":
                # This response contains decrypted credentials. Retired welfare
                # Teams are historical-only and must never reach decryption.
                return {
                    "success": False,
                    "team": None,
                    "team_accounts": [],
                    "error": "福利 Team 已退役，仅保留历史数据只读访问"
                }

            # 解密 Token
            access_token = ""
            id_token = ""
            refresh_token = ""
            session_token = ""
            try:
                if team.access_token_encrypted:
                    access_token = encryption_service.decrypt_token(team.access_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} access_token 失败: {e}")
            try:
                if team.id_token_encrypted:
                    id_token = encryption_service.decrypt_token(team.id_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} id_token 失败: {e}")
            try:
                if team.refresh_token_encrypted:
                    refresh_token = encryption_service.decrypt_token(team.refresh_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} refresh_token 失败: {e}")
            try:
                if team.session_token_encrypted:
                    session_token = encryption_service.decrypt_token(team.session_token_encrypted)
            except Exception as e:
                logger.error(f"解密 Team {team_id} session_token 失败: {e}")

            # 构建返回数据
            official_standard = self._official_seat_pair(team, "default")
            official_premium = self._official_seat_pair(team, self.PREMIUM_PROVIDER_SEAT_TYPE)
            team_data = {
                "id": team.id,
                "email": team.email,
                "account_id": team.account_id,
                "access_token": access_token,
                "id_token": id_token,
                "refresh_token": refresh_token,
                "session_token": session_token,
                "client_id": team.client_id or "",
                "team_name": team.team_name,
                "plan_type": team.plan_type,
                "subscription_plan": team.subscription_plan,
                "expires_at": team.expires_at.isoformat() if team.expires_at else None,
                "current_members": team.current_members,
                "max_members": team.max_members,
                "official_maximum_seats": getattr(team, "remote_maximum_seats", None),
                "official_seats_entitled": getattr(team, "remote_seats_entitled", None),
                "official_standard_seats": official_standard,
                "official_premium_seats": official_premium,
                "standard_seat_limit": getattr(team, "standard_seat_limit", None),
                "standard_seat_limit_source": getattr(team, "standard_seat_limit_source", "official") or "official",
                "redemption_enabled": bool(getattr(team, "redemption_enabled", True)),
                "redemption_disabled_reason": getattr(team, "redemption_disabled_reason", None),
                "redemption_retry_at": team.redemption_retry_at.isoformat() if team.redemption_retry_at else None,
                "official_seat_capacity": self._decode_seat_capacity(getattr(team, "remote_seat_capacity", None)),
                "official_usage_limits": self._decode_usage_limits(getattr(team, "remote_usage_limits", None)),
                "official_usage_limit_summary": self._usage_limit_summary(getattr(team, "remote_usage_limits", None)),
                "official_seat_type_counts": self._decode_seat_type_counts(
                    getattr(team, "remote_seat_type_counts", None)
                ),
                "official_seat_synced_at": (
                    team.remote_seat_synced_at.isoformat()
                    if getattr(team, "remote_seat_synced_at", None) else None
                ),
                "seat_type_summary": self._seat_type_summary(
                    getattr(team, "remote_seat_type_counts", None)
                ),
                "status": team.status,
                "account_role": team.account_role,
                "device_code_auth_enabled": team.device_code_auth_enabled,
                **team_warranty_fields(team),
                "last_sync": team.last_sync.isoformat() if team.last_sync else None,
                "created_at": team.created_at.isoformat() if team.created_at else None
            }
            premium_pool = next(
                (pool for pool in getattr(team, "seat_pools", []) if pool.seat_type == "premium"),
                None,
            )
            team_data["premium_seat_pool"] = {
                "enabled": bool(premium_pool.enabled),
                "manual_limit": int(premium_pool.manual_limit or 0),
                "official_limit": self._official_premium_limit(team, premium_pool.provider_seat_type),
                "limit_source": premium_pool.limit_source or "official",
                "remote_member_count": int(premium_pool.remote_member_count or 0),
                "reserved_count": int(premium_pool.reserved_count or 0),
                "provider_seat_type": premium_pool.provider_seat_type,
            } if premium_pool is not None else {
                "enabled": True,
                "manual_limit": 0,
                "official_limit": self._official_premium_limit(team),
                "limit_source": "official",
                "remote_member_count": 0,
                "reserved_count": 0,
                "provider_seat_type": self.PREMIUM_PROVIDER_SEAT_TYPE,
            }

            team_accounts_data = []
            for acc in team.team_accounts:
                team_accounts_data.append({
                    "id": acc.id,
                    "account_id": acc.account_id,
                    "account_name": acc.account_name,
                    "is_primary": acc.is_primary
                })

            logger.info(f"获取 Team {team_id} 详情成功")

            return {
                "success": True,
                "team": team_data,
                "team_accounts": team_accounts_data,
                "error": None
            }

        except Exception:
            logger.exception("获取 Team 详情失败")
            return {
                "success": False,
                "team": None,
                "team_accounts": [],
                "error": "获取 Team 详情失败，请稍后重试"
            }

    async def available_team_ids(self, db_session, *, pool_type=None, seat_type="any"):
        """Use the same per-seat policy before pagination and for the counter."""
        stmt = select(Team).options(selectinload(Team.seat_pools)).where(
            Team.status.in_(("active", "full")),
            or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
        )
        if pool_type:
            stmt = stmt.where(Team.pool_type == pool_type)
        candidates = (await db_session.scalars(stmt)).all()
        result = []
        for team in candidates:
            standard = seat_type != "premium" and self._standard_seat_availability(team)["available"]
            premium = seat_type != "standard" and self._premium_seat_availability(
                team, next((pool for pool in team.seat_pools if pool.seat_type == "premium"), None)
            )["available"]
            if standard or premium:
                result.append(team.id)
        return result

    async def get_all_teams(
        self,
        db_session: AsyncSession,
        page: int = 1,
        per_page: int = 20,
        search: Optional[str] = None,
        status: Optional[str] = None,
        pool_type: Optional[str] = None,
        availability: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        获取所有 Team 列表 (用于管理员页面)

        Args:
            db_session: 数据库会话
            page: 页码
            per_page: 每页数量
            search: 搜索关键词
            status: 状态过滤 (可选)

        Returns:
            结果字典,包含 success, teams, total, total_pages, current_page, error
        """
        try:
            # Historical rows remain for order references, never as live inventory.
            stmt = select(Team).where(Team.status != "deleted")
            
            # 2. 如果有搜索词,添加过滤条件
            if search:
                from sqlalchemy import or_, cast, String
                search_filter = f"%{search}%"
                stmt = stmt.where(
                    or_(
                        Team.email.ilike(search_filter),
                        Team.account_id.ilike(search_filter),
                        Team.team_name.ilike(search_filter),
                        cast(Team.id, String).ilike(search_filter)
                    )
                )

            # 3. 如果有状态过滤,添加过滤条件
            if status:
                stmt = stmt.where(Team.status == status)

            if pool_type:
                stmt = stmt.where(Team.pool_type == pool_type)

            if availability:
                if availability not in {"any", "standard", "premium"}:
                    raise ValueError("未知的可兑换席位筛选")
                eligible = await self.available_team_ids(db_session, pool_type=pool_type, seat_type=availability)
                stmt = stmt.where(Team.id.in_(eligible))

            # 4. 获取总数
            count_stmt = select(func.count()).select_from(stmt.subquery())
            count_result = await db_session.execute(count_stmt)
            total = count_result.scalar() or 0

            # 4. 计算分页
            import math
            total_pages = math.ceil(total / per_page) if total > 0 else 1
            if page < 1:
                page = 1
            if total_pages > 0 and page > total_pages:
                page = total_pages
            
            offset = (page - 1) * per_page

            # 5. 查询分页数据
            final_stmt = stmt.options(selectinload(Team.seat_pools)).order_by(Team.created_at.desc(), Team.id.desc()).limit(per_page).offset(offset)
            result = await db_session.execute(final_stmt)
            teams = result.scalars().all()

            # 构建返回数据
            from app.services.team_seat_price import public_billing_period, public_seat_quote
            team_list = []
            for team in teams:
                official_standard = self._official_seat_pair(team, "default")
                official_premium = self._official_seat_pair(team, self.PREMIUM_PROVIDER_SEAT_TYPE)
                premium_pool = next(
                    (pool for pool in getattr(team, "seat_pools", []) if pool.seat_type == "premium"),
                    None,
                )
                standard_availability = self._standard_seat_availability(team)
                premium_availability = self._premium_seat_availability(team, premium_pool)
                team_list.append({
                    "id": team.id,
                    "email": team.email,
                    "account_id": team.account_id,
                    "team_name": team.team_name,
                    "plan_type": team.plan_type,
                    "subscription_plan": team.subscription_plan,
                    "expires_at": team.expires_at.isoformat() if team.expires_at else None,
                    "expiry_checked_at": (
                        team.remote_seat_synced_at.isoformat()
                        if getattr(team, "remote_seat_synced_at", None) else None
                    ),
                    "seat_price_quote": public_seat_quote(team),
                    **public_billing_period(team),
                    "current_members": team.current_members,
                    "max_members": team.max_members,
                    "official_maximum_seats": getattr(team, "remote_maximum_seats", None),
                    "official_seats_entitled": getattr(team, "remote_seats_entitled", None),
                    "official_standard_seats": official_standard,
                    "official_premium_seats": official_premium,
                    "standard_seat_limit": getattr(team, "standard_seat_limit", None),
                    "standard_seat_limit_source": getattr(team, "standard_seat_limit_source", "official") or "official",
                    "standard_seat_availability": standard_availability,
                    "premium_seat_availability": premium_availability,
                    "official_seat_capacity": self._decode_seat_capacity(getattr(team, "remote_seat_capacity", None)),
                    "official_usage_limits": self._decode_usage_limits(getattr(team, "remote_usage_limits", None)),
                    "official_usage_limit_summary": self._usage_limit_summary(getattr(team, "remote_usage_limits", None)),
                    "official_seat_type_counts": self._decode_seat_type_counts(
                        getattr(team, "remote_seat_type_counts", None)
                    ),
                    "official_seat_type_summary": self._seat_type_summary(
                        getattr(team, "remote_seat_type_counts", None)
                    ),
                    "official_seat_synced_at": (
                        team.remote_seat_synced_at.isoformat()
                        if getattr(team, "remote_seat_synced_at", None) else None
                    ),
                    "premium_seat_pool": {
                        "enabled": bool(premium_pool.enabled),
                        "manual_limit": int(premium_pool.manual_limit or 0),
                        "official_limit": self._official_premium_limit(team, premium_pool.provider_seat_type),
                        "limit_source": premium_pool.limit_source or "official",
                        "remote_member_count": int(premium_pool.remote_member_count or 0),
                        "reserved_count": int(premium_pool.reserved_count or 0),
                        "provider_seat_type": premium_pool.provider_seat_type,
                    } if premium_pool is not None else {
                        "enabled": True,
                        "manual_limit": 0,
                        "official_limit": self._official_premium_limit(team),
                        "limit_source": "official",
                        "remote_member_count": 0,
                        "reserved_count": 0,
                        "provider_seat_type": self.PREMIUM_PROVIDER_SEAT_TYPE,
                    },
                    "status": team.status,
                    "redemption_enabled": bool(getattr(team, "redemption_enabled", True)),
                    "redemption_disabled_reason": getattr(team, "redemption_disabled_reason", None),
                    "redemption_retry_at": team.redemption_retry_at.isoformat() if team.redemption_retry_at else None,
                    "account_role": getattr(team, "account_role", None),
                    "seat_source": getattr(team, "seat_source", None) or "default",
                    "device_code_auth_enabled": getattr(team, 'device_code_auth_enabled', False),
                    **team_warranty_fields(team),
                    "last_sync": team.last_sync.isoformat() if team.last_sync else None,
                    "created_at": team.created_at.isoformat() if team.created_at else None,
                    "pool_type": getattr(team, "pool_type", "normal")
                })

            logger.info(f"获取所有 Team 列表成功: 第 {page} 页, 共 {len(team_list)} 个 / 总数 {total}")

            return {
                "success": True,
                "teams": team_list,
                "total": total,
                "total_pages": total_pages,
                "current_page": page,
                "error": None
            }

        except Exception as e:
            logger.error(f"获取所有 Team 列表失败: {e}")
            return {
                "success": False,
                "teams": [],
                "error": f"获取所有 Team 列表失败: {str(e)}"
            }

    async def remove_invite_or_member(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """Serialize the lookup plus remote mutation as one Team operation."""
        from app.services.redeem_flow import _team_lock_manager
        async with _team_lock_manager.acquire(team_id):
            return await self._remove_invite_or_member_locked(
                team_id,
                email,
                db_session,
                sync_redemption_records=sync_redemption_records,
            )

    async def _remove_invite_or_member_locked(
        self,
        team_id: int,
        email: str,
        db_session: AsyncSession,
        sync_redemption_records: bool = True,
    ) -> Dict[str, Any]:
        """
        撤回邀请或删除成员 (根据邮箱自动判断)

        Args:
            team_id: Team ID
            email: 目标邮箱
            db_session: 数据库会话

        Returns:
            结果字典
        """
        try:
            team = await db_session.get(Team, team_id)
            if team and team.pool_type != "normal":
                return {"success": False, "error": "福利 Team 已退役，仅保留历史数据只读访问"}

            # 1. 获取最新成员和邀请列表
            members_result = await self.get_team_members(team_id, db_session)
            if not members_result["success"]:
                return members_result

            all_members = members_result["members"]
            
            # 2. 查找匹配的记录
            target = next((m for m in all_members if m["email"] == email), None)
            
            if not target:
                logger.warning(f"在 Team {team_id} 中未找到邮箱为 {email} 的成员或邀请")
                # The remote member+invite snapshot is complete, so explicitly
                # close the local mapping before recomputing the count floor.
                # Leaving it active would keep a standard seat occupied forever
                # even though the destructive caller treats this as success.
                await self.mark_team_email_mapping_removed(
                    team_id,
                    email,
                    db_session,
                    source="remote_absent",
                )
                team = await db_session.get(Team, team_id)
                if team is not None:
                    observed_standard_count = sum(
                        1
                        for member in all_members
                        if member.get("seat_type") != "premium"
                    )
                    await self._apply_member_count_floor(
                        team,
                        observed_standard_count,
                        db_session,
                    )
                await db_session.commit()
                # 即使没找到也返回成功，以便上层逻辑继续更新记录
                return {"success": True, "message": "成员已不存在"}

            # 3. 根据状态执行删除
            if target["status"] == "joined":
                # 已加入，调用删除成员
                return await self._delete_team_member_locked(
                    team_id,
                    target["user_id"],
                    db_session,
                    email=email,
                    sync_redemption_records=sync_redemption_records,
                )
            else:
                # 待加入，调用撤回邀请
                return await self._revoke_team_invite_locked(
                    team_id,
                    email,
                    db_session,
                    sync_redemption_records=sync_redemption_records,
                )

        except Exception:
            logger.exception("撤回邀请或删除成员时发生异常")
            return {"success": False, "error": "撤回或删除成员失败，请稍后重试"}

    async def delete_team(
        self,
        team_id: int,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        codes = sorted(set((await db_session.execute(
            select(RedemptionCode.code)
            .join(
                SeatReservation,
                SeatReservation.redemption_code_id == RedemptionCode.id,
            )
            .where(
                SeatReservation.team_id == int(team_id),
                SeatReservation.status == "reserved",
            )
        )).scalars().all()))
        if not (db_session.new or db_session.dirty or db_session.deleted):
            await db_session.rollback()
        async with lock_code_lifecycles(codes):
            if not (db_session.new or db_session.dirty or db_session.deleted):
                await db_session.rollback()
            return await self._delete_team_locked(team_id, db_session)

    async def _delete_team_locked(
        self,
        team_id: int,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        停用 Team 并保留兑换、订单和审计历史。

        Args:
            team_id: Team ID
            db_session: 数据库会话

        Returns:
            结果字典,包含 success, message, error
        """
        try:
            # 1. 查询 Team
            stmt = select(Team).where(Team.id == team_id)
            result = await db_session.execute(stmt)
            team = result.scalar_one_or_none()

            if not team:
                return self._admin_error(
                    "team_not_found",
                    f"未找到 ID 为 {team_id} 的 Team",
                )
            if team.pool_type != "normal":
                return self._admin_error(
                    "retired_team_pool",
                    "福利 Team 已退役，仅保留历史数据只读访问",
                )

            now = get_now()
            from app.services.seat_inventory import seat_inventory_service

            reserved_rows = list((await db_session.execute(
                select(SeatReservation).where(
                    SeatReservation.team_id == int(team_id),
                    SeatReservation.status == "reserved",
                )
            )).scalars().all())
            released_reservations = 0
            for reservation in reserved_rows:
                released = await seat_inventory_service.release_reservation(
                    db_session,
                    reservation,
                    status="voided",
                    reason="team_deleted",
                )
                if released:
                    released_reservations += 1
                    continue

                # A failed release may mean another transaction consumed this
                # reservation. Re-read and use CAS before reconciling only a
                # genuinely broken legacy counter.
                fresh_reservation = (await db_session.execute(
                    select(SeatReservation)
                    .where(SeatReservation.id == reservation.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if fresh_reservation is None or fresh_reservation.status != "reserved":
                    continue
                code = (await db_session.execute(
                    select(RedemptionCode)
                    .where(RedemptionCode.id == fresh_reservation.redemption_code_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if code is not None and redemption_claim_is_active(code):
                    await db_session.rollback()
                    return self._admin_error(
                        "reservation_redeeming",
                        "该 Team 有卡密正在兑换，请稍后重试删除",
                    )
                reservation_result = await db_session.execute(
                    update(SeatReservation)
                    .where(
                        SeatReservation.id == fresh_reservation.id,
                        SeatReservation.status == "reserved",
                    )
                    .values(
                        status="voided",
                        released_at=now,
                        release_reason="team_deleted_counter_reconciled",
                    )
                )
                allocation_result = await db_session.execute(
                    update(AgentCodeAllocation)
                    .where(
                        AgentCodeAllocation.id == fresh_reservation.allocation_id,
                        AgentCodeAllocation.status == "allocated",
                    )
                    .values(status="voided", voided_at=now)
                )
                if (
                    (reservation_result.rowcount or 0) != 1
                    or (allocation_result.rowcount or 0) != 1
                ):
                    await db_session.rollback()
                    return self._admin_error(
                        "reservation_changed",
                        "该 Team 的订单席位状态刚刚发生变化，请重试删除",
                    )
                if code is not None and code.used_at is None:
                    code.status = "destroyed"
                released_reservations += 1

            active_records = list((await db_session.execute(
                select(RedemptionRecord).where(
                    RedemptionRecord.team_id == team_id,
                    RedemptionRecord.status == "active",
                )
            )).scalars().all())
            for record in active_records:
                record.status = "revoked"
                record.revoked_at = now
                record.revoke_reason = "team_deleted"

            mappings = list((await db_session.execute(
                select(TeamEmailMapping).where(TeamEmailMapping.team_id == team_id)
            )).scalars().all())
            for mapping in mappings:
                mapping.status = "removed"
                mapping.source = "team_delete"
                mapping.last_seen_at = now

            # Soft-delete keeps Team ID/account identity stable for historical
            # RedemptionRecord and RedemptionCode references. Credentials are
            # destroyed so a deleted Team cannot be used again accidentally.
            team.status = "deleted"
            team.access_token_encrypted = encryption_service.encrypt_token("")
            team.id_token_encrypted = None
            team.refresh_token_encrypted = None
            team.session_token_encrypted = None
            team.client_id = None
            team.current_members = 0
            team.reserved_members = 0
            team.error_count = 0
            team.last_sync = now
            for pool in (await db_session.execute(
                select(TeamSeatPool).where(TeamSeatPool.team_id == int(team_id))
            )).scalars().all():
                pool.reserved_count = 0
            await db_session.commit()

            logger.info(
                "Team %s 已停用并保留 %s 条兑换历史，终结 %s 个预留",
                team_id,
                len(active_records),
                released_reservations,
            )

            return {
                "success": True,
                "message": f"Team 已删除，{len(active_records)} 条兑换历史已保留",
                "preserved_records": len(active_records),
                "voided_reservations": released_reservations,
                "error": None
            }

        except Exception:
            await db_session.rollback()
            logger.exception("删除 Team 失败")
            return {
                "success": False,
                "message": None,
                "error": "删除 Team 失败，请稍后重试"
            }

    async def get_total_available_seats(
        self,
        db_session: AsyncSession,
        pool_type: str = "normal"
    ) -> int:
        """
        获取所有活跃 Team 的总剩余车位数
        """
        try:
            stmt = select(Team).where(
                Team.status.in_(("active", "full")),
                Team.identity_status != "invalid",
                Team.redemption_enabled.is_(True),
                Team.pool_type == pool_type,
            )
            result = await db_session.execute(stmt)
            teams = result.scalars().all()
            teams = [
                team for team in teams
                if self._standard_seat_availability(team)["available"]
            ]
            return sum(
                max(
                    0,
                    self._seat_inventory_values(team, "default")["available"]
                    - int(team.reserved_members or 0),
                )
                for team in teams
            )
        except Exception as e:
            logger.error(f"获取总可用车位数失败: {e}")
            return 0

    @staticmethod
    def _mask_public_redemption_code(code: Any) -> str:
        """Mask a card code before it reaches an anonymous response."""
        value = str(code or "").strip()
        parts = value.split("-")
        if len(parts) >= 3 and parts[0] and parts[-1]:
            return f"{parts[0]}-****-****-{parts[-1]}"
        if len(value) <= 6:
            return "*" * max(len(value), 4)
        return f"{value[:3]}{'*' * max(len(value) - 6, 4)}{value[-3:]}"

    async def get_public_seat_overview(
        self,
        db_session: AsyncSession,
        pool_type: str = "normal",
        *,
        team_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Return public sellable seats and recent claim activity.

        ``available`` is intentionally limited to seats a new visitor can
        receive immediately. Existing card reservations are reported in
        ``reserved``/``unredeemed`` but never included in that count.
        """
        try:
            from app.services.settings import settings_service
            from app.services.warranty import warranty_service

            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            usage_period_days = await warranty_service._get_auto_kick_usage_period_days(db_session)
            now = get_now()
            team_result = await db_session.execute(
                select(Team)
                .where(
                    *([Team.id.in_(team_ids)] if team_ids is not None else []),
                    Team.pool_type == pool_type,
                    Team.status.in_(("active", "full", "error")),
                )
                .order_by(Team.id.asc())
            )
            teams = list(team_result.scalars().all())
            team_ids = [team.id for team in teams]
            release_by_team: Dict[int, Dict[str, Dict[str, datetime]]] = {
                team_id: {"standard": {}, "premium": {}}
                for team_id in team_ids
            }
            # 以兑换码 ID 合并“已兑换记录”和“订单锁位”两类动态，避免同一张
            # 卡因同时存在 RedemptionRecord/SeatReservation 被重复展示。
            raw_code_activity: Dict[int, Dict[str, Any]] = {}
            active_expiry_by_code_id: Dict[int, List[datetime]] = {}
            redeemed_code_values: set[str] = set()

            if team_ids:
                now = get_now()
                record_result = await db_session.execute(
                    select(RedemptionRecord, RedemptionCode)
                    .join(RedemptionCode, RedemptionRecord.code == RedemptionCode.code)
                    .where(
                        RedemptionRecord.status == "active",
                        RedemptionRecord.team_id.in_(team_ids),
                        RedemptionCode.pool_type == pool_type,
                    )
                )
                for record, redemption_code in record_result.all():
                    redeemed_code_values.add(str(redemption_code.code))
                    seat_type = (
                        "premium"
                        if str(getattr(record, "seat_type", "") or getattr(redemption_code, "seat_type", "")).lower() == "premium"
                        else "standard"
                    )
                    expiry = await warranty_service._resolve_display_expiry_date(
                        db_session,
                        redemption_code,
                        reference_record=record,
                        expiration_mode=expiration_mode,
                        usage_period_days=usage_period_days,
                    )
                    if expiry and expiry > now:
                        release_by_team.setdefault(
                            record.team_id,
                            {"standard": {}, "premium": {}},
                        )[seat_type][
                            f"code:{redemption_code.id}"
                        ] = expiry
                        code_id = int(redemption_code.id)
                        active_expiry_by_code_id.setdefault(code_id, []).append(expiry)
                        raw_code_activity[code_id] = {
                            "masked_code": self._mask_public_redemption_code(redemption_code.code),
                            "status": "redeemed",
                            "status_label": "已兑换",
                            "expires_at": expiry,
                            "reserved_at": record.redeemed_at or redemption_code.used_at or redemption_code.created_at,
                            "seat_type": seat_type,
                        }

                # Order-reserved seats occupy capacity immediately, including
                # during their timer buffer before redemption.  Include every
                # fixed reservation release so the public schedule does not
                # omit seats that have not been redeemed yet.
                reservation_result = await db_session.execute(
                    select(
                        SeatReservation.team_id,
                        SeatReservation.redemption_code_id,
                        SeatReservation.expires_at,
                        SeatReservation.status,
                        SeatReservation.reserved_at,
                        SeatReservation.seat_type,
                        RedemptionCode.code,
                        RedemptionCode.seat_type,
                    )
                    .join(
                        RedemptionCode,
                        RedemptionCode.id == SeatReservation.redemption_code_id,
                    )
                    .where(
                        SeatReservation.team_id.in_(team_ids),
                        SeatReservation.status.in_(("reserved", "redeemed")),
                        SeatReservation.expires_at.is_not(None),
                        SeatReservation.expires_at > now,
                        RedemptionCode.pool_type == pool_type,
                        RedemptionCode.status.not_in(("expired", "destroyed")),
                    )
                )
                for (
                    team_id,
                    redemption_code_id,
                    expiry,
                    reservation_status,
                    reserved_at,
                    reservation_seat_type,
                    code_value,
                    code_seat_type,
                ) in reservation_result.all():
                    seat_type = (
                        "premium"
                        if str(reservation_seat_type or code_seat_type or "").lower() == "premium"
                        else "standard"
                    )
                    release_by_team.setdefault(
                        int(team_id),
                        {"standard": {}, "premium": {}},
                    )[seat_type][
                        f"code:{redemption_code_id}"
                    ] = expiry
                    actual_status = "redeemed" if str(code_value) in redeemed_code_values else "reserved"
                    activity_item = {
                        "masked_code": self._mask_public_redemption_code(code_value),
                        "status": actual_status,
                        "status_label": (
                            "已兑换" if actual_status == "redeemed" else "占用未兑换"
                        ),
                        "expires_at": expiry,
                        "reserved_at": reserved_at,
                        "seat_type": seat_type,
                    }
                    existing_activity = raw_code_activity.get(int(redemption_code_id))
                    if existing_activity is None:
                        raw_code_activity[int(redemption_code_id)] = activity_item
                    else:
                        # 订单锁位是卡密当前席位生命周期的权威到期时间；
                        # 只有确实存在活动兑换记录时才标为已兑换。
                        existing_activity.update({
                            "status": "redeemed" if actual_status == "redeemed" or existing_activity.get("status") == "redeemed" else "reserved",
                            "status_label": "已兑换" if actual_status == "redeemed" or existing_activity.get("status") == "redeemed" else "占用未兑换",
                            "expires_at": expiry,
                            "reserved_at": reserved_at or existing_activity.get("reserved_at"),
                            "seat_type": seat_type,
                        })

                # 动态条只展示真正占用席位的卡：预留但未兑换显示“占用未兑换”，
                # 已兑换显示“已兑换”。尚未占用席位的普通未兑换码不进入公开滚动条。

            timezone = pytz.timezone(settings.timezone)

            def to_iso(value: Optional[datetime]) -> Optional[str]:
                if value is None:
                    return None
                aware_value = (
                    timezone.localize(value)
                    if value.tzinfo is None
                    else value.astimezone(timezone)
                )
                return aware_value.isoformat()

            groups = []
            all_release_times = []
            release_times_by_type = {"standard": [], "premium": []}
            sync_states = []
            for index, team in enumerate(teams, start=1):
                values = self._seat_inventory_values(team, "default")
                current = values["occupied"]
                reserved = max(int(team.reserved_members or 0), 0)
                capacity = values["capacity"]
                team_is_current = team.expires_at is None or team.expires_at >= now
                team_is_eligible = self._team_seat_unavailability(team, now) is None
                sync_state = self._public_seat_sync_state(team, now)
                if team.status == "error":
                    sync_state = {**sync_state, "status": "failed", "verified": False}
                if team_is_current:
                    sync_states.append(sync_state)
                # Public redemption is for a new visitor, so only genuinely
                # sellable seats belong in the headline and group counters.
                # Seats held by an existing card remain visible as metadata,
                # but must never make anonymous stock look available.
                remaining_capacity = (
                    values["available"]
                    if team_is_eligible
                    else 0
                )
                unredeemed = min(reserved, remaining_capacity)
                sellable = max(remaining_capacity - reserved, 0)
                release_candidates = sorted(
                    release_by_team.get(team.id, {}).get("standard", {}).values()
                ) if team_is_eligible else []
                next_release = min(release_candidates) if release_candidates else None
                if next_release:
                    all_release_times.append(next_release)
                    release_times_by_type["standard"].append(next_release)

                groups.append({
                    "label": f"车位组 {index}",
                    "seat_type": "warranty" if team_warranty_enabled(team, "standard") else "normal",
                    "status": (
                        "available" if sellable > 0
                        else "full" if team.status in {"active", "full"} and team_is_current
                        else "unavailable"
                    ),
                    "occupied": min(current, capacity) if capacity else current,
                    "reserved": reserved,
                    "capacity": capacity,
                    "sync_status": sync_state["status"],
                    "verified": sync_state["verified"],
                    # `available` is the public compatibility field and now
                    # means seats available to a new redemption only.
                    "available": sellable,
                    "unredeemed": unredeemed,
                    "sellable": sellable,
                    "next_release_at": to_iso(next_release),
                    "scheduled_releases": len(release_candidates),
                    "release_schedule": [to_iso(value) for value in release_candidates],
                })

            summary = {}
            for seat_type in ("normal", "warranty"):
                matching = [group for group in groups if group["seat_type"] == seat_type]
                summary[seat_type] = {
                    "capacity": sum(group["capacity"] for group in matching),
                    "occupied": sum(group["occupied"] for group in matching),
                    "reserved": sum(group["reserved"] for group in matching),
                    "available": sum(group["available"] for group in matching),
                    "unredeemed": sum(group["unredeemed"] for group in matching),
                    "sellable": sum(group["sellable"] for group in matching),
                    "scheduled_releases": sum(group["scheduled_releases"] for group in matching),
                }

            summary["standard_total"] = {
                key: summary["normal"][key] + summary["warranty"][key]
                for key in summary["normal"]
            }

            # Premium uses the same official snapshot, restricted by the pool
            # policy required by the actual redemption selector.
            premium_summary = {
                "capacity": 0,
                "occupied": 0,
                "reserved": 0,
                "available": 0,
                "unredeemed": 0,
                "sellable": 0,
                "scheduled_releases": 0,
            }
            premium_warranty_summary = dict(premium_summary)
            if team_ids:
                premium_rows = (await db_session.execute(
                    select(TeamSeatPool, Team.id)
                    .join(Team, Team.id == TeamSeatPool.team_id)
                    .where(
                        TeamSeatPool.team_id.in_(team_ids),
                        TeamSeatPool.seat_type == "premium",
                        TeamSeatPool.enabled.is_(True),
                        Team.redemption_enabled.is_(True),
                        Team.status.in_(("active", "full")),
                        or_(Team.expires_at.is_(None), Team.expires_at >= now),
                    )
                )).all()
                teams_by_id = {team.id: team for team in teams}
                for pool, team_id in premium_rows:
                    # Keep order-held seats in their own counters below;
                    # otherwise they would be deducted twice from the public
                    # sellable total.
                    values = self._seat_inventory_values(
                        teams_by_id[team_id],
                        self.PREMIUM_PROVIDER_SEAT_TYPE,
                        pool,
                        include_reserved=False,
                    )
                    capacity = values["capacity"]
                    occupied = values["occupied"]
                    reserved = max(int(pool.reserved_count or 0), 0)
                    remaining_capacity = values["available"]
                    unredeemed = min(reserved, remaining_capacity)
                    sellable = max(remaining_capacity - reserved, 0)
                    target = premium_warranty_summary if team_warranty_enabled(teams_by_id[team_id], "premium") else premium_summary
                    target["capacity"] += capacity
                    target["occupied"] += occupied
                    target["reserved"] += reserved
                    target["available"] += sellable
                    target["unredeemed"] += unredeemed
                    target["sellable"] += sellable
                    release_candidates = sorted(
                        release_by_team.get(int(team_id), {}).get("premium", {}).values()
                    )
                    target["scheduled_releases"] += len(release_candidates)
                    all_release_times.extend(release_candidates)
                    release_times_by_type["premium"].extend(release_candidates)
            summary["premium"] = premium_summary
            summary["premium_warranty"] = premium_warranty_summary
            summary["premium_total"] = {
                key: premium_summary[key] + premium_warranty_summary[key]
                for key in premium_summary
            }
            activity_items = list(raw_code_activity.values())
            activity_items.sort(
                key=lambda item: item.get("reserved_at") or datetime.min,
                reverse=True,
            )
            code_activity = [
                {
                    "masked_code": item["masked_code"],
                    "status": item["status"],
                    "status_label": item["status_label"],
                    "expires_at": to_iso(item["expires_at"]),
                    "seat_type": item.get("seat_type", "standard"),
                }
                for item in activity_items[: self.PUBLIC_CODE_ACTIVITY_LIMIT]
            ]
            standard_available = summary["standard_total"]["available"]
            premium_available = summary["premium_total"]["available"]
            # Never include seats already reserved by another card in the
            # public headline. They are not available to a new visitor.
            total_available = standard_available + premium_available
            total_unredeemed = (
                summary["standard_total"]["unredeemed"]
                + summary["premium_total"]["unredeemed"]
            )
            total_sellable = (
                summary["standard_total"]["sellable"]
                + summary["premium_total"]["sellable"]
            )
            sync_counts = {status: sum(item["status"] == status for item in sync_states)
                           for status in ("failed", "stale", "unverified")}
            sync_status = next((status for status in ("failed", "stale", "unverified") if sync_counts[status]),
                               "synced" if sync_states else "unverified")
            successes = [item["last_success_at"] for item in sync_states if item["last_success_at"]]
            public_sync = {
                "status": sync_status, "verified": sync_status == "synced",
                "last_success_at": to_iso(min(successes)) if successes else None,
                **{status + "_teams": count for status, count in sync_counts.items()},
            }
            return {
                "status": "available" if total_available > 0 else (
                    "estimated" if all_release_times else "unknown"
                ),
                "available_seats": total_available,
                "standard_available_seats": standard_available,
                "premium_available_seats": premium_available,
                "unredeemed_seats": total_unredeemed,
                "sellable_seats": total_sellable,
                "next_release_at": to_iso(min(all_release_times)) if all_release_times else None,
                "standard_next_release_at": to_iso(min(release_times_by_type["standard"])) if release_times_by_type["standard"] else None,
                "premium_next_release_at": to_iso(min(release_times_by_type["premium"])) if release_times_by_type["premium"] else None,
                "groups": groups,
                "summary": summary,
                "sync": public_sync,
                "code_activity": code_activity,
            }
        except Exception:
            logger.exception("计算公开车位概览失败")
            return {
                "status": "unknown",
                "available_seats": 0,
                "standard_available_seats": 0,
                "premium_available_seats": 0,
                "unredeemed_seats": 0,
                "sellable_seats": 0,
                "next_release_at": None,
                "standard_next_release_at": None,
                "premium_next_release_at": None,
                "groups": [],
                "code_activity": [],
                "sync": {"status": "failed", "verified": False, "last_success_at": None,
                         "failed_teams": 0, "stale_teams": 0, "unverified_teams": 0},
                "summary": {
                    "normal": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                    "warranty": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                    "standard_total": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                    "premium": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                    "premium_warranty": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                    "premium_total": {"capacity": 0, "occupied": 0, "reserved": 0, "available": 0, "unredeemed": 0, "sellable": 0, "scheduled_releases": 0},
                },
            }

    async def get_next_seat_release_estimate(
        self,
        db_session: AsyncSession,
        pool_type: str = "normal",
    ) -> Dict[str, Any]:
        """兼容旧调用方，返回概览中的汇总信息。"""
        overview = await self.get_public_seat_overview(db_session, pool_type)
        return {
            "status": overview["status"],
            "available_seats": overview["available_seats"],
            "release_at": overview["next_release_at"],
        }

    async def get_stats(
        self,
        db_session: AsyncSession,
        pool_type: Optional[str] = None
    ) -> Dict[str, int]:
        """获取 Team 统计信息"""
        try:
            stmt = select(Team.status, func.count(Team.id)).where(Team.status != "deleted")
            if pool_type:
                stmt = stmt.where(Team.pool_type == pool_type)
            counts = dict((await db_session.execute(stmt.group_by(Team.status))).all())
            available = len(await self.available_team_ids(db_session, pool_type=pool_type))
            return {"total": sum(counts.values()), "available": available,
                    "live": counts.get("active", 0) + counts.get("full", 0),
                    **{name: counts.get(name, 0) for name in ("banned", "expired", "deactivated", "delinquent")}}
        except Exception as e:
            logger.error(f"获取 Team 统计信息失败: {e}")
            return {"total": 0, "available": 0, "live": 0, "banned": 0, "expired": 0, "deactivated": 0, "delinquent": 0}


# 创建全局 Team 服务实例
team_service = TeamService()
