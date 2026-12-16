"""Multi-account warranty contracts, using disposable SQLite and an offline gateway."""

import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
import app.register.models  # Register the same complete metadata as application startup.
from app.models import (
    RedemptionCode, RedemptionRecord, Team, TeamSeatPool,
    WarrantyBinding, WarrantyMemberGuard, WarrantyOperation,
)
from app.services.multi_account_warranty import (
    INVITE_UNCERTAIN_MAX_SECONDS, MultiAccountWarrantyService, TeamGateway,
    _acquire_member, _remote_workspace_terminal_status, digest,
)
from app.utils.time_utils import get_now


class OfflineMembershipGateway:
    """Models remote effects separately from local transactions; never makes network calls."""

    def __init__(self):
        self.members = {}
        self.invites = []
        self.removals = []
        self.inspections = []
        self.invite_result = {"success": True, "status": "invited"}
        self.remove_result = {"success": True, "status": "absent"}
        self.remove_results = {}
        self.invite_started = asyncio.Event()
        self.invite_release = None

    async def inspect(self, team_id, email):
        self.inspections.append((team_id, email))
        member = self.members.get((team_id, email))
        return {
            "success": True,
            "complete": True,
            "account_id": "offline-team-account" if team_id == 1 else None,
            "absence_verified": member is None,
            "present": member is not None,
            "status": member["status"] if member else "absent",
            "seat_type": member["seat_type"] if member else "standard",
            "managed": bool(member),
            "standard_count": 1 + sum(
                tid == team_id and item["seat_type"] == "standard"
                for (tid, _email), item in self.members.items()
            ),
            "premium_count": sum(
                tid == team_id and item["seat_type"] == "premium"
                for (tid, _email), item in self.members.items()
            ),
        }

    async def invite(self, team_id, email, seat_type):
        self.invites.append((team_id, email, seat_type))
        self.invite_started.set()
        if self.invite_release is not None:
            await self.invite_release.wait()
        result = dict(self.invite_result)
        if result.get("success"):
            self.members[(team_id, email)] = {
                "seat_type": seat_type,
                "status": result.get("status", "invited"),
            }
        return result

    async def remove(self, team_id, email):
        self.removals.append((team_id, email))
        result = dict(self.remove_results.get((team_id, email), self.remove_result))
        if result.get("success"):
            self.members.pop((team_id, email), None)
        return result


