"""Focused regressions for uncertain-invitation starvation and terminal recovery."""
import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import test_multi_account_warranty as fixtures
from fastapi import HTTPException
from app.models import RedemptionCode, WarrantyOperation
from app.services.multi_account_warranty import EXECUTION_TIMEOUT
from app.utils.time_utils import get_now


class WarrantyQueueFairnessTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit

    async def uncertain(self, email):
        card = await self.card(start_mode="first_success", activation_deadline=get_now() + timedelta(hours=24))
        self.gateway.invite_result = {"success": False, "uncertain": True}
        submitted = await self.submit(await self.preview(card, email))
        await self.service.process(submitted["operation_id"])
        return card, submitted["operation_id"]

    async def due(self, op_id):
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            op.lease_until = get_now() - timedelta(seconds=1)
            await db.commit()

    async def test_uncertain_send_has_backoff_and_cannot_immediately_reinspect(self):
        _, op_id = await self.uncertain("one@example.com")
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            self.assertGreater(op.lease_until, get_now())
        inspections = len(self.gateway.inspections)
        await self.new_service().process(op_id)
        self.assertEqual(len(self.gateway.inspections), inspections)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_unconfirmed_read_defers_again_without_resending(self):
        _, op_id = await self.uncertain("two@example.com")
        await self.due(op_id)
        await self.service.process(op_id)
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            self.assertEqual(op.status, "queued")
            self.assertGreater(op.lease_until, get_now())
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_three_uncertain_invites_do_not_starve_new_submission(self):
        for index in range(3):
            await self.uncertain(f"old{index}@example.com")
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "new@example.com"))
        processed = []

        async def record(op_id):
            processed.append(op_id)

        with patch.object(self.service, "process", side_effect=record), \
             patch.object(self.service, "_maintenance", AsyncMock()):
            try:
                await self.service.tick()
                await asyncio.gather(*self.service._tasks.values())
            finally:
                await self.service.shutdown()
        self.assertEqual(processed, [submitted["operation_id"]])

    async def test_reconcile_release_is_not_reopened_as_queued(self):
        card, op_id = await self.uncertain("anonymous@example.com")
        await self.due(op_id)
        original = self.gateway.inspect

        async def unmatched(team_id, email):
            return {**await original(team_id, email), "anonymous_uid_unmatched": True}

        self.gateway.inspect = unmatched
        await self.service.process(op_id)
        await self.service.process(op_id)
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            current = await db.get(RedemptionCode, card.id)
            self.assertEqual((op.status, op.invite_phase), ("failed", "settled"))
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
            self.assertIsNone(op.lease_until)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_unstarted_queue_age_does_not_release_reservation(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "queued@example.com"))
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.created_at = get_now() - timedelta(days=30)
            await db.commit()
        select_target = AsyncMock(side_effect=HTTPException(409, "当前暂无可兑换工作区，请稍后重试"))
        with patch.object(self.service, "_select_target", select_target):
            await self.service.process(submitted["operation_id"])
        select_target.assert_awaited_once()
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            current = await db.get(RedemptionCode, card.id)
            self.assertEqual(op.status, "failed")
            self.assertNotIn("排队等待超时", op.message)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertEqual(self.gateway.invites, [])

    async def test_started_operation_is_stopped_after_execution_timeout(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "timeout@example.com"))
        op_id = submitted["operation_id"]
        entered = asyncio.Event()

        async def hangs(_operation_id):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(self.service, "_select_target", hangs), \
             patch.object(self.service, "_maintenance", AsyncMock()):
            await self.service.tick()
            await asyncio.wait_for(entered.wait(), timeout=1)
            self.service._task_started[op_id] = get_now() - timedelta(seconds=EXECUTION_TIMEOUT + 1)
            await self.service.tick()
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, op_id)
            current = await db.get(RedemptionCode, card.id)
            self.assertEqual(op.status, "failed")
            self.assertIn("执行超过 2 分钟", op.message)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertEqual(self.gateway.invites, [])
