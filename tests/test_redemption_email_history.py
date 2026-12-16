"""Historical-email rejection contracts on disposable SQLite, without network I/O."""
import asyncio
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import func, select

import test_redemption_queue as queue_fixtures
from redemption_fixtures import verify_card
from app.models import (
    CustomerActionReceipt, RedemptionCode, RedemptionQueueJob, RedemptionRecord,
    TeamEmailMapping, WarrantyBinding, WarrantyOperation,
)
from app.services import redemption_queue as queue
from app.services.multi_account_warranty import MultiAccountWarrantyService
from app.services.redeem_flow import redeem_flow_service
from app.services.redemption_email_policy import (
    HISTORY_MESSAGE, PENDING_MESSAGE, ensure_history_indexes, redemption_email_conflict,
)
from app.utils.time_utils import get_now


class RedemptionEmailHistoryTests(unittest.IsolatedAsyncioTestCase):
    config = queue_fixtures.RedemptionQueueTests.config
    token = queue_fixtures.RedemptionQueueTests.token
    asset = queue_fixtures.RedemptionQueueTests.asset
    payload = queue_fixtures.RedemptionQueueTests.payload
    submit = queue_fixtures.RedemptionQueueTests.submit
    asyncSetUp = queue_fixtures.RedemptionQueueTests.asyncSetUp
    asyncTearDown = queue_fixtures.RedemptionQueueTests.asyncTearDown

    async def record(self, email, *, status="active"):
        self.n += 1
        async with self.Session() as db:
            card = RedemptionCode(code=f"HISTORY-{self.n}", status="used")
            db.add(card)
            await db.flush()
            record = RedemptionRecord(code=card.code, email=email, team_id=100,
                account_id="fixture-account-0", status=status)
            db.add(record)
            await db.commit()
            return record.id

    async def conflict(self, email):
        async with self.Session() as db:
            return await redemption_email_conflict(db, email)

    async def assert_rejected(self, payload, message=HISTORY_MESSAGE):
        with self.assertRaises(HTTPException) as caught:
            await self.submit(payload)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail, message)
        async with self.Session() as db:
            card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == payload.code))
            self.assertEqual(card.status, "unused")
            self.assertEqual(card.used_redemptions, 0)
            self.assertEqual(card.reserved_redemptions, 0)
            self.assertIsNone(card.redeeming_token)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueJob).where(
                RedemptionQueueJob.redemption_code_id == card.id)), 0)

    async def warranty_preview(self, email):
        self.n += 1
        service = MultiAccountWarrantyService(session_factory=self.Session, gateway=object())
        card = RedemptionCode(code=f"WARRANTY-HISTORY-{self.n}", status="unused")
        service.configure_card(card, max_redemptions=3, max_bindings=2,
            warranty_start_mode="creation", warranty_duration_hours=24)
        async with self.Session() as db:
            db.add(card)
            await db.commit()
            token = service.issue_session(card)
            confirmation = await service.preview(db, token, email)
        return service, token, confirmation["confirmation_token"], card.id

    async def warranty_submit(self, prepared):
        service, token, confirmation, _ = prepared
        async with self.Session() as db:
            return await service.submit(db, token, confirmation, True)

    async def test_active_expired_and_revoked_history_all_reject_before_reservation(self):
        for state in ("active", "expired", "revoked"):
            with self.subTest(state=state):
                email = f"{state}@example.com"
                payload = await self.payload(email=email)
                await self.record(f"  {email.upper()}  ", status=state)
                await self.assert_rejected(payload)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)

    async def test_legacy_card_use_without_record_still_rejects(self):
        payload = await self.payload(email="legacy@example.com")
        async with self.Session() as db:
            db.add(RedemptionCode(code="LEGACY-USED", status="expired",
                used_by_email=" Legacy@Example.COM ", used_at=get_now()))
            await db.commit()
        await self.assert_rejected(payload)

    async def test_imported_used_card_without_timestamp_still_rejects(self):
        payload = await self.payload(email="imported@example.com")
        async with self.Session() as db:
            db.add(RedemptionCode(code="IMPORTED-USED", status="used",
                used_by_email=" Imported@Example.COM ", used_at=None))
            await db.commit()
        await self.assert_rejected(payload)

    async def test_member_and_invitation_history_are_not_erased_by_removal(self):
        for state in ("invited", "joined", "removed"):
            email = f"member-{state}@example.com"
            payload = await self.payload(email=email)
            async with self.Session() as db:
                db.add(TeamEmailMapping(team_id=100, email=f" {email.upper()} ", status=state))
                await db.commit()
            await self.assert_rejected(payload)

    async def test_binding_with_successful_invitation_rejects_without_record(self):
        for state in ("invited", "joined", "releasing"):
            email = f"binding-{state}@example.com"
            payload = await self.payload(email=email)
            async with self.Session() as db:
                old = RedemptionCode(code=f"BINDING-{state}", status="used")
                db.add(old)
                await db.flush()
                db.add(WarrantyBinding(card_id=old.id, slot_no=1, email=email,
                    seat_type="standard", state=state, team_id=100))
                await db.commit()
            await self.assert_rejected(payload)

    async def test_completed_task_history_rejects_even_without_remaining_record(self):
        first = await self.payload(email="completed@example.com")
        task = await self.submit(first)
        async with self.Session() as db:
            row = await db.get(RedemptionQueueJob, task["queue_number"])
            row.status = "completed"
            await db.commit()
        await self.assert_rejected(await self.payload(email="completed@example.com"))

    async def test_failed_and_cancelled_attempts_without_usage_allow_retry(self):
        for state in ("failed", "cancelled"):
            email = f"{state}-only@example.com"
            payload = await self.payload(email=email)
            task = await self.submit(payload)
            async with self.Session() as db:
                row = await db.get(RedemptionQueueJob, task["queue_number"])
                row.status = state
                await db.commit()
            self.assertIsNone(await self.conflict(email))
            self.assertEqual((await self.submit(await self.payload(email=email)))["status"], "queued")

    async def test_new_suffixes_and_plus_addresses_are_not_a_domain_allowlist(self):
        for email in ("new@icloud.com", "new@outlook.com", "new@customer.company", "new+tag@gmail.com"):
            self.assertEqual((await self.submit(await self.payload(email=email)))["status"], "queued")

    async def test_case_variants_share_one_active_submission(self):
        payloads = [await self.payload(email=email) for email in
            (" Concurrent@Example.COM ", "concurrent@example.com", "CONCURRENT@example.com")]
        results = await asyncio.gather(*(self.submit(p) for p in payloads), return_exceptions=True)
        self.assertEqual(sum(isinstance(value, dict) for value in results), 1, results)
        errors = [value for value in results if isinstance(value, HTTPException)]
        self.assertEqual(len(errors), 2, results)
        self.assertTrue(all(value.detail == PENDING_MESSAGE for value in errors))
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueJob)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 1)

    async def test_same_confirmation_replay_returns_original_task(self):
        payload = await self.payload(email="replay@example.com")
        first = await self.submit(payload)
        await self.record("replay@example.com")
        second = await self.submit(payload)
        self.assertEqual(first["queue_number"], second["queue_number"])
        self.assertEqual(first["task_token"], second["task_token"])

    async def test_confirmation_http_rejects_without_side_effects(self):
        payload = await self.payload(email="confirmation@example.com")
        verified = await verify_card(self.client, self.Session, payload.code)
        self.assertEqual(verified.status_code, 200, verified.text)
        await self.record("confirmation@example.com", status="expired")
        response = await self.client.post("/redeem/confirmation", json=payload.model_dump())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], HISTORY_MESSAGE)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)

    async def test_confirm_http_cannot_bypass_preview_check(self):
        payload = await self.payload(email="between-steps@example.com")
        verified = await verify_card(self.client, self.Session, payload.code)
        self.assertEqual(verified.status_code, 200, verified.text)
        await self.record("between-steps@example.com")
        with patch.object(queue, "tick", AsyncMock()) as tick:
            response = await self.client.post("/redeem/confirm", json=payload.model_dump())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], HISTORY_MESSAGE)
        tick.assert_not_awaited()

    async def test_write_boundary_rechecks_and_rolls_back_receipt(self):
        payload = await self.payload(email="writer-race@example.com")
        original = queue._dispatch_team
        async def insert_history(*args, **kwargs):
            await self.record("writer-race@example.com")
            return await original(*args, **kwargs)
        with patch.object(queue, "_dispatch_team", insert_history):
            await self.assert_rejected(payload)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)

    async def test_worker_rechecks_new_history_without_sending_invitation(self):
        payload = await self.payload(email="worker-race@example.com")
        await self.record("worker-race@example.com")
        with patch.object(redeem_flow_service.chatgpt_service, "send_invite", AsyncMock()) as invite:
            async with self.Session() as db:
                result = await redeem_flow_service.redeem_and_join_team(payload.email, payload.code, None, db)
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "email_already_used")
        invite.assert_not_awaited()

    async def test_json_delivery_without_email_is_unchanged(self):
        payload = await self.payload(json_mode=True)
        self.assertIsNone(payload.email)
        self.assertEqual((await self.submit(payload))["status"], "queued")

    async def test_multi_account_preview_rejects_history(self):
        await self.record("warranty-old@example.com", status="revoked")
        with self.assertRaises(HTTPException) as caught:
            await self.warranty_preview("warranty-old@example.com")
        self.assertEqual(caught.exception.detail, HISTORY_MESSAGE)

    async def test_multi_account_submit_rechecks_before_deducting_quota(self):
        prepared = await self.warranty_preview("warranty-race@example.com")
        await self.record("warranty-race@example.com")
        with self.assertRaises(HTTPException) as caught:
            await self.warranty_submit(prepared)
        self.assertEqual(caught.exception.detail, HISTORY_MESSAGE)
        async with self.Session() as db:
            card = await db.get(RedemptionCode, prepared[3])
            self.assertEqual((card.reserved_redemptions, card.used_redemptions), (0, 0))
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 0)

    async def test_multi_account_completed_and_released_history_blocks_new_card(self):
        prepared = await self.warranty_preview("warranty-completed@example.com")
        result = await self.warranty_submit(prepared)
        async with self.Session() as db:
            op = await db.get(WarrantyOperation, result["operation_id"])
            op.status = "completed"
            binding = await db.get(WarrantyBinding, op.binding_id)
            binding.state = "removed"
            await db.commit()
        await self.assert_rejected(await self.payload(email="warranty-completed@example.com"))

    async def test_failed_warranty_reserved_binding_is_not_usage(self):
        prepared = await self.warranty_preview("warranty-failed@example.com")
        result = await self.warranty_submit(prepared)
        service = prepared[0]
        await service._failure(result["operation_id"], "Offline known rejection")
        self.assertIsNone(await self.conflict("warranty-failed@example.com"))
        self.assertEqual((await self.submit(await self.payload(email="warranty-failed@example.com")))["status"], "queued")

    async def test_cross_queue_concurrency_reserves_only_one_email(self):
        email = "cross-queue@example.com"
        payload = await self.payload(email=email)
        prepared = await self.warranty_preview(email)
        results = await asyncio.gather(self.submit(payload), self.warranty_submit(prepared), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1, results)
        errors = [value for value in results if isinstance(value, HTTPException)]
        self.assertEqual(len(errors), 1, results)
        self.assertEqual(errors[0].detail, PENDING_MESSAGE)
        async with self.Session() as db:
            jobs = await db.scalar(select(func.count()).select_from(RedemptionQueueJob))
            ops = await db.scalar(select(func.count()).select_from(WarrantyOperation))
            self.assertEqual(jobs + ops, 1)

    async def test_warranty_confirmation_replay_does_not_reserve_twice(self):
        prepared = await self.warranty_preview("warranty-replay@example.com")
        first = await self.warranty_submit(prepared)
        second = await self.warranty_submit(prepared)
        self.assertEqual(first["operation_id"], second["operation_id"])
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, prepared[3])).reserved_redemptions, 1)

    async def test_indexes_are_used_for_legacy_normalization(self):
        async with self.engine.connect() as connection:
            for table, column in (
                ("redemption_records", "email"), ("redemption_codes", "used_by_email"),
                ("team_email_mappings", "email"), ("warranty_bindings", "email"),
                ("redemption_queue_jobs", "email"), ("warranty_operations", "email"),
            ):
                plan = (await connection.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} WHERE lower(trim({column}))=?",
                    ("sample@example.com",))).all()
                self.assertIn(f"idx_{table}_email_history", str(plan))
                self.assertNotIn(f"SCAN {table}", str(plan))

    async def test_ten_day_boundary_keeps_history_and_allows_reuse(self):
        now = get_now()
        record_id = await self.record("cooldown@example.com", status="expired")
        async with self.Session() as db:
            row = await db.get(RedemptionRecord, record_id)
            row.redeemed_at = now - timedelta(days=10) + timedelta(seconds=1)
            await db.commit()
        with patch("app.services.redemption_email_policy.get_now", return_value=now):
            self.assertEqual(await self.conflict(" COOLDOWN@Example.com "), HISTORY_MESSAGE)
        with patch("app.services.redemption_email_policy.get_now", return_value=now + timedelta(seconds=1)):
            self.assertIsNone(await self.conflict("cooldown@example.com"))
        async with self.Session() as db:
            self.assertIsNotNone(await db.get(RedemptionRecord, record_id))

    async def test_old_active_authorization_and_pending_task_still_block(self):
        record_id = await self.record("active-old@example.com")
        payload = await self.payload(email="pending-old@example.com")
        task = await self.submit(payload)
        async with self.Session() as db:
            (await db.get(RedemptionRecord, record_id)).redeemed_at = get_now() - timedelta(days=30)
            (await db.get(RedemptionQueueJob, task["queue_number"])).created_at = get_now() - timedelta(days=30)
            await db.commit()
        self.assertEqual(await self.conflict("active-old@example.com"), HISTORY_MESSAGE)
        self.assertEqual(await self.conflict("pending-old@example.com"), PENDING_MESSAGE)

    async def test_all_old_terminal_history_sources_allow_reuse(self):
        old = get_now() - timedelta(days=11)
        task = await self.submit(await self.payload(email="old-task@example.com"))
        prepared = await self.warranty_preview("old-operation@example.com")
        operation = await self.warranty_submit(prepared)
        async with self.Session() as db:
            db.add(RedemptionCode(code="OLD-LEGACY", status="expired", used_by_email="old-card@example.com", used_at=old))
            db.add(TeamEmailMapping(team_id=100, email="old-mapping@example.com", status="removed", last_seen_at=old, created_at=old))
            job = await db.get(RedemptionQueueJob, task["queue_number"])
            job.status, job.finished_at = "completed", old
            op = await db.get(WarrantyOperation, operation["operation_id"])
            op.status, op.finished_at = "completed", old
            binding = await db.get(WarrantyBinding, op.binding_id)
            binding.state, binding.created_at = "removed", old
            await db.commit()
        for email in ("old-card@example.com", "old-mapping@example.com", "old-task@example.com", "old-operation@example.com"):
            self.assertIsNone(await self.conflict(email), email)

    async def test_newer_history_restarts_cooldown_across_sources(self):
        record_id = await self.record("latest@example.com", status="revoked")
        async with self.Session() as db:
            (await db.get(RedemptionRecord, record_id)).redeemed_at = get_now() - timedelta(days=30)
            db.add(TeamEmailMapping(team_id=100, email="latest@example.com", status="removed", last_seen_at=get_now()))
            await db.commit()
        self.assertEqual(await self.conflict("latest@example.com"), HISTORY_MESSAGE)


class HistoryIndexMigrationTests(unittest.TestCase):
    def test_additive_idempotent_migration_preserves_original_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE redemption_records(id INTEGER PRIMARY KEY,email TEXT,status TEXT)")
            db.execute("INSERT INTO redemption_records VALUES(1,' Old@Example.COM ','expired')")
            before = db.execute("SELECT * FROM redemption_records").fetchall()
            ensure_history_indexes(db.cursor())
            ensure_history_indexes(db.cursor())
            self.assertEqual(before, db.execute("SELECT * FROM redemption_records").fetchall())
            plan = db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM redemption_records WHERE lower(trim(email))=?",
                ("old@example.com",)).fetchall()
            self.assertIn("idx_redemption_records_email_history", str(plan))


if __name__ == "__main__":
    unittest.main()
