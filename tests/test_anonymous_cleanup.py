"""Offline regressions of the single anonymous-member cleanup pipeline."""
import asyncio
import copy
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.register.models
from app.database import Base
from app.member_identity_models import MemberIdentity
from app.models import (
    CredentialAsset,
    RedemptionCode,
    RedemptionRecord,
    Setting,
    Team,
    WarrantyBinding,
    WarrantyMemberGuard,
    WarrantyOperation,
)
from app.register.models import RegisteredAccount
from app.services.anonymous_cleanup import AnonymousMemberCleanup
from app.services.member_identity import MemberIdentityService
from app.services.settings import settings_service
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class AnonymousCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add(Team(id=1, email="owner@example.com", account_id="workspace-a",
                        access_token_encrypted="test", status="error", pool_type="normal"))
            db.add(Setting(key="auto_kick_unauthorized_enabled", value="true"))
            await db.commit()
        self.snapshot = {
            "success": True, "complete": True, "team_id": 1, "account_id": "workspace-a",
            "members": [self.member()], "invites": [],
        }
        self.identity = MemberIdentityService(
            self.Session, AsyncMock(side_effect=lambda _: copy.deepcopy(self.snapshot)))
        self.transport = AsyncMock()
        self.transport.delete_member.side_effect = self.delete
        self.warranty = WarrantyService()
        self.cleaner = AnonymousMemberCleanup(self.Session, self.identity, self.warranty, self.transport)
        self.decrypt = patch("app.services.anonymous_cleanup.encryption_service.decrypt_token", return_value="test")
        self.audit = patch("app.services.anonymous_cleanup.audit_business_event")
        self.card_audit = patch("app.services.warranty.audit_business_event")
        self.decrypt.start()
        self.audit.start()
        self.card_audit.start()

    async def asyncTearDown(self):
        self.decrypt.stop()
        self.audit.stop()
        self.card_audit.stop()
        settings_service.clear_cache()
        await self.engine.dispose()

    @staticmethod
    def member(email=None, uid="synthetic-uid", role="standard-user"):
        return {"user_id": uid, "email": email, "name": "Synthetic",
                "seat_type": "standard", "role": role}

    async def delete(self, token, account_id, uid, db, **kwargs):
        observed = next(row for row in self.snapshot["members"] if row["user_id"] == uid)
        self.assertEqual(kwargs["email"], observed["email"])
        self.snapshot["members"] = [row for row in self.snapshot["members"] if row["user_id"] != uid]
        return {"success": True, "status_code": 200}

    async def seed_card(self, multi=False, second=False):
        now = get_now()
        async with self.Session() as db:
            db.add(RedemptionCode(id=1, code="SYNTHETIC", status="used", used_redemptions=1,
                                 reserved_redemptions=0, valid_until_at=now+timedelta(days=1),
                                 redemption_policy="multi_account" if multi else "standard",
                                 warranty_state="active" if multi else None))
            db.add(RedemptionRecord(id=1, code="SYNTHETIC", team_id=1, account_id="workspace-a",
                                    email="buyer@example.com", member_user_id="synthetic-uid",
                                    identity_evidence_type="official_email", status="active"))
            if multi:
                db.add(WarrantyBinding(id=1, card_id=1, slot_no=1, team_id=1, account_id="workspace-a",
                                       email="buyer@example.com", member_user_id="synthetic-uid",
                                       record_id=1, state="joined", seat_type="standard"))
            if second:
                db.add(RedemptionRecord(id=2, code="SYNTHETIC", team_id=1, account_id="workspace-a",
                    email="other@example.com", member_user_id="other-uid",
                    identity_evidence_type="official_email", status="active"))
                db.add(WarrantyBinding(id=2, card_id=1, slot_no=2, team_id=1, account_id="workspace-a",
                    email="other@example.com", member_user_id="other-uid",
                    record_id=2, state="joined", seat_type="standard"))
            await db.commit()

    async def seed_json_asset(self, *, status="delivered", expires_at=None, add_account=True):
        async with self.Session() as db:
            asset = CredentialAsset(
                id=20,
                asset_uuid="synthetic-json-asset",
                email_normalized="buyer@example.com",
                team_id=1,
                workspace_account_id="workspace-a",
                payload_encrypted="encrypted-payload",
                payload_fingerprint="synthetic-json-fingerprint",
                status=status,
                credential_expires_at=expires_at,
            )
            db.add(asset)
            await db.flush()
            if add_account:
                db.add(RegisteredAccount(
                    id=20,
                    email="buyer@example.com",
                    account_id="source-account",
                    team_account_id="workspace-a",
                    join_status="switched",
                    asset_id=asset.id,
                ))
            await db.commit()

    async def test_valid_uid_authorization_and_stopped_team_do_not_exempt_anonymous(self):
        await self.seed_card(multi=True)
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        async with self.Session() as db:
            card = await db.get(RedemptionCode, 1)
            self.assertEqual((card.status, card.warranty_state, card.used_redemptions), ("destroyed", "destroyed", 1))
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "removed")
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "revoked")
            self.assertIsNone(await db.scalar(select(WarrantyMemberGuard)))
        self.assertEqual((await self.cleaner.run())["kicked"], 0)
        self.transport.delete_member.assert_awaited_once()

    async def test_anonymous_never_uses_historical_email_as_authorization(self):
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        await self.identity.remember_official(self.snapshot)
        await self.seed_card()
        self.snapshot["members"][0]["email"] = None
        result = await self.cleaner.run()
        self.assertEqual(result["kicked"], 1)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "destroyed")

    async def test_shared_card_keeps_other_named_member_and_binding(self):
        await self.seed_card(multi=True, second=True)
        self.snapshot["members"].append(self.member("other@example.com", "other-uid"))
        result = await self.cleaner.run()
        self.assertEqual(result["kicked"], 1)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
            self.assertEqual((await db.get(WarrantyBinding, 2)).state, "joined")
        self.assertEqual(self.snapshot["members"][0]["email"], "other@example.com")

    async def test_200_without_absence_is_not_success_and_later_absence_settles(self):
        await self.seed_card()
        self.transport.delete_member.side_effect = None
        self.transport.delete_member.return_value = {"success": True, "status_code": 200}
        first = await self.cleaner.run()
        self.assertEqual((first["kicked"], first["failed"]), (0, 1))
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
        self.snapshot["members"] = []
        second = await self.cleaner.run()
        self.assertEqual((second["reconciled"], second["failed"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()

    async def test_partial_roster_never_deletes_or_finalizes(self):
        await self.seed_card()
        self.snapshot["complete"] = False
        result = await self.cleaner.run()
        self.assertEqual(result["failed"], 1)
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "active")

    async def test_rate_limit_is_visible_and_does_not_continue_hammering_team(self):
        self.snapshot["members"].append(self.member(uid="second"))
        self.transport.delete_member.side_effect = None
        self.transport.delete_member.return_value = {
            "success": False, "status_code": 429, "error_code": "rate_limit", "error": "limited"}
        result = await self.cleaner.run()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["results"][0]["results"][0]["status_code"], 429)
        self.transport.delete_member.assert_awaited_once()
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual(team.status, "error")
            self.assertTrue(team.redemption_enabled)

    async def test_live_invitation_only_defers_until_commit_window_expires(self):
        await self.seed_card(multi=True)
        self.snapshot["members"] = [self.member("buyer@example.com")]
        async with self.Session() as db:
            (await db.get(RedemptionRecord, 1)).status = "revoked"
            db.add(WarrantyOperation(id="synthetic-running-invite", card_id=1,
                nonce="synthetic-live-nonce", token_hash="synthetic-live-hash",
                token_encrypted="synthetic", card_version=0,
                kind="add", status="running", stage="inviting", team_id=1,
                account_id="workspace-a", email="buyer@example.com",
                lease_until=get_now()+timedelta(minutes=10), updated_at=get_now()))
            await db.commit()
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["deferred"]), (0, 1))
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            (await db.get(WarrantyOperation, "synthetic-running-invite")).updated_at = get_now()-timedelta(seconds=121)
            await db.commit()
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))

    async def test_owner_is_reported_not_silently_deleted(self):
        self.snapshot["members"][0]["role"] = "account-owner"
        result = await self.cleaner.run()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["results"][0]["results"][0]["error_code"], "workspace_owner")
        self.transport.delete_member.assert_not_awaited()

    async def test_configured_batch_limit_defers_remaining_members_to_next_cycle(self):
        async with self.Session() as db:
            db.add(Setting(key="auto_kick_unauthorized_batch_size", value="1"))
            await db.commit()
        self.snapshot["members"].append(self.member(uid="second"))
        first = await self.cleaner.run()
        self.assertEqual((first["kicked"], first["deferred"]), (1, 1))
        second = await self.cleaner.run()
        self.assertEqual((second["kicked"], second["deferred"]), (1, 0))
        self.assertEqual(self.transport.delete_member.await_count, 2)

    async def test_team_deadline_releases_mutex_and_does_not_finalize_missing_evidence(self):
        from app.services.redeem_flow import active_team_ids
        await self.seed_card()
        waiting = asyncio.Event()
        async def stalled(_team_id):
            await waiting.wait()
        with patch.object(self.identity, "read_snapshot", side_effect=stalled), \
                patch("app.services.anonymous_cleanup.TEAM_CLEANUP_TIMEOUT_SECONDS", 0.02):
            result = await self.cleaner.clean_team(1)
        self.assertEqual(result["error_code"], "anonymous_cleanup_deadline")
        self.assertNotIn(1, active_team_ids())
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
        self.assertEqual((await self.cleaner.clean_team(1))["kicked"], 1)

    async def test_disabled_flag_does_not_read_or_delete(self):
        async with self.Session() as db:
            (await db.scalar(select(Setting))).value = "false"
            await db.commit()
        self.assertFalse((await self.cleaner.run())["enabled"])
        self.identity.reader.assert_not_awaited()
        self.transport.delete_member.assert_not_awaited()

    async def test_old_manual_invitation_without_card_is_removed_by_current_roster(self):
        from app.models import TeamEmailMapping
        self.snapshot["members"] = [self.member("unlicensed@example.com")]
        async with self.Session() as db:
            db.add(TeamEmailMapping(team_id=1, email="unlicensed@example.com", status="joined",
                is_admin_invited=True, created_at=get_now()-timedelta(days=90)))
            await db.commit()
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()

    async def test_current_email_card_authorizes_without_uid_but_expiry_does_not(self):
        await self.seed_card(multi=True)
        self.snapshot["members"] = [self.member("buyer@example.com")]
        async with self.Session() as db:
            (await db.get(RedemptionRecord, 1)).member_user_id = None
            (await db.get(WarrantyBinding, 1)).member_user_id = None
            await db.commit()
        self.assertEqual((await self.cleaner.run())["kicked"], 0)
        async with self.Session() as db:
            (await db.get(RedemptionCode, 1)).valid_until_at = get_now()-timedelta(seconds=1)
            await db.commit()
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "removed")
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "revoked")

    async def test_current_json_asset_authorizes_named_member(self):
        self.snapshot["members"] = [self.member("buyer@example.com")]
        await self.seed_json_asset()

        result = await self.cleaner.run()

        self.assertEqual((result["kicked"], result["failed"]), (0, 0))
        self.transport.delete_member.assert_not_awaited()

    async def test_revoked_or_expired_json_asset_does_not_authorize_member(self):
        self.snapshot["members"] = [self.member("buyer@example.com")]
        await self.seed_json_asset(status="revoked")

        result = await self.cleaner.run()

        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()

        self.snapshot["members"] = [self.member("buyer@example.com")]
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, 20)
            asset.status = "delivered"
            asset.credential_expires_at = get_now() - timedelta(seconds=1)
            await db.commit()

        result = await self.cleaner.run()

        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.assertEqual(self.transport.delete_member.await_count, 2)

    async def test_unbound_json_inventory_does_not_authorize_member(self):
        self.snapshot["members"] = [self.member("buyer@example.com")]
        await self.seed_json_asset(add_account=False)

        result = await self.cleaner.run()

        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()

    async def test_unlicensed_invitation_is_revoked_without_touching_authorized_member(self):
        await self.seed_card()
        self.snapshot["members"] = [self.member("buyer@example.com")]
        self.snapshot["invites"] = [{"email": "stranger@example.com", "seat_type": "standard"}]
        async def revoke(*args, **kwargs):
            self.assertEqual(args[2], "stranger@example.com")
            self.snapshot["invites"] = []
            return {"success": True, "status_code": 200}
        self.transport.delete_invite.side_effect = revoke
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (1, 0))
        self.transport.delete_member.assert_not_awaited()

    async def test_real_transport_cleanup_does_not_reenter_legacy_member_guard(self):
        from app.services.chatgpt import ChatGPTService
        self.snapshot["members"] = [self.member("unlicensed@example.com")]
        self.snapshot["invites"] = [{"email": "invite@example.com", "seat_type": "standard"}]
        transport = ChatGPTService()
        async def provider_delete(method, url, *args, **kwargs):
            self.assertEqual(method, "DELETE")
            if "/users/" in url:
                self.snapshot["members"] = []
            else:
                self.snapshot["invites"] = []
            return {"success": True, "status_code": 200}
        self.cleaner.transport = transport
        with patch("app.services.multi_account_warranty.external_member_guard",
                   side_effect=AssertionError("Must not reenter retired cleanup guard")), \
                patch.object(transport, "_make_request", side_effect=provider_delete) as remote:
            result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (2, 0))
        self.assertEqual(remote.await_count, 2)

    async def test_delayed_named_absence_reconciles_persisted_grant_next_cycle(self):
        from app.models import TeamEmailMapping
        await self.seed_card(multi=True)
        self.snapshot["members"] = [self.member("buyer@example.com")]
        async with self.Session() as db:
            (await db.get(RedemptionCode, 1)).valid_until_at = get_now()-timedelta(seconds=1)
            db.add(TeamEmailMapping(team_id=1, email="buyer@example.com", status="joined"))
            await db.commit()
        self.transport.delete_member.side_effect = None
        self.transport.delete_member.return_value = {"success": True, "status_code": 200}
        first = await self.cleaner.run()
        self.assertEqual((first["kicked"], first["failed"]), (0, 1))
        self.snapshot["members"] = []
        second = await self.cleaner.run()
        self.assertEqual((second["reconciled"], second["failed"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "revoked")
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "removed")
            self.assertEqual((await db.scalar(select(TeamEmailMapping))).status, "removed")

    async def test_concurrent_same_team_deletes_exactly_once(self):
        results = await asyncio.gather(self.cleaner.clean_team(1), self.cleaner.clean_team(1))
        self.assertEqual(sum(row["kicked"] for row in results), 1)
        self.transport.delete_member.assert_awaited_once()

    async def test_deleted_workspace_does_not_finalize_absent_email(self):
        await self.seed_card(multi=True)
        async with self.Session() as db:
            (await db.get(Team, 1)).status = "deleted"
            (await db.get(RedemptionCode, 1)).valid_until_at = get_now()-timedelta(seconds=1)
            await db.commit()
        result = await self.cleaner.finalize_email(1, "workspace-a", "buyer@example.com")
        self.assertEqual(result["error_code"], "workspace_identity_changed")
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "active")
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "joined")

    async def test_mixed_case_persisted_email_reconciles_once_after_absence(self):
        from app.models import TeamEmailMapping
        self.snapshot["members"] = []
        async with self.Session() as db:
            db.add(TeamEmailMapping(team_id=1, email="Missing@Example.Com", status="joined"))
            await db.commit()
        result = await self.cleaner.run()
        self.assertEqual((result["reconciled"], result["failed"]), (1, 0))
        self.assertEqual((await self.cleaner.run())["reconciled"], 0)
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(TeamEmailMapping))).status, "removed")

    async def test_named_identity_at_latest_read_is_not_deleted(self):
        await self.identity.remember_official(self.snapshot)
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        result = await self.cleaner.clean_team(1, only_uid="synthetic-uid")
        self.assertEqual(result["kicked"], 0)
        self.transport.delete_member.assert_not_awaited()

    async def test_workspace_replaced_before_finalization_preserves_business_history(self):
        await self.seed_card()
        async def changed(*args, **kwargs):
            await self.delete(*args, **kwargs)
            async with self.Session() as db:
                (await db.get(Team, 1)).account_id = "workspace-b"
                await db.commit()
            return {"success": True, "status_code": 200}
        self.transport.delete_member.side_effect = changed
        result = await self.cleaner.run()
        self.assertEqual(result["failed"], 1)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")

    async def test_unknown_uid_does_not_destroy_unbound_email_card(self):
        await self.seed_card()
        async with self.Session() as db:
            (await db.get(RedemptionRecord, 1)).member_user_id = None
            await db.commit()
        self.assertEqual((await self.cleaner.run())["kicked"], 1)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "active")
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")

    async def test_omitted_email_field_never_deletes_or_destroys_valid_card(self):
        await self.seed_card(multi=True)
        self.snapshot["members"][0].pop("email")
        for _ in range(2):
            result = await self.cleaner.run()
            self.assertEqual((result["kicked"], result["deferred"]), (0, 1))
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "joined")
            self.assertIsNone(await db.scalar(select(MemberIdentity)))

    async def test_transient_null_then_valid_email_is_retained(self):
        await self.seed_card(multi=True)
        first = copy.deepcopy(self.snapshot)
        self.snapshot["members"][0]["email"] = "buyer@example.com"
        self.identity.reader.side_effect = [first, copy.deepcopy(self.snapshot)]
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (0, 0))
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
            self.assertTrue((await db.scalar(select(MemberIdentity))).provider_email_present)

    async def test_incomplete_second_read_never_deletes_or_sets_removal_intent(self):
        await self.seed_card()
        self.identity.reader.side_effect = [copy.deepcopy(self.snapshot),
                                           {"success": False, "complete": False}]
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["failed"]), (0, 1))
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertNotEqual((await db.scalar(select(MemberIdentity))).evidence_type,
                                "anonymous_removal_requested")
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")

    async def test_observed_empty_then_natural_absence_is_not_card_destruction(self):
        await self.seed_card(multi=True)
        await self.identity.remember_official(self.snapshot)
        self.snapshot["members"] = []
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["reconciled"]), (0, 0))
        self.transport.delete_member.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "active")

    async def test_real_anonymous_is_read_twice_before_delete_and_audited(self):
        async def verified_delete(*args, **kwargs):
            self.assertEqual(self.identity.reader.await_count, 2)
            async with self.Session() as db:
                self.assertEqual((await db.scalar(select(MemberIdentity))).evidence_type,
                                 "anonymous_removal_requested")
            return await self.delete(*args, **kwargs)
        self.transport.delete_member.side_effect = verified_delete
        self.assertEqual((await self.cleaner.run())["kicked"], 1)

    async def test_other_candidate_leaving_during_cleanup_does_not_destroy_its_card(self):
        await self.seed_card(multi=True)
        self.snapshot["members"].insert(0, self.member(uid="unrelated-uid"))
        async def both_leave(*args, **kwargs):
            self.assertEqual(args[2], "unrelated-uid")
            self.snapshot["members"] = []
            return {"success": True, "status_code": 200}
        self.transport.delete_member.side_effect = both_leave
        result = await self.cleaner.run()
        self.assertEqual((result["kicked"], result["reconciled"]), (1, 0))
        self.transport.delete_member.assert_awaited_once()
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "used")
            self.assertEqual((await db.get(RedemptionRecord, 1)).status, "active")

    async def test_email_only_close_finishes_after_independent_anonymous_cleanup(self):
        from app.services.multi_account_warranty import MultiAccountWarrantyService
        from app.services.team import team_service
        await self.seed_card(multi=True)
        async with self.Session() as db:
            (await db.get(Team, 1)).status = "active"
            (await db.get(RedemptionRecord, 1)).member_user_id = None
            (await db.get(WarrantyBinding, 1)).member_user_id = None
            await db.commit()
        service = MultiAccountWarrantyService(self.Session)
        async with self.Session() as db:
            await service.close(db, await db.get(RedemptionCode, 1), "manual")
        async with self.Session() as db:
            op_id = await db.scalar(select(WarrantyOperation.id))

        async def provider_get(method, url, *args, **kwargs):
            self.assertEqual(method, "GET")
            rows = self.snapshot["members"] if "/users?" in url else self.snapshot["invites"]
            return {"success": True, "data": {"items": copy.deepcopy(rows), "total": len(rows)}}

        with patch("app.services.member_identity.MemberIdentityService", return_value=self.identity), \
                patch.object(team_service.chatgpt_service, "_make_request", side_effect=provider_get):
            await service.process(op_id)
            async with self.Session() as db:
                self.assertEqual((await db.get(RedemptionCode, 1)).status, "closing")
                binding = await db.get(WarrantyBinding, 1)
                self.assertIn("匿名清理任务", binding.last_error)
            self.assertEqual((await self.cleaner.run())["kicked"], 1)
            async with self.Session() as db:
                (await db.get(WarrantyOperation, op_id)).lease_until = get_now() - timedelta(seconds=1)
                await db.commit()
            await service.process(op_id)
            await service.process(op_id)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 1)).status, "destroyed")
            self.assertEqual((await db.get(WarrantyOperation, op_id)).status, "completed")
            self.assertEqual((await db.get(WarrantyBinding, 1)).state, "removed")
        self.transport.delete_member.assert_awaited_once()
