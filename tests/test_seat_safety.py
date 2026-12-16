"""
席位安全改造测试：真实席位上限解析 + 邀请前实时复查。

运行：项目根目录下
    .venv\Scripts\python.exe -m unittest tests.test_seat_safety -v
或全量：
    .venv\Scripts\python.exe -m unittest discover -s tests
"""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import jwt as pyjwt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Team, TeamSeatPool
from app.services.redeem_flow import RedeemFlowService
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.chatgpt import ChatGPTService
from app.utils.seat_parser import extract_max_seats_from_id_token, extract_seat_limit, extract_seats_entitled
from app.utils.quota_parser import extract_usage_limit_windows, usage_limit_summary


class SeatParserTests(unittest.TestCase):
    """seat_parser 工具函数单测。"""

    def test_extract_direct_key(self):
        self.assertEqual(extract_seat_limit({"max_seats": 5}), 5)

    def test_extract_nested_limits(self):
        payload = {"entitlement": {"limits": {"max_chatgpt_team_seats": 10}}}
        self.assertEqual(extract_seat_limit(payload), 10)

    def test_extract_from_organizations(self):
        payload = {
            "organizations": [
                {"id": "org_1", "role": "owner", "limits": {"max_team_seats": 7}},
            ]
        }
        self.assertEqual(extract_seat_limit(payload), 7)

    def test_case_insensitive(self):
        self.assertEqual(extract_seat_limit({"MAX_SEATS": 8}), 8)

    def test_ignores_non_positive_or_invalid(self):
        self.assertIsNone(extract_seat_limit({"max_seats": 0}))
        self.assertIsNone(extract_seat_limit({"seats": "abc"}))
        self.assertIsNone(extract_seat_limit({"seat_count": -1}))

    def test_missing_returns_none(self):
        self.assertIsNone(extract_seat_limit({"plan_type": "team", "name": "x"}))
        self.assertIsNone(extract_seat_limit(None))

    def test_seats_key(self):
        self.assertEqual(extract_seat_limit({"seats": 3}), 3)

    def test_extract_seats_entitled_from_nested_entitlement(self):
        payload = {"subscription": {"limits": {"seats_entitled": 200}}}
        self.assertEqual(extract_seats_entitled(payload), 200)
        self.assertIsNone(extract_seats_entitled({"seats_entitled": 0}))
        self.assertIsNone(extract_seats_entitled({"seats_entitled": "unknown"}))

    def test_seats_entitled_is_not_treated_as_generic_seat_limit(self):
        self.assertIsNone(extract_seat_limit({"seats_entitled": 200}))

    def test_extract_five_hour_weekly_and_monthly_usage_windows(self):
        payload = {
            "rate_limit": {
                "primary_window": {"limit_window_seconds": 18000, "used_percent": 10},
                "secondary_window": {"limit_window_seconds": 604800, "used_percent": 20},
                "monthly_window": {"limit_window_seconds": 2592000, "used_percent": 30},
            }
        }
        windows = extract_usage_limit_windows(payload)
        self.assertEqual([item["kind"] for item in windows], ["five_hour", "weekly", "monthly"])
        self.assertEqual(usage_limit_summary(windows), "5小时限制 / 月限制")

    def test_extract_max_seats_from_id_token(self):
        token = pyjwt.encode(
            {
                "sub": "user_1",
                "organizations": [
                    {"id": "org_1", "role": "owner", "limits": {"max_chatgpt_team_seats": 10}},
                ],
            },
            key="secret",
            algorithm="HS256",
        )
        self.assertEqual(extract_max_seats_from_id_token(token), 10)

    def test_extract_max_seats_from_id_token_fallback_payload(self):
        token = pyjwt.encode({"limits": {"team_seats": 4}}, key="secret", algorithm="HS256")
        self.assertEqual(extract_max_seats_from_id_token(token), 4)

    def test_extract_max_seats_from_id_token_invalid(self):
        self.assertIsNone(extract_max_seats_from_id_token("not-a-jwt"))
        self.assertIsNone(extract_max_seats_from_id_token(None))


