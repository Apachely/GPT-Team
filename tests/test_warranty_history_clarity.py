"""Differentiate abandoned reservations from actual member removals."""
import unittest
from unittest.mock import patch

import test_multi_account_warranty as fixtures
from app.models import WarrantyBinding
from app.utils.time_utils import get_now


class WarrantyHistoryClarityTests(unittest.IsolatedAsyncioTestCase):
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit
    redeem = fixtures.MultiAccountWarrantyTests.redeem
    state = fixtures.MultiAccountWarrantyTests.state
    active_bindings = fixtures.MultiAccountWarrantyTests.active_bindings

    async def asyncSetUp(self):
        await fixtures.MultiAccountWarrantyTests.asyncSetUp(self)

    async def asyncTearDown(self):
        await self.service.shutdown()
        await fixtures.MultiAccountWarrantyTests.asyncTearDown(self)

    async def test_unsent_failure_shows_reason_and_preserves_quota(self):
        card = await self.card()
        operation = await self.submit(await self.preview(card, "customer@example.com"))
        await self.service._failure(operation["operation_id"], "高级席位库存不足")
        async with self.Session() as db:
            snapshot = await self.service.snapshot(db, card.id)
        self.assertEqual(snapshot["used_redemptions"], 0)
        self.assertEqual(snapshot["reserved_redemptions"], 0)
        self.assertEqual(snapshot["binding_count"], 0)
        history = snapshot["history_bindings"][0]
        self.assertIn("未发送邀请", history["message"])
        self.assertIn("未扣次数", history["message"])
        self.assertEqual(history["failure_reason"], "高级席位库存不足")
        self.assertFalse(history["remote_removal"])

    async def test_real_confirmed_removal_is_not_relabelled_as_unsent(self):
        card = await self.card()
        async with self.Session() as db:
            db.add(WarrantyBinding(card_id=card.id, slot_no=1, email="customer@example.com",
                team_id=1, state="removed", seat_type="standard", remove_phase="confirmed",
                released_at=get_now(), release_reason="expired"))
            await db.commit()
            snapshot = await self.service.snapshot(db, card.id)
        history = snapshot["history_bindings"][0]
        self.assertEqual(history["message"], "成员移除已确认")
        self.assertIsNone(history["failure_reason"])
        self.assertTrue(history["remote_removal"])

    async def test_confirmed_absence_changes_display_without_reinviting_or_refunding(self):
        card = await self.card()
        await self.redeem(card, "customer@example.com")
        self.gateway.members.clear()
        invitations_before = len(self.gateway.invites)
        binding_id = (await self.active_bindings(card))[0].id
        with patch("app.services.multi_account_warranty.RECONCILE_ABANDON_ENABLED", False):
            await self.service._reconcile_committed_invitations(binding_id=binding_id)
        async with self.Session() as db:
            snapshot = await self.service.snapshot(db, card.id)
            binding = await db.get(WarrantyBinding, snapshot["bindings"][0]["id"])
            self.assertEqual(snapshot["bindings"][0]["status"], "invite_missing")
            self.assertEqual(binding.state, "invited")
            self.assertEqual(snapshot["used_redemptions"], 1)
            self.assertEqual(snapshot["reserved_redemptions"], 0)
            binding_id = binding.id
            await db.commit()
        self.assertEqual(len(self.gateway.invites), invitations_before)
        self.gateway.members[(1, "customer@example.com")] = {"status": "invited", "seat_type": "standard"}
        await self.service._reconcile_committed_invitations(binding_id=binding_id)
        async with self.Session() as db:
            snapshot = await self.service.snapshot(db, card.id)
        self.assertEqual(snapshot["bindings"][0]["status"], "invited")
        self.assertIsNone(snapshot["bindings"][0]["error"])

    async def test_incomplete_observation_cannot_mark_invitation_missing(self):
        card = await self.card()
        await self.redeem(card, "customer@example.com")
        binding_id = (await self.active_bindings(card))[0].id
        from unittest.mock import AsyncMock
        with patch.object(self.gateway, "inspect", AsyncMock(return_value={
            "success": True, "complete": False, "present": False, "absence_verified": False,
            "account_id": "offline-team-account",
        })):
            await self.service._reconcile_committed_invitations(binding_id=binding_id)
        async with self.Session() as db:
            snapshot = await self.service.snapshot(db, card.id)
        self.assertEqual(snapshot["bindings"][0]["status"], "invited")

    async def test_stale_absence_cannot_mark_new_binding_version_missing(self):
        from unittest.mock import AsyncMock

        card = await self.card()
        await self.redeem(card, "customer@example.com")
        binding_id = (await self.active_bindings(card))[0].id

        async def changed_while_reading(team_id, email):
            async with self.Session() as db:
                binding = await db.get(WarrantyBinding, binding_id)
                binding.version += 1
                await db.commit()
            return {
                "success": True, "complete": True, "present": False,
                "absence_verified": True, "account_id": "offline-team-account",
            }

        with patch.object(self.gateway, "inspect", AsyncMock(side_effect=changed_while_reading)):
            await self.service._reconcile_committed_invitations(binding_id=binding_id)
        async with self.Session() as db:
            snapshot = await self.service.snapshot(db, card.id)
        self.assertEqual(snapshot["bindings"][0]["status"], "invited")
        self.assertEqual(snapshot["used_redemptions"], 1)
        self.assertIsNone(snapshot["bindings"][0]["error"])
