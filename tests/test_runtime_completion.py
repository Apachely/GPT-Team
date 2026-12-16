"""Local regression evidence for synchronization, cancellation and provider gates."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select
import test_multi_account_warranty as warranty_fixtures
from app.models import RedemptionCode, Team, TeamSeatPool, WarrantyBinding
from app.services.chatgpt import ChatGPTService
from app.services.member_identity import MemberIdentityService
from app.services.multi_account_warranty import MultiAccountWarrantyService, TeamGateway
from app.services.redeem_flow import _KeyedLockManager
from app.services.team import TeamService
from app.utils.time_utils import get_now


class InvitationGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_service_instances_serialize_same_workspace_but_allow_five_workspaces(self):
        active, peak = {}, {}
        global_active, global_peak = 0, 0
        @asynccontextmanager
        async def member_guard(*args, **kwargs):
            yield SimpleNamespace(resolve=AsyncMock())
        async def request(method, url, headers, *args, **kwargs):
            nonlocal global_active, global_peak
            key = headers["chatgpt-account-id"]
            active[key] = active.get(key, 0) + 1
            peak[key] = max(peak.get(key, 0), active[key])
            global_active += 1
            global_peak = max(global_peak, global_active)
            await asyncio.sleep(0.02)
            global_active -= 1
            active[key] -= 1
            return {"success": True}
        with patch("app.services.multi_account_warranty.external_member_guard", member_guard), \
             patch.object(ChatGPTService, "_make_request", side_effect=request):
            await asyncio.gather(*(ChatGPTService().send_invite(
                "fixture", f"workspace-{i % 5}", f"member-{i}@example.com", None)
                for i in range(15)))
        self.assertEqual(set(peak.values()), {1})
        self.assertEqual(global_peak, 5)

    async def test_team_mutation_wrappers_serialize_same_team_but_allow_other_teams(self):
        active, peak = {}, {}
        global_active, global_peak = 0, 0
        service = TeamService()

        async def mutate(team_id, *_args, **_kwargs):
            nonlocal global_active, global_peak
            active[team_id] = active.get(team_id, 0) + 1
            peak[team_id] = max(peak.get(team_id, 0), active[team_id])
            global_active += 1
            global_peak = max(global_peak, global_active)
            await asyncio.sleep(0.02)
            global_active -= 1
            active[team_id] -= 1
            return {"success": True}

        service._delete_team_member_locked = mutate
        await asyncio.gather(
            service.delete_team_member(1, "uid-a", None),
            service.delete_team_member(1, "uid-b", None),
            service.delete_team_member(2, "uid-c", None),
        )
        self.assertEqual(peak[1], 1)
        self.assertEqual(global_peak, 2)

    async def test_cancelled_waiter_does_not_leave_busy_team_reference(self):
        locks, refs = {}, {}
        manager = _KeyedLockManager(locks, refs, asyncio.Lock())
        async def wait():
            async with manager.acquire(1):
                self.fail("Cancelled waiter acquired the lock")
        async with manager.acquire(1):
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            self.assertEqual(refs[1], 2)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(refs[1], 1)
        self.assertEqual(refs, {})
        self.assertEqual(locks, {})


class BindingCompletionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = warranty_fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = warranty_fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = warranty_fixtures.MultiAccountWarrantyTests.new_service
    card = warranty_fixtures.MultiAccountWarrantyTests.card
    preview = warranty_fixtures.MultiAccountWarrantyTests.preview
    submit = warranty_fixtures.MultiAccountWarrantyTests.submit
    redeem = warranty_fixtures.MultiAccountWarrantyTests.redeem
    state = warranty_fixtures.MultiAccountWarrantyTests.state
    active_bindings = warranty_fixtures.MultiAccountWarrantyTests.active_bindings

    async def test_unreadable_or_wrong_workspace_cannot_release_uncertain_invitation(self):
        from app.models import WarrantyOperation
        from app.services.multi_account_warranty import INVITE_UNCERTAIN_MAX_SECONDS
        card = await self.card()
        self.gateway.invite_result = {"success": False, "uncertain": True}
        submitted = await self.submit(await self.preview(card, "pending@example.com"))
        await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.created_at = get_now() - timedelta(seconds=INVITE_UNCERTAIN_MAX_SECONDS + 5)
            await db.commit()
        expected = {"success": True, "complete": True, "present": False,
                    "absence_verified": True, "account_id": "offline-team-account"}
        for changes in ({"success": False}, {"complete": False},
                        {"absence_verified": False}, {"account_id": "wrong"}, {"present": True}):
            with patch.object(self.gateway, "inspect", AsyncMock(return_value={**expected, **changes})):
                self.assertFalse(await self.service._fail_uncertain_invite(submitted["operation_id"]))
            current, _ = await self.state(card)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        with patch.object(self.gateway, "inspect", AsyncMock(return_value=expected)):
            self.assertTrue(await self.service._fail_uncertain_invite(submitted["operation_id"]))
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_cancelled_uncertain_invitation_releases_on_verified_absence_without_grace(self):
        from app.models import WarrantyOperation

        card = await self.card()
        self.gateway.invite_result = {"success": False, "uncertain": True}
        submitted = await self.submit(await self.preview(card, "cancelled@example.com"))
        await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            operation.cancel_requested = True
            await db.commit()

        expected = {"success": True, "complete": True, "present": False,
                    "absence_verified": True, "account_id": "offline-team-account"}
        with patch.object(self.gateway, "inspect", AsyncMock(return_value=expected)):
            self.assertTrue(await self.service._fail_uncertain_invite(submitted["operation_id"]))
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))

    async def test_anonymous_uid_mismatch_releases_immediately_and_requests_new_email(self):
        from app.models import WarrantyOperation

        card = await self.card()
        self.gateway.invite_result = {"success": False, "uncertain": True}
        submitted = await self.submit(await self.preview(card, "anonymous@example.com"))
        await self.service.process(submitted["operation_id"])
        expected = {
            "success": True,
            "complete": True,
            "present": False,
            "account_id": "offline-team-account",
            "anonymous_uid_unmatched": True,
        }
        with patch.object(self.gateway, "inspect", AsyncMock(return_value=expected)):
            self.assertFalse(await self.service._reconcile(submitted["operation_id"]))
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.stage, "failed_anonymous_uid_unmatched")
            self.assertIn("更换邮箱", operation.message)

    async def test_anonymous_uid_mismatch_at_preflight_releases_before_invite(self):
        from app.models import WarrantyOperation

        card = await self.card()
        submitted = await self.submit(await self.preview(card, "anonymous-preflight@example.com"))
        observed = {
            "success": True,
            "complete": True,
            "present": False,
            "account_id": "offline-team-account",
            "anonymous_uid_unmatched": True,
        }
        with patch.object(self.gateway, "inspect", AsyncMock(return_value=observed)):
            await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertEqual(self.gateway.invites, [])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertIn("更换邮箱", operation.message)

    async def test_accepted_invitation_error_cannot_release_successful_send(self):
        from app.models import WarrantyOperation
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "accepted@example.com"))
        op_id = submitted["operation_id"]
        await self.service._select_target(op_id)
        self.assertTrue(await self.service._invite_new(op_id))
        await self.service._failure(op_id, "fixture post-invitation storage failure")
        self.assertFalse(await self.service._fail_uncertain_invite(op_id))
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, op_id)).invite_phase, "accepted")
        await self.service.process(op_id)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, op_id)
            self.assertEqual(operation.status, "queued")
            self.assertGreater(operation.lease_until, get_now())
            operation.lease_until = get_now()-timedelta(seconds=1)
            await db.commit()
        await self.service.process(op_id)
        await self.service.process(op_id)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_official_premium_stale_manual_zero_completes_invitation(self):
        card = await self.card(seat_type="premium")
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.remote_seat_capacity = json.dumps({"prolite": {
                "paid": 2, "available": 2, "occupied": 0, "operational_available": 2}})
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                manual_limit=0, remote_member_count=0, reserved_count=0, limit_source="official"))
            await db.commit()
        await self.redeem(card, "premium@example.com")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(self.gateway.invites, [(1, "premium@example.com", "premium")])

    async def test_closed_workspace_not_probed_or_invited(self):
        from app.models import WarrantyOperation
        card = await self.card()
        async with self.Session() as db:
            (await db.get(Team, 1)).redemption_enabled = False
            await db.commit()
        submitted = await self.submit(await self.preview(card, "closed@example.com"))
        await self.service.process(submitted["operation_id"])
        self.assertEqual(self.gateway.inspections, [])
        self.assertEqual(self.gateway.invites, [])
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, submitted["operation_id"])).status, "failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))

    async def test_workspace_closed_after_reservation_does_not_send(self):
        from app.models import WarrantyOperation
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "late-close@example.com"))
        await self.service._select_target(submitted["operation_id"])
        async with self.Session() as db:
            (await db.get(Team, 1)).redemption_enabled = False
            await db.commit()
        await self.service.process(submitted["operation_id"])
        self.assertEqual(self.gateway.invites, [])
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyOperation, submitted["operation_id"])).status, "failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))

    async def test_existing_authorized_member_cannot_be_redeemed_by_another_card(self):
        first, second = await self.card(), await self.card()
        async with self.Session() as db:
            (await db.get(Team, 1)).max_members = 2
            await db.commit()
        await self.redeem(first, "shared-full@example.com")
        with self.assertRaises(HTTPException) as blocked:
            await self.redeem(second, "shared-full@example.com")
        self.assertEqual(blocked.exception.status_code, 409)
        self.assertEqual(self.gateway.invites, [(1, "shared-full@example.com", "standard")])
        untouched, _ = await self.state(second)
        self.assertEqual((untouched.used_redemptions, untouched.reserved_redemptions), (0, 0))
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual((team.current_members, team.reserved_members), (2, 0))

    async def test_old_member_exit_requires_complete_matching_absence(self):
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": True}
        submitted = await self.submit(await self.preview(card, "next@example.com", old.id))
        await self.service.process(submitted["operation_id"])
        expected = {"success": True, "complete": True, "present": False,
                    "absence_verified": True, "account_id": "offline-team-account"}
        for changes in ({"complete": False}, {"absence_verified": False}, {"account_id": "wrong"}):
            with patch.object(self.gateway, "inspect", AsyncMock(return_value={**expected, **changes})):
                self.assertFalse(await self.service._settle_or_wait_old(submitted["operation_id"]))
            async with self.Session() as db:
                self.assertNotEqual((await db.get(WarrantyBinding, old.id)).state, "removed")
        self.assertEqual(len(self.gateway.invites), 1)

    async def seed_bindings(self, count=25):
        async with self.Session() as db:
            for i in range(count):
                card = RedemptionCode(code=f"SYNC-FIXTURE-{i}", used_redemptions=1, status="used")
                db.add(card)
                await db.flush()
                db.add(WarrantyBinding(card_id=card.id, slot_no=1, email=f"sync-{i}@example.com",
                    team_id=1, account_id="offline-team-account", state="invited",
                    seat_type="standard", operation_id="fixture-op",
                    member_user_id=f"uid-{i}", created_at=get_now()-timedelta(hours=2)))
            await db.commit()

    async def test_more_than_twenty_bindings_are_fairly_polled_and_joined_without_recounting(self):
        await self.seed_bindings()
        reads = []
        async def inspect_many(team, emails):
            reads.append((team, emails))
            return {email: {"success": True, "complete": True, "present": True,
                "status": "joined", "account_id": "offline-team-account", "seat_type": "standard",
                "member_role": "standard-user", "user_id": "uid-" + email.split("@")[0].split("-")[1]}
                for email in emails}
        self.service.gateway = SimpleNamespace(inspect_many=inspect_many)
        await self.service._reconcile_committed_invitations()
        await self.service._reconcile_committed_invitations()
        await self.service._reconcile_committed_invitations()
        self.assertEqual([len(emails) for _, emails in reads], [20, 5])
        async with self.Session() as db:
            bindings = list((await db.scalars(select(WarrantyBinding))).all())
            self.assertEqual({b.state for b in bindings}, {"joined"})
            self.assertTrue(all(b.identity_checked_at for b in bindings))
            self.assertEqual(set((await db.scalars(select(RedemptionCode.used_redemptions))).all()), {1})

    async def test_later_absence_does_not_restore_previously_confirmed_consumption(self):
        from app.models import RedemptionRecord, WarrantyOperation
        from app.services.multi_account_warranty import RECONCILE_ABANDON_SECONDS

        card = await self.card()
        submitted = await self.submit(await self.preview(card, "stale@example.com"))
        await self.service.process(submitted["operation_id"])
        self.gateway.members.pop((1, "stale@example.com"), None)

        async with self.Session() as db:
            binding = await db.scalar(select(WarrantyBinding))
            binding.created_at = get_now() - timedelta(seconds=RECONCILE_ABANDON_SECONDS + 1)
            binding.next_check_at = None
            await db.commit()

        await self.service._reconcile_committed_invitations()

        async with self.Session() as db:
            current_card = await db.get(RedemptionCode, card.id)
            current_binding = await db.scalar(select(WarrantyBinding))
            record = await db.scalar(select(RedemptionRecord))
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(current_card.used_redemptions, 1)
            self.assertEqual(current_binding.state, "invited")
            self.assertEqual(record.status, "active")
            self.assertIn("官方名单", current_binding.last_error)
            self.assertEqual(operation.status, "completed")

    async def test_failure_gets_persistent_backoff_without_starving_later_bindings(self):
        await self.seed_bindings()
        inspected = []
        async def inspect_many(team, emails):
            inspected.extend(emails)
            return {email: {"success": False} for email in emails}
        self.service.gateway = SimpleNamespace(inspect_many=inspect_many)
        await self.service._reconcile_committed_invitations()
        replacement = MultiAccountWarrantyService(self.Session, self.service.gateway)
        await replacement._reconcile_committed_invitations()
        await replacement._reconcile_committed_invitations()
        self.assertEqual(len(inspected), 25)
        self.assertEqual(len(set(inspected)), 25)

    async def test_wrong_workspace_or_uid_cannot_mark_joined(self):
        await self.seed_bindings(1)
        for changes in ({"account_id": "different"}, {"user_id": "different"},
                        {"complete": False}, {"seat_type": "premium"}):
            async with self.Session() as db:
                (await db.scalar(select(WarrantyBinding))).next_check_at = None
                await db.commit()
            result = dict(success=True, complete=True, present=True, status="joined",
                          account_id="offline-team-account", user_id="uid-0",
                          seat_type="standard", member_role="standard-user")
            result.update(changes)
            self.service.gateway = SimpleNamespace(inspect_many=AsyncMock(return_value={"sync-0@example.com": result}))
            await self.service._reconcile_committed_invitations()
            async with self.Session() as db:
                self.assertEqual((await db.scalar(select(WarrantyBinding))).state, "invited")

    async def test_gateway_reads_one_official_snapshot_for_multiple_members(self):
        snapshot = {"success": True, "complete": True, "team_id": 1,
                    "account_id": "offline-team-account", "members": [], "invites": []}
        read = AsyncMock(return_value=snapshot)
        with patch.object(MemberIdentityService, "read_snapshot", read):
            results = await TeamGateway(self.Session).inspect_many(1, ["a@example.com", "b@example.com"])
        self.assertEqual(read.await_count, 1)
        self.assertEqual(len(results), 2)

    async def test_error_reset_accepts_a_rollback_expired_orm_instance(self):
        async with self.Session() as db:
            team = await db.get(Team, 1)
            await db.rollback()
            await TeamService()._reset_error_status(team, db)
            self.assertEqual((await db.get(Team, 1)).error_count, 0)

    async def test_remote_delete_success_survives_refresh_rollback(self):
        service = TeamService()
        async def refresh(team_id, db):
            await db.rollback()
            return {"success": False, "error": "fixture database busy"}
        async with self.Session() as db:
            with patch.object(service, "ensure_access_token", AsyncMock(return_value="fixture")), \
                 patch.object(service.chatgpt_service, "delete_member", AsyncMock(return_value={"success": True})), \
                 patch.object(service, "sync_team_info", refresh):
                result = await service.delete_team_member(1, "uid-0", db, email="a@example.com",
                                                          sync_redemption_records=False)
        self.assertTrue(result["success"], result)
