"""Inventory must retain asset identity and every stored customer audit row."""
import json
import unittest
from datetime import timedelta

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (
    Account, AssetReservation, CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent,
    CustomerActionReceipt, RedemptionCode,
)
from app.register.models import AccountOperation, RefreshJob
from app.routes.admin_asset_history import router
from app.services import asset_history
from app.utils.time_utils import get_now


class AssetInventoryHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        now = get_now()
        async with self.Session() as db:
            db.add(Account(id=1, agent_uuid="inventory-test-admin", username="inventory-admin",
                email="admin@example.test", password_hash="unused", role="super_admin", status="active"))
            await db.flush()
            assets = [CredentialAsset(id=index, asset_uuid=f"asset-{index}",
                provider="manual" if index == 2 else "default", email_normalized=f"asset-{index}@example.test",
                payload_encrypted=f"DO-NOT-DECRYPT-{index}", payload_fingerprint=f"fingerprint-{index}",
                status=status, last_validated_at=now if index != 2 else None,
                credential_expires_at=now + timedelta(days=3), seat_type="premium", created_at=now)
                for index, status in enumerate(("quarantined", "ready", "expired", "reserved", "delivered"), start=1)]
            db.add_all(assets)
            db.add_all([RedemptionCode(id=index, code=f"CARD-{index:04}", status="used",
                used_by_email="json-delivery@system.local" if index == 2 else "buyer@example.test")
                for index in range(1, 29)])
            await db.flush()
            # More than 20 deliveries for the same identity, representing stored
            # historical ownership, plus a genuinely legacy delivered asset.
            for index in range(1, 27):
                db.add(CredentialDeliveryRecord(id=index, redemption_code_id=index, asset_id=1,
                    delivery_token_hash=f"SECRET-HASH-{index}", delivery_token_expires_at=now + timedelta(days=1),
                    status="pending", issued_ip=f"192.0.2.{index}", created_at=now + timedelta(seconds=index)))
            db.add(CredentialDeliveryRecord(id=27, redemption_code_id=27, asset_id=5,
                delivery_token_hash="LEGACY-SECRET", delivery_token_expires_at=now,
                delivery_token_consumed_at=now, delivered_at=now, status="delivered"))
            db.add(AssetReservation(asset_id=4, redemption_code_id=28, status="reserved"))
            await db.flush()
            for index, outcome in enumerate(("sent", "failed", "denied", "prepared", "sent"), start=1):
                db.add(CredentialDownloadEvent(id=index, asset_id=1, delivery_id=1,
                    outcome=outcome, http_status=200 if outcome in ("sent", "prepared") else 403,
                    source="repair" if index == 5 else "redemption", requested_at=now,
                    completed_at=now if outcome != "prepared" else None, ip_address="192.0.2.100"))
            for index in range(1, 29):
                db.add(CustomerActionReceipt(id=index, nonce=f"SECRET-NONCE-{index}", action="redeem_json",
                    subject_json='{"secret":"NEVER-EXPOSE"}', notice_version="1", notice_hash="hash", notice_text="确认",
                    redemption_code_id=1 if index <= 27 else None, asset_id=None if index <= 27 else 2,
                    outcome="succeeded", email="buyer@example.test", ip_address="192.0.2.101"))
            db.add(RefreshJob(id=1, task_uuid="repair-1", asset_id=1, delivery_id=1, status="running", ip_hash="card",
                events_json=json.dumps([{"id":index,"time":now.isoformat(),"message":f"step {index}"} for index in range(1, 352)]),
                download_token_hash="SECRET-DOWNLOAD-HASH", result_json='{"secret":"NEVER-EXPOSE"}'))
            db.add(RefreshJob(id=2, task_uuid="repair-2", asset_id=2, status="failed",
                events_json='[{"id":9,"message":"Older retained event"}]'))
            for index, operation, account_ids in ((1, "verify_asset", [1, 2]), (2, "verify_asset", [11]), (3, "liveness", [1])):
                db.add(AccountOperation(id=index, operation_uuid=f"operation-{index}", operation=operation,
                    payload_json=json.dumps({"account_ids":account_ids}), status="completed", total=len(account_ids),
                    created_by=1, idempotency_key=f"key-{index}", request_fingerprint=f"fingerprint-{index}"))
            await db.commit()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="test-inventory-history")
        self.app.include_router(router, prefix="/admin")

        async def database():
            async with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = database
        self.app.dependency_overrides[require_super_admin_session] = lambda: {"principal_id": 1, "role": "super_admin"}
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def test_all_inventory_preserves_delivered_assets_during_repair_and_manual_imports(self):
        response = await self.client.get("/admin/json-assets/inventory")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        data = response.json()
        self.assertEqual(data["total"], 5)
        self.assertEqual(data["counts"], {"all":5, "in_stock":2, "outbound":1, "delivered":2})
        rows = {row["id"]: row for row in data["rows"]}
        self.assertEqual(rows[1]["inventory_status"], "delivered")
        self.assertEqual(rows[1]["health_status"], "repairing")
        self.assertEqual(rows[1]["successful_download_count"], 2)
        self.assertEqual(rows[1]["download_event_count"], 5)
        self.assertEqual(rows[1]["delivery_count"], 26)
        self.assertEqual(rows[2]["provider"], "manual")
        self.assertEqual(rows[2]["health_status"], "pending")
        self.assertEqual(rows[3]["health_status"], "expired")
        self.assertIsNone(rows[5]["download_count"])
        self.assertTrue(rows[5]["download_history_unknown"])
        self.assertNotIn("DO-NOT-DECRYPT", response.text)

    async def test_filters_search_all_historical_codes_and_do_not_duplicate_assets(self):
        response = await self.client.get("/admin/json-assets/inventory?q=CARD-&inventory_status=delivered&health_status=repairing")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(response.json()["rows"][0]["id"], 1)
        allocation = (await self.client.get("/admin/json-assets/inventory?q=CARD-0028")).json()
        self.assertEqual([row["id"] for row in allocation["rows"]], [4])
        # Literal wildcard search cannot accidentally return every account.
        self.assertEqual((await self.client.get("/admin/json-assets/inventory?q=%25")).json()["total"], 0)

    async def test_history_pages_keep_all_deliveries_and_code_only_claims(self):
        base = "/admin/json-assets/inventory/1/history"
        first = (await self.client.get(base + "?kind=deliveries&page_size=25")).json()
        last = (await self.client.get(base + "?kind=deliveries&page=2&page_size=25")).json()
        self.assertEqual(first["total"], 26)
        self.assertEqual(len(first["rows"]), 25)
        self.assertEqual(len(last["rows"]), 1)
        self.assertEqual(len({row["id"] for row in first["rows"] + last["rows"]}), 26)
        placeholder = next(row for row in first["rows"] if row["id"] == 2)
        self.assertIsNone(placeholder["claimed_by_email"])
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, 2)).used_by_email, "json-delivery@system.local")
        self.assertEqual(last["rows"][0]["issued_ip"], "192.0.2.1")
        self.assertEqual(last["rows"][0]["claimed_by_email"], "buyer@example.test")
        self.assertEqual(last["rows"][0]["download_count"], 2)
        receipts = (await self.client.get(base + "?kind=receipts&page=2&page_size=25")).json()
        self.assertEqual(receipts["total"], 27)
        self.assertEqual(len(receipts["rows"]), 2)
        self.assertTrue(all(row["linked_by_code"] for row in receipts["rows"]))
        downloads = (await self.client.get(base + "?kind=downloads")).json()
        self.assertEqual(downloads["total"], 5)
        self.assertEqual({row["outcome"] for row in downloads["rows"]}, {"sent", "failed", "denied", "prepared"})

    async def test_repair_logs_have_no_300_limit_and_cannot_cross_asset_identity(self):
        base = "/admin/json-assets/inventory/1/repairs/1/logs"
        response = await self.client.get(base + "?page=4&page_size=100")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total"], 351)
        self.assertEqual(len(data["rows"]), 51)
        self.assertEqual(data["rows"][-1]["id"], 351)
        self.assertFalse(data["history_incomplete"])
        self.assertEqual((await self.client.get("/admin/json-assets/inventory/2/repairs/1/logs")).status_code, 404)
        older = (await self.client.get("/admin/json-assets/inventory/2/repairs/2/logs")).json()
        self.assertTrue(older["history_incomplete"])

    async def _database_snapshot(self):
        async with self.engine.connect() as conn:
            # Compare all persisted columns, including encrypted payloads and
            # relationships, not just totals or the visible inventory fields.
            return {table.name: [tuple(row) for row in (await conn.execute(select(table))).all()]
                for table in Base.metadata.sorted_tables}

    async def test_detail_and_timeline_are_read_only_and_exclude_secrets(self):
        before = await self._database_snapshot()
        for suffix in ("", "/history?kind=timeline", "/history?kind=receipts", "/history?kind=repairs",
                       "/history?kind=downloads", "/history?kind=deliveries", "/repairs/1/logs"):
            response = await self.client.get("/admin/json-assets/inventory/1" + suffix)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("SECRET-", response.text)
            self.assertNotIn("NEVER-EXPOSE", response.text)
            self.assertNotIn("DO-NOT-DECRYPT", response.text)
        timeline = (await self.client.get("/admin/json-assets/inventory/1/history?kind=timeline&page_size=100")).json()
        self.assertEqual(timeline["total"], 62)  # entry + validation + 26 deliveries + 27 receipts + 5 requests + repair + verification
        verification = [row for row in timeline["rows"] if row["kind"] == "verification_task"]
        self.assertEqual([row["task_key"] for row in verification], ["operation:operation-1"])
        self.assertEqual(await self._database_snapshot(), before)

    async def test_authentication_missing_records_and_invalid_pagination(self):
        self.assertEqual((await self.client.get("/admin/json-assets/inventory/999")).status_code, 404)
        self.assertEqual((await self.client.get("/admin/json-assets/inventory/999/history")).status_code, 404)
        self.assertEqual((await self.client.get("/admin/json-assets/inventory?page=0")).status_code, 422)
        self.assertEqual((await self.client.get("/admin/json-assets/inventory?page_size=101")).status_code, 422)
        self.app.dependency_overrides.pop(require_super_admin_session)
        for suffix in ("", "/1", "/1/history", "/1/repairs/1/logs"):
            response = await self.client.get("/admin/json-assets/inventory" + suffix)
            self.assertIn(response.status_code, (401, 403), response.text)


if __name__ == "__main__":
    unittest.main()
