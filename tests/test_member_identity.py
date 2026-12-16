"""Automatic official ID evidence uses synthetic accounts, never name challenges."""
import copy
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import func, select

import test_multi_account_warranty as fixtures
from app.models import WarrantyBinding, Team
from app.member_identity_models import MemberIdentity, MemberIdentityChallenge
from app.services.member_identity import MemberIdentityService, identity_email, identity_email_state
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now


class SessionIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_closing_old_identity_does_not_remove_concurrent_replacement(self):
        service = ChatGPTService()
        replacement = AsyncMock()

        async def replace():
            self.assertNotIn("same", service._sessions)
            service._sessions["same"] = replacement

        old = AsyncMock()
        old.close.side_effect = replace
        service._sessions["same"] = old
        await service.clear_session("same")
        self.assertIs(service._sessions["same"], replacement)
        replacement.close.assert_not_awaited()

    async def test_close_all_detaches_snapshot_before_waiting(self):
        service = ChatGPTService()
        replacement = AsyncMock()

        async def replace():
            self.assertEqual(service._sessions, {})
            service._sessions["new"] = replacement

        first, second = AsyncMock(), AsyncMock()
        first.close.side_effect = replace
        service._sessions.update(first=first, second=second)
        await service.close()
        first.close.assert_awaited_once()
        second.close.assert_awaited_once()
        replacement.close.assert_not_awaited()
        self.assertEqual(service._sessions, {"new": replacement})


class MemberIdentityTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit
    state = fixtures.MultiAccountWarrantyTests.state
    active_bindings = fixtures.MultiAccountWarrantyTests.active_bindings

    async def asyncSetUp(self):
        await fixtures.MultiAccountWarrantyTests.asyncSetUp(self)
        self.remote = {"success": True, "complete": True, "team_id": 1, "account_id": "offline-team-account",
            "members": [{"user_id": "stable-member-1", "email": "first@example.com", "name": "Same Name", "seat_type": "standard", "role": "standard-user"}],
            "invites": []}
        self.reader = AsyncMock(side_effect=lambda team_id: copy.deepcopy(self.remote))
        self.identity = MemberIdentityService(self.Session, self.reader)

    async def bound(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        await self.service.process(submitted["operation_id"])
        binding = (await self.active_bindings(card))[0]
        return card, binding, self.service.issue_session(card)

    async def begin(self, token, binding):
        async with self.Session() as db:
            return await self.identity.begin_challenge(db, token, binding.id)

    async def check(self, token, binding, challenge):
        async with self.Session() as db:
            return await self.identity.check_challenge(db, token, binding.id, challenge["challenge_id"])

    async def test_verified_id_survives_hidden_email_and_duplicate_display_name(self):
        first = await self.identity.inspect(1, "first@example.com")
        self.assertEqual(first["user_id"], "stable-member-1")
        self.remote["members"][0]["email"] = None
        self.remote["members"].append({"user_id": "other-member", "email": None, "name": "Same Name", "seat_type": "standard", "role": "standard-user"})
        later = await self.identity.inspect(1, "first@example.com")
        self.assertEqual(later["user_id"], "stable-member-1")
        self.assertEqual(later["standard_count"], 2)
        self.assertIsNone(await self.identity.lookup("different-account", "first@example.com"))

    async def test_binding_uid_proves_absence_without_identity_cache(self):
        _, binding, _ = await self.bound()
        async with self.Session() as db:
            row = await db.get(WarrantyBinding, binding.id)
            row.member_user_id = "stable-member-1"
            await db.commit()

        # The provider now hides all emails and the known UID is gone.  An
        # unrelated anonymous member must not keep this binding unresolved.
        self.remote["members"] = [{
            "user_id": "unrelated-member",
            "email": None,
            "name": "Another member",
            "seat_type": "standard",
            "role": "standard-user",
        }]
        observed = await self.identity.inspect(1, "first@example.com")
        self.assertFalse(observed["present"])
        self.assertTrue(observed["absence_verified"])
        self.assertEqual(observed["known_user_id"], "stable-member-1")

    async def test_anonymous_provider_row_without_matching_uid_is_explicitly_unmatched(self):
        self.remote["members"] = [{
            "user_id": "anonymous-provider-user",
            "email": None,
            "name": "Anonymous",
            "seat_type": "standard",
            "role": "standard-user",
        }]
        observed = await self.identity.inspect(1, "first@example.com")
        self.assertTrue(observed["anonymous_uid_unmatched"])
        self.assertFalse(observed["absence_verified"])

    async def test_name_alone_does_not_invent_historical_email_or_create_challenge(self):
        card, binding, token = await self.bound()
        self.remote["members"][0]["email"] = None
        before = await self.identity.inspect(1, "first@example.com")
        self.assertFalse(before["present"])
        waiting = await self.begin(token, binding)
        self.assertEqual(waiting["state"], "unresolved")
        self.assertNotIn("challenge_name", waiting)
        self.assertNotIn("challenge_id", waiting)
        self.remote["members"][0]["name"] = "first@example.com"
        result = await self.begin(token, binding)
        self.assertFalse(result["verified"])
        self.assertIsNone(await self.identity.lookup("offline-team-account", "first@example.com"))
        async with self.Session() as db:
            identity = await db.scalar(select(MemberIdentity))
            self.assertEqual(identity.evidence_type, "official_member_id")
            self.assertIsNone(identity.email)
            self.assertEqual(await db.scalar(select(func.count()).select_from(MemberIdentityChallenge)), 0)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(len(await self.active_bindings(card)), 1)
        self.assertEqual(self.gateway.removals, [])

    async def test_official_history_automatically_identifies_account_without_new_redemption(self):
        card, binding, token = await self.bound()
        await self.identity.remember_official(self.remote)
        self.remote["members"][0]["email"] = None
        result = await self.begin(token, binding)
        self.assertTrue(result["verified"])
        self.assertEqual(result["state"], "identified")
        self.assertNotIn("challenge_name", result)
        self.assertEqual(self.gateway.removals, [])
        current, _ = await self.state(card)
        self.assertEqual(current.used_redemptions, 1)

    async def test_different_card_cannot_check_or_create_challenge_for_another_binding(self):
        _, binding, token = await self.bound()
        another = await self.card()
        wrong_token = self.service.issue_session(another)
        for action in (self.begin(wrong_token, binding),
                       self.check(wrong_token, binding, {"challenge_id": "synthetic-legacy-challenge"})):
            with self.assertRaises(HTTPException):
                await action
        self.assertEqual(self.reader.await_count, 0)

    async def test_binding_changed_during_official_read_rejects_reconciliation(self):
        _, binding, token = await self.bound()
        async def changed(_):
            async with self.Session() as db:
                row = await db.get(WarrantyBinding, binding.id)
                row.version += 1
                await db.commit()
            return copy.deepcopy(self.remote)
        self.identity.reader = changed
        with self.assertRaises(HTTPException) as rejected:
            await self.begin(token, binding)
        self.assertEqual(rejected.exception.status_code, 409)

    async def test_owner_unknown_role_wrong_seat_and_wrong_email_are_rejected(self):
        _, binding, token = await self.bound()
        await self.identity.remember_official(self.remote)
        for change in ({"role": "account-owner"}, {"role": None}, {"seat_type": "premium"}, {"email": "other@example.com"}):
            with self.subTest(change=change):
                self.remote["members"] = [{"user_id": "stable-member-1", "email": None,
                    "name": "same-display-name", "seat_type": "standard", "role": "standard-user", **change}]
                result = await self.begin(token, binding)
                self.assertFalse(result["verified"])
                self.assertFalse(result["absent"])
                self.assertEqual(self.gateway.removals, [])

    async def test_conflicting_official_email_remains_quarantined_on_later_observation(self):
        await self.identity.remember_official(self.remote)
        self.remote["members"][0]["email"] = "changed@example.com"
        await self.identity.remember_official(self.remote)
        self.remote["members"][0]["email"] = "first@example.com"
        await self.identity.remember_official(self.remote)
        self.assertIsNone(await self.identity.lookup("offline-team-account", "first@example.com"))
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(MemberIdentity))).evidence_type, "email_conflict")

    async def test_unrelated_anonymous_member_allows_known_id_absence_but_not_email_only(self):
        self.remote["members"][0]["email"] = None
        evidence = {"team_id": 1, "account_id": "offline-team-account", "email": "old@example.com", "target": "member", "user_id": "known-departed-id"}
        observed = await self.identity.verify_absence(evidence)
        self.assertTrue(observed["complete"])
        self.assertFalse(observed["present"])
        self.assertFalse((await self.identity.verify_absence({**evidence, "target": "invite", "user_id": None}))["complete"])
        self.remote["complete"] = False
        self.assertFalse((await self.identity.verify_absence(evidence))["complete"])

    async def test_official_reader_requires_complete_lists_and_uses_only_get(self):
        reader = MemberIdentityService(self.Session)
        member = {"id": "known-id", "email": None, "seat_type": "default", "name": "Same Name", "role": "standard-user"}
        calls = []
        async def request(method, url, *_args, **_kwargs):
            calls.append(method)
            return {"success": True, "data": {"items": [member], "total": 2}} if '/users?' in url else {"success": True, "data": {"items": [], "total": 0}}
        with patch.object(ChatGPTService, "_make_request", side_effect=request), patch.object(encryption_service, "decrypt_token", return_value="fixture"):
            result = await reader.read_snapshot(1)
        self.assertFalse(result["complete"])
        self.assertEqual(calls, ["GET"])

    def test_verified_email_boolean_is_not_an_email_or_conflict(self):
        self.assertEqual(identity_email({"email": "FIRST@example.com", "verified_email": True}), "first@example.com")
        self.assertIsNone(identity_email({"email": None, "verified_email": False}))
        with self.assertRaises(ValueError):
            identity_email({"email": "first@example.com", "email_address": "other@example.com"})

    def test_mailbox_evidence_distinguishes_missing_empty_and_valid_aliases(self):
        for row in ({}, {"verified_email": False}, {"email": False},
                    {"email": None, "email_state": "missing"}):
            self.assertEqual(identity_email_state(row), "missing", row)
        for row in ({"email": None}, {"email_address": ""}, {"profile": {"email": None}}):
            self.assertEqual(identity_email_state(row), "empty", row)
        for row in ({"email": "valid@icloud.com"}, {"email_address": "valid@icloud.com"},
                    {"user_email": "valid@icloud.com"}, {"verified_email": "valid@icloud.com"},
                    {"profile": {"email": "valid@icloud.com"}}):
            self.assertEqual(identity_email_state(row), "present", row)
        with self.assertRaises(ValueError):
            identity_email_state({"email": "not-an-email"})

    async def test_official_reader_does_not_turn_missing_email_into_anonymous(self):
        reader = MemberIdentityService(self.Session)
        row = {"id": "known-id", "seat_type": "default", "role": "standard-user"}
        async def request(method, url, *_args, **_kwargs):
            self.assertEqual(method, "GET")
            return {"success": True, "data": {"items": [row] if "/users?" in url else [],
                                            "total": 1 if "/users?" in url else 0}}
        with patch.object(ChatGPTService, "_make_request", side_effect=request), \
                patch.object(encryption_service, "decrypt_token", return_value="fixture"):
            result = await reader.read_snapshot(1)
            self.assertFalse(result["complete"])
            self.assertEqual(result["error_code"], "identity_email_missing")
            row["email"] = None
            result = await reader.read_snapshot(1)
            self.assertTrue(result["complete"], result)
            self.assertEqual(result["members"][0]["email_state"], "empty")
            row["email"] = "buyer@icloud.com"
            result = await reader.read_snapshot(1)
            self.assertEqual(result["members"][0]["email_state"], "present")

    async def test_missing_email_observation_keeps_previous_verified_identity(self):
        await self.identity.remember_official(self.remote)
        self.remote["members"][0].pop("email")
        await self.identity.remember_official(self.remote)
        async with self.Session() as db:
            row = await db.scalar(select(MemberIdentity))
            self.assertEqual(row.email, "first@example.com")
            self.assertTrue(row.provider_email_present)
            self.assertEqual(row.evidence_type, "official_email")
