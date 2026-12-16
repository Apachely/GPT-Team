"""Synthetic, offline regressions for standard-card UID authorization."""
import asyncio
import copy
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.register.models
from app.database import Base
from app.db_migrations import _ensure_redemption_identity_schema
from app.member_identity_models import MemberIdentity
from app.models import RedemptionCode, RedemptionRecord, Setting, StandardSeatReinvite, Team, TeamEmailMapping, WarrantyMemberGuard
from app.services.member_identity import MemberIdentityService
from app.services.anonymous_cleanup import AnonymousMemberCleanup
from app.services.lifecycle_lock import lock_code_lifecycle
from app.services.multi_account_warranty import digest
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class StandardUidTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.now = get_now()
        async with self.Session() as db:
            db.add(Team(id=1, email="owner@example.com", account_id="workspace-a",
                        access_token_encrypted="synthetic-only", status="active", pool_type="normal",
                        max_members=8, current_members=2))
            db.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(key="auto_kick_unauthorized_enabled_since", value=(self.now - timedelta(days=1)).isoformat()),
                Setting(key="auto_kick_unauthorized_batch_size", value="100"),
            ])
            await db.commit()
        self.snapshot = {"success": True, "complete": True, "team_id": 1, "account_id": "workspace-a",
                         "members": [self.member()], "invites": []}
        self.reader = AsyncMock(side_effect=lambda _team: copy.deepcopy(self.snapshot))
        self.identity = MemberIdentityService(self.Session, self.reader)
        self.service = WarrantyService()
        self.service.team_service.delete_team_member = AsyncMock(return_value={"success": True})
        self.service.team_service.remove_invite_or_member = AsyncMock(return_value={"success": True})
        self.service.team_service.ensure_access_token = AsyncMock(return_value="synthetic-only")
        self.service.team_service.chatgpt_service.send_invite = AsyncMock(return_value={"success": True})
        self.identity_patch = patch("app.services.member_identity.member_identity_service", self.identity)
        self.audit_patch = patch("app.services.warranty.audit_business_event")
        self.identity_patch.start()
        self.audit = self.audit_patch.start()

    async def asyncTearDown(self):
        self.identity_patch.stop()
        self.audit_patch.stop()
        settings_service.clear_cache()
        await self.engine.dispose()

    @staticmethod
    def member(email=None, user_id="synthetic-user-1", **changes):
        return {"user_id": user_id, "email": email, "name": "Synthetic Person",
                "seat_type": "standard", "role": "standard-user", **changes}

    async def seed(self, number=1, *, custom_code=None, **record_changes):
        email = "buyer@example.com" if number == 1 else f"buyer{number}@example.com"
        code_value = custom_code or f"SYNTHETIC-CARD-{number}"
        async with self.Session() as db:
            db.add(RedemptionCode(id=number, code=code_value, status="used",
                                 has_warranty=False, used_by_email=email, used_team_id=1,
                                 used_at=self.now - timedelta(minutes=10),
                                 valid_until_at=self.now + timedelta(hours=12),
                                 seat_type="standard", redemption_policy="standard"))
            db.add(RedemptionRecord(id=number, code=code_value,
                                    email=email, team_id=1, account_id="workspace-a", status="active",
                                    redeemed_at=self.now - timedelta(minutes=10), seat_type="standard",
                                    is_warranty_redemption=False, **record_changes))
            mapping = await db.scalar(select(TeamEmailMapping).where(
                TeamEmailMapping.team_id == 1, TeamEmailMapping.email == email))
            if mapping:
                mapping.status, mapping.source = "invited", "redeem"
            else:
                db.add(TeamEmailMapping(team_id=1, email=email, status="invited", source="redeem",
                                       is_admin_invited=False, created_at=self.now - timedelta(minutes=10),
                                       last_seen_at=self.now - timedelta(minutes=10)))
            await db.commit()

    async def reconcile(self, limit=20):
        async with self.Session() as db:
            return await self.service.reconcile_standard_seat_invites(db, limit)

    async def cleanup(self):
        async with self.Session() as db:
            return await self.service.run_unauthorized_member_auto_kick(db)

    async def anonymous_cleanup(self):
        self.anonymous_transport = AsyncMock()
        async def removed(_token, _account, uid, _db, **kwargs):
            self.assertIsNone(kwargs["email"])
            self.snapshot["members"] = [row for row in self.snapshot["members"] if row["user_id"] != uid]
            return {"success": True, "status_code": 200}
        self.anonymous_transport.delete_member.side_effect = removed
        cleaner = AnonymousMemberCleanup(self.Session, self.identity, self.service, self.anonymous_transport)
        with patch("app.services.anonymous_cleanup.encryption_service.decrypt_token", return_value="synthetic"):
            result = await cleaner.run()
        # The retired email-cache scan must not attempt a second anonymous delete.
        self.assertEqual((await self.cleanup())["kicked"], 0)
        return {**result, "identity_pending": 0,
                "results": [item for team in result["results"] for item in team["results"]]}

    async def load(self, model, pk=1):
        async with self.Session() as db:
            return await db.get(model, pk)

    async def cache(self):
        await self.identity.remember_official(self.snapshot)

    async def test_hidden_unknown_uid_is_not_deleted_or_reinvited(self):
        await self.seed()
        result = await self.reconcile()
        self.assertEqual(result["identity_pending"], 1)
        cleanup = await self.anonymous_cleanup()
        self.assertEqual(cleanup["identity_pending"], 0)
        self.assertEqual(cleanup["kicked"], 1)
        self.anonymous_transport.delete_member.assert_awaited_once()
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()
        tracker = await self.load(StandardSeatReinvite)
        self.assertEqual((tracker.attempts, tracker.verification_state), (0, "identity_pending"))
        self.assertIsNotNone(tracker.last_checked_at)
        self.assertEqual((await self.load(RedemptionRecord)).status, "active")

    async def test_official_email_binds_uid_but_hidden_email_is_cleaned(self):
        await self.seed()
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        self.assertEqual((await self.reconcile())["present"], 1)
        record = await self.load(RedemptionRecord)
        self.assertEqual((record.member_user_id, record.identity_evidence_type),
                         ("synthetic-user-1", "official_email"))
        self.snapshot["members"][0]["email"] = None
        # The UID remains useful for precise deletion, but hidden provider
        # email is now an unconditional anonymous-member cleanup signal.
        async with self.Session() as db:
            identity = await db.scalar(select(MemberIdentity))
            identity.email = None
            identity.evidence_type = "official_member_id"
            await db.commit()
        observed = await self.identity.inspect(1, "buyer@example.com")
        self.assertTrue(observed["present"])
        self.assertEqual(observed["user_id"], "synthetic-user-1")
        cleanup = await self.anonymous_cleanup()
        self.assertEqual((cleanup["kicked"], cleanup["failed"]), (1, 0))
        self.assertEqual(cleanup["results"][0]["card_cleanup"]["destroyed_codes"], 1)
        self.assertEqual((await self.load(RedemptionCode)).status, "destroyed")

    async def test_automatic_retry_resolves_later_official_email(self):
        await self.seed()
        await self.reconcile()
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        self.assertEqual((await self.reconcile())["present"], 1)
        self.assertEqual((await self.load(StandardSeatReinvite)).verification_state, "present")
        self.assertEqual((await self.load(RedemptionRecord)).member_user_id, "synthetic-user-1")
        self.service.team_service.delete_team_member.assert_not_awaited()

    async def test_trusted_historical_email_backfills_uid_when_current_email_hidden(self):
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()
        await self.seed()
        self.snapshot["members"][0]["email"] = None
        self.assertEqual((await self.reconcile())["present"], 1)
        self.assertEqual((await self.load(RedemptionRecord)).member_user_id, "synthetic-user-1")

    async def test_names_or_only_one_new_member_do_not_bind_uid(self):
        await self.seed()
        self.snapshot["members"][0]["name"] = "buyer@example.com"
        await self.reconcile()
        self.assertIsNone((await self.load(RedemptionRecord)).member_user_id)

    async def test_wrong_role_or_seat_cannot_establish_binding(self):
        await self.seed()
        for change in ({"role": "account-owner"}, {"role": None}, {"seat_type": "premium"}):
            self.snapshot["members"] = [self.member("buyer@example.com", **change)]
            await self.cache()
            self.assertIsNone((await self.load(RedemptionRecord)).member_user_id)

    async def test_duplicate_email_does_not_bind_either_uid(self):
        await self.seed()
        self.snapshot["members"] = [self.member("buyer@example.com"),
                                    self.member("buyer@example.com", "synthetic-user-2")]
        await self.cache()
        self.assertIsNone((await self.load(RedemptionRecord)).member_user_id)
        self.assertFalse((await self.identity.inspect(1, "buyer@example.com"))["success"])

    async def test_established_uid_is_not_overwritten_by_different_uid(self):
        await self.seed()
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()
        self.snapshot["members"] = [self.member("buyer@example.com", "synthetic-user-2")]
        await self.cache()
        self.assertEqual((await self.load(RedemptionRecord)).member_user_id, "synthetic-user-1")
        self.assertFalse((await self.identity.inspect(1, "buyer@example.com"))["success"])

    async def test_conflicting_provider_email_blocks_automatic_deletion(self):
        await self.seed()
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()
        self.snapshot["members"][0]["email"] = "changed@example.com"
        await self.cache()
        async with self.Session() as db:
            result = await self.service.kick_unauthorized_team_member(
                db, 1, "", "synthetic-user-1")
        self.assertEqual(result["category"], "pending")
        self.service.team_service.delete_team_member.assert_not_awaited()

    async def test_client_supplied_uid_or_email_cannot_grant_authorization(self):
        await self.seed()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            status = await self.service._member_authorization_state(db, team, "buyer@example.com", "unobserved-user")
        self.assertEqual(status, "identity_pending")
        await self.cache()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            status = await self.service._member_authorization_state(db, team, "buyer@example.com", "synthetic-user-1")
        self.assertEqual(status, "anonymous_uid_without_authorization")

    async def test_workspace_mismatch_does_not_bind_or_inherit_authorization(self):
        await self.seed()
        async with self.Session() as db:
            record = await db.get(RedemptionRecord, 1)
            record.account_id = "old-workspace"
            record.member_user_id = "synthetic-user-1"
            record.identity_evidence_type = "official_email"
            await db.commit()
        await self.cache()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            status = await self.service._member_authorization_state(db, team, None, "synthetic-user-1")
        self.assertEqual(status, "anonymous_uid_without_authorization")
        self.assertEqual((await self.reconcile())["skipped"], 1)

    async def test_current_known_unlicensed_member_is_still_removed(self):
        self.snapshot["members"][0]["email"] = "unlicensed@example.com"
        await self.cache()
        result = await self.cleanup()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.service.team_service.delete_team_member.assert_awaited_once()
        identity = await self.load(MemberIdentity)
        self.assertEqual(identity.evidence_type, "removed_unauthorized")
        self.assertIsNotNone(identity.last_removed_at)

    async def test_real_guard_conflict_survives_rollback_without_unlock_or_remote_delete(self):
        self.snapshot["members"][0]["email"] = "unlicensed@example.com"
        await self.cache()
        key = digest("workspace-a\nunlicensed@example.com")
        async with self.Session() as db:
            db.add(WarrantyMemberGuard(
                key=key, account_id="workspace-a", team_id=1, email="unlicensed@example.com",
                owner="synthetic-running-operation", action="invite", phase="sending",
                lease_until=self.now - timedelta(seconds=1)))
            await db.commit()
        team_service = self.service.team_service
        team_service.delete_team_member = TeamService.delete_team_member.__get__(team_service)
        with patch.object(team_service.chatgpt_service, "_make_request", new_callable=AsyncMock) as remote:
            result = await self.cleanup()
            self.assertEqual(result["failed"], 1)
            item = result["results"][0]
            self.assertEqual(item.get("error_code"), "member_operation_conflict")
            self.assertEqual(item.get("status_code"), 409)
            self.assertNotIn("MissingGreenlet", item["error"])
            self.assertEqual((await self.load(MemberIdentity)).evidence_type, "unauthorized_pending")
            async with self.Session() as db:
                guard = await db.get(WarrantyMemberGuard, key)
                self.assertEqual((guard.owner, guard.phase), ("synthetic-running-operation", "sending"))
            remote.assert_not_awaited()

    async def test_transport_rollback_failure_persists_retry_state(self):
        self.snapshot["members"][0]["email"] = "unlicensed@example.com"
        await self.cache()

        async def rolled_back(team_id, member_id, db, **kwargs):
            await db.rollback()
            return {"success": False, "error": "synthetic transport failure"}

        self.service.team_service.delete_team_member.side_effect = rolled_back
        result = await self.cleanup()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["results"][0]["error"], "synthetic transport failure")
        self.assertEqual((await self.load(MemberIdentity)).evidence_type, "unauthorized_pending")

    async def test_failed_member_does_not_block_other_cleanup_candidates(self):
        self.snapshot["members"] = [
            self.member("blocked@example.com", "synthetic-blocked"),
            self.member("other@example.com", "synthetic-other"),
        ]
        await self.cache()

        async def transport(team_id, member_id, db, **kwargs):
            await db.rollback()
            if member_id == "synthetic-blocked":
                return {"success": False, "error": "synthetic lock conflict"}
            return {"success": True}

        self.service.team_service.delete_team_member.side_effect = transport
        result = await self.cleanup()
        self.assertEqual((result["failed"], result["kicked"]), (1, 1))
        async with self.Session() as db:
            states = {row.user_id: row.evidence_type
                      for row in (await db.scalars(select(MemberIdentity))).all()}
        self.assertEqual(states, {"synthetic-blocked": "unauthorized_pending",
                                  "synthetic-other": "removed_unauthorized"})

    async def test_new_authorization_after_failed_cleanup_prevents_retry_delete(self):
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()

        async def rolled_back(team_id, member_id, db, **kwargs):
            await db.rollback()
            return {"success": False, "error": "synthetic temporary conflict"}

        self.service.team_service.delete_team_member.side_effect = rolled_back
        self.assertEqual((await self.cleanup())["failed"], 1)
        await self.seed()
        result = await self.cleanup()
        self.assertEqual((result["kicked"], result["failed"]), (0, 0))
        self.service.team_service.delete_team_member.assert_awaited_once()

    async def test_workspace_change_during_removal_does_not_mark_new_workspace_identity(self):
        self.snapshot["members"][0]["email"] = "unlicensed@example.com"
        await self.cache()

        async def changed_workspace(team_id, member_id, db, **kwargs):
            await db.rollback()
            team = await db.get(Team, team_id)
            team.account_id = "workspace-b"
            db.add(MemberIdentity(
                team_id=team_id, account_id="workspace-b", user_id=member_id,
                email="unlicensed@example.com", seat_type="standard", evidence_type="official_email",
                created_at=self.now, verified_at=self.now))
            await db.commit()
            return {"success": False, "error": "synthetic failure during workspace replacement"}

        self.service.team_service.delete_team_member.side_effect = changed_workspace
        result = await self.cleanup()
        self.assertEqual(result["identity_pending"], 1)
        self.assertEqual(result["results"][0]["skip_reason"], "workspace_identity_changed")
        async with self.Session() as db:
            identities = (await db.scalars(select(MemberIdentity))).all()
            self.assertEqual(len(identities), 2)
            self.assertTrue(all(row.evidence_type == "official_email" for row in identities))

    async def test_expired_uid_binding_does_not_protect_hidden_member(self):
        await self.seed(member_user_id="synthetic-user-1", identity_evidence_type="official_email",
                        identity_verified_at=self.now)
        async with self.Session() as db:
            code = await db.get(RedemptionCode, 1)
            code.valid_until_at = self.now - timedelta(seconds=1)
            await db.commit()
        await self.cache()
        result = await self.anonymous_cleanup()
        self.assertEqual(result["kicked"], 1)

    async def test_revoked_refunded_destroyed_grants_do_not_protect_uid(self):
        await self.seed(member_user_id="synthetic-user-1", identity_evidence_type="official_email")
        await self.cache()
        for status in ("refunded", "destroyed", "revoked", "expired"):
            async with self.Session() as db:
                code = await db.get(RedemptionCode, 1)
                code.status = status
                await db.commit()
                team = await db.get(Team, 1)
                result = await self.service._member_authorization_state(db, team, None, "synthetic-user-1")
                self.assertEqual(result, "anonymous_uid_without_authorization")

    async def test_anonymous_uid_cleanup_destroys_only_exactly_bound_expired_card(self):
        await self.seed(member_user_id="synthetic-user-1", identity_evidence_type="official_email")
        async with self.Session() as db:
            code = await db.get(RedemptionCode, 1)
            code.valid_until_at = self.now - timedelta(seconds=1)
            await db.commit()
        self.snapshot["members"][0]["email"] = None
        await self.cache()

        result = await self.anonymous_cleanup()

        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        item = result["results"][0]
        self.assertEqual(item["authorization_state"], "anonymous_uid_without_authorization")
        self.assertEqual(item["card_cleanup"]["destroyed_codes"], 1)
        self.assertEqual(item["card_cleanup"]["revoked_records"], 1)
        self.assertEqual(item["card_cleanup"]["unresolved_codes"], 0)
        self.assertEqual((await self.load(RedemptionCode)).status, "destroyed")
        record = await self.load(RedemptionRecord)
        self.assertEqual((record.status, record.revoke_reason),
                         ("revoked", "anonymous_member_unauthorized"))
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(WarrantyMemberGuard)))

    async def test_wrong_role_or_seat_stays_in_automatic_verification(self):
        await self.seed()
        self.snapshot["members"] = [self.member("buyer@example.com", role="account-owner")]
        self.assertEqual((await self.reconcile())["identity_pending"], 1)
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()

    async def test_failure_during_transport_spends_reserved_attempt(self):
        await self.seed()
        self.snapshot["members"] = []
        self.service.team_service.chatgpt_service.send_invite.side_effect = RuntimeError("synthetic lost response")
        self.assertEqual((await self.reconcile())["failed"], 1)
        self.assertEqual((await self.load(StandardSeatReinvite)).attempts, 1)
        self.assertEqual((await self.load(StandardSeatReinvite)).verification_state, "unavailable")
        self.assertEqual((await self.reconcile())["throttled"], 1)

    async def test_authorization_added_after_scan_prevents_delete(self):
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()
        async with self.Session() as db:
            self.assertEqual((await self.service.scan_unauthorized_team_members(db))["total"], 1)
        await self.seed()
        async with self.Session() as db:
            result = await self.service.kick_unauthorized_team_member(db, 1, "buyer@example.com", "synthetic-user-1")
        self.assertEqual(result["category"], "skipped")
        self.service.team_service.delete_team_member.assert_not_awaited()

    async def test_removed_identity_observation_preserves_tombstone_and_cooldown(self):
        self.snapshot["members"][0]["email"] = "unlicensed@example.com"
        await self.cache()
        await self.cleanup()
        await self.cache()
        self.assertEqual((await self.load(MemberIdentity)).evidence_type, "removed_unauthorized")
        self.assertEqual((await self.cleanup())["kicked"], 0)
        self.service.team_service.delete_team_member.assert_awaited_once()
        async with self.Session() as db:
            identity = await db.get(MemberIdentity, 1)
            identity.last_removed_at = self.now - timedelta(minutes=6)
            await db.commit()
        await self.cache()
        self.assertEqual((await self.cleanup())["kicked"], 1)
        self.assertEqual(self.service.team_service.delete_team_member.await_count, 2)

    async def test_new_valid_grant_protects_rejoined_previously_removed_uid(self):
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.cache()
        await self.cleanup()
        await self.seed()
        await self.cache()
        self.assertEqual((await self.load(RedemptionRecord)).member_user_id, "synthetic-user-1")
        self.assertEqual((await self.cleanup())["kicked"], 0)

    async def test_confirmed_absence_invites_only_once_under_concurrency(self):
        await self.seed()
        self.snapshot["members"] = []
        results = await asyncio.gather(self.reconcile(), self.reconcile())
        self.assertEqual(sum(r["reinvited"] for r in results), 1)
        self.service.team_service.chatgpt_service.send_invite.assert_awaited_once()
        self.assertEqual((await self.load(StandardSeatReinvite)).attempts, 1)

    async def test_custom_card_equal_to_task_lock_name_does_not_deadlock(self):
        await self.seed(custom_code="standard-seat-reconcile")
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        result = await asyncio.wait_for(self.reconcile(), timeout=10)
        self.assertEqual(result["present"], 1)

    async def test_invite_budget_remains_bounded_but_verification_continues(self):
        await self.seed()
        self.snapshot["members"] = []
        await self.reconcile()
        async with self.Session() as db:
            tracker = await db.get(StandardSeatReinvite, 1)
            tracker.last_attempt_at = self.now - timedelta(minutes=31)
            await db.commit()
        await self.reconcile()
        self.assertEqual((await self.reconcile())["exhausted"], 1)
        self.assertEqual(self.service.team_service.chatgpt_service.send_invite.await_count, 2)
        self.snapshot["members"] = [self.member("buyer@example.com")]
        self.assertEqual((await self.reconcile())["present"], 1)

    async def test_incomplete_snapshot_does_not_invite_or_spend_attempt(self):
        await self.seed()
        self.snapshot.update(success=False, complete=False)
        self.assertEqual((await self.reconcile())["failed"], 1)
        self.assertEqual((await self.load(StandardSeatReinvite)).attempts, 0)
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()

    async def test_membership_already_invited_does_not_reinvite(self):
        await self.seed()
        self.snapshot["members"] = []
        self.snapshot["invites"] = [{"email": "buyer@example.com", "seat_type": "standard"}]
        self.assertEqual((await self.reconcile())["present"], 1)
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()

    async def test_full_workspace_does_not_reinvite_even_after_confirmed_absence(self):
        await self.seed()
        self.snapshot["members"] = [self.member("other@example.com", "synthetic-other")]
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.max_members = 1
            await db.commit()
        self.assertEqual((await self.reconcile())["throttled"], 1)
        self.assertEqual((await self.load(StandardSeatReinvite)).verification_state, "capacity_wait")
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()

    async def test_revocation_during_observation_prevents_reinvite(self):
        await self.seed()
        self.snapshot["members"] = []
        async def revoke(_team):
            async with self.Session() as db:
                record = await db.get(RedemptionRecord, 1)
                record.status = "revoked"
                await db.commit()
            return copy.deepcopy(self.snapshot)
        self.identity.reader = revoke
        self.assertEqual((await self.reconcile())["skipped"], 1)
        self.service.team_service.chatgpt_service.send_invite.assert_not_awaited()

    async def test_round_robin_does_not_starve_records_after_first_twenty(self):
        for number in range(1, 23):
            await self.seed(number)
        self.assertEqual((await self.reconcile())["scanned"], 20)
        await self.reconcile()
        self.assertIsNotNone((await self.load(StandardSeatReinvite, 22)).last_checked_at)
        self.assertEqual(self.service.team_service.chatgpt_service.send_invite.await_count, 0)


class LifecycleNamespaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_different_namespaces_do_not_share_card_locks(self):
        async def nested():
            async with lock_code_lifecycle("same-text", namespace="task"):
                async with lock_code_lifecycle("same-text"):
                    return True
        self.assertTrue(await asyncio.wait_for(nested(), timeout=1))

    async def test_default_card_namespace_still_serializes(self):
        entered = asyncio.Event()
        async def contender():
            async with lock_code_lifecycle("same-card"):
                entered.set()
        async with lock_code_lifecycle("same-card"):
            task = asyncio.create_task(contender())
            await asyncio.sleep(0)
            self.assertFalse(entered.is_set())
        await asyncio.wait_for(task, timeout=1)
        self.assertTrue(entered.is_set())


class UidMigrationTests(unittest.TestCase):
    def test_legacy_migration_is_additive_idempotent_and_never_guesses_uids(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE redemption_records(id INTEGER PRIMARY KEY, account_id TEXT, status TEXT, email TEXT);
                CREATE TABLE member_identities(id INTEGER PRIMARY KEY, user_id TEXT, email TEXT);
                CREATE TABLE standard_seat_reinvites(record_id INTEGER PRIMARY KEY, attempts INTEGER);
                INSERT INTO redemption_records VALUES(1,'a','active','buyer@example.com');
                INSERT INTO member_identities VALUES(1,'synthetic-user',NULL);
                INSERT INTO standard_seat_reinvites VALUES(1,2);
            """)
            changes = []
            _ensure_redemption_identity_schema(db.cursor(), changes)
            self.assertEqual(len(changes), 7)
            again = []
            _ensure_redemption_identity_schema(db.cursor(), again)
            self.assertEqual(again, [])
            self.assertEqual(db.execute("SELECT status,member_user_id FROM redemption_records").fetchone(), ("active", None))
            self.assertEqual(db.execute("SELECT attempts,verification_state FROM standard_seat_reinvites").fetchone(), (2, "pending"))
