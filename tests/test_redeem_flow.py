import asyncio
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account,
    AgentCodeAllocation,
    AgentOrder,
    AgentOrderItem,
    CardProduct,
    RedemptionCode,
    RedemptionRecord,
    Setting,
    Team,
    TeamEmailMapping,
    TeamSeatPool,
)
from app.member_identity_models import MemberIdentity
from app.services.redeem_flow import RedeemFlowService
from app.services.notification import notification_service
from app.services.redemption import RedemptionService
from app.services.seat_inventory import seat_inventory_service
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class StubRedemptionService:
    def __init__(self, *, has_warranty=False, seat_type="standard"):
        self.has_warranty = has_warranty
        self.seat_type = seat_type

    async def validate_code(self, code, db_session):
        return {
            "success": True,
            "valid": True,
            "redemption_code": {
                "pool_type": "normal",
                "has_warranty": self.has_warranty,
                "seat_type": self.seat_type,
            },
        }


class StubTeamService:
    def __init__(self, sync_results=None, active_team_ids_by_email=None, reserve_results=None):
        self.sync_results = sync_results or {}
        self.active_team_ids_by_email = {
            str(email).strip().lower(): set(team_ids)
            for email, team_ids in (active_team_ids_by_email or {}).items()
        }
        self.mapping_updates = []
        self.reserve_results = reserve_results or {}
        self.released_team_ids = []

    @staticmethod
    def _append_warranty_seat_condition(conditions, warranty_required, seat_type="standard"):
        return None

    @staticmethod
    def _normalize_member_email(email):
        if not email:
            return ""
        return str(email).strip().lower()

    @classmethod
    def _member_email_from_payload(cls, member):
        if not isinstance(member, dict):
            return None
        profile = member.get("profile")
        profile_email = profile.get("email") if isinstance(profile, dict) else None
        return cls._normalize_member_email(
            member.get("email")
            or member.get("email_address")
            or member.get("user_email")
            or profile_email
        ) or None

    @classmethod
    def _filter_pending_invites(cls, invite_items, joined_emails=None):
        joined = {email for email in (joined_emails or set()) if email}
        active_statuses = {"pending", "invited", "sent", "open", "active"}
        pending = []
        for invite in invite_items or []:
            email = cls._member_email_from_payload(invite)
            if not email or email in joined:
                continue
            raw_status = ""
            for key in ("invite_status", "state"):
                value = invite.get(key)
                if value is not None and str(value).strip():
                    raw_status = str(value).strip().lower()
                    break
            if not raw_status and invite.get("status") is not None:
                raw_status = str(invite.get("status")).strip().lower()
                if raw_status == "2":
                    raw_status = "pending"
            if raw_status and raw_status not in active_statuses:
                continue
            pending.append({**invite, "email_address": email})
        return pending

    async def sync_team_info(self, team_id, db_session):
        team_results = (self.sync_results or {}).get(team_id, [])
        if team_results:
            result = team_results.pop(0)
            if team_results:
                return result
            self.sync_results[team_id] = [result]
            return result

        return {"success": True, "member_emails": [], "error": None}


    async def reserve_seat_if_available(self, team_id, db_session, pool_type="normal", warranty_required=None):
        queued = self.reserve_results.get(team_id) or []
        if queued:
            result = queued.pop(0)
            if not queued:
                self.reserve_results[team_id] = [result]
            if result.get("success"):
                team = await db_session.get(Team, team_id)
                if team:
                    team.current_members += 1
                    if team.current_members >= team.max_members:
                        team.status = "full"
                result = {**result, "team": team}
            return result

        team = await db_session.get(Team, team_id)
        if not team or team.pool_type != pool_type or team.status != "active":
            return {"success": False, "error": f"目标 Team {team_id} 不可用"}
        if warranty_required is not None and team.warranty_seat_enabled != bool(warranty_required):
            mode_label = "已开启质保的 Team" if warranty_required else "未开启质保的 Team"
            return {"success": False, "error": f"当前兑换码仅可加入{mode_label}"}
        if team.current_members >= team.max_members:
            team.status = "full"
            return {"success": False, "error": "该 Team 已满, 请选择其他 Team 尝试"}

        team.current_members += 1
        if team.current_members >= team.max_members:
            team.status = "full"
        return {"success": True, "team": team, "error": None}

    async def release_reserved_seat(self, team_id, db_session, pool_type="normal"):
        self.released_team_ids.append(team_id)
        team = await db_session.get(Team, team_id)
        if team and team.current_members > 0:
            team.current_members -= 1
            if team.current_members >= team.max_members:
                team.status = "full"
            else:
                team.status = "active"

    async def _handle_api_error(self, result, team, db_session):
        error_code = result.get("error_code")
        error_msg = str(result.get("error", "")).lower()

        if error_code in {"account_deactivated", "token_invalidated"}:
            team.status = "banned"
            await db_session.commit()
            return True

        if any(keyword in error_msg for keyword in ["token has been invalidated", "deactivated", "suspended", "not found", "deleted"]):
            team.status = "banned"
            await db_session.commit()
            return True

        if any(keyword in error_msg for keyword in ["maximum number of seats", "full", "no seats"]):
            team.status = "full"
            await db_session.commit()
            return True

        await db_session.commit()
        return False

    async def ensure_access_token(self, team, db_session):
        return "token"

    async def get_active_team_ids_for_email(self, email, db_session, pool_type=None):
        normalized_email = str(email).strip().lower()
        return sorted(self.active_team_ids_by_email.get(normalized_email, set()))

    async def upsert_team_email_mapping(
        self,
        team_id,
        email,
        status,
        db_session,
        source="sync",
        seat_type=None,
    ):
        normalized_email = str(email).strip().lower()
        self.mapping_updates.append(
            (team_id, normalized_email, status, source, seat_type)
        )
        active_team_ids = self.active_team_ids_by_email.setdefault(normalized_email, set())
        if status in {"joined", "invited"}:
            active_team_ids.add(team_id)
        else:
            active_team_ids.discard(team_id)
        return None


class StubChatGPTService:
    def __init__(self, invite_results):
        self.invite_results = invite_results
        self.invite_seat_types = []

    async def send_invite(self, access_token, account_id, email, db_session, identifier="default", seat_type=None):
        self.invite_seat_types.append(seat_type)
        team_results = self.invite_results.get(account_id, [])
        if team_results:
            result = team_results.pop(0)
            if team_results:
                return result
            self.invite_results[account_id] = [result]
            return result

        return {"success": True, "data": {"account_invites": [{"email": email}]}}

    async def get_members(self, access_token, account_id, db_session, identifier="default"):
        # 邀请前实时复查用：默认返回空成员列表，让旧用例继续走原邀请路径
        return {"success": True, "members": [], "total": 0, "error": None}

    async def get_invites(self, access_token, account_id, db_session, identifier="default"):
        return {"success": True, "items": [], "total": 0, "error": None}

    async def get_seat_type_counts(self, access_token, account_id, db_session, identifier="default"):
        return {
            "success": True,
            "seat_type_counts": {"default": 1, "prolite": 0},
            "maximum_seats": 200,
            "error": None,
        }


