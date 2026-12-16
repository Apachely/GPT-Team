"""The administrator's destruction explanation must survive the actual HTTP boundary."""
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

import test_multi_account_integration as fixtures
from app.models import RedemptionCode, WarrantyEvent
from app.services.team import TeamService


class MultiAccountAdminReasonTests(unittest.IsolatedAsyncioTestCase):
    new_service = fixtures.MultiAccountIntegrationTests.new_service
    card = fixtures.MultiAccountIntegrationTests.card
    asyncSetUp = fixtures.MultiAccountIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountIntegrationTests.asyncTearDown

    async def test_destruction_reason_is_saved_and_duplicate_close_preserves_original_intent(self):
        card = await self.card()
        reason = "Customer requested termination of this synthetic card"
        first = await self.client.post(f"/admin/codes/{card.code}/destroy", json={"reason": reason})
        self.assertEqual(first.status_code, 200, first.text)
        repeated = await self.client.post(f"/admin/codes/{card.code}/destroy", json={"reason": "Duplicate request"})
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(first.json()["operation_id"], repeated.json()["operation_id"])
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            self.assertEqual(current.warranty_close_reason, reason)
            events = list((await db.scalars(select(WarrantyEvent).where(
                WarrantyEvent.card_id == card.id, WarrantyEvent.kind == "close_requested"))).all())
            self.assertEqual(len(events), 1)
            self.assertIn(reason, events[0].detail_json)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])


class AdminInviteFailureReasonTests(unittest.IsolatedAsyncioTestCase):
    """后台邀请失败时，前端必须拿到可操作的原因，而不是只有"均未发送成功"。"""

    new_service = fixtures.MultiAccountIntegrationTests.new_service
    asyncSetUp = fixtures.MultiAccountIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountIntegrationTests.asyncTearDown
    card = fixtures.MultiAccountIntegrationTests.card

    async def test_multi_account_code_is_refused_with_the_real_reason(self):
        card = await self.card()
        # 让 Team 凭证校验通过，才能走到卡密类型校验这一步。
        # 补丁打在类方法上：admin 路由自己持有 TeamService 实例。
        with patch.object(TeamService, "ensure_access_token", AsyncMock(return_value="offline-token")), \
             patch.object(TeamService, "sync_team_info", AsyncMock(
                 return_value={"success": True, "message": "ok", "member_emails": [], "error": None})):
            response = await self.client.post(
                "/admin/teams/1/members/add",
                json={"emails": ["invitee@example.com"], "redemption_codes": [card.code]},
            )
        body = response.json()
        self.assertFalse(body["success"], body)
        self.assertFalse(body["results"][0]["success"], body)
        # 顶层必须同时带上可读原因和机器可读的 error_code，
        # 否则前端只能显示"操作未完成"这类通用兜底文案。
        self.assertTrue(body.get("error_code"), body)
        self.assertIn("多账号质保", body.get("error") or "", body)
        self.assertEqual(body["error"], body["results"][0]["error"], body)
        self.assertEqual(body["error_code"], body["results"][0]["error_code"], body)