class MultiAccountWarrantyTests(unittest.IsolatedAsyncioTestCase):
    def test_token_revoked_is_terminal_workspace_loss_for_member_removal(self):
        self.assertEqual(
            _remote_workspace_terminal_status({
                "success": False,
                "status_code": 401,
                "error_code": "token_revoked",
                "error": "上游成员名单请求失败（HTTP 401 / token_revoked），未发送删除",
            }),
            "deactivated",
        )

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="warranty-test-")
        database = Path(self.tmp.name) / "warranty.db"
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///" + database.as_posix(),
            connect_args={"timeout": 10},
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure_connection(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.close()

        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        self.gateway = OfflineMembershipGateway()
        self.service = self.new_service()
        self.sequence = 0
        async with self.Session() as db:
            db.add(Team(
                id=1,
                email="owner@example.com",
                access_token_encrypted="offline-fixture",
                account_id="offline-team-account",
                team_name="Offline warranty team",
                status="active",
                pool_type="normal",
                warranty_seat_enabled=True,
                current_members=1,
                reserved_members=0,
                max_members=20,
            ))
            await db.commit()

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.engine.dispose()
        self.tmp.cleanup()

    def new_service(self):
        return MultiAccountWarrantyService(session_factory=self.Session, gateway=self.gateway)

    async def card(self, *, max_redemptions=3, max_bindings=1,
                   start_mode="creation", duration_hours=24, activation_deadline=None,
                   seat_type="standard"):
        self.sequence += 1
        card = RedemptionCode(
            code=f"OFFLINE-WARRANTY-{self.sequence}",
            created_at=get_now(),
            status="unused",
            seat_type=seat_type,
            delivery_mode_snapshot="invite",
        )
        self.service.configure_card(
            card,
            max_redemptions=max_redemptions,
            max_bindings=max_bindings,
            warranty_start_mode=start_mode,
            warranty_duration_hours=duration_hours,
            activation_deadline=activation_deadline,
        )
        async with self.Session() as db:
            db.add(card)
            await db.commit()
        return card

    async def preview(self, card, email, old_binding_id=None, *, service=None):
        service = service or self.service
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            session_token = service.issue_session(current)
            preview = await service.preview(db, session_token, email, old_binding_id)
        self.assertTrue(preview["success"], preview)
        return session_token, preview["confirmation_token"]

    async def submit(self, confirmation, *, accepted=True, service=None):
        service = service or self.service
        async with self.Session() as db:
            return await service.submit(db, confirmation[0], confirmation[1], accepted)

    async def redeem(self, card, email, old_binding_id=None):
        result = await self.submit(await self.preview(card, email, old_binding_id))
        await self.service.process(result["operation_id"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, result["operation_id"])
            self.assertEqual(operation.status, "completed", operation.message)
        return result

    async def legacy_shared_grant(self, card, email):
        # Seed pre-policy data only. Existing shared grants must still be cleaned
        # up safely, although new public submissions now reject used emails.
        with patch("app.services.redemption_email_policy.require_unused_redemption_email", AsyncMock()):
            return await self.redeem(card, email)

    async def state(self, card):
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            snapshot = await self.service.snapshot(db, current)
        return current, snapshot

    async def active_bindings(self, card):
        async with self.Session() as db:
            return list((await db.scalars(select(WarrantyBinding).where(
                WarrantyBinding.card_id == card.id,
                WarrantyBinding.state != "removed",
            ))).all())

    async def test_configuration_persists_explicit_finite_and_unlimited_policies(self):
        finite = await self.card(max_redemptions=7, max_bindings=2, duration_hours=36)
        unlimited = await self.card(max_redemptions=None, max_bindings=3)
        async with self.Session() as db:
            finite = await db.get(RedemptionCode, finite.id)
            unlimited = await db.get(RedemptionCode, unlimited.id)
            self.assertEqual(finite.redemption_policy, "multi_account")
            self.assertEqual((finite.max_redemptions, finite.max_bindings), (7, 2))
            self.assertEqual(finite.warranty_duration_hours, 36)
            self.assertEqual((finite.used_redemptions, finite.reserved_redemptions), (0, 0))
            self.assertIsNone(unlimited.max_redemptions)
            self.assertEqual(unlimited.max_bindings, 3)
            self.assertFalse(finite.reusable_by_seat)

    async def test_invalid_configuration_rejects_zero_limits_and_missing_activation_deadline(self):
        invalid = (
            {"max_redemptions": 0},
            {"max_redemptions": -1},
            {"max_bindings": 0},
            {"warranty_duration_hours": 0},
            {"warranty_start_mode": "first_success", "activation_deadline": None},
        )
        for change in invalid:
            with self.subTest(change=change):
                options = dict(max_redemptions=3, max_bindings=1,
                               warranty_start_mode="creation", warranty_duration_hours=24,
                               activation_deadline=None)
                options.update(change)
                with self.assertRaises((ValueError, HTTPException)):
                    self.service.configure_card(RedemptionCode(code="INVALID"), **options)

    async def test_created_clock_runs_before_first_use_and_is_not_extended_by_replacement(self):
        card = await self.card(duration_hours=48)
        initial, snapshot = await self.state(card)
        self.assertIsNone(initial.used_at)
        self.assertIsNotNone(initial.warranty_started_at)
        self.assertEqual(initial.warranty_deadline - initial.warranty_started_at, timedelta(hours=48))
        self.assertEqual(snapshot["warranty_start_mode"], "creation")
        self.assertIsNotNone(snapshot["warranty_deadline"])
        deadline = initial.warranty_deadline
        await self.redeem(card, "first@example.com")
        old = (await self.active_bindings(card))[0]
        await self.redeem(card, "second@example.com", old.id)
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_deadline, deadline)
        self.assertEqual(current.used_redemptions, 2)

    async def test_first_success_clock_ignores_failed_invitation(self):
        card = await self.card(start_mode="first_success", duration_hours=12,
                               activation_deadline=get_now() + timedelta(days=2))
        current, _ = await self.state(card)
        self.assertIsNone(current.warranty_started_at)
        self.assertIsNone(current.warranty_deadline)
        self.gateway.invite_result = {
            "success": False, "uncertain": False, "status_code": 400,
            "error": "invitation rejected",
        }
        failed = await self.submit(await self.preview(card, "first@example.com"))
        await self.service.process(failed["operation_id"])
        current, _ = await self.state(card)
        self.assertIsNone(current.warranty_started_at)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.gateway.invite_result = {"success": True, "status": "invited"}
        before = get_now()
        await self.redeem(card, "first@example.com")
        current, _ = await self.state(card)
        self.assertGreaterEqual(current.warranty_started_at, before)
        self.assertEqual(current.warranty_deadline - current.warranty_started_at, timedelta(hours=12))

    async def test_unaccepted_confirmation_has_no_persistent_or_remote_effect(self):
        card = await self.card()
        confirmation = await self.preview(card, "first@example.com")
        with self.assertRaises(HTTPException):
            await self.submit(confirmation, accepted=False)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 0)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_confirmation_is_bound_to_the_card_session(self):
        first, second = await self.card(), await self.card()
        first_confirmation = await self.preview(first, "first@example.com")
        second_confirmation = await self.preview(second, "second@example.com")
        with self.assertRaises(HTTPException):
            await self.submit((second_confirmation[0], first_confirmation[1]))
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 0)
        self.assertEqual(self.gateway.invites, [])

    async def test_duplicate_confirmation_survives_new_service_without_double_charge(self):
        card = await self.card(max_redemptions=1)
        confirmation = await self.preview(card, "first@example.com")
        first = await self.submit(confirmation)
        restarted = self.new_service()
        second = await self.submit(confirmation, service=restarted)
        self.assertEqual(first["operation_id"], second["operation_id"])
        self.assertEqual(first["operation_token"], second["operation_token"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        await restarted.process(first["operation_id"])
        again = await self.submit(confirmation, service=self.new_service())
        self.assertEqual(again["operation_id"], first["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(len(self.gateway.invites), 1)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionRecord)), 1)

    async def test_independent_workers_cannot_reserve_last_use_twice(self):
        card = await self.card(max_redemptions=1, max_bindings=2)
        second_worker = self.new_service()
        first_confirmation = await self.preview(card, "first@example.com")
        second_confirmation = await self.preview(card, "second@example.com", service=second_worker)
        results = await asyncio.gather(
            self.submit(first_confirmation),
            self.submit(second_confirmation, service=second_worker),
            return_exceptions=True,
        )
        accepted = [item for item in results if isinstance(item, dict) and item.get("success")]
        rejected = [item for item in results if isinstance(item, HTTPException)]
        self.assertEqual(len(accepted), 1, results)
        self.assertEqual(len(rejected), 1, results)
        self.assertEqual(rejected[0].status_code, 409)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        async with self.Session() as db:
            operations = list((await db.scalars(select(WarrantyOperation))).all())
            self.assertEqual(len(operations), 1)
        await second_worker.process(accepted[0]["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_pending_invitation_occupies_slot_and_full_card_requires_explicit_selection(self):
        card = await self.card(max_bindings=2)
        await self.redeem(card, "first@example.com")
        await self.redeem(card, "second@example.com")
        current, snapshot = await self.state(card)
        self.assertEqual(snapshot["binding_count"], 2)
        self.assertEqual({row["email"] for row in snapshot["bindings"]},
                         {"first@example.com", "second@example.com"})
        self.assertTrue(all(row["id"] for row in snapshot["bindings"]))
        self.assertTrue(all(row["state"] == "invited" for row in snapshot["bindings"]))
        with self.assertRaises(HTTPException):
            await self.preview(card, "third@example.com")
        self.assertEqual(self.gateway.removals, [])
        old = next(row for row in snapshot["bindings"] if row["email"] == "first@example.com")
        await self.redeem(card, "third@example.com", old["id"])
        self.assertEqual(self.gateway.removals, [(1, "first@example.com")])
        self.assertEqual({row.email for row in await self.active_bindings(card)},
                         {"second@example.com", "third@example.com"})

    async def test_replacement_cannot_select_another_cards_binding(self):
        first, second = await self.card(), await self.card()
        await self.redeem(first, "first@example.com")
        foreign_binding = (await self.active_bindings(first))[0]
        with self.assertRaises(HTTPException):
            await self.preview(second, "second@example.com", foreign_binding.id)
        self.assertEqual(self.gateway.removals, [])
        self.assertEqual(len(await self.active_bindings(first)), 1)

    async def test_total_success_limit_remains_after_account_replacement(self):
        card = await self.card(max_redemptions=2)
        await self.redeem(card, "first@example.com")
        old = (await self.active_bindings(card))[0]
        await self.redeem(card, "second@example.com", old.id)
        replacement = (await self.active_bindings(card))[0]
        with self.assertRaises(HTTPException):
            await self.preview(card, "third@example.com", replacement.id)
        current, snapshot = await self.state(card)
        self.assertEqual(current.used_redemptions, 2)
        self.assertEqual(snapshot["remaining_redemptions"], 0)
        self.assertEqual(len(self.gateway.invites), 2)

    async def test_unlimited_redemptions_still_obey_single_binding_cap(self):
        card = await self.card(max_redemptions=None, max_bindings=1)
        old_id = None
        for email in ("first@example.com", "second@example.com", "third@example.com"):
            await self.redeem(card, email, old_id)
            bindings = await self.active_bindings(card)
            self.assertEqual(len(bindings), 1)
            self.assertEqual(bindings[0].email, email)
            old_id = bindings[0].id
        current, snapshot = await self.state(card)
        self.assertEqual(current.used_redemptions, 3)
        self.assertIsNone(snapshot["remaining_redemptions"])

    async def test_unknown_invitation_keeps_quota_and_does_not_resend_after_restart(self):
        """After grace, only a complete matching absence may release the reservation."""
        card = await self.card()
        self.gateway.invite_result = {"success": False, "uncertain": True, "error": "response lost"}
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "queued")
            self.assertEqual(operation.stage, "awaiting_invite_visibility")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        # 重启后不会重复发送邀请，只是继续核查。
        await self.new_service().process(submitted["operation_id"])
        self.assertEqual(len(self.gateway.invites), 1)
        # 超过有界等待仍未被官方名单证实：判失败并释放名额，用户可重新发起。
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.created_at = get_now() - timedelta(seconds=INVITE_UNCERTAIN_MAX_SECONDS + 5)
            op.lease_until = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.new_service().process(submitted["operation_id"])
        current, snapshot = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertTrue(snapshot["can_redeem"])
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_expiry_between_confirmation_and_execution_never_invites_or_reactivates(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.warranty_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertIn(current.warranty_state, {"closing", "closed", "expired", "destroyed"})
        self.assertEqual(current.used_redemptions, 0)
        self.assertEqual(self.gateway.invites, [])
        with self.assertRaises(HTTPException):
            await self.preview(card, "second@example.com")
        await self.new_service().process(submitted["operation_id"])
        self.assertEqual(self.gateway.invites, [])

    async def test_close_while_invitation_in_flight_cleans_up_late_success(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        self.gateway.invite_release = asyncio.Event()
        execution = asyncio.create_task(self.service.process(submitted["operation_id"]))
        try:
            await asyncio.wait_for(self.gateway.invite_started.wait(), timeout=10)
            async with self.Session() as db:
                current = await db.get(RedemptionCode, card.id)
                closing = await self.new_service().close(db, current, reason="manual")
            disabled, _ = await self.state(card)
            self.assertIn(disabled.warranty_state, {"closing", "closed", "destroyed"})
            self.gateway.invite_release.set()
            await asyncio.wait_for(execution, timeout=10)
            await self.new_service().process(closing["operation_id"])
        finally:
            self.gateway.invite_release.set()
            if not execution.done():
                execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        current, _ = await self.state(card)
        self.assertIn(current.warranty_state, {"closing", "closed", "destroyed"})
        self.assertEqual(current.used_redemptions, 0)
        self.assertEqual(await self.active_bindings(card), [])
        self.assertNotIn((1, "first@example.com"), self.gateway.members)
        with self.assertRaises(HTTPException):
            await self.preview(card, "second@example.com")

    async def test_closing_one_card_preserves_membership_authorized_by_another(self):
        first, second = await self.card(), await self.card()
        await self.redeem(first, "shared@example.com")
        await self.legacy_shared_grant(second, "shared@example.com")
        self.assertEqual(len(self.gateway.invites), 1)
        async with self.Session() as db:
            closing = await self.service.close(db, await db.get(RedemptionCode, first.id))
        await self.service.process(closing["operation_id"])
        first_state, _ = await self.state(first)
        second_state, _ = await self.state(second)
        self.assertEqual(first_state.warranty_state, "destroyed")
        self.assertEqual(second_state.warranty_state, "active")
        self.assertEqual(second_state.used_redemptions, 1)
        self.assertEqual(await self.active_bindings(first), [])
        self.assertEqual([row.email for row in await self.active_bindings(second)], ["shared@example.com"])
        self.assertIn((1, "shared@example.com"), self.gateway.members)
        self.assertEqual(self.gateway.removals, [])
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual((team.current_members, team.reserved_members), (2, 0))

    async def test_rejected_new_invitation_after_old_removal_is_partial_and_does_not_charge(self):
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.invite_result = {
            "success": False, "uncertain": False, "status_code": 400,
            "error": "new invitation rejected",
        }
        submitted = await self.submit(await self.preview(card, "new@example.com", old.id))
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(await self.active_bindings(card), [])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertNotIn((1, "old@example.com"), self.gateway.members)
        self.assertNotIn((1, "new@example.com"), self.gateway.members)
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertEqual(operation.stage, "failed_after_old_release")
            self.assertTrue(operation.old_released)
            history = list((await db.scalars(select(RedemptionRecord).where(
                RedemptionRecord.code == card.code))).all())
            self.assertEqual([(row.email, row.status) for row in history], [("old@example.com", "revoked")])
            team = await db.get(Team, 1)
            self.assertEqual((team.current_members, team.reserved_members), (1, 0))

    async def test_full_team_can_transfer_exclusively_owned_seat_without_capacity_leak(self):
        card = await self.card()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.max_members = 2
            await db.commit()
        await self.redeem(card, "old@example.com")
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual(team.current_members, team.max_members)
            team.status = "full"
            await db.commit()
        old = (await self.active_bindings(card))[0]
        await self.redeem(card, "new@example.com", old.id)
        self.assertEqual([row.email for row in await self.active_bindings(card)], ["new@example.com"])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual((team.current_members, team.reserved_members, team.max_members), (2, 0, 2))

    async def test_close_after_shared_target_preflight_does_not_create_second_grant_in_old_slot(self):
        first, second = await self.card(), await self.card()
        await self.redeem(first, "old@example.com")
        await self.redeem(second, "shared@example.com")
        old = (await self.active_bindings(first))[0]
        # This replacement was already submitted before the new email policy.
        with patch("app.services.redemption_email_policy.require_unused_redemption_email", AsyncMock()):
            submitted = await self.submit(await self.preview(first, "shared@example.com", old.id))
        # Pause at the durable preflight boundary, before the old slot is released.
        await self.service._select_target(submitted["operation_id"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertTrue(operation.target_was_present)
            self.assertEqual(operation.invite_phase, "accepted")
            self.assertFalse(operation.old_released)
            closing = await self.service.close(db, await db.get(RedemptionCode, first.id))
        await self.service.process(closing["operation_id"])
        first_state, _ = await self.state(first)
        self.assertEqual(first_state.warranty_state, "destroyed")
        self.assertEqual((first_state.used_redemptions, first_state.reserved_redemptions), (1, 0))
        self.assertEqual(await self.active_bindings(first), [])
        self.assertEqual([row.email for row in await self.active_bindings(second)], ["shared@example.com"])
        self.assertIn((1, "shared@example.com"), self.gateway.members)
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(len(self.gateway.invites), 2)

    async def test_cleanup_continues_after_first_removal_fails_and_reports_each_result(self):
        card = await self.card(max_bindings=2)
        await self.redeem(card, "first@example.com")
        await self.redeem(card, "second@example.com")
        self.gateway.remove_results[(1, "first@example.com")] = {
            "success": False, "uncertain": False, "status_code": 403,
            "error": "first removal denied",
        }
        async with self.Session() as db:
            closing = await self.service.close(db, await db.get(RedemptionCode, card.id))
        await self.service.process(closing["operation_id"])
        current, snapshot = await self.state(card)
        self.assertEqual(current.warranty_state, "closing")
        self.assertEqual(self.gateway.removals, [(1, "first@example.com"), (1, "second@example.com")])
        items = {row["email"]: row for row in snapshot["cleanup_items"]}
        self.assertEqual(set(items), {"first@example.com", "second@example.com"})
        self.assertTrue(items["first@example.com"]["error"])
        self.assertNotEqual(items["first@example.com"]["state"], "removed")
        self.assertEqual(items["second@example.com"]["remove_phase"], "confirmed")
        self.assertEqual(items["second@example.com"]["state"], "removed")
        self.assertIsNone(items["second@example.com"]["error"])
        self.assertIn((1, "first@example.com"), self.gateway.members)
        self.assertNotIn((1, "second@example.com"), self.gateway.members)

    async def test_uncertain_removal_absence_requires_settlement_before_replacement_continues(self):
        """结果未知时自动查名单，不要求持卡人或管理员手动继续。"""
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": True, "error": "response lost"}
        self.gateway.verify_removal = AsyncMock(side_effect=AssertionError("unknown DELETE must not auto-settle"))
        session_token, confirmation_token = await self.preview(card, "new@example.com", old.id)
        submitted = await self.submit((session_token, confirmation_token))
        await self.service.process(submitted["operation_id"])
        # 等待下一次自动核验，不重复邀请。
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "queued")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 1))
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        # 完整官方名单确认缺席后，下一次自动核验即可继续。
        self.gateway.members.pop((1, "old@example.com"))
        async with self.Session() as db:
            (await db.get(WarrantyOperation, submitted["operation_id"])).lease_until = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (2, 0))
        self.assertEqual([row.email for row in await self.active_bindings(card)], ["new@example.com"])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard"), (1, "new@example.com", "standard")])
        self.gateway.verify_removal.assert_not_awaited()
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard"), (1, "new@example.com", "standard")])
        self.gateway.verify_removal.assert_not_awaited()

    async def preparing_settled_removal(self):
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": True, "request_settled": True,
            "removal_evidence": {"team_id": 1, "account_id": "offline-team-account", "email": "old@example.com",
                "target": "member", "user_id": "original-member-id", "status_code": 200}}
        self.gateway.verify_removal = AsyncMock(return_value={"success": True, "complete": True,
            "present": True, "account_id": "offline-team-account"})
        submitted = await self.submit(await self.preview(card, "new@example.com", old.id))
        await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            binding = await db.get(WarrantyBinding, old.id)
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(binding.remove_phase, "confirming")
            self.assertEqual(op.stage, "awaiting_removal_visibility")
        return card, old, submitted

    async def test_settled_delete_waits_for_complete_absence_and_resumes_original_replacement_after_restart(self):
        from app.models import WarrantyEvent
        card, old, submitted = await self.preparing_settled_removal()
        self.gateway.members.pop((1, "old@example.com"))
        self.gateway.verify_removal.return_value = {"success": False, "complete": False}
        await self.new_service().process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 1))
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        self.gateway.verify_removal.return_value = {"success": True, "complete": True,
            "present": False, "account_id": "offline-team-account"}
        await self.new_service().process(submitted["operation_id"])
        await self.new_service().process(submitted["operation_id"])
        current, snapshot = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (2, 0))
        self.assertTrue(snapshot["can_redeem"])
        self.assertEqual([row.email for row in await self.active_bindings(card)], ["new@example.com"])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard"), (1, "new@example.com", "standard")])
        async with self.Session() as db:
            events = (await db.scalars(select(WarrantyEvent.kind).where(
                WarrantyEvent.operation_id == submitted["operation_id"]))).all()
            self.assertEqual(events.count("removal_response_completed"), 1)
            self.assertEqual(events.count("removal_visibility_confirmed"), 1)
            self.assertEqual((await db.get(WarrantyBinding, old.id)).remove_attempts, 1)

    async def test_deleted_workspace_releases_confirming_grant_once_without_remote_retry(self):
        card, old, submitted = await self.preparing_settled_removal()
        async with self.Session() as db:
            (await db.get(Team, 1)).status = "deleted"
            await db.commit()
        for _ in range(2):
            self.assertTrue(await self.service._remove_binding(
                old.id, submitted["operation_id"], reason="replacement"))
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 1))
        self.assertEqual(await self.active_bindings(card), [])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        async with self.Session() as db:
            self.assertTrue((await db.get(WarrantyOperation, submitted["operation_id"])).old_released)
            self.assertEqual((await db.get(WarrantyBinding, old.id)).state, "removed")

    async def test_deleted_workspace_with_changed_identity_keeps_confirming_grant(self):
        card, old, submitted = await self.preparing_settled_removal()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.status, team.account_id = "deleted", "other-workspace"
            await db.commit()
        self.assertFalse(await self.service._remove_binding(
            old.id, submitted["operation_id"], reason="replacement"))
        self.assertEqual(len(await self.active_bindings(card)), 1)

    async def changed_during_removal_observation(self, change):
        card, old, submitted = await self.preparing_settled_removal()

        async def changed_during_read(evidence):
            async with self.Session() as db:
                if change == "workspace":
                    (await db.get(Team, 1)).account_id = "reimported-workspace"
                elif change == "binding":
                    (await db.get(WarrantyBinding, old.id)).version += 1
                else:
                    guard = await db.scalar(select(WarrantyMemberGuard).where(WarrantyMemberGuard.email == "old@example.com"))
                    guard.owner = "another-operation"
                await db.commit()
            return {"success": True, "complete": True, "present": False, "account_id": "offline-team-account"}

        self.gateway.verify_removal.side_effect = changed_during_read
        await self.new_service().process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 1))
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        self.assertEqual([row.id for row in await self.active_bindings(card)], [old.id])

    async def test_settled_removal_rechecks_workspace_after_observation(self):
        await self.changed_during_removal_observation("workspace")

    async def test_settled_removal_rechecks_binding_after_observation(self):
        await self.changed_during_removal_observation("binding")

    async def test_settled_removal_rechecks_guard_after_observation(self):
        await self.changed_during_removal_observation("guard")

    async def test_card_closing_during_settled_removal_read_never_invites_new_target(self):
        card, old, submitted = await self.preparing_settled_removal()
        self.gateway.members.pop((1, "old@example.com"))

        async def close_during_read(evidence):
            async with self.Session() as db:
                await self.service.close(db, await db.get(RedemptionCode, card.id))
            return {"success": True, "complete": True, "present": False, "account_id": "offline-team-account"}

        self.gateway.verify_removal.side_effect = close_during_read
        await self.new_service().process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "closing")
        self.assertEqual(current.used_redemptions, 1)
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])

    async def test_closure_settles_completed_delete_without_resending_or_inviting(self):
        card, old, submitted = await self.preparing_settled_removal()
        self.gateway.members.pop((1, "old@example.com"))
        async with self.Session() as db:
            closed = await self.service.close(db, await db.get(RedemptionCode, card.id))
        self.gateway.verify_removal.return_value = {"success": True, "complete": True,
            "present": False, "account_id": "offline-team-account"}
        await self.new_service().process(closed["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])

    async def test_simultaneous_settled_removal_observations_release_grant_once(self):
        from app.models import WarrantyEvent
        card, old, submitted = await self.preparing_settled_removal()
        arrived = 0
        both = asyncio.Event()

        async def complete_read(evidence):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                both.set()
            await asyncio.wait_for(both.wait(), timeout=5)
            return {"success": True, "complete": True, "present": False, "account_id": "offline-team-account"}

        self.gateway.verify_removal.side_effect = complete_read
        results = await asyncio.gather(*(self.new_service()._confirm_removal(old.id, submitted["operation_id"]) for _ in range(2)))
        self.assertEqual(results, [True, True])
        async with self.Session() as db:
            count = await db.scalar(select(func.count(WarrantyEvent.id)).where(
                WarrantyEvent.operation_id == submitted["operation_id"], WarrantyEvent.kind == "removal_visibility_confirmed"))
            self.assertEqual(count, 1)
            self.assertEqual((await db.get(WarrantyBinding, old.id)).version, old.version + 1)
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])

    async def test_late_preinvite_observation_cannot_repeat_another_workers_completed_invitation(self):
        card, old, submitted = await self.preparing_settled_removal()
        self.gateway.members.pop((1, "old@example.com"))
        self.gateway.verify_removal.return_value = {"success": True, "complete": True,
            "present": False, "account_id": "offline-team-account"}
        await self.service._confirm_removal(old.id, submitted["operation_id"])
        original_inspect = self.gateway.inspect
        first_started, release_first = asyncio.Event(), asyncio.Event()
        reads = 0

        async def delayed_inspect(team_id, email):
            nonlocal reads
            observed = await original_inspect(team_id, email)
            reads += 1
            if reads == 1:
                first_started.set()
                await asyncio.wait_for(release_first.wait(), timeout=5)
            return observed

        self.gateway.inspect = delayed_inspect
        late = asyncio.create_task(self.new_service()._invite_new(submitted["operation_id"]))
        await asyncio.wait_for(first_started.wait(), timeout=5)
        try:
            self.assertTrue(await self.new_service()._invite_new(submitted["operation_id"]))
        finally:
            release_first.set()
        self.assertTrue(await late)
        await self.service._commit_grant(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (2, 0))
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard"), (1, "new@example.com", "standard")])

    async def test_completed_delete_without_durable_response_evidence_stays_uncertain(self):
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": True, "request_settled": True,
            "removal_evidence": {"team_id": 1, "account_id": "offline-team-account", "email": "old@example.com",
                "target": "member", "user_id": "original-member-id", "status_code": 200}}
        self.gateway.verify_removal = AsyncMock(side_effect=AssertionError("response evidence was not committed"))
        submitted = await self.submit(await self.preview(card, "new@example.com", old.id))
        original_event = self.service._event

        async def fail_before_evidence_commit(db, card_id, kind, detail, operation_id=None):
            if kind == "removal_response_completed":
                raise RuntimeError("simulated process interruption before response journal commit")
            return await original_event(db, card_id, kind, detail, operation_id)

        with patch.object(self.service, "_event", side_effect=fail_before_evidence_commit), \
                self.assertLogs("app.services.multi_account_warranty", level="ERROR"):
            await self.service.process(submitted["operation_id"])
        self.gateway.members.pop((1, "old@example.com"))
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.lease_until = get_now() - timedelta(seconds=1)
            guard = await db.scalar(select(WarrantyMemberGuard).where(WarrantyMemberGuard.email == "old@example.com"))
            guard.lease_until = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.new_service().recover()
        # 中断发生在响应证据落库之前；官方名单已确认旧账号缺席，视为自助退出并继续。
        for _ in range(3):
            await self.new_service().process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (2, 0))
        self.assertEqual([row.email for row in await self.active_bindings(card)], ["new@example.com"])
        # 只发起过一次移除请求，且从未依赖响应证据自动结算。
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.gateway.verify_removal.assert_not_awaited()

    async def returning_invite_cannot_reopen_settled_task(self, *, cancelled):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "new@example.com"))
        await self.service._select_target(submitted["operation_id"])
        self.gateway.invite_result = {"success": False, "uncertain": True, "error": "late lost response"}
        self.gateway.invite_release = asyncio.Event()
        pending = asyncio.create_task(self.new_service()._invite_new(submitted["operation_id"]))
        await asyncio.wait_for(self.gateway.invite_started.wait(), timeout=5)
        try:
            self.gateway.members[(1, "new@example.com")] = {"seat_type": "standard", "status": "joined"}
            self.assertTrue(await self.new_service()._reconcile(submitted["operation_id"]))
            if cancelled:
                async with self.Session() as db:
                    await self.service.close(db, await db.get(RedemptionCode, card.id))
                self.assertTrue(await self.new_service()._terminate_operation(submitted["operation_id"]))
            else:
                await self.new_service()._commit_grant(submitted["operation_id"])
        finally:
            self.gateway.invite_release.set()
        self.assertEqual(await pending, not cancelled)
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(op.status, "cancelled" if cancelled else "completed")
            self.assertEqual(op.invite_phase, "settled" if cancelled else "accepted")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0 if cancelled else 1, 0))
        self.assertEqual(self.gateway.invites, [(1, "new@example.com", "standard")])

    async def test_late_failed_invite_response_cannot_reopen_completed_task(self):
        await self.returning_invite_cannot_reopen_settled_task(cancelled=False)

    async def test_late_failed_invite_response_cannot_reopen_cancelled_task(self):
        await self.returning_invite_cannot_reopen_settled_task(cancelled=True)

    async def test_uncertain_invitation_settled_absent_releases_quota_without_resending(self):
        card = await self.card()
        self.gateway.invite_result = {"success": False, "uncertain": True, "error": "response lost"}
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        await self.service.process(submitted["operation_id"])
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            with self.assertRaises(HTTPException):
                await self.service.resolve_uncertain(db, current, submitted["operation_id"],
                    target="invite", outcome="absent", request_settled=False,
                    note="the member is currently absent")
            resolved = await self.service.resolve_uncertain(db, current, submitted["operation_id"],
                target="invite", outcome="absent", request_settled=True,
                note="original invitation request ended without creating a member")
            self.assertEqual(resolved["status"], "failed")
        await self.new_service().process(submitted["operation_id"])
        current, snapshot = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertTrue(snapshot["can_redeem"])
        self.assertEqual(await self.active_bindings(card), [])
        self.assertEqual(self.gateway.invites, [(1, "first@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [])

    async def test_recover_registers_expired_closure_without_calling_any_gateway_method(self):
        created = await self.card()
        inactive = await self.card(start_mode="first_success", activation_deadline=get_now() + timedelta(days=1))
        await self.redeem(created, "first@example.com")
        async with self.Session() as db:
            first = await db.get(RedemptionCode, created.id)
            second = await db.get(RedemptionCode, inactive.id)
            first.warranty_deadline = second.activation_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        calls_before = tuple(map(len, (self.gateway.invites, self.gateway.removals, self.gateway.inspections)))
        await self.new_service().recover()
        await self.new_service().recover()
        self.assertEqual(tuple(map(len, (self.gateway.invites, self.gateway.removals, self.gateway.inspections))), calls_before)
        async with self.Session() as db:
            closures = list((await db.scalars(select(WarrantyOperation).where(WarrantyOperation.kind == "close"))).all())
            self.assertEqual(len(closures), 2)
            self.assertTrue(all(operation.status == "queued" for operation in closures))
            for card in (created, inactive):
                current = await db.get(RedemptionCode, card.id)
                self.assertEqual((current.status, current.warranty_state), ("closing", "closing"))
        self.assertIn((1, "first@example.com"), self.gateway.members)

    async def test_shared_effect_change_at_removal_boundary_requires_new_confirmation(self):
        first, second = await self.card(), await self.card()
        await self.redeem(first, "shared@example.com")
        await self.legacy_shared_grant(second, "shared@example.com")
        old = (await self.active_bindings(first))[0]
        submitted = await self.submit(await self.preview(first, "new@example.com", old.id))
        remove_binding = self.service._remove_binding

        async def close_other_card_before_atomic_removal(binding_id, owner, **options):
            # The preview and preliminary read observed a protected shared member.
            # End the other entitlement immediately before the atomic final check.
            async with self.Session() as db:
                await self.new_service().close(db, await db.get(RedemptionCode, second.id))
            return await remove_binding(binding_id, owner, **options)

        with patch.object(self.service, "_remove_binding", side_effect=close_other_card_before_atomic_removal):
            await self.service.process(submitted["operation_id"])
        self.assertEqual(self.gateway.removals, [])
        self.assertEqual(self.gateway.invites, [(1, "shared@example.com", "standard")])
        self.assertEqual([row.email for row in await self.active_bindings(first)], ["shared@example.com"])
        current, _ = await self.state(first)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertFalse(operation.old_released)

    async def test_reimported_team_identity_blocks_old_removal_and_prepared_invitation(self):
        bound, pending = await self.card(), await self.card()
        await self.redeem(bound, "old@example.com")
        submitted = await self.submit(await self.preview(pending, "new@example.com"))
        await self.service._select_target(submitted["operation_id"])
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.account_id = "different-upstream-workspace"
            await db.commit()
            closing = await self.service.close(db, await db.get(RedemptionCode, bound.id))
        await self.service.process(submitted["operation_id"])
        await self.service.process(closing["operation_id"])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [])
        bound_state, snapshot = await self.state(bound)
        pending_state, _ = await self.state(pending)
        self.assertEqual(bound_state.warranty_state, "closing")
        self.assertEqual(pending_state.used_redemptions, 0)
        self.assertTrue(snapshot["cleanup_items"][0]["error"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertNotEqual(operation.status, "completed")
            binding = await db.get(WarrantyBinding, (await self.active_bindings(bound))[0].id)
            self.assertEqual(binding.account_id, "offline-team-account")

    async def test_real_gateway_always_requires_official_membership_evidence(self):
        from app.services.team import team_service
        gateway = TeamGateway(self.Session)
        responses = (
            {"success": True, "data": {"account_invites": []}},
            {"success": True, "data": {"account_invites": [{"email_address": "other@example.com", "status": "pending"}]}},
            {"success": True, "data": {"account_invites": [{"id": "unidentified-invitation"}]}},
            {"success": True, "data": {"account_invites": [{"email": "first@example.com", "status": "revoked"}]}},
            {"success": True, "data": {"account_invites": [
                {"email_address": "FIRST@EXAMPLE.COM", "status": "pending", "seat_type": "default"}]}},
        )
        for response in responses:
            with self.subTest(response=response):
                send = AsyncMock(return_value=response)
                members = AsyncMock(return_value={"success": True, "complete": True, "present": False,
                    "account_id": "offline-team-account"})
                with patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
                     patch.object(team_service.chatgpt_service, "send_invite", send), \
                     patch.object(gateway, "inspect", members):
                    result = await gateway.invite(1, "first@example.com", "standard")
                self.assertFalse(result["success"], result)
                self.assertTrue(result["uncertain"], result)
                send.assert_awaited_once()
                members.assert_awaited_once()
        send = AsyncMock(return_value={"success": True, "data": {"account_invites": [
            {"email_address": "FIRST@EXAMPLE.COM", "status": "pending", "seat_type": "default"},
        ]}})
        members = AsyncMock(return_value={"success": True, "complete": True, "present": True,
            "account_id": "offline-team-account", "seat_type": "standard", "status": "invited"})
        with patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
             patch.object(team_service.chatgpt_service, "send_invite", send), \
             patch.object(gateway, "inspect", members):
            result = await gateway.invite(1, "first@example.com", "standard")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "invited")
        send.assert_awaited_once()
        members.assert_awaited_once()
        send = AsyncMock(return_value={"success": True, "data": {"account_invites": []}})
        members = AsyncMock(return_value={"success": True, "complete": True, "present": True,
            "status": "joined", "seat_type": "standard", "user_id": "offline-user",
            "account_id": "offline-team-account"})
        with patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
             patch.object(team_service.chatgpt_service, "send_invite", send), \
             patch.object(gateway, "inspect", members):
            result = await gateway.invite(1, "first@example.com", "standard")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "joined")
        send.assert_awaited_once()
        members.assert_awaited_once()

    async def test_real_gateway_cannot_confirm_wrong_workspace_seat_or_incomplete_roster(self):
        from app.services.team import team_service

        gateway = TeamGateway(self.Session)
        for changed in (
            {"account_id": "another-account"},
            {"seat_type": "premium"},
            {"complete": False},
        ):
            with self.subTest(changed=changed):
                observed = {"success": True, "complete": True, "present": True,
                    "account_id": "offline-team-account", "seat_type": "standard",
                    "status": "invited", **changed}
                send = AsyncMock(return_value={"success": True, "data": {"account_invites": [
                    {"email_address": "first@example.com", "status": "pending"}]}})
                with patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
                     patch.object(team_service.chatgpt_service, "send_invite", send), \
                     patch.object(gateway, "inspect", AsyncMock(return_value=observed)):
                    result = await gateway.invite(1, "first@example.com", "standard")
                self.assertFalse(result["success"], result)
                self.assertTrue(result["uncertain"], result)
                self.assertTrue(result["visibility_pending"], result)
                send.assert_awaited_once()

    async def legacy_migration_card(self, *, duplicate_active=False):
        self.sequence += 1
        created = get_now() - timedelta(days=1)
        deadline = created + timedelta(hours=72)
        card = RedemptionCode(
            code=f"LEGACY-TO-MIGRATE-{self.sequence}", created_at=created,
            status="used", has_warranty=True, reusable_by_seat=True,
            redemption_policy="multi_account", warranty_state="migration_required",
            used_at=created + timedelta(hours=1), used_by_email="legacy@example.com",
            used_team_id=1, seat_type="standard", pool_type="normal",
            delivery_mode_snapshot="invite", valid_until_at=deadline,
            absolute_expires_at=deadline, warranty_expires_at=deadline,
        )
        async with self.Session() as db:
            if duplicate_active:
                db.add(Team(id=2, email="second-owner@example.com", access_token_encrypted="offline-fixture",
                    account_id="second-offline-account", status="active", warranty_seat_enabled=True))
            db.add(card)
            await db.flush()
            history = [
                RedemptionRecord(code=card.code, email="legacy@example.com", team_id=1,
                    account_id="offline-team-account", redeemed_at=card.used_at,
                    status="active", seat_type="standard"),
                RedemptionRecord(code=card.code,
                    email="LEGACY@example.com" if duplicate_active else "previous@example.com",
                    team_id=2 if duplicate_active else 1,
                    account_id="second-offline-account" if duplicate_active else "offline-team-account",
                    redeemed_at=card.used_at + timedelta(hours=1),
                    status="active" if duplicate_active else "revoked", seat_type="standard",
                    revoked_at=None if duplicate_active else created + timedelta(hours=3),
                    revoke_reason=None if duplicate_active else "historical-removal"),
            ]
            db.add_all(history)
            await db.flush()
            card.used_redemptions = None  # The old flag does not prove a lifetime count.
            await db.commit()
        return card, history

    async def test_legacy_migration_requires_verified_history_and_preserves_original_clock(self):
        card, history = await self.legacy_migration_card()
        values = dict(max_redemptions=8, max_bindings=2, used_redemptions=4,
                      warranty_start_mode="creation", warranty_duration_hours=72,
                      warranty_started_at=card.created_at, warranty_deadline=card.valid_until_at,
                      note="verified complete history including archived successful uses")
        async with self.Session() as db:
            inventory = await self.service.migration_inventory(db)
            self.assertEqual(inventory["count"], 1)
            self.assertEqual(inventory["cards"][0]["history_record_count"], 2)
            self.assertEqual(inventory["cards"][0]["active_record_count"], 1)
            self.assertEqual(inventory["cards"][0]["conflicts"], [])
            current = await db.get(RedemptionCode, card.id)
            with self.assertRaises(ValueError):
                await self.service.migrate_card(db, current, **values, history_verified=False)
            with self.assertRaises(ValueError):
                await self.service.migrate_card(db, current, **{**values, "warranty_started_at": get_now()}, history_verified=True)
            result = await self.service.migrate_card(db, current, **values, history_verified=True)
            self.assertTrue(result["success"])
            self.assertEqual((current.max_redemptions, current.max_bindings, current.used_redemptions), (8, 2, 4))
            self.assertEqual(current.warranty_started_at, card.created_at)
            self.assertEqual(current.warranty_deadline, card.valid_until_at)
            self.assertEqual(current.warranty_state, "active")
            records = list((await db.scalars(select(RedemptionRecord).where(
                RedemptionRecord.code == card.code).order_by(RedemptionRecord.id))).all())
            self.assertEqual([(r.id, r.status, r.redeemed_at, r.revoked_at) for r in records],
                             [(r.id, r.status, r.redeemed_at, r.revoked_at) for r in history])
            self.assertEqual((await self.service.migration_inventory(db))["count"], 0)
        bindings = await self.active_bindings(card)
        self.assertEqual(len(bindings), 1)
        self.assertEqual((bindings[0].record_id, bindings[0].email, bindings[0].created_at),
                         (history[0].id, "legacy@example.com", history[0].redeemed_at))
        self.assertEqual((self.gateway.invites, self.gateway.removals, self.gateway.inspections), ([], [], []))

    async def test_legacy_migration_rejects_duplicate_bindings_and_understated_success_history(self):
        for duplicate_active in (True, False):
            with self.subTest(duplicate_active=duplicate_active):
                card, history = await self.legacy_migration_card(duplicate_active=duplicate_active)
                async with self.Session() as db:
                    current = await db.get(RedemptionCode, card.id)
                    with self.assertRaises(ValueError):
                        await self.service.migrate_card(db, current,
                            max_redemptions=8, max_bindings=2,
                            used_redemptions=2 if duplicate_active else 1,
                            warranty_start_mode="creation", warranty_duration_hours=72,
                            warranty_started_at=card.created_at, warranty_deadline=card.valid_until_at,
                            history_verified=True, note="verified the retained source records")
                    await db.refresh(current)
                    self.assertEqual(current.warranty_state, "migration_required")
                    self.assertIsNone(current.used_redemptions)
                    records = list((await db.scalars(select(RedemptionRecord).where(
                        RedemptionRecord.code == card.code).order_by(RedemptionRecord.id))).all())
                    self.assertEqual([(r.id, r.email, r.team_id, r.status, r.redeemed_at) for r in records],
                                     [(r.id, r.email, r.team_id, r.status, r.redeemed_at) for r in history])
                    self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyBinding).where(
                        WarrantyBinding.card_id == card.id)), 0)
        self.assertEqual((self.gateway.invites, self.gateway.removals, self.gateway.inspections), ([], [], []))

    async def test_tick_does_not_let_old_review_operations_starve_queued_redemptions(self):
        now = get_now()
        review_ids = []
        for _ in range(3):
            card = await self.card()
            async with self.Session() as db:
                closing = await self.service.close(db, await db.get(RedemptionCode, card.id))
                operation = await db.get(WarrantyOperation, closing["operation_id"])
                operation.status = "review"
                operation.created_at = now - timedelta(hours=3)
                operation.lease_until = now - timedelta(seconds=5)
                await db.commit()
                review_ids.append(operation.id)
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            operation.created_at = now - timedelta(hours=1)
            await db.commit()
        processed = []

        async def record_process(operation_id):
            processed.append(operation_id)

        with patch.object(self.service, "recover", AsyncMock()), \
             patch.object(self.service, "process", side_effect=record_process):
            await self.service.tick()
            await asyncio.gather(*self.service._tasks.values())
            await self.service.shutdown()
        # Card cleanup has its own maintenance budget and must not consume
        # the shared redemption slot reserved for the new queued operation.
        self.assertEqual(set(processed), set(review_ids + [submitted["operation_id"]]))
        self.assertEqual(len(set(processed) & set(review_ids)), 3)
        self.assertIn(submitted["operation_id"], processed)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_review_operation_respects_backoff_lease(self):
        card = await self.card()
        async with self.Session() as db:
            closing = await self.service.close(db, await db.get(RedemptionCode, card.id))
            operation = await db.get(WarrantyOperation, closing["operation_id"])
            operation.status = "review"
            operation.stage = "needs_review"
            operation.lease_owner = "old-owner"
            operation.lease_until = get_now() + timedelta(minutes=5)
            await db.commit()
        with patch.object(self.service, "_process_close", AsyncMock()) as close:
            await self.service.process(operation.id)
        close.assert_not_awaited()
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, operation.id)
            self.assertEqual(operation.status, "review")
            self.assertEqual(operation.lease_owner, "old-owner")

    async def test_expired_external_guard_is_reclaimed_without_manual_intervention(self):
        card = await self.card()
        del card
        external_owner = "external:expired-operation-owner"
        email = "locked@example.com"
        async with self.Session() as db:
            guard = WarrantyMemberGuard(
                key=digest("offline-team-account" + "\n" + email),
                team_id=1,
                account_id="offline-team-account",
                email=email,
                owner=external_owner,
                phase="uncertain",
                lease_until=get_now() - timedelta(minutes=2),
            )
            db.add(guard)
            await db.commit()
            team = await db.get(Team, 1)
            acquired = await _acquire_member(
                db, team, email, "new-operation-owner", "remove"
            )
            self.assertEqual(acquired.owner, "new-operation-owner")
            self.assertEqual(acquired.phase, "held")
            self.assertIsNotNone(acquired.lease_until)

    async def test_premium_card_selects_enabled_premium_pool_and_keeps_standard_inventory_separate(self):
        async with self.Session() as db:
            db.add(Team(id=2, email="premium-owner@example.com", access_token_encrypted="offline-fixture",
                account_id="premium-offline-account", status="active", pool_type="normal",
                warranty_seat_enabled=True, current_members=1, reserved_members=0, max_members=20))
            await db.flush()
            db.add(TeamSeatPool(team_id=2, seat_type="premium", enabled=True,
                manual_limit=2, remote_member_count=0, reserved_count=0))
            await db.commit()
        premium = await self.card(seat_type="premium")
        standard = await self.card()
        await self.redeem(premium, "premium@example.com")
        await self.redeem(standard, "standard@example.com")
        standard_binding = (await self.active_bindings(standard))[0]
        self.assertIn(standard_binding.team_id, (1, 2))
        self.assertEqual(self.gateway.invites, [(2, "premium@example.com", "premium"),
                                               (standard_binding.team_id, "standard@example.com", "standard")])
        premium_binding = (await self.active_bindings(premium))[0]
        self.assertEqual((premium_binding.team_id, premium_binding.seat_type), (2, "premium"))
        async with self.Session() as db:
            pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == 2))
            self.assertEqual((pool.remote_member_count, pool.reserved_count), (1, 0))
            first, second = await db.get(Team, 1), await db.get(Team, 2)
            self.assertEqual((first.current_members, first.reserved_members), (1 + int(standard_binding.team_id == 1), 0))
            self.assertEqual((second.current_members, second.reserved_members), (1 + int(standard_binding.team_id == 2), 0))

    async def test_full_team_shared_replacement_without_inventory_keeps_old_entitlements(self):
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.max_members = 2
            await db.commit()
        first, second = await self.card(), await self.card()
        await self.redeem(first, "shared@example.com")
        await self.legacy_shared_grant(second, "shared@example.com")
        old = (await self.active_bindings(first))[0]
        submitted = await self.submit(await self.preview(first, "new@example.com", old.id))
        await self.service.process(submitted["operation_id"])
        self.assertEqual(self.gateway.invites, [(1, "shared@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [])
        self.assertEqual([row.email for row in await self.active_bindings(first)], ["shared@example.com"])
        self.assertEqual([row.email for row in await self.active_bindings(second)], ["shared@example.com"])
        current, _ = await self.state(first)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertFalse(operation.old_released)
            team = await db.get(Team, 1)
            self.assertEqual((team.current_members, team.reserved_members, team.max_members), (2, 0, 2))

    async def test_premium_stock_failure_releases_claim_without_starting_first_success_clock(self):
        async with self.Session() as db:
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                               manual_limit=1, remote_member_count=1, reserved_count=0))
            await db.commit()
        card = await self.card(seat_type="premium", max_redemptions=1,
                               start_mode="first_success",
                               activation_deadline=get_now() + timedelta(days=30))
        for _ in range(2):
            submitted = await self.submit(await self.preview(card, "stock-fixture@example.com"))
            await self.service.process(submitted["operation_id"])
            current, snapshot = await self.state(card)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
            self.assertEqual(current.status, "unused")
            self.assertIsNone(current.used_at)
            self.assertIsNone(current.warranty_started_at)
            self.assertIsNone(current.warranty_deadline)
            self.assertEqual(await self.active_bindings(card), [])
            async with self.Session() as db:
                operation = await db.get(WarrantyOperation, submitted["operation_id"])
                self.assertEqual((operation.status, operation.invite_phase), ("failed", "none"))
                self.assertIn("库存不足", operation.message)
                self.assertFalse(operation.quota_reserved)
                pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == 1))
                self.assertEqual((pool.remote_member_count, pool.reserved_count), (1, 0))
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_uncertain_removal_blocks_another_cards_same_member_grant_even_after_lease_expiry(self):
        first, second = await self.card(), await self.card()
        await self.redeem(first, "old@example.com")
        old = (await self.active_bindings(first))[0]
        self.gateway.remove_result = {"success": False, "uncertain": True, "error": "response lost"}
        replacing = await self.submit(await self.preview(first, "new@example.com", old.id))
        await self.service.process(replacing["operation_id"])
        async with self.Session() as db:
            guard = await db.scalar(select(WarrantyMemberGuard).where(WarrantyMemberGuard.email == "old@example.com"))
            self.assertEqual(guard.phase, "uncertain")
            guard.lease_until = get_now() - timedelta(hours=1)
            operation = await db.get(WarrantyOperation, replacing["operation_id"])
            operation.lease_until = get_now() - timedelta(hours=1)
            await db.commit()
        with self.assertRaises(HTTPException) as caught:
            await self.preview(second, "old@example.com")
        self.assertIn("历史使用记录", caught.exception.detail)
        first_state, _ = await self.state(first)
        second_state, _ = await self.state(second)
        self.assertEqual((first_state.used_redemptions, first_state.reserved_redemptions), (1, 1))
        self.assertEqual(second_state.used_redemptions, 0)
        self.assertEqual(await self.active_bindings(second), [])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation).where(
                WarrantyOperation.card_id == second.id)), 0)
            guard = await db.scalar(select(WarrantyMemberGuard).where(WarrantyMemberGuard.email == "old@example.com"))
            self.assertEqual((guard.owner, guard.phase), (replacing["operation_id"], "uncertain"))

    async def test_never_used_creation_card_expires_and_tick_finishes_empty_destruction(self):
        card = await self.card(start_mode="creation")
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.created_at = current.warranty_started_at = get_now() - timedelta(hours=25)
            current.warranty_deadline = current.warranty_started_at + timedelta(hours=24)
            current.valid_until_at = current.absolute_expires_at = current.warranty_expires_at = current.warranty_deadline
            await db.commit()
        current, snapshot = await self.state(card)
        self.assertIsNone(current.used_at)
        self.assertIsNone(current.activation_deadline)
        self.assertFalse(snapshot["can_redeem"])
        worker = self.new_service()
        await worker.tick()
        await asyncio.gather(*worker._tasks.values())
        await worker.shutdown()
        current, snapshot = await self.state(card)
        self.assertEqual((current.status, current.warranty_state), ("destroyed", "destroyed"))
        self.assertEqual(current.used_redemptions, 0)
        self.assertFalse(snapshot["can_redeem"])
        self.assertFalse(snapshot["busy"])
        self.assertEqual((self.gateway.invites, self.gateway.removals, self.gateway.inspections), ([], [], []))
        async with self.Session() as db:
            operation = await db.scalar(select(WarrantyOperation).where(WarrantyOperation.card_id == card.id))
            self.assertEqual((operation.kind, operation.status), ("close", "completed"))

    async def test_definite_old_removal_failure_never_invites_new_email_or_charges_replacement(self):
        """明确拒绝时失败释放本次预留；不邀请新账号，不动原绑定。"""
        card = await self.card()
        await self.redeem(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": False, "status_code": 403, "error": "removal rejected"}
        submitted = await self.submit(await self.preview(card, "new@example.com", old.id))
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual([(row.id, row.email) for row in await self.active_bindings(card)], [(old.id, "old@example.com")])
        self.assertEqual(self.gateway.invites, [(1, "old@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [(1, "old@example.com")])
        self.assertIn((1, "old@example.com"), self.gateway.members)
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "failed")
            self.assertFalse(operation.old_released)
            self.assertEqual(operation.invite_phase, "none")


if __name__ == "__main__":
    unittest.main()