class WarrantyAutoKickTests(unittest.IsolatedAsyncioTestCase):
    def test_member_email_payload_field_compatibility(self):
        service = TeamService()
        cases = [
            ({"email": "A@EXAMPLE.COM"}, "a@example.com"),
            ({"email_address": "B@EXAMPLE.COM"}, "b@example.com"),
            ({"user_email": "C@EXAMPLE.COM"}, "c@example.com"),
            ({"profile": {"email": "D@EXAMPLE.COM"}}, "d@example.com"),
            ({"id": "opaque"}, None),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(service._member_email_from_payload(payload), expected)

    def test_pending_invite_field_compatibility(self):
        service = TeamService()
        result = service._filter_pending_invites([
            {"user_email": "invite@example.com", "state": "pending"},
            {"profile": {"email": "profile@example.com"}, "status": 2},
        ])
        self.assertEqual(
            {item["email_address"] for item in result},
            {"invite@example.com", "profile@example.com"},
        )

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def test_scan_expired_warranty_codes_recomputes_history_using_current_mode(self):
        async with self.session_factory() as session:
            team = Team(
                id=201,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-auto-kick",
                team_name="Warranty Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="WARRANTY-RECALC-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="user@example.com",
                used_team_id=201,
                used_at=get_now() - timedelta(days=1),
                warranty_expires_at=get_now() + timedelta(days=20),
            )
            first_record = RedemptionRecord(
                email="user@example.com",
                code="WARRANTY-RECALC-001",
                team_id=201,
                account_id="acct-auto-kick",
                redeemed_at=get_now() - timedelta(days=40),
                is_warranty_redemption=True,
            )
            second_record = RedemptionRecord(
                email="user@example.com",
                code="WARRANTY-RECALC-001",
                team_id=201,
                account_id="acct-auto-kick",
                redeemed_at=get_now() - timedelta(days=1),
                is_warranty_redemption=True,
            )
            session.add_all([
                code,
                first_record,
                second_record,
                Setting(key="warranty_expiration_mode", value="first_use"),
            ])
            await session.commit()

            service = WarrantyService()
            result = await service.scan_expired_warranty_codes(session)

            self.assertTrue(result["success"])
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["codes"][0]["code"], "WARRANTY-RECALC-001")

    async def test_kick_uses_active_record_when_code_binding_fields_are_stale(self):
        async with self.session_factory() as session:
            session.add(Team(
                id=203, email="owner-stale@example.com", access_token_encrypted="token",
                account_id="acct-stale", team_name="Stale Binding Team", current_members=1,
                max_members=5, status="active", pool_type="normal",
            ))
            code = RedemptionCode(
                code="STALE-CODE-BINDING", status="used", has_warranty=True, warranty_days=1,
                used_by_email=None, used_team_id=None, used_at=get_now() - timedelta(days=3),
                warranty_expires_at=get_now() - timedelta(days=1),
            )
            record = RedemptionRecord(
                email="active-record@example.com", code=code.code, team_id=203,
                account_id="acct-stale", redeemed_at=get_now() - timedelta(days=3),
                is_warranty_redemption=True,
            )
            session.add_all([code, record, Setting(key="warranty_expiration_mode", value="first_use")])
            await session.commit()
            service = WarrantyService()
            calls = []
            async def remove(team_id, email, db_session, sync_redemption_records=True):
                self.assertFalse(sync_redemption_records)
                calls.append((team_id, email))
                return {"success": True, "message": "成员已删除", "error": None}
            service.team_service.remove_invite_or_member = remove
            result = await service.kick_and_destroy_expired_warranty_code(session, code.code)
            self.assertTrue(result["success"])
            self.assertEqual(calls, [(203, "active-record@example.com")])
            refreshed_record = await session.get(RedemptionRecord, record.id)
            self.assertEqual(refreshed_record.status, "revoked")

    async def test_kick_expired_warranty_code_retains_records_and_code(self):
        async with self.session_factory() as session:
            team = Team(
                id=202,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-auto-kick-2",
                team_name="Kick Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="WARRANTY-KICK-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="member@example.com",
                used_team_id=202,
                used_at=get_now() - timedelta(days=35),
                warranty_expires_at=get_now() - timedelta(days=5),
            )
            record = RedemptionRecord(
                email="member@example.com",
                code="WARRANTY-KICK-001",
                team_id=202,
                account_id="acct-auto-kick-2",
                redeemed_at=get_now() - timedelta(days=35),
                is_warranty_redemption=True,
            )
            session.add_all([
                code,
                record,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()

            async def stub_remove_invite_or_member(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                self.assertEqual(team_id, 202)
                self.assertEqual(email, "member@example.com")
                self.assertFalse(sync_redemption_records)
                return {"success": True, "message": "成员已删除", "error": None}

            service.team_service.remove_invite_or_member = stub_remove_invite_or_member

            result = await service.kick_and_destroy_expired_warranty_code(session, "WARRANTY-KICK-001")

            self.assertTrue(result["success"])
            self.assertEqual(result["action"], "kicked_and_expired")

            remaining_code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-KICK-001")
            )).scalar_one()
            self.assertEqual(remaining_code.status, "destroyed")

            remaining_records = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == "WARRANTY-KICK-001")
            )).scalars().all()
            self.assertEqual(len(remaining_records), 1)
            self.assertEqual(remaining_records[0].status, "revoked")
            self.assertEqual(remaining_records[0].revoke_reason, "auto_warranty_expired")
            self.assertIsNotNone(remaining_records[0].revoked_at)

    async def test_auto_kick_does_not_exempt_codes_used_before_old_enabled_since(self):
        """旧 enabled_since 设置不得再让已过期 active 记录永久豁免。"""
        async with self.session_factory() as session:
            now = get_now()
            team = Team(
                id=209,
                email="owner-old@example.com",
                access_token_encrypted="token-old",
                account_id="acct-old",
                team_name="Old Active Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="OLD-EXEMPTION-REMOVED",
                status="used",
                has_warranty=False,
                used_by_email="old@example.com",
                used_team_id=209,
                used_at=now - timedelta(days=40),
            )
            record = RedemptionRecord(
                email="old@example.com",
                code=code.code,
                team_id=209,
                account_id="acct-old",
                redeemed_at=now - timedelta(days=40),
                status="active",
            )
            session.add(team)
            await session.flush()
            session.add_all([
                code,
                record,
                Setting(key="auto_kick_usage_period_days", value="30"),
                Setting(key="warranty_auto_kick_enabled_since", value=(now - timedelta(days=1)).isoformat()),
            ])
            await session.commit()

            scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertIn(code.code, [item["code"] for item in scan["codes"]])
            self.assertEqual(scan["exempted"], 0)
            self.assertIsNone(scan["enabled_since"])

    async def test_auto_kick_expires_non_warranty_code_and_retains_history(self):
        """无质保兑换码到期后应踢人并关闭 active 记录，但保留历史。"""
        async with self.session_factory() as session:
            team = Team(
                id=210,
                email="owner@example.com",
                access_token_encrypted="token-nw",
                account_id="acct-non-warranty",
                team_name="Non-Warranty Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="NORMAL-KICK-001",
                status="used",
                has_warranty=False,
                warranty_days=30,
                used_by_email="user@example.com",
                used_team_id=210,
                used_at=get_now() - timedelta(days=40),
            )
            record = RedemptionRecord(
                email="user@example.com",
                code="NORMAL-KICK-001",
                team_id=210,
                account_id="acct-non-warranty",
                redeemed_at=get_now() - timedelta(days=40),
                is_warranty_redemption=False,
            )
            session.add_all([
                code,
                record,
                Setting(key="warranty_expiration_mode", value="first_use"),
                Setting(key="auto_kick_usage_period_days", value="30"),
            ])
            await session.commit()

            service = WarrantyService()

            async def stub_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                self.assertEqual(team_id, 210)
                self.assertEqual(email, "user@example.com")
                self.assertFalse(sync_redemption_records)
                return {"success": True, "message": "成员已删除", "error": None}

            service.team_service.remove_invite_or_member = stub_remove

            scan_result = await service.scan_expired_warranty_codes(session)
            self.assertTrue(scan_result["success"])
            codes = [c["code"] for c in scan_result["codes"]]
            self.assertIn("NORMAL-KICK-001", codes)

            result = await service.kick_and_destroy_expired_warranty_code(session, "NORMAL-KICK-001")
            self.assertTrue(result["success"])
            self.assertEqual(result["category"], "expired")
            self.assertEqual(result["action"], "kicked_and_expired")

            remaining_code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "NORMAL-KICK-001")
            )).scalar_one()
            self.assertEqual(remaining_code.status, "destroyed")
            remaining_record = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == "NORMAL-KICK-001")
            )).scalar_one()
            self.assertEqual(remaining_record.status, "revoked")
            self.assertEqual(remaining_record.revoke_reason, "auto_usage_expired")

    async def test_auto_kick_skips_non_warranty_code_within_usage_period(self):
        """无质保兑换码尚未达到使用期限时，自动踢人不应触发。"""
        async with self.session_factory() as session:
            team = Team(
                id=211,
                email="owner2@example.com",
                access_token_encrypted="token-nw2",
                account_id="acct-non-warranty-2",
                team_name="Non-Warranty Active Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="NORMAL-ACTIVE-001",
                status="used",
                has_warranty=False,
                warranty_days=30,
                used_by_email="user2@example.com",
                used_team_id=211,
                used_at=get_now() - timedelta(days=10),
            )
            record = RedemptionRecord(
                email="user2@example.com",
                code="NORMAL-ACTIVE-001",
                team_id=211,
                account_id="acct-non-warranty-2",
                redeemed_at=get_now() - timedelta(days=10),
                is_warranty_redemption=False,
            )
            session.add_all([
                code,
                record,
                Setting(key="warranty_expiration_mode", value="first_use"),
                Setting(key="auto_kick_usage_period_days", value="30"),
            ])
            await session.commit()

            service = WarrantyService()

            async def stub_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                raise AssertionError("未到期的无质保码不应触发踢人")

            service.team_service.remove_invite_or_member = stub_remove

            scan_result = await service.scan_expired_warranty_codes(session)
            self.assertTrue(scan_result["success"])
            self.assertEqual(scan_result["total"], 0)

            result = await service.kick_and_destroy_expired_warranty_code(session, "NORMAL-ACTIVE-001")
            self.assertTrue(result["success"])
            self.assertEqual(result["category"], "skipped")
            self.assertEqual(result["skip_reason"], "not_expired")

            remaining_code = await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "NORMAL-ACTIVE-001")
            )
            self.assertIsNotNone(remaining_code.scalar_one_or_none())

    async def test_auto_kick_usage_period_setting_drives_non_warranty_kick(self):
        """调整 auto_kick_usage_period_days 会改变无质保码的判定结果。"""
        async with self.session_factory() as session:
            team = Team(
                id=212,
                email="owner3@example.com",
                access_token_encrypted="token-nw3",
                account_id="acct-non-warranty-3",
                team_name="Non-Warranty Period Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="NORMAL-PERIOD-001",
                status="used",
                has_warranty=False,
                warranty_days=30,
                used_by_email="user3@example.com",
                used_team_id=212,
                used_at=get_now() - timedelta(days=20),
            )
            record = RedemptionRecord(
                email="user3@example.com",
                code="NORMAL-PERIOD-001",
                team_id=212,
                account_id="acct-non-warranty-3",
                redeemed_at=get_now() - timedelta(days=20),
                is_warranty_redemption=False,
            )
            session.add_all([
                code,
                record,
                Setting(key="warranty_expiration_mode", value="first_use"),
                # 期限默认 30 天，码使用 20 天，未到期。
                Setting(key="auto_kick_usage_period_days", value="30"),
            ])
            await session.commit()

            service = WarrantyService()

            scan_default = await service.scan_expired_warranty_codes(session)
            self.assertTrue(scan_default["success"])
            self.assertEqual(scan_default["total"], 0)

            # 改为 7 天，码使用 20 天，已过期。
            settings_service.clear_cache()
            await session.execute(
                __import__("sqlalchemy").update(Setting)
                .where(Setting.key == "auto_kick_usage_period_days")
                .values(value="7")
            )
            await session.commit()

            scan_short = await service.scan_expired_warranty_codes(session)
            self.assertTrue(scan_short["success"])
            codes = [c["code"] for c in scan_short["codes"]]
            self.assertIn("NORMAL-PERIOD-001", codes)
            self.assertEqual(scan_short["codes"][0]["usage_period_days"], 7)
            self.assertFalse(scan_short["codes"][0]["has_warranty"])

    async def test_extension_days_prevent_auto_kick_until_extended_expiry(self):
        async with self.session_factory() as session:
            team = Team(
                id=202,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-auto-kick-keep",
                team_name="Extended Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="WARRANTY-EXTEND-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                extension_days=10,
                used_by_email="extend@example.com",
                used_team_id=202,
                used_at=get_now() - timedelta(days=35),
                warranty_expires_at=get_now() + timedelta(days=5),
            )
            session.add_all([
                code,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()
            result = await service.scan_expired_warranty_codes(session)
            self.assertTrue(result["success"])
            self.assertEqual(result["total"], 0)

    async def test_run_warranty_auto_kick_categorizes_results(self):
        """整轮任务：expired / skipped / failed 按类别独立统计。"""
        async with self.session_factory() as session:
            team = Team(
                id=420,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-run-auto-kick",
                team_name="Run Auto Kick Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            expired_code = RedemptionCode(
                code="WARRANTY-RUN-OK",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="ok@example.com",
                used_team_id=420,
                used_at=get_now() - timedelta(days=40),
                warranty_expires_at=get_now() - timedelta(days=10),
            )
            session.add_all([
                expired_code,
                RedemptionRecord(
                    email="ok@example.com",
                    code="WARRANTY-RUN-OK",
                    team_id=420,
                    account_id="acct-run-auto-kick",
                    redeemed_at=get_now() - timedelta(days=40),
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()

            async def stub_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                self.assertFalse(sync_redemption_records)
                return {"success": True, "message": "成员已删除", "error": None}

            service.team_service.remove_invite_or_member = stub_remove

            stats = await service.run_warranty_auto_kick(session)
            self.assertTrue(stats["success"])
            self.assertEqual(stats["expired"], 1)
            self.assertEqual(stats["destroyed"], 1)
            self.assertEqual(stats["skipped"], 0)
            self.assertEqual(stats["failed"], 0)

    async def test_clear_code_usage_state_resets_extension_days(self):
        """所有记录被撤回后 extension_days 必须清零，避免下一个用户白嫖剩余天数。"""
        from app.services.redemption import RedemptionService
        async with self.session_factory() as session:
            code = RedemptionCode(
                code="WARRANTY-EXTRESET-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                extension_days=15,
                used_by_email="prev@example.com",
                used_team_id=None,
                used_at=get_now() - timedelta(days=3),
                warranty_expires_at=get_now() + timedelta(days=42),
            )
            session.add(code)
            await session.commit()

            RedemptionService._clear_code_usage_state(code)
            await session.commit()

            refreshed = await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-EXTRESET-001")
            )
            row = refreshed.scalar_one()
            self.assertEqual(row.extension_days, 0)
            self.assertIsNone(row.used_by_email)
            self.assertEqual(row.status, "unused")

    async def test_bulk_update_codes_recomputes_warranty_expiry(self):
        """改 warranty_days 时已用码的 warranty_expires_at 必须同步重算，避免 UI 与定时踢人脱钩。"""
        from app.services.redemption import RedemptionService

        async with self.session_factory() as session:
            used_at = get_now() - timedelta(days=10)
            code = RedemptionCode(
                code="WARRANTY-BULK-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="user@example.com",
                used_team_id=None,
                used_at=used_at,
                warranty_expires_at=used_at + timedelta(days=30),
            )
            team = Team(
                id=801,
                email="owner-801@example.com",
                access_token_encrypted="token-801",
                account_id="account-801",
                team_name="Warranty Bulk Team",
                current_members=2,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.flush()
            session.add_all([
                code,
                RedemptionRecord(
                    email="user@example.com",
                    code=code.code,
                    team_id=team.id,
                    account_id=team.account_id,
                    redeemed_at=used_at,
                    status="active",
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            redemption_service = RedemptionService()
            result = await redemption_service.bulk_update_codes(
                ["WARRANTY-BULK-001"], session, warranty_days=60
            )
            self.assertTrue(result["success"])

            refreshed = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-BULK-001")
            )).scalar_one()
            self.assertEqual(refreshed.warranty_days, 60)
            # used_at + 60 天，允许 1 秒抖动
            expected = used_at + timedelta(days=60)
            delta_seconds = abs((refreshed.warranty_expires_at - expected).total_seconds())
            self.assertLess(delta_seconds, 5)

    async def test_bulk_update_codes_clears_expiry_when_warranty_disabled(self):
        """关掉 has_warranty 时，已用码的 warranty_expires_at 必须清掉，避免 UI 仍显示"未到期"。"""
        from app.services.redemption import RedemptionService

        async with self.session_factory() as session:
            used_at = get_now() - timedelta(days=5)
            code = RedemptionCode(
                code="WARRANTY-BULK-OFF-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="user@example.com",
                used_team_id=None,
                used_at=used_at,
                warranty_expires_at=used_at + timedelta(days=30),
            )
            team = Team(
                id=802,
                email="owner-802@example.com",
                access_token_encrypted="token-802",
                account_id="account-802",
                team_name="Warranty Disable Team",
                current_members=2,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.flush()
            session.add_all([
                code,
                RedemptionRecord(
                    email="user@example.com",
                    code=code.code,
                    team_id=team.id,
                    account_id=team.account_id,
                    redeemed_at=used_at,
                    status="active",
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            redemption_service = RedemptionService()
            result = await redemption_service.bulk_update_codes(
                ["WARRANTY-BULK-OFF-001"], session, has_warranty=False
            )
            self.assertTrue(result["success"])

            refreshed = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-BULK-OFF-001")
            )).scalar_one()
            self.assertFalse(refreshed.has_warranty)
            self.assertIsNone(refreshed.warranty_expires_at)

    async def test_kick_when_team_missing_expires_code_without_deleting_history(self):
        """Team 已删除时不应当作 failed，兑换码应保留并标记过期。"""
        async with self.session_factory() as session:
            team = Team(
                id=430,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-missing-team",
                team_name="To Be Deleted",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            code = RedemptionCode(
                code="WARRANTY-AK-MISSING-TEAM",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_by_email="ghost@example.com",
                used_team_id=430,
                used_at=get_now() - timedelta(days=40),
                warranty_expires_at=get_now() - timedelta(days=10),
            )
            session.add_all([
                code,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            # 模拟 Team 已被管理员手动删除（保持 used_team_id 指向已不存在的 ID），
            # 暂时关闭 FK 约束以便构造这种历史脏数据。
            sa = __import__("sqlalchemy")
            await session.execute(sa.text("PRAGMA foreign_keys = OFF"))
            await session.execute(sa.text("DELETE FROM teams WHERE id = 430"))
            await session.commit()
            await session.execute(sa.text("PRAGMA foreign_keys = ON"))

            service = WarrantyService()

            async def fail_remove(*args, **kwargs):
                self.fail("Team 不存在时不应调用 remove_invite_or_member")

            service.team_service.remove_invite_or_member = fail_remove

            result = await service.kick_and_destroy_expired_warranty_code(
                session, "WARRANTY-AK-MISSING-TEAM"
            )
            self.assertTrue(result["success"])
            self.assertEqual(result["category"], "expired")
            self.assertEqual(result["action"], "expired_after_team_missing")

            remaining_code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-AK-MISSING-TEAM")
            )).scalar_one()
            self.assertEqual(remaining_code.status, "destroyed")


class UnauthorizedMemberAutoKickTests(unittest.IsolatedAsyncioTestCase):
    """清退依据当前卡密授权；历史时间和手工邀请不代替有效授权。"""

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def _seed_team(self, session, team_id=900):
        team = Team(
            id=team_id,
            email="owner@example.com",
            access_token_encrypted="token",
            account_id=f"acct-unauth-{team_id}",
            team_name="Unauth Team",
            current_members=1,
            max_members=10,
            status="active",
            pool_type="normal",
        )
        session.add(team)
        await session.commit()
        return team

    async def test_skip_when_toggle_disabled(self):
        async with self.session_factory() as session:
            await self._seed_team(session)
            session.add(TeamEmailMapping(
                team_id=900,
                email="someone@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=get_now(),
                last_seen_at=get_now(),
            ))
            session.add(Setting(key="auto_kick_unauthorized_enabled", value="false"))
            await session.commit()

            service = WarrantyService()
            scan = await service.scan_unauthorized_team_members(session)

            self.assertTrue(scan["success"])
            self.assertFalse(scan["enabled"])
            self.assertEqual(scan["candidates"], [])

    async def test_historical_mapping_without_authorization_is_not_exempt(self):
        async with self.session_factory() as session:
            await self._seed_team(session)

            cutoff = get_now()
            old_member = TeamEmailMapping(
                team_id=900,
                email="legacy@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=cutoff - timedelta(days=10),
                last_seen_at=cutoff,
            )
            session.add(old_member)
            session.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(
                    key="auto_kick_unauthorized_enabled_since",
                    value=cutoff.isoformat(),
                ),
            ])
            await session.commit()

            service = WarrantyService()
            scan = await service.scan_unauthorized_team_members(session)

            self.assertTrue(scan["success"])
            self.assertTrue(scan["enabled"])
            self.assertEqual([item["email"] for item in scan["candidates"]], ["legacy@example.com"])

    async def test_only_current_card_authorization_and_owner_are_protected(self):
        async with self.session_factory() as session:
            await self._seed_team(session)

            cutoff = get_now() - timedelta(minutes=5)
            session.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(
                    key="auto_kick_unauthorized_enabled_since",
                    value=cutoff.isoformat(),
                ),
            ])

            # 1) Team owner email：永久豁免
            session.add(TeamEmailMapping(
                team_id=900,
                email="owner@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=cutoff + timedelta(seconds=30),
                last_seen_at=get_now(),
            ))
            # Manual invitation without a current card is not an authorization.
            session.add(TeamEmailMapping(
                team_id=900,
                email="admin-added@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=cutoff + timedelta(seconds=30),
                last_seen_at=get_now(),
            ))
            # 3) 兑换码进来：豁免
            session.add(TeamEmailMapping(
                team_id=900,
                email="redeemer@example.com",
                status="joined",
                source="redeem",
                is_admin_invited=False,
                created_at=cutoff + timedelta(seconds=30),
                last_seen_at=get_now(),
            ))
            session.add(RedemptionCode(
                code="ANY-CODE",
                status="used",
                has_warranty=False,
                used_by_email="redeemer@example.com",
                used_team_id=900,
                used_at=cutoff + timedelta(seconds=30),
            ))
            session.add(RedemptionRecord(
                email="redeemer@example.com",
                code="ANY-CODE",
                team_id=900,
                account_id="acct-unauth-900",
                redeemed_at=cutoff + timedelta(seconds=30),
            ))
            # 4) 偷拉的人（开关后才进来）→ 应被踢
            session.add(TeamEmailMapping(
                team_id=900,
                email="sneak@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=cutoff + timedelta(seconds=30),
                last_seen_at=get_now(),
            ))
            await session.commit()

            service = WarrantyService()

            scan = await service.scan_unauthorized_team_members(session)
            self.assertTrue(scan["success"])
            self.assertEqual(scan["total"], 2)
            self.assertEqual([item["email"] for item in scan["candidates"]],
                             ["admin-added@example.com", "sneak@example.com"])

            removed_calls = []

            async def stub_remove(team_id, email, db_session):
                removed_calls.append((team_id, email))
                return {"success": True, "message": "ok", "error": None}

            service.team_service.remove_invite_or_member = stub_remove

            stats = await service.run_unauthorized_member_auto_kick(session)
            self.assertTrue(stats["success"])
            self.assertEqual(stats["kicked"], 2)
            self.assertEqual(stats["skipped"], 0)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(removed_calls, [(900, "admin-added@example.com"), (900, "sneak@example.com")])

            # 验证 sneak 的 mapping 已经标 removed 且 source=auto_kick_unauthorized
            check = await session.execute(
                select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == 900,
                    TeamEmailMapping.email == "sneak@example.com",
                )
            )
            mapping = check.scalar_one()
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(mapping.source, "auto_kick_unauthorized")

    async def test_current_authorization_scan_does_not_require_historical_cutoff(self):
        async with self.session_factory() as session:
            await self._seed_team(session)
            session.add(Setting(key="auto_kick_unauthorized_enabled", value="true"))
            session.add(TeamEmailMapping(
                team_id=900,
                email="must-not-be-kicked@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=get_now(),
                last_seen_at=get_now(),
            ))
            await session.commit()

            scan = await WarrantyService().scan_unauthorized_team_members(session)

            self.assertTrue(scan["success"])
            self.assertEqual([item["email"] for item in scan["candidates"]], ["must-not-be-kicked@example.com"])

    async def test_identity_and_mapping_deduplicate_without_historical_exemptions(self):
        async with self.session_factory() as session:
            await self._seed_team(session)
            cutoff = get_now() - timedelta(minutes=5)
            session.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(key="auto_kick_unauthorized_enabled_since", value=cutoff.isoformat()),
                # Duplicate identity evidence must not produce duplicate removals.
                TeamEmailMapping(
                    team_id=900, email="legacy-identity@example.com", status="joined",
                    source="sync", is_admin_invited=False,
                    created_at=cutoff - timedelta(days=1), last_seen_at=get_now(),
                ),
                TeamEmailMapping(
                    team_id=900, email="manual-identity@example.com", status="invited",
                    source="admin_add", is_admin_invited=True,
                    created_at=cutoff + timedelta(minutes=1), last_seen_at=get_now(),
                ),
                MemberIdentity(
                    team_id=900, account_id="acct-unauth-900", user_id="legacy-user",
                    email="legacy-identity@example.com", seat_type="default",
                    evidence_type="official_email", created_at=cutoff + timedelta(minutes=2),
                    verified_at=cutoff + timedelta(minutes=2),
                ),
                MemberIdentity(
                    team_id=900, account_id="acct-unauth-900", user_id="manual-user",
                    email="manual-identity@example.com", seat_type="default",
                    evidence_type="official_member_id", created_at=cutoff + timedelta(minutes=2),
                    verified_at=cutoff + timedelta(minutes=2),
                ),
                MemberIdentity(
                    team_id=900, account_id="acct-unauth-900", user_id="new-user",
                    email="new-identity@example.com", seat_type="default",
                    evidence_type="official_email", created_at=cutoff + timedelta(minutes=2),
                    verified_at=cutoff + timedelta(minutes=2),
                ),
            ])
            await session.commit()

            scan = await WarrantyService().scan_unauthorized_team_members(session)

            self.assertTrue(scan["success"])
            self.assertEqual([item["email"] for item in scan["candidates"]],
                             ["legacy-identity@example.com", "manual-identity@example.com", "new-identity@example.com"])

    async def test_anonymous_uid_is_left_to_the_dedicated_live_roster_worker(self):
        async with self.session_factory() as session:
            await self._seed_team(session)
            cutoff = get_now()
            session.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(key="auto_kick_unauthorized_enabled_since", value=cutoff.isoformat()),
                MemberIdentity(
                    team_id=900, account_id="acct-unauth-900", user_id="old-no-email",
                    email=None, seat_type="default", evidence_type="official_member_id",
                    created_at=cutoff - timedelta(minutes=1), verified_at=cutoff - timedelta(minutes=1),
                ),
            ])
            await session.commit()

            scan = await WarrantyService().scan_unauthorized_team_members(session)

            self.assertTrue(scan["success"])
            self.assertEqual(scan["total"], 0)

    async def test_admin_invited_flag_survives_sync_overwrite(self):
        """同步流程不应清掉 is_admin_invited 标记。"""
        async with self.session_factory() as session:
            await self._seed_team(session)

            from app.services.team import TeamService

            team_service = TeamService()

            # 模拟 admin 邀请：先打白名单标记
            await team_service.upsert_team_email_mapping(
                team_id=900,
                email="protected@example.com",
                status="invited",
                db_session=session,
                source="admin_add",
                is_admin_invited=True,
            )
            await session.commit()

            # 同步把 protected 当作 joined 写回（应保留 is_admin_invited）
            await team_service._reconcile_team_email_mappings(
                team_id=900,
                joined_emails={"protected@example.com"},
                invited_emails=set(),
                db_session=session,
            )
            await session.commit()

            check = await session.execute(
                select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == 900,
                    TeamEmailMapping.email == "protected@example.com",
                )
            )
            mapping = check.scalar_one()
            self.assertTrue(mapping.is_admin_invited)
            self.assertEqual(mapping.status, "joined")
            # source 会被同步流程重置为 sync，但 is_admin_invited 必须保留
            self.assertEqual(mapping.source, "sync")


