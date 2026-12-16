import asyncio
import json
import jwt
import time
from pathlib import Path
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import CredentialAsset, CredentialDeliveryRecord, ProvisioningJob, ProvisioningMailbox, RedemptionCode, Team, CardProduct
from app.register import join, refresh
from app.register.models import RegisteredAccount, RefreshJob, WorkspacePool, AccountOperation, AccountQuotaSnapshot
from app.register.service import EngineDb
from app.routes import register_routes
from app.services import account_operations, request_limits
from app.services import account_quota
from app.services.asset_import import resolve_import
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.json_delivery import JsonDeliveryService, JsonDeliveryError, decrypt_payload
from app.services.production_config import ProductionConfig
from app.utils.time_utils import get_now


class RemediationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.engine = create_async_engine("sqlite+aiosqlite:///" + self.path.as_posix(), connect_args={"timeout": 10})
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.exec_driver_sql("PRAGMA journal_mode=WAL")
            await db.run_sync(Base.metadata.create_all)
        self.patches = [patch(module + ".AsyncSessionLocal", self.Session) for module in
            ("app.register.refresh", "app.register.join", "app.register.service", "app.database", "app.services.account_operations", "app.services.account_quota")]
        for item in self.patches:
            item.start()
        request_limits._windows.clear()
        account_quota.LIMIT = asyncio.Semaphore(2)
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="remediation-local-tests")
        self.app.include_router(register_routes.router)
        async def db_dependency():
            async with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = db_dependency
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")
        self.counter = 0

    async def asyncTearDown(self):
        await refresh.shutdown()
        await account_operations.shutdown()
        await account_quota.shutdown()
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    def admin(self):
        self.app.dependency_overrides[require_super_admin_session] = lambda: {"principal_id": 1, "username": "test-admin", "role": "super_admin"}

    async def test_refresh_updates_known_expiry(self):
        asset_id, payload, _ = await self.asset(expired=True)
        await refresh.create_refresh_jobs([asset_id], "admin", authorized=True)
        payload["access_token"] = jwt.encode({"exp": int(time.time()) + 3600}, "test-key-not-production", algorithm="HS256")
        async with self.Session() as db:
            job_id = await db.scalar(select(RefreshJob.id))
        with patch.object(refresh, "_refresh_payload", AsyncMock(return_value=payload)):
            await refresh._refresh_one(job_id)
        async with self.Session() as db:
            self.assertEqual((await db.get(RefreshJob, job_id)).status, "completed")
            self.assertGreater((await db.get(CredentialAsset, asset_id)).credential_expires_at, get_now())

    async def test_partial_account_protects_source_deletion(self):
        async with self.Session() as db:
            mailbox = ProvisioningMailbox(email_normalized="partial@example.test", verification_url_encrypted="test", source_fingerprint="partial", batch_id="test", status="manual_required")
            db.add(mailbox)
            await db.flush()
            job = ProvisioningJob(public_job_id="partial", mailbox_id=mailbox.id, status="paused", stage="sms")
            db.add(job)
            await db.flush()
            db.add(RegisteredAccount(email=mailbox.email_normalized, source_job_id=job.id))
            await db.commit()
            service = JsonDeliveryService()
            with self.assertRaises(JsonDeliveryError):
                await service.delete_job(db, job.id)
            with self.assertRaises(JsonDeliveryError):
                await service.delete_mailbox(db, mailbox.id)

    async def asset(self, *, delivered=False, reserved=False, expired=False, seat_type="standard"):
        self.counter += 1
        payload = {"email": f"owner-{self.counter}@example.test", "access_token": "a" * 48,
                   "session_token": "s" * 48, "workspace_type": seat_type}
        async with self.Session() as db:
            service = JsonDeliveryService()
            asset = await service.create_asset(db, email=payload["email"], payload=payload)
            code_id = None
            if reserved or delivered:
                code = RedemptionCode(code=f"TEST-CODE-{self.counter}", status="unused", delivery_mode_snapshot="json", seat_type=seat_type)
                db.add(code)
                await db.flush()
                await service.reserve_asset(db, code)
                code_id = code.id
                if delivered:
                    delivery = await service.prepare_delivery(db, code)
                    await db.commit()
                    await service.consume_download(db, delivery["token"])
            if expired:
                asset.credential_expires_at = get_now() - timedelta(days=1)
            await db.commit()
            return asset.id, decrypt_payload(asset.payload_encrypted), code_id

    async def test_email_only_and_raw_asset_id_are_denied(self):
        asset_id, payload, _ = await self.asset(delivered=True)
        verified = await self.client.post("/refresh/verify", json={"payloads": [{"email": payload["email"]}]})
        self.assertEqual(verified.status_code, 404)
        submitted = await self.client.post("/refresh/repair", json={"asset_ids": [asset_id]})
        self.assertEqual(submitted.status_code, 404)

    async def test_authorized_refresh_deduplicates_job_and_protects_status(self):
        asset_id, _, _ = await self.asset(delivered=True)
        first = await refresh.create_refresh_jobs([asset_id], "test", authorized=True, public=True)
        second = await refresh.create_refresh_jobs([asset_id], "test", authorized=True, public=True)
        self.assertEqual(first[0]["task_uuid"], second[0]["task_uuid"])
        self.assertIsNone(await refresh.get_job_status(first[0]["task_uuid"]))
        self.assertIsNotNone(await refresh.get_job_status(first[0]["task_uuid"], first[0]["access_token"]))

    async def test_raw_file_and_ticket_cannot_reopen_retired_repair_api(self):
        _, payload, _ = await self.asset(delivered=True)
        for body in ({"payloads": [payload]}, {"tickets": ["old-ticket"]}):
            response = await self.client.post("/refresh/repair", json=body)
            self.assertEqual(response.status_code, 404)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(RefreshJob.id))), 0)

    async def test_revocation_invalidates_refresh_status_access(self):
        asset_id, _, _ = await self.asset(delivered=True)
        jobs = await refresh.create_refresh_jobs([asset_id], "admin", authorized=True)
        async with self.Session() as db:
            await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset_id).values(status="revoked"))
            await db.commit()
        with patch.object(refresh, "_refresh_payload", new=AsyncMock()) as provider:
            await refresh._refresh_one(1)
            provider.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RefreshJob, 1)).status, "failed")

    async def test_unused_inventory_cannot_be_publicly_repaired(self):
        _, payload, _ = await self.asset()
        response = await self.client.post("/refresh/verify", json={"payloads": [payload]})
        self.assertEqual(response.status_code, 404)

    async def test_admin_list_requires_login_and_disables_cache(self):
        self.assertEqual((await self.client.get("/admin/json-assets/refresh-jobs")).status_code, 401)
        self.admin()
        result = await self.client.get("/admin/json-assets/refresh-jobs")
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["cache-control"])

    async def test_reserved_state_survives_refresh_and_can_deliver(self):
        asset_id, payload, code_id = await self.asset(reserved=True)
        descriptors = await refresh.create_refresh_jobs([asset_id], "admin", authorized=True)
        async with self.Session() as db:
            job_id = await db.scalar(select(RefreshJob.id))
        payload["access_token"] = "new" * 20
        with patch("app.register.refresh._refresh_payload", new=AsyncMock(return_value=payload)):
            await refresh._refresh_one(job_id)
        async with self.Session() as db:
            self.assertEqual((await db.get(CredentialAsset, asset_id)).status, "reserved")
            result = await JsonDeliveryService().prepare_delivery(db, await db.get(RedemptionCode, code_id))
            self.assertTrue(result["token"])
        state = await refresh.get_job_status(descriptors[0]["task_uuid"], descriptors[0]["access_token"])
        self.assertEqual(state["status"], "completed")

    async def test_download_token_works_once_and_original_delivery_survives(self):
        asset_id, original, _ = await self.asset(delivered=True)
        descriptors = await refresh.create_refresh_jobs([asset_id], "test", authorized=True, public=True)
        async with self.Session() as db:
            job_id = await db.scalar(select(RefreshJob.id))
        updated = {**original, "access_token": "new" * 20}
        with patch("app.register.refresh._refresh_payload", new=AsyncMock(return_value=updated)):
            await refresh._refresh_one(job_id)
        state = await refresh.get_job_status(descriptors[0]["task_uuid"], descriptors[0]["access_token"])
        self.assertTrue(state["download_token"])
        results = await asyncio.gather(refresh.consume_download(state["download_token"]), refresh.consume_download(state["download_token"]))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIsNone(await refresh.consume_download(state["download_token"]))
        async with self.Session() as db:
            self.assertEqual((await db.get(CredentialAsset, asset_id)).status, "delivered")

    async def test_stale_refresh_does_not_overwrite_concurrent_revocation(self):
        asset_id, payload, _ = await self.asset()
        await refresh.create_refresh_jobs([asset_id], "admin", authorized=True)
        async def provider(*args, **kwargs):
            async with self.Session() as db:
                await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset_id).values(status="revoked"))
                await db.commit()
            return payload
        with patch("app.register.refresh._refresh_payload", new=provider):
            await refresh._refresh_one(1)
        async with self.Session() as db:
            self.assertEqual((await db.get(CredentialAsset, asset_id)).status, "revoked")
            self.assertEqual((await db.get(RefreshJob, 1)).status, "failed")

    async def test_expired_credentials_and_wrong_grade_are_not_reserved(self):
        await self.asset(expired=True)
        async with self.Session() as db:
            code = RedemptionCode(code="NO-EXPIRED", status="unused", delivery_mode_snapshot="json", seat_type="standard")
            db.add(code)
            await db.flush()
            with self.assertRaises(JsonDeliveryError):
                await JsonDeliveryService().reserve_asset(db, code)
            await db.rollback()
        await self.asset(seat_type="standard")
        async with self.Session() as db:
            code = RedemptionCode(code="NO-WRONG-GRADE", status="unused", delivery_mode_snapshot="json", seat_type="premium")
            db.add(code)
            await db.flush()
            with self.assertRaises(JsonDeliveryError):
                await JsonDeliveryService().reserve_asset(db, code)

    async def test_unclassified_asset_requires_explicit_classification(self):
        async with self.Session() as db:
            with self.assertRaises(JsonDeliveryError):
                await JsonDeliveryService().create_asset(db, email="unknown@example.test", payload={"access_token": "x" * 48})

    async def test_delivery_updates_registered_account_sale_status(self):
        asset_id, payload, code_id = await self.asset(reserved=True)
        async with self.Session() as db:
            account = RegisteredAccount(email=payload["email"], asset_id=asset_id, sell_status="pending")
            db.add(account)
            await db.flush()
            await JsonDeliveryService().prepare_delivery(db, await db.get(RedemptionCode, code_id))
            await db.commit()
            await db.refresh(account)
            self.assertEqual(account.sell_status, "sold")

    async def test_credentials_encrypted_at_rest_and_not_in_list(self):
        async with self.Session() as db:
            account = RegisteredAccount(email="encrypted@example.test", chatgpt_password="test-password", access_token="test-access", password_set="1")
            db.add(account)
            await db.commit()
            raw = (await db.execute(text("SELECT chatgpt_password,access_token FROM registered_accounts"))).first()
            self.assertTrue(raw[0].startswith("enc:v1:"))
            self.assertNotIn("test-password", raw[0])
            await db.refresh(account)
            self.assertEqual(account.chatgpt_password, "test-password")
        self.admin()
        response = await self.client.get("/admin/json-assets/accounts", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("test-password", response.text)
        self.assertNotIn("test-access", response.text)

    async def test_real_pagination_reaches_account_201(self):
        async with self.Session() as db:
            db.add_all([RegisteredAccount(email=f"page-{index}@example.test") for index in range(201)])
            await db.commit()
        self.admin()
        result = await self.client.get("/admin/json-assets/accounts?page=9", headers={"Accept": "application/json"})
        self.assertEqual(result.json()["json_total"], 201)
        self.assertEqual(len(result.json()["json_accounts"]), 1)

    async def seed_join(self, *, seats=1, count=1):
        self._join_seats = seats
        self._official_invites = set()
        async with self.Session() as db:
            team = Team(email="team@example.test", account_id="target-team", access_token_encrypted=encryption_service.encrypt_token("team-token"), status="active")
            db.add(team)
            await db.flush()
            pool = WorkspacePool(seat_type="standard", team_name="Test Team", team_id=team.id, team_account_id=team.account_id,
                                 total_seats=seats, used_seats=0, reserved_seats=0, status="active")
            accounts = [RegisteredAccount(email=f"join-{index}@example.test", join_status="none", password_set="0",
                oauth_status="completed", refresh_token="fixture-refresh", oauth_access_token="fixture-oauth-access", id_token="fixture-id", session_token="fixture-session") for index in range(count)]
            db.add_all([pool, *accounts])
            await db.commit()
            return [account.id for account in accounts], pool.id

    def mock_join(self, *, invite=True, workspace=True):
        token = jwt.encode({"exp": int(time.time()) + 3600,
            "https://api.openai.com/auth": {"chatgpt_account_id": "target-team", "chatgpt_plan_type": "team"}},
            "test-key-not-production", algorithm="HS256")
        async def login(db, account, cfg, **kwargs):
            return {"email": account.email, "access_token": "account-token", "session_token": "session-token"}
        async def official_snapshot(db, team):
            used = len(self._official_invites)
            return {"capacity": {"default": {"paid": self._join_seats, "available": max(0, self._join_seats-used),
                "occupied": used}, "prolite": {"paid": 0, "available": 0, "occupied": 0}}, "access_token": "team-token",
                "members": [], "invites": [{"email": email, "seat_type": "default", "status": "pending"}
                                            for email in self._official_invites]}
        async def send_invite(**kwargs):
            self._official_invites.add(kwargs["email"])
            return {"success": invite}
        return [patch("app.register.workspace_allocation.live_snapshot", new=AsyncMock(side_effect=official_snapshot)),
                patch("app.services.account_liveness.check_account_liveness", new=AsyncMock(return_value={"status": "alive"})),
                patch.object(ChatGPTService, "send_invite", new=AsyncMock(side_effect=send_invite)),
                patch.object(ChatGPTService, "close", new=AsyncMock()),
                patch.object(ChatGPTService, "refresh_access_token_with_refresh_token", new=AsyncMock(return_value={"success": True,
                    "access_token": token, "refresh_token": "fixture-refresh", "id_token": "fixture-id"})),
                patch.object(ChatGPTService, "get_account_info", new=AsyncMock(return_value={"success": True, "accounts": [{"account_id": "target-team" if workspace else "other-team", "has_active_subscription": True}]})),
                patch.object(ChatGPTService, "get_members", new=AsyncMock(return_value={"success": True, "members": [{"email": f"join-{index}@example.test", "seat_type": "default"} for index in range(4)]})),
                patch.object(ChatGPTService, "refresh_access_token_with_session_token", new=AsyncMock(return_value={"success": True, "access_token": "workspace-token"})),
                patch("app.register.join._login_account", new=login),
                patch("app.register.join.asyncio.sleep", new=AsyncMock())]

    async def do_join(self, ids, **options):
        patches = self.mock_join(**options)
        for item in patches:
            item.start()
        try:
            return await join.start_join(ids, "standard")
        finally:
            for item in reversed(patches):
                item.stop()

    async def test_failed_invitation_does_not_create_ready_stock(self):
        ids, pool_id = await self.seed_join()
        result = await self.do_join(ids, invite=False)
        self.assertEqual(result["success"], 0)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)
            self.assertEqual((await db.get(RegisteredAccount, ids[0])).join_status, "pending_confirmation")
            self.assertEqual((await db.get(WorkspacePool, pool_id)).reserved_seats, 0)

    async def test_wrong_workspace_is_not_marked_joined(self):
        ids, _ = await self.seed_join()
        result = await self.do_join(ids, workspace=False)
        self.assertEqual(result["success"], 0)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_batch_cannot_overbook_one_slot(self):
        ids, pool_id = await self.seed_join(count=2, seats=1)
        result = await self.do_join(ids)
        self.assertEqual(result["success"], 1, result)
        self.assertEqual(result["waiting"], 1)
        async with self.Session() as db:
            pool = await db.get(WorkspacePool, pool_id)
            self.assertEqual((pool.used_seats, pool.reserved_seats), (0, 0))
            asset = await db.scalar(select(CredentialAsset))
            self.assertEqual(asset.workspace_account_id, "target-team")
            self.assertIsNotNone(asset.team_id)

    async def test_resume_preserves_official_invite_without_local_reservation(self):
        ids, pool_id = await self.seed_join()
        await self.do_join(ids, workspace=False)
        patches = self.mock_join()
        for item in patches:
            item.start()
        try:
            invitation = ChatGPTService.send_invite
            result = await join.start_join(ids, "standard")
            self.assertEqual(result["success"], 1, result)
            invitation.assert_not_awaited()
        finally:
            for item in reversed(patches):
                item.stop()
        async with self.Session() as db:
            pool = await db.get(WorkspacePool, pool_id)
            self.assertEqual((pool.used_seats, pool.reserved_seats), (0, 0))

    async def test_pool_api_returns_json_for_json_accept(self):
        self.admin()
        response = await self.client.get("/admin/json-assets/workspace-pools", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/json", response.headers["content-type"])

    async def seed_job(self):
        async with self.Session() as db:
            mailbox = ProvisioningMailbox(email_normalized="job@example.test", verification_url_encrypted=encryption_service.encrypt_token("https://mail.example.test"), source_fingerprint="test-source", batch_id="TEST", status="queued")
            db.add(mailbox)
            await db.flush()
            job = ProvisioningJob(public_job_id="test-job", mailbox_id=mailbox.id, status="queued", stage="queued", attempt_count=0, max_attempts=1)
            db.add(job)
            await db.commit()
            return job.id, mailbox.id

    async def test_attempt_count_increments_on_lease_and_exhaustion_is_blocked(self):
        job_id, _ = await self.seed_job()
        service = EngineDb("worker-one")
        self.assertTrue(await service.lease_job(job_id, "worker-one"))
        await service.fail_job(job_id, retryable=True, error_code="NETWORK", error_message="test")
        self.assertEqual(await service.pick_queued_jobs(), [])
        self.assertFalse(await service.lease_job(job_id, "worker-two"))
        async with self.Session() as db:
            job = await db.get(ProvisioningJob, job_id)
            self.assertEqual(job.attempt_count, 1)
            self.assertEqual(job.status, "permanent_failed")

    async def test_paused_job_rejects_late_completion_and_account_write(self):
        job_id, mailbox_id = await self.seed_job()
        service = EngineDb("worker-one")
        await service.lease_job(job_id, "worker-one")
        async with self.Session() as db:
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.id == job_id).values(status="paused"))
            await db.commit()
        await service.complete_job(job_id)
        with self.assertRaises(RuntimeError):
            await service.save_account(job_id, mailbox_id, {"email": "job@example.test", "access_token": "valid", "password_set": True})
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningJob, job_id)).status, "paused")
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))), 0)

    async def test_batch_creation_is_idempotent_and_runs_in_background(self):
        ids, _ = await self.seed_join()
        self.admin()
        with patch("app.services.account_operations.tick", new=AsyncMock()):
            first = await self.client.post("/admin/json-assets/accounts/join", json={"account_ids": ids, "workspace_type": "standard"}, headers={"Idempotency-Key": "same-request"})
            second = await self.client.post("/admin/json-assets/accounts/join", json={"account_ids": ids, "workspace_type": "standard"}, headers={"Idempotency-Key": "same-request"})
        self.assertEqual(first.status_code, 202)
        self.assertIs(first.json()["success"], True)
        self.assertEqual(first.json()["job_id"], second.json()["job_id"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AccountOperation.id))), 1)

    async def test_invalid_payload_is_rejected_without_traceback(self):
        for body in ([], None, "text"):
            response = await self.client.post("/refresh/card/verify", json=body)
            self.assertEqual(response.status_code, 422)
        response = await self.client.post("/refresh/card/verify", json={"payloads": [{}] * 21})
        self.assertEqual(response.status_code, 422)

    async def test_import_auto_detects_premium_without_network(self):
        async with self.Session() as db:
            with patch.object(ChatGPTService, "get_account_info", AsyncMock()) as query:
                result = await resolve_import(db, {"email":"test@example.test", "access_token":"x"*48, "workspace_type":"premium"})
        self.assertEqual(result, ("test@example.test", "premium", "", "file"))
        query.assert_not_awaited()

    async def test_import_extracts_jwt_expiry_and_blocks_expired_inventory(self):
        async with self.Session() as db:
            payload = {"workspace_type":"standard", "access_token":jwt.encode({"exp":int(time.time())-60}, "local-expiry-regression-secret-only", algorithm="HS256")}
            service = JsonDeliveryService()
            asset = await service.create_asset(db, email="expired@example.test", payload=payload)
            self.assertLess(asset.credential_expires_at, get_now())
            code = RedemptionCode(code="EXPIRED-IMPORT", status="unused", seat_type="standard", delivery_mode_snapshot="json")
            db.add(code)
            await db.flush()
            with self.assertRaises(JsonDeliveryError):
                await service.reserve_asset(db, code)

    async def test_import_auto_uses_provider_current_member_type(self):
        info = {"success":True, "accounts":[{"account_id":"target", "has_active_subscription":True,
                "seat_meta":{"account":{"account_user_seat_type":"prolite"}}}]}
        async with self.Session() as db:
            with patch.object(ChatGPTService, "get_account_info", AsyncMock(return_value=info)):
                result = await resolve_import(db, {"email":"test@example.test", "access_token":"x"*48, "plan_type":"team"})
        self.assertEqual(result, ("test@example.test", "premium", "target", "provider"))

    async def test_import_auto_does_not_guess_standard_from_team_plan(self):
        info = {"success":True, "accounts":[{"account_id":"target", "has_active_subscription":True}]}
        async with self.Session() as db:
            with patch.object(ChatGPTService, "get_account_info", AsyncMock(return_value=info)):
                with self.assertRaises(JsonDeliveryError):
                    await resolve_import(db, {"email":"test@example.test", "access_token":"x"*48, "plan_type":"team"})

    async def test_import_rejects_email_and_manual_grade_conflicts(self):
        payload = {"email":"test@example.test", "access_token":"x"*48, "workspace_type":"premium"}
        async with self.Session() as db:
            with self.assertRaises(JsonDeliveryError):
                await resolve_import(db, payload, "different@example.test")
            with self.assertRaises(JsonDeliveryError):
                await resolve_import(db, payload, seat_type="standard")

    async def test_quota_normalizes_remaining_and_unknown_without_invention(self):
        values = [25, 100, None, "NaN", float("inf"), -1, True, 101]
        windows = account_quota.normalize_windows([{"label":"test","used_percent":v} for v in values], get_now())
        self.assertEqual([item["remaining_percent"] for item in windows], [75.0, 0.0, None, None, None, None, None, None])
        self.assertEqual(account_quota.normalize_windows([{"limit_reached":True}], get_now())[0]["remaining_percent"], 0)

    async def test_quota_cache_singleflight_and_inventory_state_unchanged(self):
        asset_id, _, _ = await self.asset(delivered=True)
        async def query(*args, **kwargs):
            await asyncio.sleep(0.02)
            return {"success":True, "usage_limits":[{"kind":"five_hour", "label":"5小时限制", "used_percent":25}, {"kind":"weekly","label":"周限制","used_percent":70}]}
        with patch.object(ChatGPTService, "get_usage_limits", AsyncMock(side_effect=query)) as mocked:
            first, second = await asyncio.gather(account_quota.refresh("assets", asset_id), account_quota.refresh("assets", asset_id))
            third = await account_quota.refresh("assets", asset_id)
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertEqual(mocked.await_count, 1)
        self.assertEqual([w["remaining_percent"] for w in first["windows"]], [75, 30])
        async with self.Session() as db:
            self.assertEqual((await db.get(CredentialAsset, asset_id)).status, "delivered")
            snapshot = await db.scalar(select(AccountQuotaSnapshot))
            self.assertNotIn("access_token", snapshot.windows_json)

    async def test_quota_failure_keeps_previous_snapshot_but_marks_stale(self):
        asset_id, _, _ = await self.asset()
        with patch.object(ChatGPTService, "get_usage_limits", AsyncMock(return_value={"success":True,"usage_limits":[{"used_percent":20,"label":"额度"}]})):
            await account_quota.refresh("assets", asset_id)
        async with self.Session() as db:
            await db.execute(update(AccountQuotaSnapshot).values(checked_at=get_now()-timedelta(minutes=6)))
            await db.commit()
        with patch.object(ChatGPTService, "get_usage_limits", AsyncMock(return_value={"success":False,"error":"private provider error"})):
            value = await account_quota.refresh("assets", asset_id)
        self.assertEqual(value["status"], "error")
        self.assertTrue(value["stale"])
        self.assertEqual(value["windows"][0]["remaining_percent"], 80)
        self.assertNotIn("private", value["message"])

    async def test_quota_token_change_invalidates_listing_snapshot(self):
        asset_id, _, _ = await self.asset()
        with patch.object(ChatGPTService, "get_usage_limits", AsyncMock(return_value={"success":True,"usage_limits":[{"used_percent":20}]})):
            await account_quota.refresh("assets", asset_id)
        from app.services.json_delivery import encrypt_payload
        async with self.Session() as db:
            await db.execute(update(CredentialAsset).where(CredentialAsset.id == asset_id).values(payload_encrypted=encrypt_payload({"access_token":"new-token"})))
            await db.commit()
            rows = [{"id":asset_id}]
            await account_quota.attach(db, "assets", rows)
            self.assertEqual(rows[0]["quota"]["windows"], [])

    async def test_quota_reset_does_not_assume_full_new_allowance(self):
        snapshot = AccountQuotaSnapshot(status="ok", windows_json=json.dumps([{"label":"5小时","remaining_percent":50,
            "reset_at":(get_now()-timedelta(seconds=1)).isoformat()}]), checked_at=get_now(), last_success_at=get_now())
        value = account_quota.view(snapshot)
        self.assertIsNone(value["windows"][0]["remaining_percent"])
        self.assertTrue(value["stale"])

    async def test_quota_endpoint_requires_admin(self):
        result = await self.client.post("/admin/json-assets/quota/assets/1", json={})
        self.assertEqual(result.status_code, 401)
        self.admin()
        self.assertEqual((await self.client.post("/admin/json-assets/quota/other/1", json={})).status_code, 422)
        self.assertEqual((await self.client.post("/admin/json-assets/quota/assets/9999", json={})).status_code, 404)

    async def test_account_plan_comes_from_provider_not_seat_grade(self):
        asset_id, _, _ = await self.asset(seat_type="premium")
        with patch.object(ChatGPTService,"get_usage_limits",AsyncMock(return_value={"success":True,"plan_type":"business","usage_limits":[]})):
            value = await account_quota.refresh("assets", asset_id)
        self.assertEqual(value["plan_type"], "business")
        self.assertFalse(value["plan_stale"])
        async with self.Session() as db:
            rows = [{"id":asset_id}]
            await account_quota.attach(db,"assets",rows)
            self.assertEqual(rows[0]["account_plan"]["source"],"upstream")

    async def test_account_plan_token_fallback_is_labelled_unverified(self):
        token = jwt.encode({"https://api.openai.com/auth":{"chatgpt_plan_type":"free"}},"synthetic-plan-key-never-production",algorithm="HS256")
        async with self.Session() as db:
            account = RegisteredAccount(email="plan@example.test",access_token=token,workspace_type="premium")
            db.add(account)
            await db.commit()
            rows = [{"id":account.id}]
            await account_quota.attach(db,"accounts",rows)
            self.assertEqual(rows[0]["account_plan"]["type"],"free")
            self.assertEqual(rows[0]["account_plan"]["source"],"token")
            self.assertTrue(rows[0]["account_plan"]["stale"])

    async def test_otp_is_encrypted_and_legacy_password_confirmation_is_checked(self):
        job_id,_ = await self.seed_job()
        service = EngineDb("worker")
        await service.lease_job(job_id,"worker")
        await service.record_email_otp(job_id,"246810")
        async with self.Session() as db:
            raw = await db.scalar(text("SELECT email_otp_encrypted FROM provisioning_jobs"))
            self.assertNotIn("246810",raw)
            self.assertEqual(encryption_service.decrypt_token(raw),"246810")
        self.assertEqual((await self.client.post(f"/admin/json-assets/jobs/{job_id}/verification-code",json={})).status_code,401)
        self.admin()
        from app.services.account_auth import account_service, AuthenticationError
        with patch.object(account_service,"authenticate_password",AsyncMock(side_effect=AuthenticationError("wrong password"))):
            response = await self.client.post(f"/admin/json-assets/jobs/{job_id}/verification-code",json={"current_password":"wrong"})
            self.assertEqual(response.status_code,403)
        with patch.object(account_service,"authenticate_password",AsyncMock(return_value=None)):
            response = await self.client.post(f"/admin/json-assets/jobs/{job_id}/verification-code",json={"current_password":"test"})
            self.assertEqual(response.json()["otp"],"246810")
            self.assertEqual(response.json()["job_id"],job_id)
            self.assertIn("no-store",response.headers["cache-control"])

    async def test_expired_otp_is_denied_and_cleaned(self):
        job_id,_ = await self.seed_job()
        service = EngineDb("worker")
        await service.lease_job(job_id,"worker")
        await service.record_email_otp(job_id,"246810")
        async with self.Session() as db:
            await db.execute(update(ProvisioningJob).values(email_otp_expires_at=get_now()-timedelta(seconds=1)))
            await db.commit()
        self.admin()
        from app.services.account_auth import account_service
        with patch.object(account_service,"authenticate_password",AsyncMock(return_value=None)):
            response = await self.client.post(f"/admin/json-assets/jobs/{job_id}/verification-code",json={"current_password":"test"})
            self.assertEqual(response.status_code,404)
        await service.clear_expired_otp()
        async with self.Session() as db:
            self.assertIsNone((await db.get(ProvisioningJob,job_id)).email_otp_encrypted)

    async def test_action_log_returns_structured_events_without_otp(self):
        from app.routes import admin_json_assets
        self.app.include_router(admin_json_assets.router,prefix="/admin")
        job_id,_ = await self.seed_job()
        self.admin()
        service = EngineDb("worker")
        await service.lease_job(job_id,"worker")
        await service.record_email_otp(job_id,"246810")
        await service.add_event(job_id,"INFO","verify","processing","已收到邮箱验证码")
        response = await self.client.get(f"/admin/json-assets/logs/live?job_id={job_id}")
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["events"][-1]["message"],"已收到邮箱验证码")
        self.assertTrue(response.json()["verification"]["available"])
        self.assertNotIn("246810",response.text)

    async def test_oauth_callback_port_decoding_and_state_validation(self):
        from app.register.browser import oauth_callback_code, BrowserError
        self.assertEqual(oauth_callback_code("http://localhost:1455/auth/callback?code=a%2Bb&state=expected","expected"),"a+b")
        invalid = ["http://localhost/auth/callback?code=a&state=expected", "http://localhost:1455/auth/callback?code=a&state=other",
                   "http://localhost:1455/auth/callback?code=a&state=expected&state=expected", "http://elsewhere:1455/auth/callback?code=a&state=expected"]
        for url in invalid:
            with self.assertRaises(BrowserError):
                oauth_callback_code(url,"expected")

    async def test_browser_receives_otp_without_logging_its_value(self):
        from app.register.browser import BrowserEngine
        events=[]
        sink=AsyncMock()
        browser=BrowserEngine(event=events.append,otp_sink=sink)
        provider=SimpleNamespace(wait_for_otp=lambda *args,**kwargs:"246810")
        with patch.object(browser,"_wait_for_any",AsyncMock(return_value=object())):
            self.assertEqual(await browser._wait_email_otp(object(),provider,"example@example.test",10),"246810")
        sink.assert_awaited_once_with("246810")
        self.assertNotIn("246810",json.dumps(events))

    async def test_engine_events_preserve_emission_order(self):
        from app.register.engine import _JobEvents
        written=[]
        async def save(job_id,level,stage,status,message):
            if message=="first":
                await asyncio.sleep(0.02)
            written.append((level,message))
        sink=_JobEvents(SimpleNamespace(add_event=save),1)
        sink("first"); sink("second"); sink("指纹: test")
        await sink.flush()
        self.assertEqual(written,[("INFO","first"),("INFO","second"),("DEBUG","指纹: test")])

    async def test_added_metadata_migration_is_idempotent(self):
        from app.db_migrations import run_auto_migration
        async with self.engine.begin() as db:
            for table,column in (("account_quota_snapshots","plan_type"),("account_quota_snapshots","plan_checked_at"),
                ("provisioning_jobs","email_otp_encrypted"),("provisioning_jobs","email_otp_received_at"),("provisioning_jobs","email_otp_expires_at")):
                await db.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        with patch("app.db_migrations.get_db_path",return_value=self.path):
            run_auto_migration()
            run_auto_migration()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(text("SELECT COUNT(*) FROM account_quota_snapshots WHERE plan_type IS NULL")),0)
            await db.execute(text("SELECT email_otp_encrypted,email_otp_expires_at FROM provisioning_jobs"))

    def oauth_tokens(self, email="job@example.test", **changes):
        return {"email":email, "access_token":"fixture-web-access", "session_token":"fixture-session",
                "oauth_status":"completed", "refresh_token":"fixture-refresh", "oauth_access_token":"fixture-oauth-access",
                "id_token":"fixture-id", "sms_verified":"none", **changes}

    async def test_registration_without_rt_is_preserved_but_not_complete(self):
        job_id, mailbox_id = await self.seed_job()
        service = EngineDb("owner")
        await service.lease_job(job_id, "owner")
        aid = await service.save_account(job_id, mailbox_id, self.oauth_tokens(refresh_token="", oauth_status="pending"))
        async with self.Session() as db:
            account, job = await db.get(RegisteredAccount, aid), await db.get(ProvisioningJob, job_id)
            self.assertEqual(account.oauth_status, "pending")
            self.assertIsNone(account.refresh_token)
            self.assertEqual((job.status, job.stage, job.error_code), ("processing", "oauth", "OAUTH_PENDING"))
            self.assertEqual(job.lease_owner, "owner")
            self.assertIsNone(job.finished_at)
            self.assertEqual((await db.get(ProvisioningMailbox, mailbox_id)).status, "consumed")
        self.assertEqual(await service.pick_queued_jobs(), [])

    async def test_registration_complete_requires_encrypted_oauth_bundle(self):
        job_id, mailbox_id = await self.seed_job()
        service = EngineDb("owner")
        await service.lease_job(job_id, "owner")
        aid = await service.save_account(job_id, mailbox_id, self.oauth_tokens())
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, aid)
            self.assertEqual(account.oauth_status, "completed")
            self.assertEqual(account.sms_verified, "not_required")
            self.assertEqual(account.oauth_access_token, "fixture-oauth-access")
            self.assertEqual((await db.get(ProvisioningJob, job_id)).status, "completed")
            raw = await db.scalar(text("SELECT oauth_access_token FROM registered_accounts"))
            self.assertTrue(raw.startswith("enc:v1:"))
            self.assertNotIn("fixture-oauth-access", raw)

    async def seed_authorization_account(self, **changes):
        async with self.Session() as db:
            account = RegisteredAccount(email="oauth@example.test", sms_verified="done", access_token="old-web", **changes)
            db.add(account)
            await db.commit()
            return account.id

    async def test_supplement_allows_sms_done_and_sms_disabled_and_persists_rt(self):
        aid = await self.seed_authorization_account()
        tokens = self.oauth_tokens(email="oauth@example.test")
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=AsyncMock(return_value=tokens)) as browser:
            outcome = await join.start_add_phone([aid])
            second = await join.start_add_phone([aid])
        self.assertEqual(outcome["success"], 1)
        self.assertEqual(second["success"], 1)
        browser.assert_awaited_once()
        self.assertTrue(browser.call_args.kwargs["prefer_email_otp"])
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, aid)
            self.assertEqual(account.refresh_token, tokens["refresh_token"])
            self.assertEqual(account.oauth_access_token, tokens["oauth_access_token"])
            self.assertEqual(account.oauth_status, "completed")
            self.assertIsNone(account.oauth_run_token)

    async def test_phone_only_result_cannot_overwrite_credentials_or_succeed(self):
        aid = await self.seed_authorization_account(refresh_token="preserved-refresh")
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=AsyncMock(return_value={"email":"oauth@example.test", "sms_verified":"done"})):
            outcome = await join.start_add_phone([aid])
        self.assertEqual(outcome["failed"], 1)
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, aid)
            self.assertEqual(account.oauth_status, "pending")
            self.assertEqual(account.refresh_token, "preserved-refresh")
            self.assertEqual(account.access_token, "old-web")

    async def test_concurrent_supplement_only_one_browser_runs(self):
        aid = await self.seed_authorization_account()
        entered, release = asyncio.Event(), asyncio.Event()
        async def run(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.oauth_tokens(email="oauth@example.test")
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=AsyncMock(side_effect=run)) as browser:
            first = asyncio.create_task(join.start_add_phone([aid]))
            await asyncio.wait_for(entered.wait(), timeout=5)
            second = await join.start_add_phone([aid])
            release.set()
            self.assertEqual((await first)["success"], 1)
            self.assertEqual(second["failed"], 1)
            browser.assert_awaited_once()

    async def test_late_oauth_result_cannot_overwrite_new_owner(self):
        aid = await self.seed_authorization_account()
        async def run(*args, **kwargs):
            async with self.Session() as db:
                await db.execute(update(RegisteredAccount).where(RegisteredAccount.id==aid).values(oauth_run_token="new-owner"))
                await db.commit()
            return self.oauth_tokens(email="oauth@example.test")
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=run):
            self.assertEqual((await join.start_add_phone([aid]))["failed"], 1)
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, aid)
            self.assertEqual(account.oauth_run_token, "new-owner")
            self.assertIsNone(account.refresh_token)

    async def test_no_rt_cannot_enter_delivery_workflow(self):
        ids, pool_id = await self.seed_join()
        async with self.Session() as db:
            await db.execute(update(RegisteredAccount).where(RegisteredAccount.id==ids[0]).values(refresh_token=None,oauth_status="pending"))
            await db.commit()
        self.assertEqual((await self.do_join(ids))["failed"], 1)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)
            self.assertEqual((await db.get(WorkspacePool, pool_id)).reserved_seats, 0)

    async def test_authorize_route_and_durable_action_events(self):
        aid = await self.seed_authorization_account()
        self.admin()
        with patch.object(account_operations, "tick", new=AsyncMock()):
            response = await self.client.post("/admin/json-assets/accounts/authorize", json={"account_ids":[aid]}, headers={"Idempotency-Key":"oauth-test"})
        self.assertEqual(response.status_code, 202)
        async def complete(ids, *, event):
            event(ids[0], "OAuth callback confirmed")
            event(ids[0], "RT persisted")
            return {"success":1, "details":[{"result":"RT persisted"}]}
        with patch.object(join, "start_add_phone", new=complete):
            await account_operations._worker(1)
        result = await account_operations.status(response.json()["job_id"])
        self.assertEqual([item["message"] for item in result["events"]], ["OAuth callback confirmed","RT persisted"])
        self.assertEqual(result["status"], "completed")

    async def test_supplement_completes_the_linked_partial_registration(self):
        job_id, mailbox_id = await self.seed_job()
        service = EngineDb("owner")
        await service.lease_job(job_id, "owner")
        aid = await service.save_account(job_id, mailbox_id, self.oauth_tokens(refresh_token="", oauth_status="pending"))
        async with self.Session() as db:
            await db.execute(update(ProvisioningJob).where(ProvisioningJob.id == job_id).values(
                status="paused", lease_owner=None, lease_expires_at=None))
            await db.commit()
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=AsyncMock(return_value=self.oauth_tokens())):
            self.assertEqual((await join.start_add_phone([aid]))["success"], 1)
        async with self.Session() as db:
            job = await db.get(ProvisioningJob, job_id)
            self.assertEqual((job.status, job.stage, job.error_code), ("completed", "completed", None))
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_legacy_no_rt_migration_is_idempotent_and_preserves_accounts(self):
        from app.db_migrations import run_auto_migration
        job_id, mailbox_id = await self.seed_job()
        service = EngineDb("owner")
        await service.lease_job(job_id, "owner")
        await service.save_account(job_id, mailbox_id, self.oauth_tokens(refresh_token="", oauth_status="pending"))
        async with self.engine.begin() as db:
            await db.exec_driver_sql("UPDATE provisioning_jobs SET status='completed',stage='completed',error_code=NULL")
            await db.exec_driver_sql("ALTER TABLE registered_accounts DROP COLUMN oauth_status")
        with patch("app.db_migrations.get_db_path",return_value=self.path):
            run_auto_migration()
            run_auto_migration()
        async with self.Session() as db:
            account = await db.scalar(select(RegisteredAccount))
            job = await db.get(ProvisioningJob, job_id)
            self.assertEqual(account.access_token, "fixture-web-access")
            self.assertEqual(account.oauth_status, "pending")
            self.assertEqual((job.status,job.error_code), ("manual_required","OAUTH_PENDING"))
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))), 1)

    async def test_sms_thread_events_are_delivered_on_the_event_loop(self):
        import threading
        aid = await self.seed_authorization_account()
        thread = threading.get_ident()
        events = []
        def emit(account_id, message):
            self.assertEqual(threading.get_ident(), thread)
            events.append(message)
        async def run(*args, **kwargs):
            await asyncio.to_thread(kwargs['event'], "provider thread event")
            return self.oauth_tokens(email="oauth@example.test")
        with patch("app.register.protocol_oauth.run_protocol_oauth", new=run):
            self.assertEqual((await join.start_add_phone([aid], event=emit))["success"], 1)
        self.assertIn("provider thread event", events)
