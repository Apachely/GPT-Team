"""Removal verification uses complete, read-only upstream evidence, entirely offline."""

from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
import app.register.models  # Complete the model registry without application startup.
from app.models import Team
from app.services.encryption import encryption_service
from app.services.multi_account_warranty import TeamGateway
from app.services.team import team_service
from app.services.chatgpt import ChatGPTService


class WarrantyRemovalVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="removal-verification-")
        database = Path(self.tmp.name) / "offline.db"
        self.engine = create_async_engine("sqlite+aiosqlite:///" + database.as_posix())
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(sync, tables=[Team.__table__])
            )
        async with self.Session() as db:
            db.add(Team(
                id=1, email="owner@example.com", access_token_encrypted="offline-fixture",
                account_id="offline-team-account", status="active", pool_type="normal",
                warranty_seat_enabled=True, current_members=2, reserved_members=0,
            ))
            await db.commit()
        self.gateway = TeamGateway(self.Session)

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    @staticmethod
    def member(index):
        return {"id": f"other-stable-id-{index}", "email": f"other{index}@example.com"}

    @staticmethod
    def response(items, total=None, **extra):
        return {"success": True, "status_code": 200, "data": {
            "items": items, "total": len(items) if total is None else total, **extra,
        }}

    @staticmethod
    def evidence(target="member", **changes):
        return {
            "team_id": 1, "account_id": "offline-team-account", "email": "old@example.com",
            "target": target, "user_id": "old-stable-id" if target == "member" else None,
            "status_code": 204, **changes,
        }

    async def verify(self, *, evidence=None, pages=None, invites=None, change_account=False,
                     token="offline-token", token_error=None):
        evidence = self.evidence() if evidence is None else evidence
        pages = {0: self.response([self.member(1)])} if pages is None else pages
        invites = self.response([]) if invites is None else invites
        calls = []

        async def request(method, url, headers, *args, **kwargs):
            self.assertEqual(method, "GET", "Verification must never send a mutation")
            parsed = urlsplit(url)
            self.assertEqual(headers.get("chatgpt-account-id"), "offline-team-account")
            self.assertTrue(parsed.path.startswith("/backend-api/accounts/offline-team-account/"), url)
            calls.append((method, url))
            endpoint = parsed.path.rsplit("/", 1)[-1]
            if endpoint == "users":
                query = parse_qs(parsed.query)
                self.assertEqual(query.get("limit"), ["50"])
                offset = int(query.get("offset", ["0"])[0])
                self.assertIn(offset, pages, "Unexpected or unbounded users pagination")
                return deepcopy(pages[offset])
            self.assertEqual(endpoint, "invites", "Only member/invitation GETs are allowed")
            if change_account:
                # Change only this disposable fixture while the observation is in flight.
                db = kwargs["db_session"]
                await db.execute(update(Team).where(Team.id == 1).values(account_id="changed-account"))
                await db.commit()
            return deepcopy(invites)

        forbidden = []
        with ExitStack() as stack:
            stack.enter_context(patch.object(encryption_service, "decrypt_token", return_value=token, side_effect=token_error))
            stack.enter_context(patch.object(ChatGPTService, "_make_request", AsyncMock(side_effect=request)))
            for owner, name in (
                (team_service, "ensure_access_token"),
                (team_service, "get_team_members"),
                (team_service.chatgpt_service, "delete_member"),
                (team_service.chatgpt_service, "delete_invite"),
                (team_service.chatgpt_service, "send_invite"),
            ):
                mock = AsyncMock(side_effect=AssertionError(f"Verification cannot call {name}"))
                forbidden.append(mock)
                stack.enter_context(patch.object(owner, name, mock))
            result = await self.gateway.verify_removal(evidence)
        for mock in forbidden:
            mock.assert_not_called()
        self.assertTrue(all(method == "GET" for method, _url in calls))
        return result, calls

    def assert_absent(self, result):
        self.assertIs(result["success"], True, result)
        self.assertIs(result["complete"], True, result)
        self.assertIs(result["present"], False, result)
        self.assertEqual(result["account_id"], "offline-team-account")

    def assert_present(self, result):
        self.assertIs(result["success"], True, result)
        self.assertIs(result["complete"], True, result)
        self.assertIs(result["present"], True, result)
        self.assertEqual(result["account_id"], "offline-team-account")

    def assert_incomplete(self, result):
        self.assertIs(result["success"], False, result)
        self.assertIs(result["complete"], False, result)

    async def test_complete_absence_for_member_and_invite(self):
        for target in ("member", "invite"):
            for status_code in (200, 204):
                with self.subTest(target=target, status_code=status_code):
                    result, calls = await self.verify(evidence=self.evidence(target, status_code=status_code))
                    self.assert_absent(result)
                    self.assertEqual(len(calls), 2)

    async def test_complete_absence_requires_all_member_pages(self):
        pages = {
            0: self.response([self.member(i) for i in range(50)], total=51),
            50: self.response([self.member(50)], total=51),
        }
        result, calls = await self.verify(pages=pages)
        self.assert_absent(result)
        self.assertEqual(len(calls), 3)

    async def test_stable_member_id_still_present_after_email_changes(self):
        result, _ = await self.verify(pages={0: self.response([
            {"id": "old-stable-id", "email": "renamed@example.com"},
        ])})
        self.assert_present(result)

    async def test_original_email_still_present_with_different_member_id(self):
        for target in ("member", "invite"):
            with self.subTest(target=target):
                result, _ = await self.verify(evidence=self.evidence(target), pages={0: self.response([
                    {"id": "new-stable-id", "profile": {"email": "OLD@EXAMPLE.COM"}},
                ])})
                self.assert_present(result)

    async def test_original_email_still_invited_even_when_status_is_unknown(self):
        for target in ("member", "invite"):
            with self.subTest(target=target):
                result, _ = await self.verify(evidence=self.evidence(target), invites=self.response([
                    {"email_address": "OLD@EXAMPLE.COM", "status": "new-provider-state"},
                ]))
                self.assert_present(result)

    async def test_hidden_email_cannot_prove_target_absence_under_another_member_id(self):
        result, _ = await self.verify(pages={0: self.response([self.member(1), {"id": "unknown-email"}])})
        self.assert_incomplete(result)
        self.assertEqual(result["error_code"], "identity_email_missing")
        result, _ = await self.verify(evidence=self.evidence("invite"),
            pages={0: self.response([self.member(1), {"id": "unknown-email"}])})
        self.assert_incomplete(result)

    async def test_member_invalid_email_or_missing_stable_id_is_incomplete(self):
        for item in (
            {"id": "invalid-email", "email": "not-an-email"},
            {"email": "other@example.com"},
        ):
            with self.subTest(item=item):
                result, _ = await self.verify(pages={0: self.response([self.member(1), item])})
                self.assert_incomplete(result)

    async def test_invite_missing_or_invalid_email_is_incomplete(self):
        for item in ({"id": "unknown-invite"}, {"email_address": "not-an-email"}):
            with self.subTest(item=item):
                result, _ = await self.verify(invites=self.response([item]))
                self.assert_incomplete(result)

    async def test_conflicting_email_fields_cannot_prove_absence(self):
        for endpoint in ("users", "invites"):
            for identity in (
                {"email": "other@example.com", "email_address": "old@example.com"},
                {"email": "other@example.com", "profile": {"email": "old@example.com"}},
                {"email": "other@example.com", "verified_email": "old@example.com"},
                {"email": "other@example.com", "user_email": "old@example.com"},
            ):
                with self.subTest(endpoint=endpoint, identity=identity):
                    response = self.response([{"id": "other-stable-id", **identity}])
                    arguments = {"pages": {0: response}} if endpoint == "users" else {"invites": response}
                    result, _ = await self.verify(**arguments)
                    self.assert_incomplete(result)

    async def test_matching_email_fields_and_verified_email_string_identify_target(self):
        for endpoint in ("users", "invites"):
            for identity in (
                {"verified_email": "OLD@EXAMPLE.COM"},
                {"email": "old@example.com", "verified_email": True},
                {"email": "OLD@EXAMPLE.COM", "email_address": "old@example.com",
                 "user_email": "old@example.com", "profile": {"email": "old@example.com"}},
            ):
                with self.subTest(endpoint=endpoint, identity=identity):
                    response = self.response([{"id": "other-stable-id", **identity}])
                    arguments = {"pages": {0: response}} if endpoint == "users" else {"invites": response}
                    result, _ = await self.verify(**arguments)
                    self.assert_present(result)

    async def test_verified_email_boolean_alone_does_not_identify_member_or_invite(self):
        for endpoint in ("users", "invites"):
            with self.subTest(endpoint=endpoint):
                response = self.response([{"id": "other-stable-id", "verified_email": True}])
                arguments = {"pages": {0: response}} if endpoint == "users" else {"invites": response}
                result, _ = await self.verify(**arguments)
                self.assert_incomplete(result)
                self.assertEqual(result["error_code"], "identity_email_missing")

    async def test_users_missing_total_is_incomplete(self):
        response = self.response([])
        del response["data"]["total"]
        result, _ = await self.verify(pages={0: response})
        self.assert_incomplete(result)

    async def test_users_missing_later_page_is_incomplete(self):
        result, _ = await self.verify(pages={
            0: self.response([self.member(i) for i in range(50)], total=51),
            50: self.response([], total=51),
        })
        self.assert_incomplete(result)

    async def test_users_short_first_page_cannot_prove_absence(self):
        result, _ = await self.verify(pages={0: self.response([self.member(1)], total=2)})
        self.assert_incomplete(result)

    async def test_duplicate_member_ids_cannot_satisfy_total(self):
        for pages in (
            {0: self.response([self.member(1), self.member(1)])},
            {0: self.response([self.member(i) for i in range(50)], total=51),
             50: self.response([self.member(0)], total=51)},
        ):
            with self.subTest(pages=list(pages)):
                result, _ = await self.verify(pages=pages)
                self.assert_incomplete(result)

    async def test_changing_member_total_between_pages_is_incomplete(self):
        result, _ = await self.verify(pages={
            0: self.response([self.member(i) for i in range(50)], total=51),
            50: self.response([self.member(50)], total=52),
        })
        self.assert_incomplete(result)

    async def test_invites_missing_total_is_incomplete(self):
        response = self.response([])
        del response["data"]["total"]
        result, _ = await self.verify(invites=response)
        self.assert_incomplete(result)

    async def test_invalid_totals_and_more_pages_are_incomplete(self):
        for endpoint in ("users", "invites"):
            for change in (
                {"total": -1}, {"total": True}, {"total": "1"}, {"total": 2},
                {"has_more": True}, {"next_cursor": "another-page"}, {"next": "another-page"},
                {"has_next_page": True}, {"next_page": 2},
            ):
                with self.subTest(endpoint=endpoint, change=change):
                    response = self.response([self.member(1)])
                    response["data"].update(change)
                    arguments = {"pages": {0: response}} if endpoint == "users" else {"invites": response}
                    result, _ = await self.verify(**arguments)
                    self.assert_incomplete(result)

    async def test_changed_workspace_before_verification_never_queries_new_account(self):
        result, calls = await self.verify(evidence=self.evidence(account_id="previous-account"))
        self.assert_incomplete(result)
        self.assertEqual(calls, [])

    async def test_changed_workspace_during_verification_cannot_confirm_absence(self):
        result, calls = await self.verify(change_account=True)
        self.assert_incomplete(result)
        self.assertEqual(len(calls), 2)

    async def test_api_failure_cannot_confirm_absence(self):
        for endpoint in ("users", "invites"):
            for status_code in (401, 429, 500):
                with self.subTest(endpoint=endpoint, status_code=status_code):
                    failure = {"success": False, "status_code": status_code, "error": "offline failure"}
                    arguments = {"pages": {0: failure}} if endpoint == "users" else {"invites": failure}
                    result, _ = await self.verify(**arguments)
                    self.assert_incomplete(result)

    async def test_missing_member_identity_does_not_query(self):
        result, calls = await self.verify(evidence=self.evidence(user_id=None))
        self.assert_incomplete(result)
        self.assertEqual(calls, [])

    async def test_unavailable_token_does_not_query(self):
        result, calls = await self.verify(token=None)
        self.assert_incomplete(result)
        self.assertEqual(calls, [])

    async def test_unreadable_token_does_not_refresh_or_query(self):
        result, calls = await self.verify(token_error=ValueError("offline invalid ciphertext"))
        self.assert_incomplete(result)
        self.assertEqual(calls, [])

    async def remove_with_response(self, target, response):
        observed = {
            "success": True, "present": True, "account_id": "offline-team-account",
            "status": "joined" if target == "member" else "invited",
            "member_role": "standard-user" if target == "member" else None,
            "user_id": "old-stable-id" if target == "member" else None,
        }
        inspection = AsyncMock(return_value=observed)
        verification = AsyncMock(side_effect=AssertionError("Evidence must be persisted before verification"))
        member_delete = AsyncMock(return_value=deepcopy(response))
        invite_delete = AsyncMock(return_value=deepcopy(response))
        raw_request = AsyncMock(side_effect=AssertionError("No actual HTTP request is allowed"))
        invite_send = AsyncMock(side_effect=AssertionError("Removal cannot invite a new member"))
        with patch.object(self.gateway, "inspect", inspection), \
             patch.object(self.gateway, "verify_removal", verification), \
             patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
             patch.object(team_service.chatgpt_service, "delete_member", member_delete), \
             patch.object(team_service.chatgpt_service, "delete_invite", invite_delete), \
             patch.object(team_service.chatgpt_service, "send_invite", invite_send), \
             patch.object(team_service.chatgpt_service, "_make_request", raw_request):
            result = await self.gateway.remove(1, "old@example.com")
        inspection.assert_awaited_once_with(1, "old@example.com")
        verification.assert_not_called()
        raw_request.assert_not_called()
        invite_send.assert_not_called()
        selected = member_delete if target == "member" else invite_delete
        unused = invite_delete if target == "member" else member_delete
        selected.assert_awaited_once()
        unused.assert_not_called()
        self.assertEqual(selected.await_args.args[:3], (
            "offline-token", "offline-team-account",
            "old-stable-id" if target == "member" else "old@example.com",
        ))
        return result

    async def test_owner_admin_and_unknown_member_role_are_never_removed(self):
        for role in ("account-owner", "account-admin", None):
            with self.subTest(role=role):
                observed = {"success": True, "present": True, "account_id": "offline-team-account",
                    "status": "joined", "user_id": "old-stable-id", "member_role": role}
                removal = AsyncMock(side_effect=AssertionError("Protected member must not be removed"))
                with patch.object(self.gateway, "inspect", AsyncMock(return_value=observed)), \
                     patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
                     patch.object(team_service.chatgpt_service, "delete_member", removal):
                    result = await self.gateway.remove(1, "old@example.com")
                self.assertFalse(result["success"])
                self.assertFalse(result["uncertain"])
                removal.assert_not_awaited()

    async def test_remove_200_or_204_returns_evidence_before_any_reinspection(self):
        for target in ("member", "invite"):
            for status_code in (200, 204):
                with self.subTest(target=target, status_code=status_code):
                    result = await self.remove_with_response(target, {
                        "success": True, "status_code": status_code,
                    })
                    self.assertIs(result["success"], False, result)
                    self.assertIs(result["uncertain"], True, result)
                    self.assertIs(result["request_settled"], True, result)
                    self.assertEqual(result["removal_evidence"], self.evidence(target, status_code=status_code))

    async def test_remove_async_acceptance_or_lost_response_cannot_settle(self):
        for target in ("member", "invite"):
            for response in (
                {"success": True, "status_code": 202},
                {"success": True},
                {"success": False, "uncertain": True, "error": "offline timeout"},
                {"success": False, "status_code": 500, "error": "offline upstream failure"},
            ):
                with self.subTest(target=target, response=response):
                    result = await self.remove_with_response(target, response)
                    self.assertIs(result["success"], False, result)
                    self.assertFalse(result.get("request_settled"), result)
                    self.assertNotIn("removal_evidence", result)


if __name__ == "__main__":
    unittest.main()
