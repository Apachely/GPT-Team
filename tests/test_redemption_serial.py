"""Cross-queue FIFO and persisted single execution slot, with offline membership."""
import asyncio
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, update
import test_multi_account_warranty as fixtures
from app.models import CustomerActionReceipt, RedemptionCode, RedemptionQueueJob, Setting, Team, WarrantyOperation
from app.services import redemption_queue as ordinary
from app.services.encryption import encryption_service
from app.services.redemption_dispatch import configured_concurrency, execution_available, is_next, queue_details
from app.utils.time_utils import get_now


class SerialRedemptionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit

    async def ordinary_job(self, when):
        async with self.Session() as db:
            card = RedemptionCode(code="ORDINARY-FIFO", status="unused")
            db.add(card)
            await db.flush()
            receipt = CustomerActionReceipt(nonce="n" * 32, action="redeem", subject_json="{}",
                notice_version="test", notice_hash="a" * 64, notice_text="Test", redemption_code_id=card.id)
            db.add(receipt)
            await db.flush()
            job = RedemptionQueueJob(
                public_id="ordinary", token_hash="a" * 64,
                token_encrypted=encryption_service.encrypt_token("b" * 64),
                redemption_code_id=card.id, receipt_id=receipt.id, confirmation_nonce="n" * 32,
                request_fingerprint="f" * 64, subject_json="{}",
                payload_encrypted=encryption_service.encrypt_token('{"code":"ORDINARY-FIFO"}'),
                status="queued", delivery_mode="json", created_at=when)
            db.add(job)
            await db.commit()
            return job.id

    async def test_two_queue_types_share_fifo_position_and_running_slot(self):
        now = get_now()
        first = await self.ordinary_job(now - timedelta(seconds=5))
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "second@example.com"))
        op_id = submitted["operation_id"]
        async with self.Session() as db:
            self.assertTrue(await is_next(db, "ordinary", first))
            view = await queue_details(db, "warranty", op_id)
            self.assertEqual((view["ahead_count"], view["position"]), (1, 2))
        await self.service.process(op_id)
        self.assertEqual(self.gateway.invites, [])
        gate = asyncio.Event()
        started = asyncio.Event()
        async def execute(*_):
            started.set()
            await gate.wait()
            return {"success": True}
        try:
            with patch.object(ordinary, "AsyncSessionLocal", self.Session), patch.object(ordinary, "_executor", execute):
                await ordinary.tick()
                await asyncio.wait_for(started.wait(), 2)
                await self.service.process(op_id)
                self.assertEqual(self.gateway.invites, [])
                async with self.Session() as db:
                    view = await queue_details(db, "warranty", op_id)
                    self.assertEqual((view["ahead_count"], view["running_count"]), (1, 1))
                gate.set()
                await asyncio.gather(*list(ordinary.RUNNING.values()))
                await self.service.process(op_id)
                self.assertEqual(len(self.gateway.invites), 1)
        finally:
            gate.set()
            await ordinary.shutdown()

    async def test_warranty_worker_prevents_ordinary_dispatch(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        self.gateway.invite_release = asyncio.Event()
        first = asyncio.create_task(self.service.process(submitted["operation_id"]))
        execute = AsyncMock(return_value={"success": True})
        try:
            await asyncio.wait_for(self.gateway.invite_started.wait(), 3)
            job_id = await self.ordinary_job(get_now())
            with patch.object(ordinary, "AsyncSessionLocal", self.Session), patch.object(ordinary, "_executor", execute):
                await ordinary.tick()
                execute.assert_not_awaited()
                async with self.Session() as db:
                    job = await db.get(RedemptionQueueJob, job_id)
                    self.assertEqual(job.status, "queued")
                    view = await ordinary.view(db, job)
                    self.assertEqual(view["ahead_count"], 1)
                self.gateway.invite_release.set()
                await first
                await ordinary.tick()
                await asyncio.gather(*list(ordinary.RUNNING.values()))
                execute.assert_awaited_once()
        finally:
            self.gateway.invite_release.set()
            await first
            await ordinary.shutdown()

    async def test_cleanup_and_delayed_reconciliation_do_not_block_new_queue(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "delayed@example.com"))
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.lease_until = get_now() + timedelta(minutes=1)
            op.invite_phase = "uncertain"
            await db.commit()
        job_id = await self.ordinary_job(get_now())
        async with self.Session() as db:
            self.assertTrue(await is_next(db, "ordinary", job_id))
            self.assertEqual((await queue_details(db, "ordinary", job_id))["ahead_count"], 0)
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            op.kind, op.status = "close", "running"
            await db.commit()
            self.assertTrue(await db.scalar(select(execution_available())))

    async def test_configured_capacity_is_shared_and_lowering_does_not_cancel_running(self):
        job_id = await self.ordinary_job(get_now())
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "limit@example.com"))
        async with self.Session() as db:
            self.assertEqual(await configured_concurrency(db), 1)
            await db.execute(update(RedemptionQueueJob).where(RedemptionQueueJob.id == job_id).values(status="processing"))
            await db.commit()
            self.assertFalse(await db.scalar(select(execution_available())))
            db.add(Setting(key="redemption_concurrency", value="3"))
            await db.commit()
            self.assertTrue(await db.scalar(select(execution_available())))
            await db.execute(update(WarrantyOperation).where(WarrantyOperation.id == submitted["operation_id"]).values(status="running"))
            await db.commit()
            self.assertTrue(await db.scalar(select(execution_available())))
            await db.execute(update(Setting).where(Setting.key == "redemption_concurrency").values(value="2"))
            await db.commit()
            self.assertFalse(await db.scalar(select(execution_available())))
            await db.execute(update(Setting).where(Setting.key == "redemption_concurrency").values(value="1"))
            await db.commit()
            self.assertFalse(await db.scalar(select(execution_available())))
            self.assertEqual((await db.get(RedemptionQueueJob, job_id)).status, "processing")
            for invalid in ("bad", "0", "99"):
                await db.execute(update(Setting).where(Setting.key == "redemption_concurrency").values(value=invalid))
                await db.commit()
                self.assertEqual(await configured_concurrency(db), 1)

    async def test_read_429_does_not_change_team_or_send_invitation(self):
        from app.services.multi_account_warranty import TeamGateway
        from app.services.member_identity import MemberIdentityService
        gateway = TeamGateway(self.Session)
        with patch.object(MemberIdentityService, "inspect", AsyncMock(return_value={
            "success": False, "status_code": 429, "complete": False})):
            result = await gateway.inspect(1, "customer@example.com")
        self.assertEqual(result["status_code"], 429)
        async with self.Session() as db:
            team = await db.get(Team, 1)
            self.assertEqual(team.status, "active")
            self.assertTrue(team.redemption_enabled)
            self.assertIsNone(team.redemption_retry_at)

    async def test_target_selection_429_fails_without_trying_next_team(self):
        card = await self.card()
        submitted = await self.submit(await self.preview(card, "read-throttled@example.com"))
        self.gateway.inspect = AsyncMock(return_value={
            "success": False, "status_code": 429, "complete": False})
        await self.service.process(submitted["operation_id"])
        self.gateway.inspect.assert_awaited_once()
        self.assertEqual(self.gateway.invites, [])
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, submitted["operation_id"])
            current = await db.get(RedemptionCode, card.id)
            self.assertEqual(op.status, "failed")
            self.assertIn("429", op.message)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
            team = await db.get(Team, 1)
            self.assertTrue(team.redemption_enabled)
            self.assertIsNone(team.redemption_retry_at)

    async def test_old_team_alias_only_uses_exact_unique_workspace_and_protects_new_grants(self):
        from app.services.member_identity import readable_workspace
        from app.services.multi_account_warranty import _protected
        from app.models import TeamEmailMapping
        async with self.Session() as db:
            old = await db.get(Team, 1)
            old.status = "deleted"
            db.add(Team(id=2, email="rebuilt@example.com", access_token_encrypted="offline",
                        account_id=old.account_id, status="active", identity_status="valid"))
            await db.flush()
            db.add(TeamEmailMapping(team_id=2, email="protected@example.com",
                                    status="joined", is_admin_invited=True))
            await db.commit()
            self.assertEqual((await readable_workspace(db, 1)).id, 2)
            self.assertTrue(await _protected(db, 1, "protected@example.com"))
            db.add(Team(id=3, email="ambiguous@example.com", access_token_encrypted="offline",
                        account_id=old.account_id, status="active", identity_status="valid"))
            await db.commit()
            self.assertIsNone(await readable_workspace(db, 1))
