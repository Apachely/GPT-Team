"""Expired removal leases reconcile without allowing stale workers to settle new state."""
import unittest
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

import test_multi_account_warranty as fixtures
from app.models import RedemptionCode, WarrantyBinding, WarrantyMemberGuard, WarrantyOperation
from app.services.multi_account_warranty import digest
from app.utils.time_utils import get_now


class CleanupRecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit
    redeem = fixtures.MultiAccountWarrantyTests.redeem
    active_bindings = fixtures.MultiAccountWarrantyTests.active_bindings

    async def stale_closure(self, *, present=True, status="running"):
        card = await self.card()
        await self.redeem(card, "cleanup@example.com")
        binding = (await self.active_bindings(card))[0]
        async with self.Session() as db:
            await self.service.close(db, await db.get(RedemptionCode, card.id), "expired")
        async with self.Session() as db:
            op = await db.scalar(select(WarrantyOperation).where(
                WarrantyOperation.card_id == card.id, WarrantyOperation.kind == "close"))
            op.status, op.lease_until = status, get_now() - timedelta(minutes=1)
            binding = await db.get(WarrantyBinding, binding.id)
            binding.remove_phase = "sending"
            guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email))
            guard.owner, guard.action, guard.phase = op.id, "remove", "sending"
            guard.lease_until = get_now() - timedelta(minutes=1)
            await db.commit()
        if not present:
            self.gateway.members.pop((1, "cleanup@example.com"))
        return card, binding, op

    async def test_expired_running_close_retries_present_member_then_finishes_once(self):
        card, binding, op = await self.stale_closure()
        await self.service.recover()
        await self.service.process(op.id)
        await self.service.process(op.id)
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, op.id)).status, "completed")
            self.assertEqual((await db.get(RedemptionCode, card.id)).warranty_state, "destroyed")
            self.assertEqual((await db.get(WarrantyBinding, binding.id)).state, "removed")
        self.assertEqual(self.gateway.removals, [(1, "cleanup@example.com")])

    async def test_queued_sending_close_absence_finishes_without_second_delete(self):
        _, binding, op = await self.stale_closure(present=False, status="queued")
        await self.service.recover()
        await self.service.process(op.id)
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, op.id)).status, "completed")
            self.assertEqual((await db.get(WarrantyBinding, binding.id)).state, "removed")
        self.assertEqual(self.gateway.removals, [])

    async def test_observation_cannot_settle_a_changed_binding_version(self):
        _, binding, op = await self.stale_closure(present=False)
        await self.service.recover()
        inspect = self.gateway.inspect
        async def changed(team_id, email):
            result = await inspect(team_id, email)
            async with self.Session() as db:
                current = await db.get(WarrantyBinding, binding.id)
                current.version += 1
                await db.commit()
            return result
        self.gateway.inspect = changed
        self.assertFalse(await self.service._reconcile_uncertain_removal(binding.id, op.id))
        async with self.Session() as db:
            current = await db.get(WarrantyBinding, binding.id)
            self.assertNotEqual(current.state, "removed")
        self.assertEqual(self.gateway.removals, [])

    async def test_live_worker_lease_is_not_stolen(self):
        _, binding, op = await self.stale_closure()
        async with self.Session() as db:
            current = await db.get(WarrantyOperation, op.id)
            current.lease_until = get_now() + timedelta(minutes=5)
            guard = await db.get(WarrantyMemberGuard, digest(binding.account_id + "\n" + binding.email))
            guard.lease_until = current.lease_until
            await db.commit()
        await self.service.recover()
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, op.id)).status, "running")
            self.assertEqual((await db.get(WarrantyBinding, binding.id)).remove_phase, "sending")

    async def test_tick_does_not_wait_for_network_and_does_not_spawn_duplicates(self):
        _, _, op = await self.stale_closure(status="queued")
        blocker = asyncio.Event()
        self.service.process = AsyncMock(side_effect=lambda _id: None)
        async def blocked(_id):
            await blocker.wait()
        self.service.process.side_effect = blocked
        self.service._maintenance = AsyncMock(side_effect=blocker.wait)
        try:
            await asyncio.wait_for(self.service.tick(), 5)
            await asyncio.sleep(0)
            await asyncio.wait_for(self.service.tick(), 5)
            self.assertEqual(len(self.service._tasks), 1)
            self.service.process.assert_awaited_once_with(op.id)
            self.service._maintenance.assert_awaited_once()
        finally:
            await self.service.shutdown()
        self.assertFalse(self.service._tasks)
