"""Account-health decisions, ownership and rotation use synthetic credentials."""
import asyncio
import base64
import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import Text, cast, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models  # Register referenced tables before metadata.create_all.
from app.database import Base
from app.db_migrations import _ensure_account_liveness_schema
from app.register.models import RegisteredAccount
from app.services import account_liveness as live
from app.utils.time_utils import get_now

EMAIL = "alive-fixture@example.test"


def token(*, email=EMAIL, subject="fixture-user", client="fixture-oauth-client", generation=0):
    claims = {"email": email, "sub": subject, "client_id": client, "aud": client,
              "exp": 2208988800, "generation": generation,
              live.AUTH: {"chatgpt_user_id": subject}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "fixture-header." + payload + ".fixture-signature"


def failure(status=401, code="token_expired"):
    return {"success": False, "status_code": status, "error_code": code}


class FakeService:
    def __init__(self, probes=None, refresh=None):
        self.probes = list(probes or [{"success": True, "accounts": []}])
        self.refresh = refresh or failure(400, "invalid_grant")
        self.calls = []
        self.refresh_calls = []
        self.probe_hook = None
        self.refresh_hook = None

    async def get_account_info(self, access_token, db, identifier="default"):
        assert not db.in_transaction(), "Database transaction leaked across network"
        self.calls.append(access_token)
        if self.probe_hook:
            await self.probe_hook()
        answer = self.probes.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def refresh_access_token_with_refresh_token(self, refresh_token, client_id, db, identifier="default"):
        assert not db.in_transaction(), "Database transaction leaked across refresh"
        self.refresh_calls.append((refresh_token, client_id))
        if self.refresh_hook:
            await self.refresh_hook()
        return self.refresh


class LivenessMigrationTests(unittest.TestCase):
    def test_historical_rows_start_unchecked_and_existing_fields_survive(self):
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE registered_accounts (id INTEGER PRIMARY KEY, email TEXT, oauth_status TEXT)")
            connection.execute("INSERT INTO registered_accounts VALUES (7, 'fixture@example.test', 'completed')")
            changes = []
            _ensure_account_liveness_schema(connection.cursor(), changes)
            self.assertEqual(len(changes), 3)
            self.assertEqual(connection.execute("SELECT * FROM registered_accounts").fetchone(),
                             (7, "fixture@example.test", "completed", "unchecked", None, None))
            connection.execute("UPDATE registered_accounts SET liveness_status='banned', liveness_message='fixture'")
            _ensure_account_liveness_schema(connection.cursor(), changes)
            self.assertEqual(len(changes), 3)
            self.assertEqual(connection.execute("SELECT liveness_status,liveness_message FROM registered_accounts").fetchone(),
                             ("banned", "fixture"))

    def test_missing_table_is_noop(self):
        with sqlite3.connect(":memory:") as connection:
            changes = []
            _ensure_account_liveness_schema(connection.cursor(), changes)
            self.assertEqual(changes, [])

    def test_only_explicit_account_codes_mean_banned(self):
        for code in live.BANNED_CODES:
            with self.subTest(code=code):
                self.assertEqual(live._classify_failure(failure(403, code))[0], "banned")
        for status, code, verdict in [(401, "", "invalid_credentials"), (400, "invalid_grant", "invalid_credentials"),
            (400, "invalid_client", "unknown"), (403, "unauthorized_client", "unknown"),
            (403, "cloudflare_blocked", "unknown"), (429, "account_deactivated", "unknown"),
            (503, "", "unknown"), (0, "", "unknown")]:
            with self.subTest(status=status, code=code):
                self.assertEqual(live._classify_failure(failure(status, code))[0], verdict)


class AccountLivenessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine("sqlite+aiosqlite:///" + (Path(self.temp.name) / "test.db").as_posix())
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.exec_driver_sql("PRAGMA journal_mode=WAL")
            await db.run_sync(Base.metadata.create_all)
        self.session_patch = patch.object(live, "AsyncSessionLocal", self.Session)
        self.session_patch.start()

    async def asyncTearDown(self):
        self.session_patch.stop()
        await self.engine.dispose()
        self.temp.cleanup()

    async def account(self, **values):
        async with self.Session() as db:
            row = RegisteredAccount(**{"email": EMAIL, "access_token": token(client="fixture-web-client"),
                "oauth_access_token": token(), "id_token": token(), "refresh_token": "fixture-refresh-before",
                "oauth_status": "completed", **values})
            db.add(row)
            await db.commit()
            return row.id

    async def stored(self, aid):
        async with self.Session() as db:
            return await db.get(RegisteredAccount, aid)

    async def raw_tokens(self, aid):
        async with self.Session() as db:
            return (await db.execute(select(*(cast(getattr(RegisteredAccount, field), Text)
                for field in live.TOKEN_FIELDS)).where(RegisteredAccount.id == aid))).one()

    async def test_free_success_persisted_without_changing_credentials_or_oauth_state(self):
        aid = await self.account()
        before = await self.raw_tokens(aid)
        service = FakeService()
        result = await live.check_account_liveness(aid, service=service)
        stored = await self.stored(aid)
        self.assertEqual(result["status"], "alive")
        self.assertTrue(result["persisted"])
        self.assertEqual(stored.liveness_status, "alive")
        self.assertIsNotNone(stored.liveness_checked_at)
        self.assertEqual(stored.oauth_status, "completed")
        self.assertIsNone(stored.oauth_run_token)
        self.assertEqual(await self.raw_tokens(aid), before)
        self.assertEqual(service.refresh_calls, [])

    async def test_cached_alive_is_never_used_to_skip_a_new_probe(self):
        aid = await self.account(liveness_status="alive", liveness_checked_at=get_now())
        service = FakeService([failure(403, "account_deactivated")])
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "banned")
        self.assertEqual(len(service.calls), 1)
        self.assertEqual((await self.stored(aid)).liveness_status, "banned")
        self.assertEqual(service.refresh_calls, [])

    async def test_expired_at_and_invalid_grant_are_credentials_failure_not_ban(self):
        aid = await self.account()
        before = await self.raw_tokens(aid)
        service = FakeService([failure(), failure()])
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "invalid_credentials")
        self.assertEqual(service.refresh_calls, [("fixture-refresh-before", "fixture-oauth-client")])
        self.assertEqual(await self.raw_tokens(aid), before)
        self.assertEqual((await self.stored(aid)).oauth_status, "completed")

    async def test_network_and_rate_limit_never_change_to_banned_or_refresh(self):
        aid = await self.account()
        for probe in [failure(429, ""), failure(503, ""), failure(0, ""), failure(403, "cloudflare_blocked"),
                      asyncio.TimeoutError(), RuntimeError("fixture-secret-must-not-appear")]:
            with self.subTest(probe_type=type(probe).__name__):
                service = FakeService([probe])
                result = await live.check_account_liveness(aid, service=service)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual((await self.stored(aid)).liveness_status, "unknown")
                self.assertEqual(service.refresh_calls, [])
                self.assertNotIn("fixture-secret", result["message"])

    async def test_refresh_requires_real_account_probe_and_retains_rotation_on_later_failure(self):
        aid = await self.account()
        fresh = {"success": True, "access_token": token(generation=1), "id_token": token(generation=1),
                 "refresh_token": "fixture-refresh-rotated"}
        service = FakeService([failure(), failure(), failure(429, "")], fresh)
        result = await live.check_account_liveness(aid, service=service)
        stored = await self.stored(aid)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(stored.refresh_token, "fixture-refresh-rotated")
        self.assertEqual(stored.oauth_access_token, fresh["access_token"])
        self.assertEqual(stored.id_token, fresh["id_token"])
        self.assertEqual(stored.access_token, token(client="fixture-web-client"))
        self.assertEqual(service.calls[-1], fresh["access_token"])

    async def test_valid_rotation_and_probe_complete_alive(self):
        aid = await self.account()
        fresh = {"success": True, "access_token": token(generation=1), "refresh_token": "fixture-new-rt"}
        service = FakeService([failure(), failure(), {"success": True, "accounts": []}], fresh)
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "alive")
        stored = await self.stored(aid)
        self.assertEqual(stored.id_token, token(), "Missing new ID must preserve previous ID")
        self.assertEqual(stored.refresh_token, "fixture-new-rt")

    async def test_wrong_email_or_subject_refresh_is_never_saved(self):
        aid = await self.account()
        before = await self.raw_tokens(aid)
        for fresh_token, identity in [(token(email="other@example.test"), token()),
                                      (token(subject="other-user"), token()),
                                      (token(), token(email="other@example.test")),
                                      (token(), "malformed-fixture-id")]:
            service = FakeService([failure(), failure()], {"success": True, "access_token": fresh_token,
                "id_token": identity, "refresh_token": "fixture-do-not-save"})
            result = await live.check_account_liveness(aid, service=service)
            self.assertEqual(result["status"], "invalid_credentials")
            self.assertEqual(await self.raw_tokens(aid), before)
            self.assertEqual(len(service.calls), 2)

    async def test_wrong_identity_token_is_not_used_to_probe_another_account(self):
        aid = await self.account(access_token=token(email="someone-else@example.test"), oauth_access_token=None,
                                 refresh_token=None, id_token=None)
        service = FakeService()
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "invalid_credentials")
        self.assertEqual(service.calls, [])

    async def test_missing_client_does_not_guess_from_web_access_token(self):
        aid = await self.account(id_token=None, oauth_access_token=None)
        service = FakeService([failure()])
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(service.refresh_calls, [])

    async def test_busy_does_not_overwrite_existing_banned_or_oauth_owner(self):
        aid = await self.account(liveness_status="banned", liveness_message="prior-observation",
            oauth_run_token="fixture-owner", oauth_lease_expires_at=get_now() + timedelta(minutes=4))
        before = await self.stored(aid)
        service = FakeService()
        result = await live.check_account_liveness(aid, service=service)
        stored = await self.stored(aid)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["persisted"])
        self.assertEqual(stored.liveness_status, "banned")
        self.assertEqual(stored.liveness_message, "prior-observation")
        self.assertEqual(stored.oauth_run_token, "fixture-owner")
        self.assertEqual(stored.updated_at, before.updated_at)
        self.assertEqual(service.calls, [])

    async def test_join_in_progress_does_not_probe_or_rotate(self):
        aid = await self.account(join_status="joining", liveness_status="alive")
        service = FakeService()
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["persisted"])
        self.assertEqual(service.calls, [])
        self.assertEqual((await self.stored(aid)).join_status, "joining")

    async def test_delivered_asset_does_not_rotate_its_bound_refresh_token(self):
        async with self.Session() as db:
            db.add(models.CredentialAsset(id=999, asset_uuid="fixture-bound-asset", email_normalized=EMAIL,
                payload_encrypted="fixture-encrypted-payload", payload_fingerprint="fixture-payload-fingerprint",
                status="delivered"))
            await db.commit()
        aid = await self.account(asset_id=999)
        before = await self.raw_tokens(aid)
        service = FakeService([failure(), failure()])
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("成品", result["message"])
        self.assertEqual(service.refresh_calls, [])
        self.assertEqual(await self.raw_tokens(aid), before)

    async def test_concurrent_credential_edit_prevents_stale_alive_persistence(self):
        aid = await self.account()
        service = FakeService()
        async def concurrent_authorization():
            async with self.Session() as db:
                await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == aid).values(
                    oauth_access_token=token(generation=20), refresh_token="fixture-concurrent-rt"))
                await db.commit()
        service.probe_hook = concurrent_authorization
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["persisted"])
        stored = await self.stored(aid)
        self.assertEqual(stored.refresh_token, "fixture-concurrent-rt")
        self.assertEqual(stored.liveness_status, "unchecked")

    async def test_concurrent_credential_edit_prevents_rotation_overwrite(self):
        aid = await self.account()
        service = FakeService([failure(), failure()], {"success": True, "access_token": token(generation=1),
                                                       "refresh_token": "fixture-do-not-save"})
        async def concurrent_authorization():
            async with self.Session() as db:
                await db.execute(update(RegisteredAccount).where(RegisteredAccount.id == aid).values(
                    refresh_token="fixture-other-worker-rt"))
                await db.commit()
        service.refresh_hook = concurrent_authorization
        result = await live.check_account_liveness(aid, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual((await self.stored(aid)).refresh_token, "fixture-other-worker-rt")
        self.assertEqual(len(service.calls), 2)

    async def test_two_checks_serialize_and_cancel_releases_lease(self):
        aid = await self.account()
        entered = asyncio.Event()
        blocked = asyncio.Event()
        first_service = FakeService()
        async def hold_probe():
            entered.set()
            await blocked.wait()
        first_service.probe_hook = hold_probe
        running = asyncio.create_task(live.check_account_liveness(aid, service=first_service))
        await asyncio.wait_for(entered.wait(), 5)
        second_service = FakeService()
        second = await live.check_account_liveness(aid, service=second_service)
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(second_service.calls, [])
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        stored = await self.stored(aid)
        self.assertIsNone(stored.oauth_run_token)
        self.assertIsNone(stored.oauth_lease_expires_at)
        self.assertEqual(stored.liveness_status, "unchecked")

    async def test_missing_account_is_unknown(self):
        service = FakeService()
        result = await live.check_account_liveness(999, service=service)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(service.calls, [])

    async def test_worker_contract_and_event_account_ids(self):
        emitted = []
        async def check(account_id, *, event):
            event("safe-fixture-event")
            return live._result(account_id, "alive" if account_id == 4 else "unknown", "fixture")
        with patch.object(live, "check_account_liveness", side_effect=check):
            result = await live.check_liveness([4, 8], event=lambda aid, message: emitted.append((aid, message)))
        self.assertFalse(result["success"])
        self.assertEqual(result["alive"], 1)
        self.assertEqual([item["id"] for item in result["details"]], [4, 8])
        self.assertEqual(emitted, [(4, "safe-fixture-event"), (8, "safe-fixture-event")])
