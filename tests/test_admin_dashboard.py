import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (CustomerActionReceipt, ProvisioningJob, ProvisioningMailbox,
                         RedemptionCode, RedemptionQueueJob, WarrantyOperation)
from app.routes.agent_admin import admin_dashboard_data
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now


class AdminDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def seed_tasks(self, db, count=1):
        created = datetime(2026, 9, 24, 9)
        for index in range(1, count + 1):
            db.add(RedemptionCode(id=index, code=f"PRIVATE-CARD-{index}", status="unused"))
            db.add(CustomerActionReceipt(id=index, nonce=f"receipt-{index}", action="redeem_json",
                subject_json="{}", notice_version="fixture", notice_hash="fixture",
                notice_text="fixture", redemption_code_id=index))
        await db.flush()
        for index in range(1, count + 1):
            db.add(RedemptionQueueJob(
                id=index, public_id=f"PRIVATE-PUBLIC-{index}", token_hash=f"PRIVATE-HASH-{index}",
                token_encrypted="PRIVATE-TOKEN", redemption_code_id=index, receipt_id=index,
                confirmation_nonce=f"nonce-{index}", request_fingerprint=f"PRIVATE-FINGERPRINT-{index}",
                payload_encrypted="PRIVATE-PAYLOAD", subject_json="{}", email=f"buyer-{index}@example.test",
                delivery_mode="json" if index % 2 else "invite", status="queued", stage="queued",
                created_at=created + timedelta(seconds=index)))
        db.add(ProvisioningMailbox(id=1, email_normalized="background@example.test",
            verification_url_encrypted="PRIVATE-MAILBOX", source_fingerprint="fixture", batch_id="fixture"))
        await db.flush()
        db.add_all([ProvisioningJob(public_job_id=f"PRIVATE-JOB-{i}", mailbox_id=1,
            status=state, stage="register", created_at=created + timedelta(hours=1))
            for i, state in enumerate(("queued", "processing", "manual_required", "retryable_failed", "permanent_failed"))])
        await db.commit()

    async def test_dashboard_excludes_background_work_from_tasks_counts_and_todos(self):
        async with self.Session() as db:
            await self.seed_tasks(db, count=2)
            (await db.get(RedemptionQueueJob, 1)).status = "failed"
            db.add_all([WarrantyOperation(
                id=f"{index:032x}", card_id=2 if kind == "replace" else 1, nonce=f"warranty-{index}", token_hash=f"PRIVATE-WARRANTY-{index}",
                token_encrypted="PRIVATE-TOKEN", kind=kind, status="running", stage="running",
                card_version=1, email=f"{kind}@example.test", created_at=datetime(2026, 9, 24, 10) + timedelta(seconds=index))
                for index, kind in enumerate(("add", "replace", "close"), start=1)])
            await db.commit()
            with patch.object(encryption_service, "decrypt_token", side_effect=AssertionError("read-only dashboard")):
                response = await admin_dashboard_data(
                    start_date="2026-09-24", end_date="2026-09-24", db=db, principal={"role": "super_admin"})
            result = json.loads(response.body)
            self.assertEqual(result["tasks"]["status"], {"queued": 1, "failed": 1, "running": 1})
            self.assertEqual(result["tasks"]["active"], 2)
            self.assertEqual([row["id"] for row in result["tasks"]["items"]],
                             [f"warranty:{1:032x}", "redemption:2"])
            self.assertEqual([row["title"] for row in result["tasks"]["items"]],
                             ["多账号兑换", "邮箱兑换"])
            self.assertNotIn("jobs", {row["key"] for row in result["todos"]})
            self.assertNotIn("PRIVATE-", response.body.decode())
            self.assertNotIn("background@example.test", response.body.decode())
            self.assertEqual((await db.get(RedemptionQueueJob, 1)).status, "failed")
            self.assertEqual((await db.get(ProvisioningJob, 1)).status, "queued")

    async def test_task_totals_precede_feed_limit_and_new_redemptions_are_first(self):
        async with self.Session() as db:
            await self.seed_tasks(db, count=15)
            response = await admin_dashboard_data(
                start_date="2026-09-24", end_date="2026-09-24", db=db, principal={"role": "super_admin"})
            tasks = json.loads(response.body)["tasks"]
            self.assertEqual(tasks["status"], {"queued": 15})
            self.assertEqual(tasks["active"], 15)
            self.assertEqual(len(tasks["items"]), 12)
            self.assertEqual(tasks["items"][0]["id"], "redemption:15")
            self.assertEqual(tasks["items"][-1]["id"], "redemption:4")

    async def test_current_tasks_are_sorted_by_created_at_not_identifier(self):
        async with self.Session() as db:
            await self.seed_tasks(db, count=3)
            rows = [await db.get(RedemptionQueueJob, index) for index in (1, 2, 3)]
            rows[0].created_at = datetime(2026, 9, 24, 11, 0)
            rows[1].created_at = datetime(2026, 9, 24, 12, 0)
            rows[2].created_at = datetime(2026, 9, 24, 10, 0)
            await db.commit()

            response = await admin_dashboard_data(
                start_date="2026-09-24", end_date="2026-09-24",
                db=db, principal={"role": "super_admin"},
            )

            items = json.loads(response.body)["tasks"]["items"]
            self.assertEqual(
                [row["id"] for row in items],
                ["redemption:2", "redemption:1", "redemption:3"],
            )

    async def test_empty_dashboard_returns_operational_sections(self):
        async with self.Session() as db:
            response = await admin_dashboard_data(
                start_date="2026-09-24",
                end_date="2026-09-24",
                db=db,
                principal={"role": "super_admin"},
            )
            payload = json.loads(response.body)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(payload["period"], {"start_date": "2026-09-24", "end_date": "2026-09-24"})
            for key in ("summary", "trend", "products", "consumers", "recharge_channels", "cards", "inventory", "seats", "agents", "tasks", "orders", "todos", "accounting"):
                self.assertIn(key, payload)
            self.assertTrue(all("redemption_count" in row for row in payload["trend"]))
            self.assertEqual(payload["cards"]["total"], 0)
            self.assertEqual(payload["inventory"]["json_available"], 0)
            self.assertEqual(payload["agents"]["unused_balance"], 0)
            self.assertEqual(payload["tasks"]["active"], 0)
            self.assertEqual(payload["seats"]["available"], 0)

    async def test_todos_include_cards_expiring_within_thirty_minutes(self):
        async with self.Session() as db:
            now = get_now()
            db.add_all([
                RedemptionCode(
                    id=101,
                    code="EXPIRING-IN-29M",
                    status="used",
                    used_at=now - timedelta(days=1),
                    warranty_expires_at=now + timedelta(minutes=29),
                ),
                RedemptionCode(
                    id=102,
                    code="EXPIRING-IN-31M",
                    status="used",
                    used_at=now - timedelta(days=1),
                    warranty_expires_at=now + timedelta(minutes=31),
                ),
                RedemptionCode(
                    id=103,
                    code="WELFARE-EXPIRING",
                    status="used",
                    pool_type="welfare",
                    used_at=now - timedelta(days=1),
                    warranty_expires_at=now + timedelta(minutes=2),
                ),
            ])
            await db.commit()

            today = now.strftime("%Y-%m-%d")
            response = await admin_dashboard_data(
                start_date=today,
                end_date=today,
                db=db,
                principal={"role": "super_admin"},
            )

            todos = json.loads(response.body)["todos"]
            expiring = next(row for row in todos if row["key"] == "expiring_codes")
            self.assertEqual(expiring["title"], "卡密时长不足")
            self.assertEqual(expiring["count"], 1)

    async def test_seats_use_existing_inventory_service_and_project_only_public_counts(self):
        overview = {
            "available_seats": 12, "standard_available_seats": 8, "premium_available_seats": 4,
            "sync": {"status": "synced", "verified": True},
            "groups": [{"internal": "must-not-be-forwarded"}],
        }
        async with self.Session() as db:
            with patch("app.routes.agent_admin.seat_inventory_service.overview", new=AsyncMock(return_value=overview)) as inventory:
                response = await admin_dashboard_data(
                    start_date="2026-09-24", end_date="2026-09-24",
                    db=db, principal={"role": "super_admin"},
                )
            inventory.assert_awaited_once_with(db)
            payload = json.loads(response.body)
            self.assertEqual(payload["seats"], {
                "available": 12, "standard_available": 8, "premium_available": 4,
                "sync": {"status": "synced", "verified": True},
            })
            self.assertNotIn("must-not-be-forwarded", response.body.decode())

    async def test_dashboard_rejects_an_empty_or_oversized_range(self):
        async with self.Session() as db:
            with self.assertRaises(Exception):
                await admin_dashboard_data(
                    start_date="2026-09-25",
                    end_date="2026-09-24",
                    db=db,
                    principal={},
                )
            with self.assertRaises(Exception):
                await admin_dashboard_data(
                    start_date="2025-01-01",
                    end_date="2026-09-24",
                    db=db,
                    principal={},
                )