class AdminInvitedExpiredKickTests(unittest.IsolatedAsyncioTestCase):
    """后台邀请过期踢人：仅扫描开关启用之后新发出的 admin 邀请，按期限到期。"""

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def _seed_team(self, session, team_id=950):
        team = Team(
            id=team_id,
            email="owner@example.com",
            access_token_encrypted="token",
            account_id=f"acct-admin-inv-{team_id}",
            team_name="Admin Invited Team",
            current_members=1,
            max_members=10,
            status="active",
            pool_type="normal",
        )
        session.add(team)
        await session.commit()
        return team

    async def test_skip_when_toggle_disabled(self):
        async with self.session_factory() as session:
            await self._seed_team(session)
            session.add(TeamEmailMapping(
                team_id=950,
                email="invitee@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=get_now() - timedelta(days=60),
                last_seen_at=get_now(),
            ))
            session.add(Setting(key="auto_kick_admin_invited_enabled", value="false"))
            session.add(Setting(key="auto_kick_admin_invited_period_days", value="30"))
            await session.commit()

            service = WarrantyService()
            scan = await service.scan_admin_invited_expired_members(session)

            self.assertTrue(scan["success"])
            self.assertFalse(scan["enabled"])
            self.assertEqual(scan["candidates"], [])

    async def test_skip_grandfathered_admin_invites(self):
        """开关启用前已存在的 admin 邀请永久豁免，哪怕已经早就超过期限。"""
        async with self.session_factory() as session:
            await self._seed_team(session)

            cutoff = get_now()
            session.add(TeamEmailMapping(
                team_id=950,
                email="legacy@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=cutoff - timedelta(days=120),
                last_seen_at=cutoff,
            ))
            session.add_all([
                Setting(key="auto_kick_admin_invited_enabled", value="true"),
                Setting(
                    key="auto_kick_admin_invited_enabled_since",
                    value=cutoff.isoformat(),
                ),
                Setting(key="auto_kick_admin_invited_period_days", value="30"),
            ])
            await session.commit()

            service = WarrantyService()
            scan = await service.scan_admin_invited_expired_members(session)

            self.assertTrue(scan["success"])
            self.assertTrue(scan["enabled"])
            self.assertEqual(scan["candidates"], [])

    async def test_only_picks_expired_admin_invited_after_cutoff(self):
        """启用之后新发出的 admin 邀请才纳入扫描；未到期的不踢；非 admin 邀请不踢。"""
        async with self.session_factory() as session:
            await self._seed_team(session)

            cutoff = get_now() - timedelta(days=60)
            session.add_all([
                Setting(key="auto_kick_admin_invited_enabled", value="true"),
                Setting(
                    key="auto_kick_admin_invited_enabled_since",
                    value=cutoff.isoformat(),
                ),
                Setting(key="auto_kick_admin_invited_period_days", value="30"),
            ])

            # 1) 开关后发出、已过期的 admin 邀请 → 唯一应被踢
            session.add(TeamEmailMapping(
                team_id=950,
                email="expired@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=cutoff + timedelta(days=1),
                last_seen_at=get_now(),
            ))
            # 2) 开关后发出、还没过期的 admin 邀请 → 跳过
            session.add(TeamEmailMapping(
                team_id=950,
                email="fresh@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=get_now() - timedelta(days=5),
                last_seen_at=get_now(),
            ))
            # 3) 开关后过来的兑换码用户 → 不被 admin_invited 扫描捕获
            session.add(TeamEmailMapping(
                team_id=950,
                email="redeemer@example.com",
                status="joined",
                source="redeem",
                is_admin_invited=False,
                created_at=cutoff + timedelta(days=1),
                last_seen_at=get_now(),
            ))
            # 4) 开关之前的 admin 邀请 → 永久豁免
            session.add(TeamEmailMapping(
                team_id=950,
                email="legacy@example.com",
                status="invited",
                source="admin_add",
                is_admin_invited=True,
                created_at=cutoff - timedelta(days=10),
                last_seen_at=get_now(),
            ))
            # 5) Team owner 邮箱（防御性兜底）
            session.add(TeamEmailMapping(
                team_id=950,
                email="owner@example.com",
                status="joined",
                source="sync",
                is_admin_invited=False,
                created_at=cutoff + timedelta(days=1),
                last_seen_at=get_now(),
            ))
            await session.commit()

            service = WarrantyService()

            scan = await service.scan_admin_invited_expired_members(session)
            self.assertTrue(scan["success"])
            self.assertEqual(scan["total"], 1)
            self.assertEqual(scan["candidates"][0]["email"], "expired@example.com")
            self.assertEqual(scan["period_days"], 30)

            removed_calls = []

            async def stub_remove(team_id, email, db_session):
                removed_calls.append((team_id, email))
                return {"success": True, "message": "ok", "error": None}

            service.team_service.remove_invite_or_member = stub_remove

            stats = await service.run_admin_invited_member_auto_kick(session)
            self.assertTrue(stats["success"])
            self.assertEqual(stats["kicked"], 1)
            self.assertEqual(stats["skipped"], 0)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(removed_calls, [(950, "expired@example.com")])

            # mapping 标 removed + source=auto_kick_admin_invited
            check = await session.execute(
                select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == 950,
                    TeamEmailMapping.email == "expired@example.com",
                )
            )
            mapping = check.scalar_one()
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(mapping.source, "auto_kick_admin_invited")

            # fresh / redeemer / legacy / owner 都不能被踢
            untouched_emails = ["fresh@example.com", "redeemer@example.com", "legacy@example.com", "owner@example.com"]
            for email in untouched_emails:
                check_other = await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 950,
                        TeamEmailMapping.email == email,
                    )
                )
                m = check_other.scalar_one()
                self.assertNotEqual(
                    m.source, "auto_kick_admin_invited",
                    f"{email} 不应被 admin_invited 扫描踢出",
                )


class TeamServiceBulkInviteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _seed_team(self, *, current_members=1, max_members=5, status="active"):
        async with self.session_factory() as session:
            team = Team(
                id=101,
                email="owner@example.com",
                access_token_encrypted="token-1",
                account_id="acct-bulk",
                team_name="Bulk Team",
                current_members=current_members,
                max_members=max_members,
                status=status,
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

    async def _seed_code(self, code: str, *, seat_type: str = "standard"):
        async with self.session_factory() as session:
            session.add(RedemptionCode(
                code=code,
                status="unused",
                pool_type="normal",
                seat_type=seat_type,
            ))
            await session.commit()

    @staticmethod
    async def _return_token(*args, **kwargs):
        return "token"

    @staticmethod
    async def _noop_reset(*args, **kwargs):
        return None

    async def test_admin_invite_binding_rejects_agent_order_allocation(self):
        await self._seed_team(current_members=1, max_members=5)
        async with self.session_factory() as session:
            agent = Account(
                username="admin-bind-agent",
                email="admin-bind-agent@example.com",
                password_hash="not-used",
                role="agent",
                status="active",
            )
            product = CardProduct(
                sku="ADMIN-BIND-SKU",
                name="Admin bind product",
                standard_price=500,
                status="active",
            )
            session.add_all([agent, product])
            await session.flush()
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="admin-bind-order",
                status="paid",
                total_amount=500,
            )
            session.add(order)
            await session.flush()
            order_item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=500,
                acquisition_price_snapshot=500,
                unit_price=500,
                line_total=500,
            )
            code = RedemptionCode(
                code="ADMIN-BIND-0001",
                status="unused",
                pool_type="normal",
                seat_type="standard",
                valid_hours_after_redeem=12,
            )
            session.add_all([order_item, code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=order_item.id,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.commit()

            team = await session.get(Team, 101)
            with self.assertRaisesRegex(ValueError, "代理订单卡"):
                await RedemptionService().bind_admin_invite_code(
                    session,
                    code,
                    "bound@example.com",
                    team,
                    "standard",
                )
            await session.refresh(allocation)

            self.assertEqual(code.status, "unused")
            self.assertEqual(allocation.status, "allocated")
            self.assertIsNone(allocation.redeemed_at)

    async def test_existing_member_binding_requires_matching_official_seat_type(self):
        await self._seed_team(current_members=2, max_members=5)
        await self._seed_code("PREMIUM-TO-STANDARD-BLOCKED", seat_type="premium")
        await self._seed_code("STANDARD-TO-PREMIUM-BLOCKED", seat_type="standard")
        team_service = TeamService()

        async def stub_sync(*args, **kwargs):
            return {
                "success": True,
                "member_emails": [
                    "standard-existing@example.com",
                    "premium-existing@example.com",
                ],
                "member_seat_types": {
                    "standard-existing@example.com": "default",
                    "premium-existing@example.com": "prolite",
                },
                "error": None,
            }

        async with self.session_factory() as session:
            with patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service, "sync_team_info", new=stub_sync):
                premium_result = await team_service.add_team_member(
                    101,
                    "standard-existing@example.com",
                    session,
                    redemption_code="PREMIUM-TO-STANDARD-BLOCKED",
                )
                standard_result = await team_service.add_team_member(
                    101,
                    "premium-existing@example.com",
                    session,
                    redemption_code="STANDARD-TO-PREMIUM-BLOCKED",
                )

            self.assertFalse(premium_result["success"])
            self.assertEqual(
                premium_result["error_code"],
                "existing_member_seat_type_mismatch",
            )
            self.assertFalse(standard_result["success"])
            self.assertEqual(
                standard_result["error_code"],
                "existing_member_seat_type_mismatch",
            )
            codes = list((await session.execute(
                select(RedemptionCode).where(
                    RedemptionCode.code.in_((
                        "PREMIUM-TO-STANDARD-BLOCKED",
                        "STANDARD-TO-PREMIUM-BLOCKED",
                    ))
                )
            )).scalars().all())
            self.assertTrue(all(code.status == "unused" for code in codes))
            self.assertTrue(all(code.redeeming_token is None for code in codes))

    async def test_add_team_members_filters_invalid_duplicate_and_existing(self):
        await self._seed_team(current_members=1, max_members=5)
        team_service = TeamService()

        async def stub_sync(team_id, db_session, force_refresh=False):
            team = await db_session.get(Team, team_id)
            return {
                "success": True,
                "message": f"同步成功,当前成员数: {team.current_members}",
                "member_emails": ["existing@example.com"],
                "error": None,
            }

        async def stub_add_member(team_id, email, db_session, redemption_code=None):
            if email == "existing@example.com":
                return {
                    "success": False,
                    "message": None,
                    "error": "该邮箱已有有效兑换记录",
                    "error_code": "email_already_bound",
                    "status": "already_exists",
                    "email": email,
                }
            return {
                "success": True,
                "message": f"邀请已发送到 {email}",
                "error": None,
                "status": "invited",
                "email": email,
            }

        async with self.session_factory() as session:
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "add_team_member", new=stub_add_member):
                result = await team_service.add_team_members(
                    101,
                    ["valid@example.com", "bad-email", "VALID@example.com", "existing@example.com"],
                    session,
                    redemption_codes=["CODE-VALID", "CODE-BAD", "CODE-DUP", "CODE-EXISTING"],
                )

            self.assertTrue(result["success"])
            self.assertTrue(result["partial_success"])
            self.assertEqual(result["summary"]["submitted"], 4)
            self.assertEqual(result["summary"]["unique"], 2)
            self.assertEqual(result["summary"]["invited"], 1)
            self.assertEqual(result["summary"]["invalid"], 1)
            self.assertEqual(result["summary"]["duplicate"], 1)
            self.assertEqual(result["summary"]["already_exists"], 1)
            self.assertEqual(result["summary"]["failed"], 0)
            self.assertEqual(result["summary"]["no_seat"], 0)

            statuses = {item["email"]: item["status"] for item in result["results"]}
            self.assertEqual(statuses["valid@example.com"], "invited")
            self.assertEqual(statuses["bad-email"], "invalid_email")
            self.assertEqual(statuses["existing@example.com"], "already_exists")

    async def test_add_team_members_marks_no_seat_for_overflow(self):
        await self._seed_team(current_members=4, max_members=5)
        team_service = TeamService()
        add_member_calls = []

        async def stub_sync(team_id, db_session, force_refresh=False):
            team = await db_session.get(Team, team_id)
            return {
                "success": True,
                "message": f"同步成功,当前成员数: {team.current_members}",
                "member_emails": [],
                "error": None,
            }

        async def stub_add_member(team_id, email, db_session, redemption_code=None):
            add_member_calls.append(email)
            if len(add_member_calls) > 1:
                return {
                    "success": False,
                    "message": None,
                    "error": "Team 已满",
                    "error_code": "team_full",
                    "status": "failed",
                    "email": email,
                }
            return {
                "success": True,
                "message": f"邀请已发送到 {email}",
                "error": None,
                "status": "invited",
                "email": email,
            }

        async with self.session_factory() as session:
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "add_team_member", new=stub_add_member):
                result = await team_service.add_team_members(
                    101,
                    ["first@example.com", "second@example.com"],
                    session,
                    redemption_codes=["CODE-FIRST", "CODE-SECOND"],
                )

            self.assertTrue(result["success"])
            self.assertTrue(result["partial_success"])
            self.assertEqual(add_member_calls, ["first@example.com", "second@example.com"])
            self.assertEqual(result["summary"]["invited"], 1)
            self.assertEqual(result["summary"]["no_seat"], 1)
            statuses = {item["email"]: item["status"] for item in result["results"]}
            self.assertEqual(statuses["second@example.com"], "no_seat")

    async def test_add_team_member_returns_success_without_blocking_on_verification(self):
        """单邮箱后台邀请：send_invite 返回成功后立即返回，不再同步阻塞 15s 等成员同步。

        修复前的行为是：同步轮询 3 次 (sleep 5s 每次)，一旦未在 15s 内看到邮件
        就把整个 Team 标为 error 并返回失败，即便邮件已经实际发出。
        """
        await self._seed_team(current_members=1, max_members=5)
        await self._seed_code("ADMIN-STANDARD-0001")
        team_service = TeamService()

        async def stub_sync(team_id, db_session, force_refresh=False):
            return {
                "success": True,
                "message": "ok",
                "member_emails": ["existing@example.com"],
                "error": None,
            }

        async def stub_ensure_token(*args, **kwargs):
            return "access-token"

        captured_seat_types = []

        async def stub_send_invite(*args, **kwargs):
            captured_seat_types.append(kwargs.get("seat_type"))
            return {
                "success": True,
                "data": {"account_invites": [{"email_address": "newuser@example.com"}]},
                "error": None,
            }

        async def stub_reset(*args, **kwargs):
            return None

        scheduled = []

        async def stub_bg_verify(team_id, email):
            scheduled.append((team_id, email))

        async with self.session_factory() as session:
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "ensure_access_token", new=stub_ensure_token), \
                 patch.object(team_service.chatgpt_service, "send_invite", new=stub_send_invite), \
                 patch.object(team_service, "_reset_error_status", new=stub_reset), \
                 patch.object(team_service, "_background_verify_admin_invite", new=stub_bg_verify):
                start = asyncio.get_event_loop().time()
                result = await team_service.add_team_member(
                    101, "newuser@example.com", session, redemption_code="ADMIN-STANDARD-0001"
                )
                elapsed = asyncio.get_event_loop().time() - start

            # 必须立即返回（远低于旧实现的 15s）
            self.assertLess(elapsed, 1.0, f"add_team_member 阻塞了 {elapsed:.2f}s, 不应同步等待")
            self.assertTrue(result["success"], f"应返回成功: {result}")
            self.assertEqual(result["status"], "invited")
            self.assertEqual(result["email"], "newuser@example.com")
            self.assertEqual(captured_seat_types, ["default"])
            # 调度了后台校验
            await asyncio.sleep(0)  # 让 create_task 真正进入 ready 队列
            self.assertEqual(scheduled, [(101, "newuser@example.com")])

            # Team 状态没有被翻成 error（旧行为会在同步校验失败时翻成 error）
            async with self.session_factory() as session2:
                team = await session2.get(Team, 101)
                self.assertNotEqual(team.status, "error")
                self.assertEqual(team.current_members, 2)
                mapping_result = await session2.execute(
                    select(TeamEmailMapping.status).where(
                        TeamEmailMapping.team_id == 101,
                        TeamEmailMapping.email == "newuser@example.com",
                    )
                )
                self.assertEqual(mapping_result.scalar_one(), "invited")
                code = (await session2.execute(
                    select(RedemptionCode).where(RedemptionCode.code == "ADMIN-STANDARD-0001")
                )).scalar_one()
                record = (await session2.execute(
                    select(RedemptionRecord).where(RedemptionRecord.code == code.code)
                )).scalar_one()
                self.assertEqual(code.status, "used")
                self.assertEqual(code.used_team_id, 101)
                self.assertEqual(record.email, "newuser@example.com")

    async def test_admin_can_invite_premium_member_without_using_standard_capacity(self):
        await self._seed_team(current_members=5, max_members=5, status="full")
        await self._seed_code("ADMIN-PREMIUM-0001", seat_type="premium")
        team_service = TeamService()
        captured = []

        async def stub_sync(team_id, db_session, force_refresh=False):
            return {"success": True, "member_emails": [], "error": None}

        async def stub_send_invite(*args, **kwargs):
            captured.append(kwargs.get("seat_type"))
            return {"success": True, "data": {"account_invites": [{"id": "invite-premium"}]}}

        async def stub_bg_verify(*args, **kwargs):
            return None

        async with self.session_factory() as session:
            session.add(TeamSeatPool(
                team_id=101,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=1,
                remote_member_count=0,
                reserved_count=0,
                enabled=True,
                limit_source="manual",
            ))
            await session.commit()
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "send_invite", new=stub_send_invite), \
                 patch.object(team_service, "_background_verify_admin_invite", new=stub_bg_verify):
                result = await team_service.add_team_member(
                    101,
                    "premium-admin@example.com",
                    session,
                    redemption_code="ADMIN-PREMIUM-0001",
                )

            self.assertTrue(result["success"], result)
            self.assertEqual(captured, ["prolite"])
            team = await session.get(Team, 101)
            pool = (await session.execute(select(TeamSeatPool))).scalar_one()
            mapping = (await session.execute(select(TeamEmailMapping))).scalar_one()
            self.assertEqual(team.current_members, 5)
            self.assertEqual((pool.remote_member_count, pool.reserved_count), (1, 0))
            self.assertEqual(mapping.seat_type, "prolite")

    async def test_failed_admin_premium_invite_releases_premium_reservation(self):
        await self._seed_team(current_members=5, max_members=5, status="full")
        await self._seed_code("ADMIN-PREMIUM-FAIL", seat_type="premium")
        team_service = TeamService()

        async def stub_sync(*args, **kwargs):
            return {"success": True, "member_emails": [], "error": None}

        async def stub_send_invite(*args, **kwargs):
            return {"success": False, "error": "temporary invite failure", "error_code": None}

        async with self.session_factory() as session:
            session.add(TeamSeatPool(
                team_id=101,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=1,
                remote_member_count=0,
                reserved_count=0,
                enabled=True,
                limit_source="manual",
            ))
            await session.commit()
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "send_invite", new=stub_send_invite):
                result = await team_service.add_team_member(
                    101,
                    "failed-premium@example.com",
                    session,
                    redemption_code="ADMIN-PREMIUM-FAIL",
                )

            self.assertFalse(result["success"])
            pool = (await session.execute(select(TeamSeatPool))).scalar_one()
            self.assertEqual((pool.remote_member_count, pool.reserved_count), (0, 0))

    async def test_existing_member_can_switch_premium_and_back_to_standard(self):
        await self._seed_team(current_members=1, max_members=2, status="active")
        team_service = TeamService()
        official_type = {"value": "default"}
        api_targets = []

        async def stub_members(team_id, db_session):
            return {
                "success": True,
                "members": [{
                    "user_id": "user-switch",
                    "email": "switch@example.com",
                    "status": "joined",
                    "seat_type": "premium" if official_type["value"] == "prolite" else "standard",
                    "provider_seat_type": official_type["value"],
                }],
                "error": None,
            }

        async def stub_update(*args, **kwargs):
            target = args[3]
            api_targets.append(target)
            official_type["value"] = target
            return {"success": True, "data": {}}

        async def stub_sync(*args, **kwargs):
            return {"success": True, "member_emails": ["switch@example.com"]}

        async with self.session_factory() as session:
            session.add(TeamSeatPool(
                team_id=101,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=1,
                remote_member_count=0,
                reserved_count=0,
                enabled=True,
                limit_source="manual",
            ))
            session.add(TeamEmailMapping(
                team_id=101,
                email="switch@example.com",
                status="joined",
                source="sync",
                seat_type="default",
            ))
            session.add(RedemptionCode(code="SWITCH-SEAT-0001", status="used", seat_type="standard"))
            await session.flush()
            session.add(RedemptionRecord(
                email="switch@example.com",
                code="SWITCH-SEAT-0001",
                team_id=101,
                account_id="acct-bulk",
                status="active",
                seat_type="standard",
            ))
            await session.commit()

            with patch.object(team_service, "get_team_members", new=stub_members), \
                 patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "update_member_seat_type", new=stub_update), \
                 patch.object(team_service, "sync_team_info", new=stub_sync):
                to_premium = await team_service.update_team_member_seat_type(
                    101, "user-switch", "premium", session, email="switch@example.com"
                )
                self.assertTrue(to_premium["success"], to_premium)
                to_standard = await team_service.update_team_member_seat_type(
                    101, "user-switch", "standard", session, email="switch@example.com"
                )
                self.assertTrue(to_standard["success"], to_standard)

            self.assertEqual(api_targets, ["prolite", "default"])
            team = await session.get(Team, 101)
            pool = (await session.execute(select(TeamSeatPool))).scalar_one()
            mapping = (await session.execute(select(TeamEmailMapping))).scalar_one()
            record = (await session.execute(select(RedemptionRecord))).scalar_one()
            self.assertEqual(team.current_members, 1)
            self.assertEqual((pool.remote_member_count, pool.reserved_count), (0, 0))
            self.assertEqual(mapping.seat_type, "default")
            self.assertEqual(record.seat_type, "standard")

    async def test_add_team_member_does_not_double_count_existing_active_mapping(self):
        await self._seed_team(current_members=2, max_members=5)
        await self._seed_code("ADMIN-PENDING-0001")
        team_service = TeamService()

        async def stub_sync(team_id, db_session, force_refresh=False):
            return {
                "success": True,
                "message": "ok",
                "member_emails": ["existing@example.com"],
                "error": None,
            }

        async def stub_ensure_token(*args, **kwargs):
            return "access-token"

        async def stub_send_invite(*args, **kwargs):
            return {
                "success": True,
                "data": {"account_invites": [{"email_address": "pending@example.com"}]},
                "error": None,
            }

        async def stub_reset(*args, **kwargs):
            return None

        async def stub_bg_verify(*args, **kwargs):
            return None

        async with self.session_factory() as session:
            await team_service.upsert_team_email_mapping(
                team_id=101,
                email="pending@example.com",
                status="invited",
                db_session=session,
                source="admin_add",
                is_admin_invited=True,
            )
            await session.commit()

            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "ensure_access_token", new=stub_ensure_token), \
                 patch.object(team_service.chatgpt_service, "send_invite", new=stub_send_invite), \
                 patch.object(team_service, "_reset_error_status", new=stub_reset), \
                 patch.object(team_service, "_background_verify_admin_invite", new=stub_bg_verify):
                result = await team_service.add_team_member(
                    101, "pending@example.com", session, redemption_code="ADMIN-PENDING-0001"
                )

        self.assertTrue(result["success"])
        async with self.session_factory() as session2:
            team = await session2.get(Team, 101)
            self.assertEqual(team.current_members, 2)
            self.assertEqual(team.status, "active")

    async def test_add_team_member_marks_full_when_last_seat_is_invited(self):
        await self._seed_team(current_members=5, max_members=6)
        await self._seed_code("ADMIN-LAST-SEAT")
        team_service = TeamService()

        async def stub_sync(team_id, db_session, force_refresh=False):
            return {
                "success": True,
                "message": "ok",
                "member_emails": ["existing@example.com"],
                "error": None,
            }

        async def stub_ensure_token(*args, **kwargs):
            return "access-token"

        async def stub_send_invite(*args, **kwargs):
            return {
                "success": True,
                "data": {"account_invites": [{"email_address": "last-seat@example.com"}]},
                "error": None,
            }

        async def stub_reset(*args, **kwargs):
            return None

        async def stub_bg_verify(*args, **kwargs):
            return None

        async with self.session_factory() as session:
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "ensure_access_token", new=stub_ensure_token), \
                 patch.object(team_service.chatgpt_service, "send_invite", new=stub_send_invite), \
                 patch.object(team_service, "_reset_error_status", new=stub_reset), \
                 patch.object(team_service, "_background_verify_admin_invite", new=stub_bg_verify):
                result = await team_service.add_team_member(
                    101, "last-seat@example.com", session, redemption_code="ADMIN-LAST-SEAT"
                )

        self.assertTrue(result["success"])
        async with self.session_factory() as session2:
            team = await session2.get(Team, 101)
            self.assertEqual(team.current_members, 6)
            self.assertEqual(team.status, "full")

    async def test_admin_remove_revokes_record_without_reissuing_consumed_agent_code(self):
        await self._seed_team(current_members=2, max_members=5)
        used_at = get_now() - timedelta(hours=1)
        async with self.session_factory() as session:
            agent = Account(
                username="revoke-sync-agent",
                email="revoke-sync-agent@example.com",
                password_hash="not-used",
                role="agent",
                status="active",
            )
            product = CardProduct(
                sku="REVOKE-SYNC-SKU",
                name="Revoke sync product",
                standard_price=500,
                status="active",
            )
            session.add_all([agent, product])
            await session.flush()
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="revoke-sync-order",
                status="paid",
                total_amount=500,
            )
            session.add(order)
            await session.flush()
            order_item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=500,
                acquisition_price_snapshot=500,
                unit_price=500,
                line_total=500,
            )
            session.add(order_item)
            await session.flush()
            code = RedemptionCode(
                code="ADMIN-REVOKE-0001",
                status="used",
                pool_type="normal",
                seat_type="standard",
                used_by_email="removed@example.com",
                used_team_id=101,
                used_at=used_at,
                valid_hours_after_redeem=12,
                valid_until_at=used_at + timedelta(hours=12),
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=order_item.id,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=used_at,
            )
            record = RedemptionRecord(
                email="removed@example.com",
                code=code.code,
                team_id=101,
                account_id="acct-bulk",
                redeemed_at=used_at,
                status="active",
                seat_type="standard",
            )
            session.add_all([record, allocation])
            await session.commit()

            result = await RedemptionService().revoke_team_email_records(
                session,
                101,
                "removed@example.com",
                reason="admin_member_removed",
            )
            await session.commit()

            await session.refresh(code)
            await session.refresh(record)
            await session.refresh(allocation)
            self.assertEqual(result["revoked_records"], 1)
            self.assertEqual(result["restored_codes"], 0)
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "admin_member_removed")
            self.assertEqual(code.status, "used")
            self.assertEqual(code.used_by_email, "removed@example.com")
            self.assertEqual(code.used_team_id, 101)
            self.assertEqual(code.used_at, used_at)
            self.assertEqual(code.valid_until_at, used_at + timedelta(hours=12))
            self.assertEqual(allocation.status, "redeemed")
            self.assertEqual(allocation.redeemed_at, used_at)

    async def test_sync_corrects_record_to_only_joined_team_without_resetting_time(self):
        await self._seed_team(current_members=1, max_members=5)
        redeemed_at = get_now() - timedelta(hours=2)
        valid_until = redeemed_at + timedelta(hours=12)
        async with self.session_factory() as session:
            target = Team(
                id=102,
                email="target-owner@example.com",
                access_token_encrypted="token-2",
                account_id="acct-target",
                team_name="Target Team",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="REBIND-CODE-0001",
                status="used",
                pool_type="normal",
                seat_type="standard",
                used_by_email="moved@example.com",
                used_team_id=101,
                used_at=redeemed_at,
                valid_hours_after_redeem=12,
                valid_until_at=valid_until,
            )
            session.add_all([target, code])
            await session.flush()
            record = RedemptionRecord(
                email="moved@example.com",
                code=code.code,
                team_id=101,
                account_id="acct-bulk",
                redeemed_at=redeemed_at,
                status="active",
                seat_type="standard",
            )
            session.add_all([
                record,
                TeamEmailMapping(
                    team_id=101,
                    email="moved@example.com",
                    status="removed",
                    source="sync",
                ),
                TeamEmailMapping(
                    team_id=102,
                    email="moved@example.com",
                    status="joined",
                    source="sync",
                ),
            ])
            await session.commit()

            changed = await TeamService()._reconcile_redemption_binding_for_email(
                "moved@example.com",
                session,
            )
            await session.commit()

            await session.refresh(code)
            await session.refresh(record)
            self.assertTrue(changed)
            self.assertEqual(record.team_id, 102)
            self.assertEqual(record.account_id, "acct-target")
            self.assertEqual(code.used_team_id, 102)
            self.assertEqual(code.used_at, redeemed_at)
            self.assertEqual(code.valid_until_at, valid_until)

    async def test_background_verify_admin_invite_does_not_flip_team_to_error(self):
        """后台校验失败时不应再把 Team 标记为 error。

        之前的实现：邀请发出后同步轮询 3x，15s 内看不到邮箱就 _handle_api_error(ghost_success)
        把 Team 翻成 error，导致用户报告的"team 变异常、刷新后又变可用"问题。
        新实现：60s 窗口 + 仅记录日志，不翻状态。
        """
        await self._seed_team(current_members=1, max_members=5)
        team_service = TeamService()

        async def stub_sync(team_id, db_session, force_refresh=False):
            return {
                "success": True,
                "message": "ok",
                # 永远没有该邮箱，模拟 OpenAI 列表始终延迟
                "member_emails": ["existing@example.com"],
                "error": None,
            }

        # 把校验窗口压缩到接近 0，避免测试等 60s
        with patch.object(team_service, "sync_team_info", new=stub_sync), \
             patch.object(team_service, "_ADMIN_INVITE_VERIFY_ATTEMPTS", 2), \
             patch.object(team_service, "_ADMIN_INVITE_VERIFY_INTERVAL_SECONDS", 0):
            await team_service._background_verify_admin_invite(101, "missing@example.com")

        # 关键断言：Team 没被翻成 error
        async with self.session_factory() as session:
            team = await session.get(Team, 101)
            self.assertEqual(
                team.status,
                "active",
                f"后台校验未见邮箱时不应把 Team 翻成 error，实际 status={team.status}",
            )

    async def test_add_team_members_stops_after_fatal_error(self):
        await self._seed_team(current_members=1, max_members=5)
        team_service = TeamService()
        invited_calls = []

        async def stub_sync(team_id, db_session, force_refresh=False):
            team = await db_session.get(Team, team_id)
            return {
                "success": True,
                "message": f"同步成功,当前成员数: {team.current_members}",
                "member_emails": [],
                "error": None,
            }

        async def stub_add_member(team_id, email, db_session, redemption_code=None):
            invited_calls.append(email)
            if email == "fatal@example.com":
                return {
                    "success": False,
                    "message": None,
                    "error": "Token 已失效 (token_invalidated)",
                    "error_code": "token_invalidated",
                    "status": "failed",
                    "email": email,
                }
            return {
                "success": True,
                "message": f"邀请已发送到 {email}",
                "error": None,
                "status": "invited",
                "email": email,
            }

        async with self.session_factory() as session:
            with patch.object(team_service, "sync_team_info", new=stub_sync), \
                 patch.object(team_service, "add_team_member", new=stub_add_member):
                result = await team_service.add_team_members(
                    101,
                    ["first@example.com", "fatal@example.com", "later@example.com"],
                    session,
                    redemption_codes=["CODE-FIRST", "CODE-FATAL", "CODE-LATER"],
                )

            self.assertTrue(result["success"])
            self.assertTrue(result["partial_success"])
            self.assertEqual(invited_calls, ["first@example.com", "fatal@example.com"])
            self.assertEqual(result["summary"]["invited"], 1)
            self.assertEqual(result["summary"]["failed"], 1)
            self.assertEqual(result["summary"]["not_processed"], 1)
            self.assertEqual(result["results"][-1]["status"], "not_processed")


class RedeemFlowServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(__import__("sqlalchemy").text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _seed_basic_data(self):
        async with self.session_factory() as session:
            team_1 = Team(
                id=1,
                email="owner-1@example.com",
                access_token_encrypted="token-1",
                account_id="acct-1",
                team_name="Team 1",
                current_members=3,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            team_2 = Team(
                id=2,
                email="owner-2@example.com",
                access_token_encrypted="token-2",
                account_id="acct-2",
                team_name="Team 2",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="TEST-CODE-0001",
                status="unused",
                pool_type="normal",
                reusable_by_seat=False,
            )
            session.add_all([team_1, team_2, code])
            await session.commit()

    async def _seed_warranty_routing_data(self):
        async with self.session_factory() as session:
            warranty_team = Team(
                id=11,
                email="warranty-owner@example.com",
                access_token_encrypted="token-11",
                account_id="acct-11",
                team_name="Warranty Team",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=True,
            )
            normal_team = Team(
                id=12,
                email="normal-owner@example.com",
                access_token_encrypted="token-12",
                account_id="acct-12",
                team_name="Normal Team",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            )
            warranty_code = RedemptionCode(
                code="WARRANTY-CODE-0001",
                status="unused",
                pool_type="normal",
                has_warranty=True,
                warranty_days=30,
                reusable_by_seat=False,
            )
            normal_code = RedemptionCode(
                code="NORMAL-CODE-0001",
                status="unused",
                pool_type="normal",
                has_warranty=False,
                reusable_by_seat=False,
            )
            session.add_all([warranty_team, normal_team, warranty_code, normal_code])
            await session.commit()

    @staticmethod
    def _close_coro(coro):
        coro.close()
        return None

    @staticmethod
    async def _noop_async(*args, **kwargs):
        return None

    @staticmethod
    async def _return_token(*args, **kwargs):
        return "token"

    @staticmethod
    async def _stub_account_info_success(*args, **kwargs):
        return {
            "success": True,
            "accounts": [{
                "account_id": "acct-64",
                "name": "Floor Team",
                "plan_type": "team",
                "subscription_plan": "chatgpt-team",
                "has_active_subscription": True,
                "expires_at": None,
                "account_user_role": "account-owner",
            }],
        }

    @staticmethod
    async def _stub_members_four(*args, **kwargs):
        return {
            "success": True,
            "total": 4,
            "members": [
                {"email": "one@example.com"},
                {"email": "two@example.com"},
                {"email": "three@example.com"},
                {"email": "four@example.com"},
            ],
        }

    @staticmethod
    async def _stub_empty_invites(*args, **kwargs):
        return {
            "success": True,
            "total": 0,
            "items": [],
        }

    @staticmethod
    async def _stub_account_settings_success(*args, **kwargs):
        return {
            "success": True,
            "data": {"beta_settings": {}},
        }

    async def test_auto_select_prefers_team_with_most_available_seats(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.team_service = StubTeamService()
        async with self.session_factory() as session:
            team_1 = await session.get(Team, 1)
            team_2 = await session.get(Team, 2)
            team_1.current_members = 5
            team_2.current_members = 1
            await session.commit()
            result = await service.select_team_auto(session, email="new@example.com", warranty_required=False)
        self.assertTrue(result["success"])
        self.assertEqual(result["team_id"], 2)

    async def test_auto_select_skips_expired_team_even_if_status_is_stale(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.team_service = StubTeamService()
        async with self.session_factory() as session:
            team_1 = await session.get(Team, 1)
            team_2 = await session.get(Team, 2)
            team_1.current_members = 0
            team_1.expires_at = get_now() - timedelta(seconds=1)
            team_1.status = "active"
            team_2.current_members = 1
            await session.commit()
            result = await service.select_team_auto(
                session,
                email="new@example.com",
                warranty_required=False,
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["team_id"], 2)

    async def test_auto_select_rotates_equal_capacity_teams_by_last_redemption(self):
        async with self.session_factory() as session:
            teams = [
                Team(
                    id=31,
                    email="owner-31@example.com",
                    access_token_encrypted="token-31",
                    account_id="org-workspace-31",
                    team_name="Team 31",
                    current_members=1,
                    max_members=6,
                    status="active",
                    pool_type="normal",
                ),
                Team(
                    id=32,
                    email="owner-32@example.com",
                    access_token_encrypted="token-32",
                    account_id="org-workspace-32",
                    team_name="Team 32",
                    current_members=1,
                    max_members=6,
                    status="active",
                    pool_type="normal",
                ),
            ]
            session.add_all(teams)
            session.add(
                RedemptionCode(
                    code="OLD-CODE",
                    status="used",
                    pool_type="normal",
                )
            )
            session.add(
                RedemptionRecord(
                    email="member@example.com",
                    code="OLD-CODE",
                    team_id=31,
                    account_id="org-workspace-31",
                    status="active",
                    redeemed_at=get_now() - timedelta(minutes=1),
                )
            )
            await session.commit()

            service = RedeemFlowService()
            result = await service.select_team_auto(
                session,
                email="new-member@example.com",
                warranty_required=False,
            )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_id"], 32)

    async def test_auto_select_skips_team_where_user_already_exists(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService(
            active_team_ids_by_email={"user@example.com": [1]}
        )
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-2": [{"success": True, "data": {"account_invites": [{"email": "user@example.com"}]}}],
            }
        )

        async with self.session_factory() as session:
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 2)
            self.assertEqual(result["team_info"]["redeemed_email"], "user@example.com")
            self.assertEqual(result["team_info"]["seat_type"], "standard")
            self.assertEqual(result["team_info"]["seat_type_label"], "标准席位")
            self.assertEqual(service.chatgpt_service.invite_seat_types, ["default"])
            self.assertEqual(service.team_service.mapping_updates[-1][-1], "default")

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.status, "used")
            self.assertEqual(code.used_team_id, 2)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].team_id, 2)

    async def test_premium_auto_redeem_selects_pool_and_invites_prolite(self):
        async with self.session_factory() as session:
            session.add(Team(
                id=70,
                email="premium-owner@example.com",
                access_token_encrypted="token-70",
                account_id="acct-premium-70",
                team_name="Premium Team",
                current_members=1,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            session.add(TeamSeatPool(
                team_id=70,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=1,
                remote_member_count=0,
                reserved_count=0,
                enabled=True,
                limit_source="manual",
            ))
            session.add(RedemptionCode(
                code="PREMIUM-AUTO-0001",
                status="unused",
                seat_type="premium",
                pool_type="normal",
                has_warranty=False,
                valid_hours_after_redeem=12,
            ))
            await session.commit()

            service = RedeemFlowService()
            chatgpt = StubChatGPTService({})
            service.chatgpt_service = chatgpt
            service.team_service.ensure_access_token = self._return_token
            live = AsyncMock(return_value={"capacity": {
                "prolite": {"paid": 1, "occupied": 0, "available": 1, "held": 0}}})
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro), \
                 patch("app.register.workspace_allocation.live_snapshot", live):
                result = await service.redeem_and_join_team(
                    email="premium-buyer@example.com",
                    code="PREMIUM-AUTO-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"], result)
            self.assertEqual(result["team_info"]["redeemed_email"], "premium-buyer@example.com")
            self.assertEqual(result["team_info"]["seat_type"], "premium")
            self.assertEqual(result["team_info"]["seat_type_label"], "高级席位")
            self.assertEqual(chatgpt.invite_seat_types, ["prolite"])
            live.assert_awaited_once()
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "PREMIUM-AUTO-0001")
            )).scalar_one()
            record = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == code.code)
            )).scalar_one()
            pool = (await session.execute(
                select(TeamSeatPool).where(TeamSeatPool.team_id == 70)
            )).scalar_one()
            mapping = (await session.execute(
                select(TeamEmailMapping).where(TeamEmailMapping.team_id == 70)
            )).scalar_one()
            self.assertEqual(code.status, "used")
            self.assertIsNotNone(code.valid_until_at)
            self.assertIsNone(code.redeeming_token)
            self.assertEqual(record.seat_type, "premium")
            self.assertEqual(mapping.seat_type, "prolite")
            self.assertEqual(pool.remote_member_count, 1)
            self.assertEqual(pool.reserved_count, 0)

    async def test_premium_auto_select_explains_when_paid_orders_own_empty_seats(self):
        async with self.session_factory() as session:
            session.add(Team(
                id=71,
                email="reserved-premium-owner@example.com",
                access_token_encrypted="token-71",
                account_id="acct-premium-71",
                team_name="Reserved Premium Team",
                current_members=2,
                reserved_members=0,
                max_members=2,
                status="full",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            session.add(TeamSeatPool(
                team_id=71,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=5,
                remote_member_count=3,
                reserved_count=2,
                enabled=True,
                limit_source="manual",
            ))
            await session.commit()

            result = await RedeemFlowService().select_team_auto(
                session,
                email="unreserved-code@example.com",
                warranty_required=False,
                seat_type="premium",
            )

        self.assertFalse(result["success"])
        self.assertIsNone(result["team_id"])
        self.assertIn("已付款订单卡锁定", result["error"])

    async def test_database_claim_blocks_other_process_and_is_owner_scoped(self):
        async with self.session_factory() as seed:
            seed.add(RedemptionCode(code="CLAIM-CODE-0001", status="unused"))
            await seed.commit()

        service = RedeemFlowService()
        async with self.session_factory() as first, self.session_factory() as second:
            self.assertTrue(await service._claim_redemption_code(first, "CLAIM-CODE-0001", "owner-one"))
            await first.commit()
            self.assertFalse(await service._claim_redemption_code(second, "CLAIM-CODE-0001", "owner-two"))
            await second.rollback()

            await service._release_redemption_claim(second, "CLAIM-CODE-0001", "wrong-owner")
            await second.commit()
            claimed = await second.get(RedemptionCode, 1)
            self.assertEqual(claimed.redeeming_token, "owner-one")

            await service._release_redemption_claim(first, "CLAIM-CODE-0001", "owner-one")
            await first.commit()
            self.assertTrue(await service._claim_redemption_code(second, "CLAIM-CODE-0001", "owner-two"))
            await second.rollback()

    async def test_redeem_success_returns_three_times_remaining_and_timezone(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService({
            "acct-1": [{"success": True, "data": {"account_invites": [{"email": "timer@example.com"}]}}]
        })

        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            team.expires_at = get_now() + timedelta(days=10)
            code = await session.get(RedemptionCode, 1)
            code.expires_at = get_now() + timedelta(days=2)
            code.valid_hours_after_redeem = 48
            await session.commit()

            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="timer@example.com",
                    code="TEST-CODE-0001",
                    team_id=1,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["timezone"], "Asia/Shanghai")
            self.assertIn("+08:00", result["team_expires_at"])
            self.assertIn("+08:00", result["code_redeem_deadline"])
            self.assertIn("+08:00", result["code_valid_until"])
            self.assertGreater(result["remaining_seconds"], 47 * 3600)
            self.assertLessEqual(result["remaining_seconds"], 48 * 3600)
            self.assertEqual(result["team_info"]["timezone"], "Asia/Shanghai")
            self.assertEqual(result["team_info"]["code_valid_until"], result["code_valid_until"])
            self.assertTrue(result["status_token"])
            payload = service.parse_status_token(result["status_token"])
            self.assertEqual(payload["team_id"], 1)
            self.assertEqual(payload["email"], "timer@example.com")

    async def test_order_reserved_card_can_redeem_before_timer_starts(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService({
            "acct-1": [{"success": True, "data": {"account_invites": [{"email": "buffer@example.com"}]}}]
        })
        timer_start = get_now() + timedelta(minutes=30)
        release_at = timer_start + timedelta(hours=4)
        reservation = SimpleNamespace(
            status="reserved",
            available_at=timer_start,
            expires_at=release_at,
            team_id=1,
        )

        async with self.session_factory() as session:
            code = await session.get(RedemptionCode, 1)
            code.available_at = timer_start
            code.absolute_expires_at = release_at
            code.valid_hours_after_redeem = 4
            await session.commit()

            validation = await RedemptionService().validate_code("TEST-CODE-0001", session)
            self.assertTrue(validation["valid"], validation)

            with (
                patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro),
                patch.object(
                    seat_inventory_service,
                    "reservation_for_code",
                    new=AsyncMock(return_value=reservation),
                ),
                patch.object(
                    seat_inventory_service,
                    "consume_reservation",
                    new=AsyncMock(),
                ),
            ):
                result = await service.redeem_and_join_team(
                    email="buffer@example.com",
                    code="TEST-CODE-0001",
                    team_id=1,
                    db_session=session,
                )

            self.assertTrue(result["success"], result)
            await session.refresh(code)
            self.assertEqual(code.valid_until_at, release_at)

    async def test_order_reserved_domain_restriction_releases_code_claim(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService(seat_type="premium")
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService({
            "acct-1": [{
                "success": False,
                "status_code": 401,
                "error": "Invitations are restricted to only emails from verified domains.",
            }],
        })
        reservation = SimpleNamespace(
            status="reserved",
            available_at=get_now(),
            expires_at=get_now() + timedelta(hours=4),
            team_id=1,
            seat_type="premium",
        )

        async with self.session_factory() as session:
            session.add(TeamSeatPool(
                team_id=1,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=2,
                remote_member_count=0,
                reserved_count=1,
                enabled=True,
                limit_source="manual",
            ))
            code = await session.get(RedemptionCode, 1)
            code.seat_type = "premium"
            await session.commit()

            with patch.object(
                seat_inventory_service,
                "reservation_for_code",
                new=AsyncMock(return_value=reservation),
            ), patch("app.register.workspace_allocation.live_snapshot", AsyncMock(return_value={
                "capacity": {"prolite": {"paid": 2, "occupied": 0, "available": 2, "held": 0}},
            })) as live:
                result = await service.redeem_and_join_team(
                    email="outside@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertFalse(result["success"])
            self.assertIn("禁止外部域名邀请", result["error"])
            self.assertEqual(service.chatgpt_service.invite_seat_types, ["prolite"])
            live.assert_awaited_once()
            await session.refresh(code)
            self.assertEqual(code.status, "unused")
            self.assertIsNone(code.redeeming_at)
            self.assertIsNone(code.redeeming_token)

    async def test_warranty_hours_drive_success_page_code_expiry(self):
        await self._seed_warranty_routing_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService(has_warranty=True)
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService({
            "acct-11": [{"success": True, "data": {"account_invites": [{"email": "warranty-timer@example.com"}]}}]
        })

        async with self.session_factory() as session:
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-CODE-0001")
            )).scalar_one()
            code.warranty_hours = 2
            await session.commit()

            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="warranty-timer@example.com",
                    code="WARRANTY-CODE-0001",
                    team_id=11,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertIsNotNone(result["code_valid_until"])
            self.assertGreater(result["remaining_seconds"], 60 * 60)
            self.assertLessEqual(result["remaining_seconds"], 2 * 60 * 60)
            await session.refresh(code)
            self.assertEqual(result["code_valid_until"], service._to_timezone_iso(code.warranty_expires_at))

    async def test_get_all_teams_includes_warranty_seat_flag(self):
        await self._seed_warranty_routing_data()
        team_service = TeamService()

        async with self.session_factory() as session:
            result = await team_service.get_all_teams(session, per_page=20, pool_type="normal")

        self.assertTrue(result["success"])
        team_flags = {team["id"]: team["warranty_seat_enabled"] for team in result["teams"]}
        self.assertTrue(team_flags[11])
        self.assertFalse(team_flags[12])

    async def test_set_warranty_seat_enabled_updates_team_flag(self):
        await self._seed_warranty_routing_data()
        team_service = TeamService()

        async with self.session_factory() as session:
            result = await team_service.set_warranty_seat_enabled(12, True, session)
            self.assertTrue(result["success"])
            refreshed_team = await session.get(Team, 12)
            self.assertTrue(refreshed_team.warranty_seat_enabled)

    async def test_verify_code_only_returns_warranty_teams_for_warranty_code(self):
        await self._seed_warranty_routing_data()
        service = RedeemFlowService()

        async with self.session_factory() as session:
            result = await service.verify_code_and_get_teams("WARRANTY-CODE-0001", session)

        self.assertTrue(result["success"])
        self.assertTrue(result["valid"])
        self.assertEqual([team["id"] for team in result["teams"]], [11])

    async def test_verify_code_only_returns_non_warranty_teams_for_normal_code(self):
        await self._seed_warranty_routing_data()
        service = RedeemFlowService()

        async with self.session_factory() as session:
            result = await service.verify_code_and_get_teams("NORMAL-CODE-0001", session)

        self.assertTrue(result["success"])
        self.assertTrue(result["valid"])
        self.assertEqual([team["id"] for team in result["teams"]], [12])

    async def test_verify_order_reserved_premium_code_returns_bound_full_team(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService(seat_type="premium")
        reservation = SimpleNamespace(
            status="reserved",
            expires_at=get_now() + timedelta(hours=4),
            team_id=1,
            seat_type="premium",
        )

        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            team.current_members = team.max_members
            team.status = "full"
            session.add(TeamSeatPool(
                team_id=1,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=5,
                remote_member_count=4,
                reserved_count=1,
                enabled=True,
                limit_source="manual",
            ))
            await session.commit()

            with patch.object(
                seat_inventory_service,
                "reservation_for_code",
                new=AsyncMock(return_value=reservation),
            ):
                result = await service.verify_code_and_get_teams(
                    "TEST-CODE-0001", session,
                )

        self.assertTrue(result["success"])
        self.assertTrue(result["valid"])
        self.assertEqual([team["id"] for team in result["teams"]], [1])
        self.assertEqual(result["teams"][0]["seat_type"], "premium")

    async def test_verify_order_reserved_code_reports_delinquent_team_without_expiring_code(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService(seat_type="premium")
        reservation = SimpleNamespace(
            status="reserved",
            expires_at=get_now() + timedelta(hours=4),
            team_id=1,
            seat_type="premium",
        )

        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            team.status = "delinquent"
            await session.commit()

            with patch.object(
                seat_inventory_service,
                "reservation_for_code",
                new=AsyncMock(return_value=reservation),
            ):
                result = await service.verify_code_and_get_teams(
                    "TEST-CODE-0001", session,
                )

            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "TEST-CODE-0001")
            )).scalar_one()

        self.assertFalse(result["success"])
        self.assertTrue(result["valid"])
        self.assertIn("订阅欠费", result["error"])
        self.assertNotIn("过期", result["error"])
        self.assertEqual(code.status, "unused")

    async def test_auto_select_routes_warranty_code_to_warranty_team(self):
        await self._seed_warranty_routing_data()
        service = RedeemFlowService()
        service.chatgpt_service = StubChatGPTService(
            {"acct-11": [{"success": True, "data": {"account_invites": [{"email": "warranty-user@example.com"}]}}]}
        )

        async with self.session_factory() as session:
            with patch.object(service.team_service, "ensure_access_token", new=self._return_token), \
                 patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="warranty-user@example.com",
                    code="WARRANTY-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 11)

            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-CODE-0001")
            )).scalar_one()
            self.assertEqual(code.used_team_id, 11)

    async def test_manual_team_selection_rejects_mismatched_warranty_mode_without_consuming_code(self):
        await self._seed_warranty_routing_data()
        service = RedeemFlowService()
        service.chatgpt_service = StubChatGPTService({})

        async with self.session_factory() as session:
            with patch.object(service.team_service, "ensure_access_token", new=self._return_token):
                result = await service.redeem_and_join_team(
                    email="wrong-target@example.com",
                    code="WARRANTY-CODE-0001",
                    team_id=12,
                    db_session=session,
                )

            self.assertFalse(result["success"])
            self.assertIn("仅可加入已开启质保的 Team", result["error"])

            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-CODE-0001")
            )).scalar_one()
            self.assertEqual(code.status, "unused")
            self.assertIsNone(code.used_team_id)

            team = await session.get(Team, 12)
            self.assertEqual(team.current_members, 1)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(records, [])

    async def test_sync_reconcile_removes_mapping_after_three_misses(self):
        await self._seed_basic_data()
        team_service = TeamService.__new__(TeamService)

        async with self.session_factory() as session:
            await team_service.upsert_team_email_mapping(
                team_id=1,
                email="user@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await session.commit()

            for expected_missing_count in (1, 2):
                await team_service._reconcile_team_email_mappings(1, set(), set(), session)
                await session.commit()

                mapping = (
                    await session.execute(
                        select(TeamEmailMapping).where(
                            TeamEmailMapping.team_id == 1,
                            TeamEmailMapping.email == "user@example.com",
                        )
                    )
                ).scalar_one()
                self.assertEqual(mapping.status, "joined")
                self.assertEqual(mapping.missing_sync_count, expected_missing_count)

            await team_service._reconcile_team_email_mappings(1, set(), set(), session)
            await session.commit()

            mapping = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 1,
                        TeamEmailMapping.email == "user@example.com",
                    )
                )
            ).scalar_one()
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(mapping.missing_sync_count, 3)

    async def test_sync_reconcile_never_destroys_code_or_revokes_record(self):
        await self._seed_basic_data()
        team_service = TeamService.__new__(TeamService)

        async with self.session_factory() as session:
            code = await session.get(RedemptionCode, 1)
            code.status = "used"
            code.used_at = get_now()
            code.used_by_email = "user@example.com"
            code.used_team_id = 1
            record = RedemptionRecord(
                email="user@example.com",
                code=code.code,
                team_id=1,
                account_id="acct-1",
                status="active",
            )
            session.add(record)
            await team_service.upsert_team_email_mapping(
                team_id=1,
                email="user@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await session.commit()

            for _ in range(3):
                await team_service._reconcile_team_email_mappings(1, set(), set(), session)
                await session.commit()

            await session.refresh(code)
            await session.refresh(record)
            mapping = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 1,
                        TeamEmailMapping.email == "user@example.com",
                    )
                )
            ).scalar_one()
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(code.status, "used")
            self.assertEqual(record.status, "active")
            self.assertIsNone(record.revoke_reason)

    async def test_sync_reconcile_resets_missing_counter_when_email_returns(self):
        await self._seed_basic_data()
        team_service = TeamService.__new__(TeamService)

        async with self.session_factory() as session:
            await team_service.upsert_team_email_mapping(
                team_id=1,
                email="user@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await session.commit()

            await team_service._reconcile_team_email_mappings(1, set(), set(), session)
            await session.commit()

            await team_service._reconcile_team_email_mappings(1, {"user@example.com"}, set(), session)
            await session.commit()

            mapping = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 1,
                        TeamEmailMapping.email == "user@example.com",
                    )
                )
            ).scalar_one()
            self.assertEqual(mapping.status, "joined")
            self.assertEqual(mapping.missing_sync_count, 0)


    async def test_delete_used_normal_code_with_history_is_blocked(self):
        async with self.session_factory() as session:
            team = Team(
                id=20,
                email="normal-owner@example.com",
                access_token_encrypted="token-20",
                account_id="acct-normal",
                team_name="Normal Team",
                current_members=2,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="NORMAL-CODE-DELETE",
                status="used",
                used_by_email="user@example.com",
                used_team_id=20,
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            session.add(code)
            await session.commit()

            session.add(
                RedemptionRecord(
                    email="user@example.com",
                    code="NORMAL-CODE-DELETE",
                    team_id=20,
                    account_id="acct-normal",
                )
            )
            await session.commit()

            service = RedemptionService()
            result = await service.delete_code("NORMAL-CODE-DELETE", session)

            self.assertFalse(result["success"])
            self.assertIn("无法直接删除", result["error"])

            remaining_code = (
                await session.execute(
                    select(RedemptionCode).where(RedemptionCode.code == "NORMAL-CODE-DELETE")
                )
            ).scalar_one_or_none()
            self.assertIsNotNone(remaining_code)

    async def test_delete_expired_normal_code_removes_closed_history(self):
        async with self.session_factory() as session:
            team = Team(
                id=21,
                email="expired-owner@example.com",
                access_token_encrypted="token-21",
                account_id="acct-expired",
                team_name="Expired Team",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="EXPIRED-CODE-DELETE",
                status="expired",
                used_by_email="expired@example.com",
                used_team_id=21,
                used_at=get_now() - timedelta(days=2),
                valid_until_at=get_now() - timedelta(days=1),
                valid_hours_after_redeem=24,
                pool_type="normal",
            )
            session.add(team)
            await session.commit()
            session.add(code)
            await session.commit()
            session.add(RedemptionRecord(
                email="expired@example.com",
                code=code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="expired",
                revoked_at=get_now() - timedelta(days=1),
            ))
            await session.commit()

            result = await RedemptionService().delete_code(code.code, session)

            self.assertTrue(result["success"], result)
            self.assertEqual(result["deleted_records"], 1)
            self.assertIsNone(await session.get(RedemptionCode, code.id))
            remaining = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == code.code)
            )).scalar_one_or_none()
            self.assertIsNone(remaining)

    async def test_delete_terminal_agent_order_code_archives_audit_record(self):
        async with self.session_factory() as session:
            agent = Account(
                username="archive-agent",
                email="archive-agent@example.com",
                password_hash="not-used",
                role="agent",
                status="active",
            )
            product = CardProduct(
                sku="ARCHIVE-SKU",
                name="Archive product",
                standard_price=500,
                status="active",
            )
            session.add_all([agent, product])
            await session.flush()
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="archive-order",
                status="paid",
                total_amount=500,
            )
            session.add(order)
            await session.flush()
            order_item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=500,
                acquisition_price_snapshot=500,
                unit_price=500,
                line_total=500,
            )
            session.add(order_item)
            await session.flush()
            code = RedemptionCode(
                code="AGENT-ORDER-TERMINAL",
                status="destroyed",
                pool_type="normal",
                valid_hours_after_redeem=12,
                absolute_expires_at=get_now() - timedelta(hours=1),
                valid_until_at=get_now() - timedelta(hours=1),
            )
            session.add(code)
            await session.flush()
            session.add(AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=order_item.id,
                redemption_code_id=code.id,
                status="voided",
            ))
            await session.commit()

            result = await RedemptionService().delete_code(code.code, session)

            self.assertTrue(result["success"], result)
            self.assertTrue(result["archived"])
            await session.refresh(code)
            self.assertEqual(code.pool_type, "archived")
            visible = await RedemptionService().get_all_codes(session, pool_type="normal")
            self.assertNotIn(code.code, {item["code"] for item in visible["codes"]})

    async def test_atomic_seat_reservation_prevents_over_allocation(self):
        async with self.session_factory() as session:
            team = Team(
                id=30,
                email="capacity-owner@example.com",
                access_token_encrypted="token-30",
                account_id="acct-capacity",
                team_name="Capacity Team",
                current_members=5,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

        async with self.session_factory() as session_one, self.session_factory() as session_two:
            team_service = TeamService()
            reserve_one, reserve_two = await asyncio.gather(
                team_service.reserve_seat_if_available(30, session_one, pool_type="normal"),
                team_service.reserve_seat_if_available(30, session_two, pool_type="normal"),
            )

            successes = [result for result in (reserve_one, reserve_two) if result["success"]]
            failures = [result for result in (reserve_one, reserve_two) if not result["success"]]

            self.assertEqual(len(successes), 1)
            self.assertEqual(len(failures), 1)
            self.assertIn("已满", failures[0]["error"])

            await session_one.commit()
            await session_two.rollback()

        async with self.session_factory() as verify_session:
            stored_team = await verify_session.get(Team, 30)
            self.assertIsNotNone(stored_team)
            self.assertEqual(stored_team.current_members, 6)
            self.assertEqual(stored_team.status, "full")

    async def test_locked_team_returns_conflict_without_consuming_code(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService(
            active_team_ids_by_email={"user@example.com": [1]}
        )
        service.chatgpt_service = StubChatGPTService({})

        async with self.session_factory() as session:
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=1,
                    db_session=session,
                )

            self.assertFalse(result["success"])
            self.assertIn("当前兑换码不会被消耗", result["error"])

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.status, "unused")
            self.assertIsNone(code.used_team_id)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(records, [])

            team_1 = await session.get(Team, 1)
            self.assertEqual(team_1.current_members, 3)

    async def test_auto_retry_when_invite_api_reports_user_already_in_team(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "Already in workspace"}],
                "acct-2": [{"success": True, "data": {"account_invites": [{"email": "user@example.com"}]}}],
            }
        )

        async with self.session_factory() as session:
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 2)

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.used_team_id, 2)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].team_id, 2)

    async def test_auto_retry_switches_to_next_team_when_first_is_full(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "maximum number of seats reached"}],
                "acct-2": [{"success": True, "data": {"account_invites": [{"email": "user@example.com"}]}}],
            }
        )

        async with self.session_factory() as session:
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro), \
                 patch("app.services.redeem_flow.asyncio.sleep", return_value=None):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 2)
            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.used_team_id, 2)

    async def test_auto_retry_when_invite_api_reports_team_banned(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "account deactivated", "error_code": "account_deactivated"}],
                "acct-2": [{"success": True, "data": {"account_invites": [{"email": "user@example.com"}]}}],
            }
        )

        async with self.session_factory() as session:
            # 固定本用例先命中 Team 1，验证失效后自动切到 Team 2。
            team_1 = await session.get(Team, 1)
            team_2 = await session.get(Team, 2)
            team_1.current_members = 3
            team_2.current_members = 5
            await session.commit()
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 2)

            team_1 = await session.get(Team, 1)
            self.assertEqual(team_1.status, "banned")
            self.assertEqual(team_1.current_members, 3)

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.status, "used")
            self.assertEqual(code.used_team_id, 2)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].team_id, 2)

    async def test_auto_retry_when_invite_api_reports_token_invalidated(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "token has been invalidated", "error_code": "token_invalidated"}],
                "acct-2": [{"success": True, "data": {"account_invites": [{"email": "user@example.com"}]}}],
            }
        )

        async with self.session_factory() as session:
            team_1 = await session.get(Team, 1)
            team_2 = await session.get(Team, 2)
            team_1.current_members = 3
            team_2.current_members = 5
            await session.commit()
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=None,
                    db_session=session,
                )

            self.assertTrue(result["success"])
            self.assertEqual(result["team_info"]["id"], 2)

            team_1 = await session.get(Team, 1)
            self.assertEqual(team_1.status, "banned")
            self.assertEqual(team_1.current_members, 3)

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.status, "used")
            self.assertEqual(code.used_team_id, 2)

    async def test_locked_team_banned_returns_conflict_without_consuming_code(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "account deactivated", "error_code": "account_deactivated"}],
            }
        )

        async with self.session_factory() as session:
            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=1,
                    db_session=session,
                )

            self.assertFalse(result["success"])
            self.assertIn("登录状态已失效", result["error"])

            team_1 = await session.get(Team, 1)
            self.assertEqual(team_1.status, "banned")
            self.assertEqual(team_1.current_members, 3)

            code = await session.get(RedemptionCode, 1)
            self.assertEqual(code.status, "unused")
            self.assertIsNone(code.used_team_id)

            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(records, [])

    async def test_validate_code_rejects_expired_warranty_code(self):
        async with self.session_factory() as session:
            code = RedemptionCode(
                code="WARRANTY-EXPIRED-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_at=get_now() - timedelta(days=40),
                warranty_expires_at=get_now() - timedelta(days=10),
            )
            session.add(code)
            await session.commit()

            service = RedemptionService()
            result = await service.validate_code("WARRANTY-EXPIRED-001", session)

            self.assertTrue(result["success"])
            self.assertFalse(result["valid"])
            self.assertEqual(result["reason"], "质保已过期")

            refreshed_code = (
                await session.execute(
                    select(RedemptionCode).where(RedemptionCode.code == "WARRANTY-EXPIRED-001")
                )
            ).scalar_one()
            self.assertEqual(refreshed_code.status, "expired")

    async def test_warranty_reuse_rejects_email_handoff(self):
        async with self.session_factory() as session:
            team = Team(
                id=40,
                email="owner-40@example.com",
                access_token_encrypted="token-40",
                account_id="acct-40",
                team_name="Old Team",
                current_members=6,
                max_members=6,
                status="expired",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="WARRANTY-HANDOFF-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_at=get_now() - timedelta(days=3),
                warranty_expires_at=get_now() + timedelta(days=27),
            )
            record = RedemptionRecord(
                email="buyer@example.com",
                code="WARRANTY-HANDOFF-001",
                team_id=40,
                account_id="acct-40",
                is_warranty_redemption=False,
            )
            session.add_all([team, code, record])
            await session.commit()

            service = WarrantyService()
            result = await service.validate_warranty_reuse(
                session,
                "WARRANTY-HANDOFF-001",
                "attacker@example.com",
            )

            self.assertTrue(result["success"])
            self.assertFalse(result["can_reuse"])
            self.assertIn("仅限原使用邮箱", result["reason"])

    async def test_warranty_check_keeps_record_when_sync_misses_member(self):
        async with self.session_factory() as session:
            team = Team(
                id=50,
                email="owner-50@example.com",
                access_token_encrypted="token-50",
                account_id="acct-50",
                team_name="Sync Team",
                current_members=2,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="WARRANTY-CHECK-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_at=get_now() - timedelta(days=1),
                warranty_expires_at=get_now() + timedelta(days=29),
            )
            record = RedemptionRecord(
                email="buyer@example.com",
                code="WARRANTY-CHECK-001",
                team_id=50,
                account_id="acct-50",
            )
            session.add_all([team, code, record])
            await session.commit()

            service = WarrantyService()
            service.team_service = StubTeamService(sync_results={50: [{"success": True, "member_emails": []}]})

            result = await service.check_warranty_status(
                session,
                code="WARRANTY-CHECK-001",
            )

            self.assertTrue(result["success"])
            self.assertTrue(result["has_warranty"])
            self.assertEqual(len(result["records"]), 1)
            self.assertEqual(result["records"][0]["team_status"], "suspected_inconsistent")
            self.assertIn("保留原始记录", result["message"])

            stored_records = (
                await session.execute(
                    select(RedemptionRecord).where(RedemptionRecord.code == "WARRANTY-CHECK-001")
                )
            ).scalars().all()
            self.assertEqual(len(stored_records), 1)

    async def test_warranty_reuse_allows_original_email_after_orphan_cleanup(self):
        async with self.session_factory() as session:
            team = Team(
                id=51,
                email="owner-51@example.com",
                access_token_encrypted="token-51",
                account_id="acct-51",
                team_name="Ghost Team",
                current_members=2,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            code = RedemptionCode(
                code="WARRANTY-GHOST-001",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_at=get_now() - timedelta(days=2),
                warranty_expires_at=get_now() + timedelta(days=28),
            )
            record = RedemptionRecord(
                email="buyer@example.com",
                code="WARRANTY-GHOST-001",
                team_id=51,
                account_id="acct-51",
            )
            session.add_all([team, code, record])
            await session.commit()

            service = WarrantyService()
            service.team_service = StubTeamService(sync_results={51: [{"success": True, "member_emails": []}]})

            result = await service.validate_warranty_reuse(
                session,
                "WARRANTY-GHOST-001",
                "buyer@example.com",
            )

            self.assertTrue(result["success"])
            self.assertTrue(result["can_reuse"])
            self.assertIn("已自动修复", result["reason"])

            stored_records = (
                await session.execute(
                    select(RedemptionRecord).where(RedemptionRecord.code == "WARRANTY-GHOST-001")
                )
            ).scalars().all()
            self.assertEqual(len(stored_records), 1)
            self.assertEqual(stored_records[0].status, "revoked")
            self.assertEqual(stored_records[0].revoke_reason, "orphan_sync_mismatch")
            self.assertIsNotNone(stored_records[0].revoked_at)

    async def test_seat_rolls_back_after_full_error(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService(
            {
                "acct-1": [{"success": False, "error": "maximum number of seats reached"}],
            }
        )

        async with self.session_factory() as session:
            team_1 = await session.get(Team, 1)
            team_1.current_members = 5
            team_1.max_members = 6
            await session.commit()

            with patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro):
                result = await service.redeem_and_join_team(
                    email="user@example.com",
                    code="TEST-CODE-0001",
                    team_id=1,
                    db_session=session,
                )

            self.assertFalse(result["success"])
            self.assertIn("席位已满", result["error"])

            refreshed_team = await session.get(Team, 1)
            self.assertEqual(refreshed_team.current_members, 5)
            self.assertEqual(refreshed_team.status, "active")

    async def test_full_precheck_returns_capacity_error_instead_of_missing_greenlet(self):
        await self._seed_basic_data()
        service = RedeemFlowService()
        service.redemption_service = StubRedemptionService()
        service.team_service = StubTeamService()
        service.chatgpt_service = StubChatGPTService({})
        service._precheck_team_seats = AsyncMock(return_value=6)

        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            team.current_members = 5
            team.max_members = 6
            await session.commit()

            result = await service.redeem_and_join_team(
                email="full-precheck@example.com",
                code="TEST-CODE-0001",
                team_id=1,
                db_session=session,
            )

            self.assertFalse(result["success"])
            self.assertIn("实时席位已满", result["error"])
            self.assertNotIn("greenlet_spawn", result["error"])
            self.assertEqual(service.chatgpt_service.invite_seat_types, [])

            refreshed_team = await session.get(Team, 1)
            self.assertEqual(refreshed_team.current_members, 6)
            self.assertEqual(refreshed_team.status, "full")

    async def test_sync_team_info_keeps_local_member_floor_when_remote_count_is_stale(self):
        async with self.session_factory() as session:
            team = Team(
                id=64,
                email="normal-owner-64@example.com",
                access_token_encrypted="token-64",
                account_id="acct-64",
                team_name="Floor Team",
                current_members=5,
                max_members=5,
                status="full",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            team_service = TeamService()
            await team_service.upsert_team_email_mapping(
                team_id=64,
                email="one@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await team_service.upsert_team_email_mapping(
                team_id=64,
                email="two@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await team_service.upsert_team_email_mapping(
                team_id=64,
                email="three@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await team_service.upsert_team_email_mapping(
                team_id=64,
                email="four@example.com",
                status="joined",
                db_session=session,
                source="sync",
            )
            await team_service.upsert_team_email_mapping(
                team_id=64,
                email="five@example.com",
                status="invited",
                db_session=session,
                source="redeem",
            )
            await session.commit()

            with patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "get_account_info", new=self._stub_account_info_success), \
                 patch.object(team_service.chatgpt_service, "get_members", new=self._stub_members_four), \
                 patch.object(team_service.chatgpt_service, "get_invites", new=self._stub_empty_invites), \
                 patch.object(team_service.chatgpt_service, "get_account_settings", new=self._stub_account_settings_success), \
                 patch.object(team_service, "_get_seat_metadata", new=AsyncMock(return_value={})), \
                 patch.object(team_service, "_get_usage_metadata", new=AsyncMock(return_value=None)):
                result = await team_service.sync_team_info(64, session)

            self.assertTrue(result["success"])
            self.assertEqual(result["message"], "同步成功,当前成员数: 5")

            self.assertTrue(result["success"])
            refreshed_team = await session.get(Team, 64)
            self.assertEqual(refreshed_team.current_members, 5)
            self.assertEqual(refreshed_team.status, "full")

    async def test_apply_member_count_floor_allows_count_to_fall_after_mapping_removed(self):
        async with self.session_factory() as session:
            team = Team(
                id=66,
                email="normal-owner-66@example.com",
                access_token_encrypted="token-66",
                account_id="acct-66",
                team_name="Falling Team",
                current_members=3,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            team_service = TeamService()
            await team_service.upsert_team_email_mapping(66, "one@example.com", "joined", session, source="sync")
            await team_service.upsert_team_email_mapping(66, "two@example.com", "joined", session, source="sync")
            await team_service.mark_team_email_mapping_removed(66, "three@example.com", session, source="api")
            await session.commit()

            effective_members = await team_service._apply_member_count_floor(team, 2, session)
            await session.commit()

            self.assertEqual(effective_members, 2)
            refreshed_team = await session.get(Team, 66)
            self.assertEqual(refreshed_team.current_members, 2)
            self.assertEqual(refreshed_team.status, "active")

    async def test_member_count_floor_keeps_team_active_when_premium_pool_has_space(self):
        async with self.session_factory() as session:
            team = Team(
                id=68,
                email="premium-space-owner@example.com",
                access_token_encrypted="token-68",
                account_id="acct-68",
                team_name="Premium Space Team",
                current_members=2,
                max_members=2,
                status="full",
                pool_type="normal",
            )
            session.add_all([
                team,
                TeamSeatPool(
                    team_id=68,
                    seat_type="premium",
                    provider_seat_type="prolite",
                    manual_limit=3,
                    remote_member_count=1,
                    reserved_count=0,
                    enabled=True,
                    limit_source="official",
                ),
            ])
            await session.commit()

            effective_members = await TeamService()._apply_member_count_floor(team, 2, session)
            await session.commit()

            self.assertEqual(effective_members, 2)
            self.assertEqual(team.status, "active")

    async def test_background_verify_delay_does_not_flip_team_to_error(self):
        async with self.session_factory() as session:
            session.add(Team(
                id=91,
                email="delayed-owner@example.com",
                access_token_encrypted="token-91",
                account_id="acct-91",
                team_name="Delayed Team",
                current_members=1,
                max_members=2,
                status="active",
                pool_type="normal",
            ))
            await session.commit()

        service = RedeemFlowService()
        service.team_service.sync_team_info = AsyncMock(return_value={
            "success": True,
            "member_emails": ["existing@example.com"],
            "error": None,
        })
        service.team_service._handle_api_error = AsyncMock()
        service._verify_pending[91] = {
            "delayed-user@example.com": asyncio.get_running_loop().time() - 1,
        }

        with patch("app.services.redeem_flow.AsyncSessionLocal", self.session_factory), \
             patch.object(service, "_REDEEM_VERIFY_WINDOW_SECONDS", 0), \
             patch.object(service, "_REDEEM_VERIFY_INTERVAL_SECONDS", 0):
            await service._background_verify_team(91)

        async with self.session_factory() as session:
            team = await session.get(Team, 91)
            self.assertEqual(team.status, "active")
        self.assertEqual(service.team_service.sync_team_info.await_count, 1)
        service.team_service._handle_api_error.assert_not_awaited()

    async def test_background_verify_queue_coalesces_same_team(self):
        service = RedeemFlowService()
        release = asyncio.Event()

        async def wait_for_release(team_id):
            await release.wait()

        with patch.object(service, "_background_verify_team", new=wait_for_release):
            await service._queue_background_verify(92, "one@example.com")
            first_task = service._verify_tasks[92]
            await service._queue_background_verify(92, "two@example.com")

            self.assertIs(service._verify_tasks[92], first_task)
            self.assertEqual(
                set(service._verify_pending[92]),
                {"one@example.com", "two@example.com"},
            )
            release.set()
            await first_task

    async def test_get_team_members_filters_non_pending_invites_and_joined_duplicates(self):
        async with self.session_factory() as session:
            team = Team(
                id=67,
                email="normal-owner-67@example.com",
                access_token_encrypted="token-67",
                account_id="acct-67",
                team_name="Invite Filter Team",
                current_members=3,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            team_service = TeamService()

            async def stub_members(*args, **kwargs):
                return {
                    "success": True,
                    "total": 2,
                    "members": [
                        {"id": "u1", "email": "joined@example.com", "role": "standard-user", "created_time": "2026-04-16T08:00:00"},
                        {"id": "u2", "email": "member2@example.com", "role": "standard-user", "created_time": "2026-04-16T08:05:00"},
                    ],
                }

            async def stub_invites(*args, **kwargs):
                return {
                    "success": True,
                    "total": 3,
                    "items": [
                        {"email_address": "joined@example.com", "role": "standard-user", "created_time": "2026-04-16T08:10:00", "status": 2, "state": "pending"},
                        {"email_address": "pending@example.com", "role": "standard-user", "created_time": "2026-04-16T08:15:00", "status": 2, "state": "pending"},
                        {"email_address": "accepted@example.com", "role": "standard-user", "created_time": "2026-04-16T08:20:00", "status": "accepted", "state": "accepted"},
                    ],
                }

            with patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "get_members", new=stub_members), \
                 patch.object(team_service.chatgpt_service, "get_invites", new=stub_invites):
                result = await team_service.get_team_members(67, session)

            self.assertTrue(result["success"])
            self.assertEqual(result["total"], 3)
            emails = [item["email"] for item in result["members"]]
            self.assertEqual(emails.count("joined@example.com"), 1)
            self.assertIn("pending@example.com", emails)
            self.assertNotIn("accepted@example.com", emails)

    async def test_get_team_members_fails_when_pending_invites_are_unavailable(self):
        async with self.session_factory() as session:
            team = Team(
                id=68,
                email="normal-owner-68@example.com",
                access_token_encrypted="token-68",
                account_id="acct-68",
                team_name="Incomplete Invite Team",
                current_members=2,
                max_members=6,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.commit()

            team_service = TeamService()

            async def stub_members(*args, **kwargs):
                return {
                    "success": True,
                    "total": 1,
                    "members": [{"id": "u1", "email": "joined@example.com"}],
                }

            async def stub_invites(*args, **kwargs):
                return {
                    "success": False,
                    "total": 0,
                    "items": [],
                    "error": "temporary invite endpoint failure",
                    "error_code": None,
                }

            with patch.object(team_service, "ensure_access_token", new=self._return_token), \
                 patch.object(team_service.chatgpt_service, "get_members", new=stub_members), \
                 patch.object(team_service.chatgpt_service, "get_invites", new=stub_invites), \
                 patch.object(team_service, "_handle_api_error", new=AsyncMock(return_value=False)):
                result = await team_service.get_team_members(68, session)

            self.assertFalse(result["success"])
            self.assertEqual(result["members"], [])
            self.assertIn("获取邀请列表失败", result["error"])

    async def test_remote_absent_member_closes_mapping_and_releases_count_floor(self):
        async with self.session_factory() as session:
            team = Team(
                id=69,
                email="normal-owner-69@example.com",
                access_token_encrypted="token-69",
                account_id="acct-69",
                team_name="Remote Absence Team",
                current_members=2,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            mapping = TeamEmailMapping(
                team_id=69,
                email="gone@example.com",
                status="joined",
                source="redeem",
                is_admin_invited=False,
                created_at=get_now() - timedelta(days=1),
                last_seen_at=get_now(),
            )
            session.add_all([team, mapping])
            await session.commit()

            team_service = TeamService()
            team_service.get_team_members = AsyncMock(return_value={
                "success": True,
                "members": [{
                    "user_id": "remaining-user",
                    "email": "remaining@example.com",
                    "status": "joined",
                    "seat_type": "standard",
                }],
                "total": 1,
                "error": None,
            })

            result = await team_service.remove_invite_or_member(
                69,
                "gone@example.com",
                session,
                sync_redemption_records=False,
            )

            self.assertTrue(result["success"], result)
            await session.refresh(team)
            await session.refresh(mapping)
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(mapping.source, "remote_absent")
            self.assertEqual(team.current_members, 1)

    async def test_filter_pending_invites_accepts_numeric_status_two(self):
        team_service = TeamService()

        pending_invites = team_service._filter_pending_invites(
            [
                {"email_address": "numeric@example.com", "status": 2},
                {"email_address": "string@example.com", "status": "pending"},
                {"email_address": "accepted@example.com", "status": "accepted"},
            ],
            joined_emails=set(),
        )

        emails = [item["email_address"] for item in pending_invites]
        self.assertIn("numeric@example.com", emails)
        self.assertIn("string@example.com", emails)
        self.assertNotIn("accepted@example.com", emails)

    async def test_filter_pending_invites_prefers_state_over_numeric_status(self):
        team_service = TeamService()

        pending_invites = team_service._filter_pending_invites(
            [
                {"email_address": "state-pending@example.com", "status": 2, "state": "pending"},
                {"email_address": "state-accepted@example.com", "status": 2, "state": "accepted"},
            ],
            joined_emails=set(),
        )

        emails = [item["email_address"] for item in pending_invites]
        self.assertIn("state-pending@example.com", emails)
        self.assertNotIn("state-accepted@example.com", emails)
