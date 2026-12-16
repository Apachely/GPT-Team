"""Explicit 429 ends the task without changing Team state or trying another Team."""
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import test_multi_account_warranty as fixtures
from sqlalchemy import select
from app.models import RedemptionCode, Team, WarrantyOperation, WarrantySeatHold
from app.services.multi_account_warranty import _definite_failure
from app.utils.time_utils import get_now


class RateLimitFailoverTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit

    async def second_team(self):
        async with self.Session() as db:
            db.add(Team(id=2, email="second-owner@example.com", access_token_encrypted="offline",
                account_id="second-offline-workspace", status="active", pool_type="normal",
                warranty_seat_enabled=True, current_members=1, reserved_members=0, max_members=20))
            await db.commit()

    async def execute(self, response, *, second=True):
        if second:
            await self.second_team()
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "customer@example.com"))
        invite = self.gateway.invite

        async def first_limited(team_id, email, seat_type):
            self.gateway.invite_result = response if team_id == 1 else {"success": True, "status": "invited"}
            return await invite(team_id, email, seat_type)

        self.gateway.invite = first_limited
        with patch("app.services.multi_account_warranty.random.shuffle", lambda rows: None):
            await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            current = await db.get(RedemptionCode, card.id)
            first = await db.get(Team, 1)
            hold = await db.scalar(select(WarrantySeatHold).where(WarrantySeatHold.operation_id == op.id))
        return op, current, first, hold

    async def test_explicit_429_fails_once_and_leaves_both_teams_unchanged(self):
        op, card, first, hold = await self.execute({"success": False, "status_code": 429})
        self.assertEqual((op.status, op.team_id), ("failed", 1))
        self.assertEqual((card.used_redemptions, card.reserved_redemptions), (0, 0))
        self.assertEqual(first.status, "active")
        self.assertTrue(first.redemption_enabled)
        self.assertIsNone(first.redemption_retry_at)
        self.assertEqual(first.reserved_members, 0)
        self.assertEqual((hold.team_id, hold.state), (1, "released"))
        self.assertEqual([row[0] for row in self.gateway.invites], [1])
        self.assertIn("429", op.message)

    async def test_no_alternative_returns_quota_without_marking_account_abnormal(self):
        op, card, first, _ = await self.execute({"success": False, "status_code": 429}, second=False)
        self.assertEqual(op.status, "failed")
        self.assertEqual((card.used_redemptions, card.reserved_redemptions), (0, 0))
        self.assertEqual(first.status, "active")
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_uncertain_response_never_switches_to_another_workspace(self):
        op, card, first, _ = await self.execute({"success": False, "status_code": 0, "uncertain": True})
        self.assertEqual((op.status, op.invite_phase, op.team_id), ("queued", "uncertain", 1))
        self.assertEqual((card.used_redemptions, card.reserved_redemptions), (0, 1))
        self.assertTrue(first.redemption_enabled)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_retry_after_does_not_change_account_sale_state(self):
        _, _, first, _ = await self.execute({"success": False, "status_code": 429, "retry_after": "7200"})
        self.assertIsNone(first.redemption_retry_at)
        self.assertTrue(first.redemption_enabled)

    def test_failure_classifier_does_not_treat_unknown_outcome_as_rate_limit(self):
        self.assertTrue(_definite_failure({"success": False, "status_code": 429}))
        self.assertFalse(_definite_failure({"success": False, "status_code": 429, "uncertain": True}))
        self.assertFalse(_definite_failure({"success": False, "status_code": 0}))


import test_redeem_flow as flow_fixtures
from app.models import TeamSeatPool
from app.services.redeem_flow import RedeemFlowService


class OrdinaryRateLimitFailoverTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = flow_fixtures.RedeemFlowServiceTests.asyncSetUp
    asyncTearDown = flow_fixtures.RedeemFlowServiceTests.asyncTearDown
    _return_token = flow_fixtures.RedeemFlowServiceTests._return_token
    _close_coro = staticmethod(flow_fixtures.RedeemFlowServiceTests._close_coro)

    async def test_ordinary_invite_429_fails_without_failover_or_account_changes(self):
        async with self.session_factory() as db:
            for team_id in (70, 71):
                db.add(Team(id=team_id, email=f"owner{team_id}@example.com", access_token_encrypted="fixture",
                    account_id=f"acct-{team_id}", status="active", pool_type="normal",
                    warranty_seat_enabled=False, current_members=1, reserved_members=0, max_members=2))
                db.add(TeamSeatPool(team_id=team_id, seat_type="premium", provider_seat_type="prolite",
                    manual_limit=1, remote_member_count=0, reserved_count=0, enabled=True, limit_source="manual"))
            db.add(RedemptionCode(code="RATE-LIMIT-TEST", status="unused", seat_type="premium",
                pool_type="normal", has_warranty=False, valid_hours_after_redeem=12))
            await db.commit()
            service = RedeemFlowService()
            service.chatgpt_service = flow_fixtures.StubChatGPTService(
                {"acct-70": [{"success": False, "status_code": 429, "error": "too many requests"}]})
            live = AsyncMock(return_value={"capacity": {
                "prolite": {"paid": 1, "occupied": 0, "available": 1, "held": 0}}})
            with patch.object(service.team_service, "ensure_access_token", self._return_token), \
                 patch("app.services.redeem_flow.asyncio.create_task", side_effect=self._close_coro), \
                 patch("app.register.workspace_allocation.live_snapshot", live):
                result = await service.redeem_and_join_team(email="ordinary@example.com",
                    code="RATE-LIMIT-TEST", team_id=None, dispatch_team_id=70, db_session=db)
            self.assertFalse(result["success"], result)
            self.assertEqual(result["error_code"], "UPSTREAM_RATE_LIMITED")
            first = await db.get(Team, 70)
            self.assertEqual(first.status, "active")
            self.assertIsNone(first.redemption_retry_at)
            self.assertTrue(first.redemption_enabled)
            pools = list((await db.scalars(select(TeamSeatPool).order_by(TeamSeatPool.team_id))).all())
            self.assertEqual([(p.remote_member_count, p.reserved_count) for p in pools], [(0, 0), (0, 0)])
            card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == "RATE-LIMIT-TEST"))
            self.assertEqual(card.status, "unused")
            self.assertIsNone(card.redeeming_token)
