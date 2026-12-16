import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import CredentialAsset, ProvisioningBatch, ProvisioningJob, ProvisioningMailbox, Team, TeamSeatPool
from app.register import engine, join, workspace_allocation as allocation
from app.register.models import RegisteredAccount, WorkspacePool
from app.register.service import EngineDb
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.production_config import ProductionConfig
from app.services.team_seat_snapshot import SnapshotError
from app.utils.time_utils import get_now


def snapshot(*, standard=0, premium=0, occupied_standard=2, occupied_premium=96):
    return {"capacity": {
        "default": {"paid": occupied_standard + standard, "available": standard, "occupied": occupied_standard},
        "prolite": {"paid": occupied_premium + premium, "available": premium, "occupied": occupied_premium},
    }, "maximum": 1000, "access_token": "test-owner-token", "members": [], "invites": []}


class AllocationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine("sqlite+aiosqlite:///" + (Path(self.tmp.name) / "test.db").as_posix())
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.exec_driver_sql("PRAGMA journal_mode=WAL")
            await db.run_sync(Base.metadata.create_all)
        self.patches = [patch(module + ".AsyncSessionLocal", self.Session) for module in
            ("app.database", "app.register.join", "app.register.service", "app.register.engine")]
        # These fixtures exercise seat allocation with synthetic credentials;
        # the real account probe and invitation gate have dedicated coverage.
        self.patches.append(patch("app.services.account_liveness.check_account_liveness",
                                  AsyncMock(return_value={"status": "alive", "message": "账号正常"})))
        for item in self.patches:
            item.start()
        allocation._scan_after.clear()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def seed(self, *, status="active", expires_at=None, seat_type="premium", count=1):
        async with self.Session() as db:
            team = Team(email="owner@example.test", account_id="official-team", team_name="Official",
                access_token_encrypted=encryption_service.encrypt_token("owner-token"), status=status,
                pool_type="normal", expires_at=expires_at, max_members=1000, current_members=0)
            db.add(team)
            await db.flush()
            db.add(TeamSeatPool(team_id=team.id, seat_type="premium", enabled=True, limit_source="official"))
            pool = WorkspacePool(team_id=team.id, team_account_id=team.account_id, seat_type=seat_type,
                total_seats=10000, used_seats=99, reserved_seats=14, status="paused", note="Historical note")
            accounts = [RegisteredAccount(email=f"account{n}@example.test", oauth_status="completed",
                refresh_token="preserved-refresh", oauth_access_token="preserved-oauth", id_token="preserved-id",
                access_token="preserved-access", chatgpt_password="preserved-password") for n in range(count)]
            db.add_all([pool, *accounts])
            await db.commit()
            return team.id, pool.id, [account.id for account in accounts]

    async def test_types_are_independent_and_maximum_cannot_create_capacity(self):
        team_id, pool_id, _ = await self.seed()
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=snapshot(premium=1))):
            async with self.Session() as db:
                self.assertIsNone(await join._pick_pool(db, "standard"))
                self.assertEqual((await join._pick_pool(db, "premium")).id, pool_id)
                pool = await db.get(WorkspacePool, pool_id)
                self.assertEqual((pool.total_seats, pool.used_seats, pool.reserved_seats, pool.status),
                                 (10000, 99, 14, "paused"))
                self.assertEqual(pool.note, "Historical note")

    async def test_no_local_pool_is_required_and_only_official_paid_capacity_is_projected(self):
        team_id, _, _ = await self.seed(seat_type="standard")
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=snapshot(premium=1))):
            async with self.Session() as db:
                pool = await join._pick_pool(db, "premium")
                self.assertEqual((pool.team_id, pool.total_seats, pool.used_seats, pool.reserved_seats),
                                 (team_id, 97, 96, 0))
                await db.commit()
                self.assertEqual(await db.scalar(select(func.count(WorkspacePool.id))), 2)

    async def test_invalid_teams_never_receive_invites(self):
        for status in ("delinquent", "banned", "deactivated", "deleted", "paused", "expired"):
            await self.seed(status=status, count=0)
        await self.seed(expires_at=get_now() - timedelta(days=1), count=0)
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=snapshot(premium=1))) as live:
            async with self.Session() as db:
                self.assertIsNone(await join._pick_pool(db, "premium"))
            live.assert_not_awaited()

    async def test_unverified_capacity_queues_without_touching_credentials_or_history(self):
        _, pool_id, ids = await self.seed()
        messages = []
        with patch.object(allocation, "live_snapshot", AsyncMock(side_effect=SnapshotError("SEATS_HTTP_429"))), \
             patch.object(ChatGPTService, "send_invite", AsyncMock()) as invite:
            result = await join.start_join(ids, "premium", config=ProductionConfig(),
                                          event=lambda aid, message: messages.append(message))
        self.assertEqual((result["success"], result["failed"], result["waiting"]), (0, 0, 1))
        self.assertEqual(result["details"][0]["result"], "等待高级席位")
        self.assertTrue(any("429" in item for item in messages))
        invite.assert_not_awaited()
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            self.assertEqual(account.join_status, "waiting_seat")
            self.assertEqual((account.refresh_token, account.oauth_access_token, account.id_token,
                              account.access_token, account.chatgpt_password),
                ("preserved-refresh", "preserved-oauth", "preserved-id", "preserved-access", "preserved-password"))
            self.assertEqual((await db.get(WorkspacePool, pool_id)).reserved_seats, 14)
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_rechecks_capacity_before_invite_without_reserving(self):
        _, pool_id, ids = await self.seed()
        with patch.object(allocation, "live_snapshot", AsyncMock(side_effect=[snapshot(premium=1), snapshot()])), \
             patch.object(ChatGPTService, "send_invite", AsyncMock()) as invite:
            result = await join.start_join(ids, "premium", config=ProductionConfig())
        self.assertEqual(result["waiting"], 1)
        invite.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(WorkspacePool, pool_id)).reserved_seats, 14)

    async def test_pending_invitation_is_verified_without_reinviting_or_local_hold(self):
        _, pool_id, ids = await self.seed()
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            account.join_status, account.assigned_pool_id = "pending_confirmation", pool_id
            await db.commit()
        remote = snapshot()
        remote["invites"] = [{"email": "account0@example.test", "seat_type": "prolite", "status": "pending"}]
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=remote)), \
             patch.object(ChatGPTService, "send_invite", AsyncMock()) as invite, \
             patch("app.register.protocol_oauth.run_protocol_oauth", AsyncMock(return_value={})), \
             patch.object(ChatGPTService, "refresh_access_token_with_refresh_token", AsyncMock(return_value={"success": False})), \
             patch.object(ChatGPTService, "close", AsyncMock()):
            result = await join.start_join(ids, "premium", config=ProductionConfig())
        self.assertEqual(result["failed"], 1)
        invite.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(RegisteredAccount, ids[0])).join_status, "pending_confirmation")
            self.assertEqual((await db.get(WorkspacePool, pool_id)).reserved_seats, 14)
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_reset_pending_join_clears_retired_team_without_provider_credential(self):
        _, pool_id, ids = await self.seed(status="deleted")
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            account.join_status, account.assigned_pool_id = "pending_confirmation", pool_id
            await db.commit()

        result = await join.reset_pending_join(ids[0])

        self.assertTrue(result["success"])
        self.assertIn("已恢复为未加入", result["message"])
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            self.assertEqual(account.join_status, "none")
            self.assertIsNone(account.workspace_type)
            self.assertIsNone(account.assigned_pool_id)
            self.assertIsNone(account.team_account_id)
            self.assertIsNone(account.team_name)
            self.assertIsNone(account.expires_at)
            self.assertIsNone(account.join_error)

    async def test_reset_pending_join_clears_expired_team_without_provider_credential(self):
        _, pool_id, ids = await self.seed(status="expired")
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            account.join_status, account.assigned_pool_id = "pending_confirmation", pool_id
            await db.commit()

        result = await join.reset_pending_join(ids[0])

        self.assertTrue(result["success"])
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            self.assertEqual(account.join_status, "none")
            self.assertIsNone(account.assigned_pool_id)

    async def test_interrupted_claim_without_remote_invite_sends_once_if_paid_capacity_exists(self):
        _, pool_id, ids = await self.seed()
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            account.join_status, account.assigned_pool_id = "pending_confirmation", pool_id
            await db.commit()
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=snapshot(premium=1))), \
             patch.object(ChatGPTService, "send_invite", AsyncMock(return_value={"success": True})) as invite, \
             patch.object(ChatGPTService, "refresh_access_token_with_refresh_token", AsyncMock(return_value={"success": False})), \
             patch.object(ChatGPTService, "close", AsyncMock()):
            await join.start_join(ids, "premium", config=ProductionConfig())
        invite.assert_awaited_once()
        self.assertEqual(invite.call_args.kwargs["email"], "account0@example.test")

    async def test_interrupted_scan_continues_with_next_team(self):
        first_id, _, _ = await self.seed(count=0)
        second_id, _, _ = await self.seed(count=0)
        seen = []
        entered = asyncio.Event()

        async def live(db, team):
            seen.append(team.id)
            if team.id == first_id:
                entered.set()
                await asyncio.Event().wait()
            return snapshot(premium=1)

        with patch.object(allocation, "live_snapshot", AsyncMock(side_effect=live)):
            async with self.Session() as db:
                first = asyncio.create_task(join._pick_pool(db, "premium"))
                await asyncio.wait_for(entered.wait(), timeout=2)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            async with self.Session() as db:
                selected = await asyncio.wait_for(join._pick_pool(db, "premium"), timeout=1)
                self.assertEqual(selected.team_id, second_id)
        self.assertEqual(seen, [first_id, second_id])

    async def test_rotated_rt_survives_later_member_verification_failure(self):
        _, _, ids = await self.seed()
        with patch.object(allocation, "live_snapshot", AsyncMock(return_value=snapshot(premium=1))), \
             patch.object(ChatGPTService, "send_invite", AsyncMock(return_value={"success": True})), \
             patch.object(ChatGPTService, "refresh_access_token_with_refresh_token", AsyncMock(return_value={
                 "success": True, "access_token": "rotated-oauth", "refresh_token": "rotated-refresh", "id_token": "rotated-id"})), \
             patch.object(ChatGPTService, "get_account_info", AsyncMock(return_value={"success": True, "accounts": [{
                 "account_id": "official-team", "has_active_subscription": True}]})), \
             patch.object(ChatGPTService, "get_members", AsyncMock(return_value={"success": True, "members": [{
                 "email": "account0@example.test", "seat_type": "default"}]})), \
             patch.object(ChatGPTService, "close", AsyncMock()):
            result = await join.start_join(ids, "premium", config=ProductionConfig())
        self.assertEqual(result["failed"], 1)
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, ids[0])
            self.assertEqual((account.refresh_token, account.oauth_access_token, account.id_token),
                             ("rotated-refresh", "rotated-oauth", "rotated-id"))
            self.assertEqual(account.access_token, "preserved-access")
            self.assertEqual(account.join_status, "pending_confirmation")
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_concurrent_joiners_share_frontend_redemption_team_lock(self):
        team_id, _, ids = await self.seed(count=2)
        from app.services.redeem_flow import _team_lock_manager
        slots = 1
        attempts = []

        async def current(db, team):
            return snapshot(premium=slots)

        async def invite(**kwargs):
            nonlocal slots
            attempts.append(kwargs["email"])
            slots -= 1
            await asyncio.sleep(0.01)
            return {"success": True}

        with patch.object(allocation, "live_snapshot", AsyncMock(side_effect=current)) as live, \
             patch.object(ChatGPTService, "send_invite", AsyncMock(side_effect=invite)) as send, \
             patch.object(ChatGPTService, "refresh_access_token_with_refresh_token", AsyncMock(return_value={"success": False})), \
             patch.object(ChatGPTService, "close", AsyncMock()):
            async with _team_lock_manager.acquire(team_id):
                first = asyncio.create_task(join.start_join([ids[0]], "premium", config=ProductionConfig()))
                second = asyncio.create_task(join.start_join([ids[1]], "premium", config=ProductionConfig()))
                await asyncio.sleep(0.03)
                live.assert_not_awaited()
            results = await asyncio.gather(first, second)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(send.call_args.kwargs["seat_type"], "prolite")
        self.assertEqual(sum(row["waiting"] for row in results), 1)

    async def test_waiting_production_resumes_existing_account_without_registration_or_attempt_loss(self):
        _, _, ids = await self.seed()
        cfg = ProductionConfig(executor="browser")
        async with self.Session() as db:
            mailbox = ProvisioningMailbox(email_normalized="account0@example.test", source_fingerprint="fixture",
                verification_url_encrypted=encryption_service.encrypt_token("https://mail.example.test/inbox"),
                batch_id="fixture", status="consumed")
            batch = ProvisioningBatch(public_id="fixture", request_key="fixture", request_fingerprint="fixture",
                quantity=1, goal="deliver", seat_type="premium")
            db.add_all([mailbox, batch])
            await db.flush()
            job = ProvisioningJob(public_job_id="fixture", mailbox_id=mailbox.id, execution_batch_id=batch.id,
                runtime_config_encrypted=encryption_service.encrypt_token(cfg.model_dump_json()), max_attempts=1)
            db.add(job)
            await db.flush()
            (await db.get(RegisteredAccount, ids[0])).source_job_id = job.id
            await db.commit()
            job_id = job.id
        service = EngineDb("fixture-owner")
        job = (await service.pick_queued_jobs())[0]
        self.assertTrue(await service.lease_job(job_id, "fixture-owner"))
        job.update(lease_owner="fixture-owner", attempt_count=1)
        waiting = {"waiting": 1, "success": 0, "failed": 0, "details": [{"result": "等待高级席位"}]}
        with patch.object(join, "start_join", AsyncMock(return_value=waiting)) as start, \
             patch.object(engine.BrowserEngine, "register", AsyncMock()) as register:
            await engine._run_job(job)
            register.assert_not_awaited()
            self.assertEqual(start.call_args.args, ([ids[0]], "premium"))
        async with self.Session() as db:
            row = await db.get(ProvisioningJob, job_id)
            self.assertEqual((row.status, row.error_code, row.attempt_count), ("retryable_failed", "WAITING_SEAT", 0))
            self.assertGreater(row.next_retry_at, get_now() + timedelta(seconds=50))
            self.assertIsNone(row.finished_at)
            row.next_retry_at = get_now() - timedelta(seconds=1)
            await db.commit()
        job = (await service.pick_queued_jobs())[0]
        self.assertTrue(await service.lease_job(job_id, "fixture-owner"))
        job.update(lease_owner="fixture-owner", attempt_count=1)
        with patch.object(join, "start_join", AsyncMock(return_value={"success": 1, "details": [{"asset_id": None}]})), \
             patch.object(engine.BrowserEngine, "register", AsyncMock()) as register:
            await engine._run_job(job)
            register.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningJob, job_id)).status, "completed")
            self.assertEqual((await db.get(RegisteredAccount, ids[0])).refresh_token, "preserved-refresh")
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))), 1)

    async def test_first_oauth_failure_is_retryable_and_retry_authorizes_the_same_account(self):
        cfg = ProductionConfig(executor="browser", retry_delay=30)
        async with self.Session() as db:
            mailbox = ProvisioningMailbox(email_normalized="retry@example.test", source_fingerprint="oauth-retry",
                verification_url_encrypted=encryption_service.encrypt_token("https://mail.example.test/inbox"),
                batch_id="oauth-retry", status="queued")
            batch = ProvisioningBatch(public_id="oauth-retry", request_key="oauth-retry", request_fingerprint="oauth-retry",
                quantity=1, goal="authorize")
            db.add_all([mailbox, batch])
            await db.flush()
            row = ProvisioningJob(public_job_id="oauth-retry", mailbox_id=mailbox.id, execution_batch_id=batch.id,
                runtime_config_encrypted=encryption_service.encrypt_token(cfg.model_dump_json()), max_attempts=3)
            db.add(row)
            await db.commit()
            job_id, mailbox_id = row.id, mailbox.id
        service = EngineDb("oauth-worker")
        task = (await service.pick_queued_jobs())[0]
        self.assertTrue(await service.lease_job(job_id, "oauth-worker"))
        task.update(lease_owner="oauth-worker", attempt_count=1)
        initial = {"email": "retry@example.test", "access_token": "original-web-token",
            "password": "original-password", "password_set": True}
        with patch.object(engine.BrowserEngine, "register", AsyncMock(return_value=initial)) as register, \
             patch("app.register.protocol_oauth.run_protocol_oauth", AsyncMock(return_value={
                 "oauth_status": "pending", "oauth_error": "temporary upstream error"})):
            await engine._run_job(task)
            register.assert_awaited_once()
        async with self.Session() as db:
            row = await db.get(ProvisioningJob, job_id)
            self.assertEqual((row.status, row.error_code, row.attempt_count), ("retryable_failed", "OAUTH_PENDING", 1))
            self.assertIsNone(row.lease_owner)
            self.assertIsNone(row.finished_at)
            self.assertGreater(row.next_retry_at, get_now() + timedelta(seconds=20))
            account = await db.scalar(select(RegisteredAccount).where(RegisteredAccount.source_job_id == job_id))
            account_id = account.id
            self.assertEqual(account.access_token, "original-web-token")
            self.assertEqual((await db.get(ProvisioningMailbox, mailbox_id)).status, "consumed")
            row.next_retry_at = get_now() - timedelta(seconds=1)
            await db.commit()
        task = (await service.pick_queued_jobs())[0]
        self.assertTrue(await service.lease_job(job_id, "oauth-worker"))
        task.update(lease_owner="oauth-worker", attempt_count=2)
        complete = {"email": "retry@example.test", "oauth_status": "completed", "oauth_access_token": "oauth-access",
            "refresh_token": "oauth-refresh", "id_token": "oauth-id"}
        with patch.object(engine.BrowserEngine, "register", AsyncMock()) as register, \
             patch("app.register.protocol_oauth.run_protocol_oauth", AsyncMock(return_value=complete)) as oauth:
            await engine._run_job(task)
            register.assert_not_awaited()
            oauth.assert_awaited_once()
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningJob, job_id)).status, "completed")
            account = await db.get(RegisteredAccount, account_id)
            self.assertEqual((account.oauth_status, account.refresh_token, account.access_token, account.chatgpt_password),
                ("completed", "oauth-refresh", "original-web-token", "original-password"))
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(ProvisioningMailbox.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)


if __name__ == "__main__":
    unittest.main()