class ResolveMaxSeatsTests(unittest.TestCase):
    """TeamService.resolve_max_seats 单测。"""

    def test_account_max_seats_wins(self):
        self.assertEqual(
            TeamService.resolve_max_seats([{"max_seats": 10, "account_id": "a"}], None),
            (10, "real"),
        )

    def test_id_token_fallback(self):
        token = pyjwt.encode(
            {"organizations": [{"limits": {"max_team_seats": 7}}]},
            key="secret",
            algorithm="HS256",
        )
        self.assertEqual(TeamService.resolve_max_seats([], token), (7, "real"))

    def test_none_when_both_missing(self):
        self.assertEqual(TeamService.resolve_max_seats([], None), (None, None))
        self.assertEqual(TeamService.resolve_max_seats([{"account_id": "a"}], None), (None, None))

    def test_ignores_invalid_account_value(self):
        self.assertEqual(
            TeamService.resolve_max_seats([{"max_seats": "10"}], None),
            (None, None),
        )

    def test_clamp_max_members(self):
        self.assertEqual(TeamService._clamp_max_members(10), 10)
        self.assertEqual(TeamService._clamp_max_members(0), 6)
        self.assertEqual(TeamService._clamp_max_members(101), 6)
        self.assertEqual(TeamService._clamp_max_members("abc"), 6)
        self.assertEqual(TeamService._clamp_max_members(None), 6)


class SeatMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_pauses_dispatch_without_falsely_incrementing_auth_errors(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                team = Team(
                    email="rate-limited@example.com",
                    account_id="acct-rate-limited",
                    access_token_encrypted="encrypted",
                    pool_type="normal",
                    status="active",
                    error_count=2,
                )
                session.add(team)
                await session.commit()

                handled = await TeamService()._handle_api_error(
                    {
                        "success": False,
                        "status_code": 429,
                        "error_code": "rate_limit_exceeded",
                        "error": "Too many requests",
                    },
                    team,
                    session,
                )

                self.assertTrue(handled)
                self.assertEqual(team.status, "active")
                self.assertTrue(team.redemption_enabled)
                self.assertIsNone(team.identity_error)
                self.assertIsNone(team.redemption_disabled_reason)
                self.assertEqual(team.error_count, 2)
        finally:
            await engine.dispose()

    async def test_token_invalidated_is_expired_and_deactivated_account_is_explicit(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                team = Team(
                    email="status@example.com",
                    account_id="acct-status",
                    access_token_encrypted="encrypted",
                    pool_type="normal",
                    status="active",
                )
                session.add(team)
                await session.commit()
                service = TeamService()

                await service._handle_api_error(
                    {"success": False, "status_code": 401, "error_code": "token_invalidated", "error": "token has been invalidated"},
                    team,
                    session,
                )
                self.assertEqual(team.status, "expired")

                team.status = "active"
                await session.commit()
                await service._handle_api_error(
                    {"success": False, "status_code": 403, "error_code": "account_deactivated", "error": "account has been deactivated"},
                    team,
                    session,
                )
                self.assertEqual(team.status, "deactivated")

                team.status = "active"
                await session.commit()
                await service._handle_api_error(
                    {"success": False, "status_code": 401, "error": "Team has a delinquent subscription"},
                    team,
                    session,
                )
                self.assertEqual(team.status, "delinquent")
        finally:
            await engine.dispose()

    async def test_valid_token_without_bound_workspace_is_marked_expired(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                team = Team(
                    email="missing-workspace@example.com",
                    account_id="acct-missing",
                    access_token_encrypted="encrypted",
                    pool_type="normal",
                    status="active",
                )
                session.add(team)
                await session.commit()
                service = TeamService()
                service.jwt_parser = SimpleNamespace(is_token_expired=lambda token: False)

                async def account_info(*args, **kwargs):
                    return {"success": True, "accounts": []}

                service.chatgpt_service = SimpleNamespace(get_account_info=account_info)
                with patch("app.services.team.encryption_service.decrypt_token", return_value="valid-token"):
                    valid = await service.check_team_token_validity(team, session)
                self.assertFalse(valid)
                self.assertEqual(team.status, "expired")

                team.status = "active"
                await session.commit()

                async def delinquent_account_info(*args, **kwargs):
                    return {
                        "success": True,
                        "accounts": [{
                            "account_id": "acct-missing",
                            "has_active_subscription": True,
                            "is_delinquent": True,
                            "expires_at": None,
                        }],
                    }

                service.chatgpt_service = SimpleNamespace(get_account_info=delinquent_account_info)
                with patch("app.services.team.encryption_service.decrypt_token", return_value="valid-token"):
                    valid = await service.check_team_token_validity(team, session)
                self.assertFalse(valid)
                self.assertEqual(team.status, "delinquent")

                team.status = "active"
                await session.commit()

                async def inactive_account_info(*args, **kwargs):
                    return {
                        "success": True,
                        "accounts": [{
                            "account_id": "acct-missing",
                            "has_active_subscription": False,
                            "expires_at": None,
                        }],
                    }

                service.chatgpt_service = SimpleNamespace(get_account_info=inactive_account_info)
                with patch("app.services.team.encryption_service.decrypt_token", return_value="valid-token"):
                    valid = await service.check_team_token_validity(team, session)
                self.assertFalse(valid)
                self.assertEqual(team.status, "expired")
        finally:
            await engine.dispose()

    async def test_sync_does_not_fall_back_to_a_different_workspace(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                team = Team(
                    id=91,
                    email="missing-original@example.com",
                    account_id="acct-original",
                    access_token_encrypted="encrypted",
                    pool_type="normal",
                    status="active",
                )
                session.add(team)
                await session.commit()
                service = TeamService()

                async def ensure(*args, **kwargs):
                    return "valid-token"

                async def account_info(*args, **kwargs):
                    return {
                        "success": True,
                        "accounts": [{
                            "account_id": "acct-other",
                            "name": "Other workspace",
                            "has_active_subscription": True,
                        }],
                    }

                service.ensure_access_token = ensure
                service.jwt_parser = SimpleNamespace(extract_email=lambda token: team.email)
                service.chatgpt_service = SimpleNamespace(get_account_info=account_info)
                result = await service.sync_team_info(91, session)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["team"]["status"], "expired")
                self.assertEqual(team.status, "expired")
                self.assertEqual(team.account_id, "acct-original")
        finally:
            await engine.dispose()

    async def test_existing_member_seat_switch_uses_official_patch_endpoint(self):
        service = ChatGPTService()
        calls = []

        async def request(method, url, headers, json_data=None, db_session=None, identifier="default"):
            calls.append((method, url, json_data, headers.get("chatgpt-account-id")))
            return {"success": True, "data": {}}

        service._make_request = request
        result = await service.update_member_seat_type(
            "token",
            "acct-switch",
            "user-switch",
            "prolite",
            None,
            identifier="owner",
        )
        self.assertTrue(result["success"])
        self.assertEqual(calls, [(
            "PATCH",
            "https://chatgpt.com/backend-api/accounts/acct-switch/users/user-switch",
            {"seat_type": "prolite"},
            "acct-switch",
        )])

    async def test_subscription_seats_preserve_default_and_prolite_capacity(self):
        service = ChatGPTService()

        async def request(*args, **kwargs):
            return {
                "success": True,
                "data": {
                    "seats_entitled": 3,
                    "seats_in_use": 2,
                    "seat_capacity": [
                        {"type": "default", "paid": 2, "available": 0},
                        {"type": "prolite", "paid": 1, "available": 0},
                    ],
                    "assigned": {"default": 1, "prolite": 1},
                },
            }

        service._make_request = request
        result = await service.get_subscription_seats("token", "acct", None)
        self.assertTrue(result["success"])
        self.assertEqual(result["seats_entitled"], 3)
        self.assertEqual(result["seat_capacity"]["default"]["paid"], 2)
        self.assertEqual(result["seat_capacity"]["prolite"]["paid"], 1)
        self.assertEqual(result["assigned"], {"default": 1, "prolite": 1})

    async def test_business_prolite_account_is_imported_as_team_workspace(self):
        service = ChatGPTService()

        async def request(*args, **kwargs):
            return {
                "success": True,
                "data": {
                    "accounts": {
                        "acct-business": {
                            "account": {
                                "name": "Business Prolite",
                                "plan_type": "self_serve_business_prolite",
                                "subscription_seat_pools_enabled": True,
                                "account_user_role": "account-owner",
                            },
                            "entitlement": {
                                "subscription_plan": "chatgptteamplan",
                                "has_active_subscription": True,
                            },
                        },
                        "personal": {
                            "account": {"plan_type": "plus"},
                            "entitlement": {"has_active_subscription": True},
                        },
                    }
                },
            }

        service._make_request = request
        result = await service.get_account_info("token", None)
        self.assertTrue(result["success"])
        self.assertEqual(len(result["accounts"]), 1)
        self.assertEqual(result["accounts"][0]["account_id"], "acct-business")
        self.assertEqual(result["accounts"][0]["plan_type"], "self_serve_business_prolite")

    def test_official_pair_uses_assigned_and_paid_not_technical_maximum(self):
        team = Team(
            remote_maximum_seats=200,
            remote_seat_type_counts='{"default":1,"prolite":1}',
            remote_seat_capacity='{"default":{"paid":2,"available":0},"prolite":{"paid":1,"available":0}}',
        )
        self.assertEqual(
            TeamService._official_seat_pair(team, "default"),
            {"used": 1, "entitled": 2, "remaining": 0},
        )
        self.assertEqual(
            TeamService._official_seat_pair(team, "prolite"),
            {"used": 1, "entitled": 1, "remaining": 0},
        )
        self.assertEqual(TeamService._official_premium_limit(team, "prolite"), 1)

    def test_seat_counts_keep_primary_values_and_fill_missing_billing_keys(self):
        self.assertEqual(
            TeamService._merge_seat_type_counts(
                {"default": 1},
                {"default": 2, "prolite": 1},
            ),
            {"default": 1, "prolite": 1},
        )
        self.assertEqual(
            TeamService._metadata_seat_count(
                {"seat_type_counts": {"default": 0, "prolite": 1}},
                "default",
            ),
            0,
        )

    async def test_send_invite_always_sends_explicit_provider_seat_type(self):
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock
        service = ChatGPTService()
        captured = []

        async def request(method, url, headers, json_data=None, db_session=None, identifier="default", max_retries=None):
            self.assertEqual(max_retries, 1)
            captured.append(json_data)
            return {"success": True, "data": {"account_invites": [{"id": "invite"}]}}

        leases = []
        @asynccontextmanager
        async def guard(db, account_id, email, action):
            self.assertEqual(account_id, "acct")
            self.assertEqual(action, "invite")
            lease = SimpleNamespace(resolve=AsyncMock())
            leases.append(lease)
            yield lease

        service._make_request = request
        with patch("app.services.multi_account_warranty.external_member_guard", guard):
            await service.send_invite("token", "acct", "standard@example.com", None)
            await service.send_invite(
                "token", "acct", "premium@example.com", None, seat_type="prolite",
            )

        self.assertEqual(captured[0]["seat_type"], "default")
        self.assertEqual(captured[1]["seat_type"], "prolite")
        self.assertTrue(all(item["resend_emails"] is False for item in captured))
        for lease in leases:
            lease.resolve.assert_awaited_once()

    def test_official_premium_sync_updates_auto_mode_but_preserves_manual_mode(self):
        automatic = TeamSeatPool(manual_limit=0, limit_source="official")
        manual = TeamSeatPool(manual_limit=5, limit_source="manual")

        self.assertTrue(TeamService._apply_official_premium_limit(automatic, 2))
        self.assertEqual((automatic.manual_limit, automatic.limit_source), (2, "official"))
        self.assertFalse(TeamService._apply_official_premium_limit(manual, 2))
        self.assertEqual((manual.manual_limit, manual.limit_source), (5, "manual"))

    def test_official_premium_sync_upgrades_only_untouched_legacy_zero_pool(self):
        created_at = datetime(2026, 1, 1)
        legacy = TeamSeatPool(
            manual_limit=0,
            remote_member_count=0,
            reserved_count=0,
            limit_source="manual",
            created_at=created_at,
            updated_at=created_at,
        )
        explicit_manual = TeamSeatPool(
            manual_limit=0,
            remote_member_count=0,
            reserved_count=0,
            limit_source="manual",
            created_at=created_at,
            updated_at=created_at + timedelta(seconds=1),
        )

        self.assertTrue(TeamService._apply_official_premium_limit(legacy, 97))
        self.assertEqual((legacy.manual_limit, legacy.limit_source), (97, "official"))
        self.assertFalse(TeamService._apply_official_premium_limit(explicit_manual, 97))
        self.assertEqual((explicit_manual.manual_limit, explicit_manual.limit_source), (0, "manual"))

    async def test_official_seats_entitled_is_normalized(self):
        service = TeamService()
        service.chatgpt_service = SimpleNamespace(
            get_seat_type_counts=lambda *args, **kwargs: None
        )

        async def getter(*args, **kwargs):
            return {
                "success": True,
                "maximum_seats": 1000,
                "seats_entitled": "200",
                "seat_type_counts": {"default": 1},
            }

        service.chatgpt_service.get_seat_type_counts = getter
        result = await service._get_seat_metadata("token", "acct", None, "owner")
        self.assertEqual(result["maximum_seats"], 1000)
        self.assertEqual(result["seats_entitled"], 200)

    async def test_failed_official_read_returns_none_for_fail_open_fallback(self):
        service = TeamService()

        async def getter(*args, **kwargs):
            return {"success": False, "error": "temporary upstream failure"}

        service.chatgpt_service = SimpleNamespace(get_seat_type_counts=getter)
        result = await service._get_seat_metadata("token", "acct", None, "owner")
        self.assertIsNone(result["seats_entitled"])
        self.assertIsNone(result["maximum_seats"])

    async def test_team_premium_limit_can_switch_between_manual_and_official(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with Session() as session:
                team = Team(
                    id=88,
                    email="premium-limit@example.com",
                    account_id="acct-premium-limit",
                    access_token_encrypted="encrypted",
                    pool_type="normal",
                    status="active",
                    current_members=1,
                    max_members=2,
                    remote_seat_capacity='{"prolite":{"paid":2,"available":1}}',
                )
                pool = TeamSeatPool(
                    team_id=88,
                    manual_limit=2,
                    remote_member_count=1,
                    reserved_count=0,
                    enabled=True,
                    limit_source="official",
                )
                session.add_all([team, pool])
                await session.commit()

                service = TeamService()
                manual_result = await service.update_team(
                    88,
                    session,
                    premium_seat_limit=5,
                    premium_seat_limit_source="manual",
                )
                self.assertTrue(manual_result["success"], manual_result)
                await session.refresh(pool)
                self.assertEqual((pool.manual_limit, pool.limit_source), (5, "manual"))

                self.assertFalse(service._apply_official_premium_limit(pool, 3))
                self.assertEqual(pool.manual_limit, 5)

                official_result = await service.update_team(
                    88,
                    session,
                    premium_seat_limit_source="official",
                )
                self.assertTrue(official_result["success"], official_result)
                await session.refresh(pool)
                self.assertEqual((pool.manual_limit, pool.limit_source), (2, "official"))
        finally:
            await engine.dispose()


class _StubChatGPT:
    """chatgpt_service 桩：可配置 get_members / get_invites 的返回。"""

    def __init__(
        self,
        members_total=0,
        invites_total=0,
        fail_members=False,
        fail_invites=False,
        members=None,
        invites=None,
    ):
        self.members_total = members_total
        self.invites_total = invites_total
        self.fail_members = fail_members
        self.fail_invites = fail_invites
        self.members = members
        self.invites = invites
        self.members_calls = 0
        self.invites_calls = 0

    async def get_members(self, access_token, account_id, db_session, identifier="default"):
        self.members_calls += 1
        if self.fail_members:
            return {"success": False, "total": 0, "members": [], "error": "mock fail"}
        return {
            "success": True,
            "total": self.members_total,
            "members": list(self.members or []),
            "error": None,
        }

    async def get_invites(self, access_token, account_id, db_session, identifier="default"):
        self.invites_calls += 1
        if self.fail_invites:
            return {"success": False, "total": 0, "items": [], "error": "mock fail"}
        items = list(self.invites) if self.invites is not None else [
            {"email": f"pending-{index}@example.com", "status": "pending"}
            for index in range(max(self.invites_total, 0))
        ]
        return {"success": True, "total": self.invites_total, "items": items, "error": None}


class SeatFullDecisionTests(unittest.TestCase):
    """邀请前席位判定 _is_seat_full 单测（含安全余量）。"""

    def test_full_when_live_ge_max(self):
        self.assertTrue(RedeemFlowService._is_seat_full(5, 5, 0))
        self.assertTrue(RedeemFlowService._is_seat_full(6, 5, 0))

    def test_allow_when_live_lt_max(self):
        self.assertFalse(RedeemFlowService._is_seat_full(4, 5, 0))

    def test_margin_reserves_capacity(self):
        # 上限 5、余量 1：实测 4 即视为满
        self.assertTrue(RedeemFlowService._is_seat_full(4, 5, 1))
        self.assertFalse(RedeemFlowService._is_seat_full(3, 5, 1))

    def test_negative_margin_normalized(self):
        self.assertFalse(RedeemFlowService._is_seat_full(4, 5, -3))
        self.assertTrue(RedeemFlowService._is_seat_full(5, 5, -3))

    def test_effective_limit_zero_always_full(self):
        # 余量 >= 上限时有效容量 <= 0，恒满（宁可全拒绝也不冒扣费风险）
        self.assertTrue(RedeemFlowService._is_seat_full(0, 5, 5))
        self.assertTrue(RedeemFlowService._is_seat_full(0, 5, 10))
        self.assertTrue(RedeemFlowService._is_seat_full(1, 1, 1))


class SeatPrecheckTests(unittest.IsolatedAsyncioTestCase):
    """邀请前实时复查（_precheck_team_seats）测试。"""

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def _make_team(self, current=0, max_members=5):
        async with self.Session() as session:
            team = Team(
                email="owner@example.com",
                access_token_encrypted="encrypted-dummy",
                account_id="acc_1",
                current_members=current,
                max_members=max_members,
                status="active",
            )
            session.add(team)
            await session.commit()
            await session.refresh(team)
            return team

    async def test_precheck_counts_members_plus_invites(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(members_total=3, invites_total=1)
        team = await self._make_team()

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertEqual(live, 4)
        self.assertEqual(service.chatgpt_service.members_calls, 1)
        self.assertEqual(service.chatgpt_service.invites_calls, 1)

    async def test_precheck_full_when_live_ge_max(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(members_total=4, invites_total=1)
        team = await self._make_team(max_members=5)

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertEqual(live, 5)
        # 决策逻辑：live >= max_members 即拒绝（该判断与 redeem_flow 主流程一致）
        self.assertTrue(live >= team.max_members)

    async def test_precheck_allow_when_live_lt_max(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(members_total=2, invites_total=1)
        team = await self._make_team(max_members=5)

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertEqual(live, 3)
        self.assertFalse(live >= team.max_members)

    async def test_precheck_keeps_premium_members_out_of_standard_capacity(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(
            members_total=2,
            members=[
                {"email": "standard@example.com", "seat_type": "default"},
                {"email": "premium@example.com", "seat_type": "prolite"},
            ],
            invites_total=2,
            invites=[
                {"email": "pending-standard@example.com", "status": "pending", "seat_type": "default"},
                {"email": "pending-premium@example.com", "status": "pending", "seat_type": "prolite"},
            ],
        )
        team = await self._make_team(max_members=3)

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertEqual(live, 2)
        self.assertFalse(live >= team.max_members)

    async def test_precheck_fail_closed_on_api_error(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(fail_members=True)
        team = await self._make_team()

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertIsNone(live)

    async def test_precheck_fail_closed_on_invites_error(self):
        service = RedeemFlowService()
        service.chatgpt_service = _StubChatGPT(members_total=2, fail_invites=True)
        team = await self._make_team()

        async with self.Session() as session:
            live = await service._precheck_team_seats("at", team, session)

        self.assertIsNone(live)

    async def test_workspace_deactivated_is_not_reported_as_expired_or_banned(self):
        team = await self._make_team(current=2, max_members=5)
        service = TeamService()

        async with self.Session() as session:
            stored = await session.get(Team, team.id)
            await service._apply_member_count_floor(
                stored,
                observed_member_count=2,
                db_session=session,
                subscription_active=False,
                workspace_deactivated=True,
            )
            await session.commit()
            self.assertEqual(stored.status, "deactivated")

    async def test_delinquent_subscription_is_not_reactivated_by_member_count_reconciliation(self):
        team = await self._make_team(current=2, max_members=5)
        service = TeamService()

        async with self.Session() as session:
            stored = await session.get(Team, team.id)
            await service._apply_member_count_floor(
                stored,
                observed_member_count=2,
                db_session=session,
                subscription_active=True,
                workspace_deactivated=False,
                subscription_delinquent=True,
            )
            await session.commit()
            self.assertEqual(stored.status, "delinquent")

    async def test_member_count_floor_prefers_official_standard_count_over_owner_total(self):
        team = await self._make_team(current=2, max_members=2)
        service = TeamService()

        async with self.Session() as session:
            stored = await session.get(Team, team.id)
            stored.remote_seat_type_counts = '{"default": 1, "prolite": 0}'
            stored.remote_seat_capacity = (
                '{"default":{"paid":2,"available":1},'
                '"prolite":{"paid":0,"available":0}}'
            )
            effective_members = await service._apply_member_count_floor(
                stored,
                observed_member_count=2,
                db_session=session,
            )
            await session.commit()

            self.assertEqual(effective_members, 1)
            self.assertEqual(stored.current_members, 1)
            self.assertEqual(stored.status, "active")
            self.assertEqual(
                service._standard_seat_availability(stored),
                {"available": True, "remaining": 1, "label": "可用"},
            )
            self.assertEqual(
                service._premium_seat_availability(stored, None),
                {"available": False, "remaining": 0, "label": "未启用", "reason": "该工作区未启用高级席位分配"},
            )

    async def test_account_deactivated_api_error_sets_deactivated_status(self):
        team = await self._make_team(current=1, max_members=5)
        service = TeamService()

        async with self.Session() as session:
            stored = await session.get(Team, team.id)
            handled = await service._handle_api_error(
                {
                    "success": False,
                    "error_code": "account_deactivated",
                    "error": "account has been deactivated",
                },
                stored,
                session,
            )
            self.assertTrue(handled)
            self.assertEqual(stored.status, "deactivated")


if __name__ == "__main__":
    unittest.main()
