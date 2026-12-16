"""The admin queue projection is read-only, complete and contains no credentials."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (CredentialAsset, CredentialDeliveryRecord, CustomerActionReceipt, ProvisioningBatch,
                        ProvisioningJob, ProvisioningMailbox, RedemptionCode, RedemptionQueueEvent, RedemptionQueueJob)
from app.register.models import AccountOperation, RefreshJob
from app.routes import admin_task_history
from app.services.encryption import encryption_service


class RedemptionAdminHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            await conn.run_sync(Base.metadata.create_all)
        self.created = datetime(2026, 9, 8, 12, 0)
        async with self.Session() as db:
            db.add(CredentialAsset(id=1, asset_uuid="original-asset", email_normalized="asset@example.test",
                payload_encrypted="PRIVATE-ASSET-CREDENTIALS", payload_fingerprint="original-fingerprint",
                seat_type="premium", status="delivered"))
            db.add(ProvisioningMailbox(id=1, email_normalized="standalone@example.test", batch_id="original-import",
                verification_url_encrypted="PRIVATE-MAILBOX", source_fingerprint="mailbox-fingerprint"))
            db.add(ProvisioningBatch(id=1, public_id="original-batch", request_key="batch-key", request_fingerprint="batch-fp",
                quantity=0, goal="register", created_at=self.created-timedelta(days=1)))
            db.add(AccountOperation(operation_uuid="original-operation", operation="join", payload_json='{"account_ids":[]}',
                status="completed", total=0, created_by=1, idempotency_key="original-key", request_fingerprint="operation-fp",
                created_at=self.created-timedelta(days=1)))
            for index, status in enumerate(("queued", "completed", "needs_review"), start=1):
                db.add(RedemptionCode(id=index, code=f"PRIVATE-CARD-{index}", status="used" if status=="completed" else "unused"))
            await db.flush()
            db.add(ProvisioningJob(id=1, public_job_id="original-job", mailbox_id=1, status="completed", stage="completed",
                created_at=self.created-timedelta(days=1)))
            db.add(RefreshJob(task_uuid="original-repair", asset_id=1, status="completed", created_at=self.created-timedelta(days=1)))
            db.add(CredentialDeliveryRecord(id=1, redemption_code_id=2, asset_id=1, delivery_token_hash="PRIVATE-DOWNLOAD-HASH",
                delivery_token_expires_at=self.created+timedelta(days=1)))
            for index in range(1, 4):
                db.add(CustomerActionReceipt(id=index, nonce=f"PRIVATE-RECEIPT-NONCE-{index}", action="redeem_json",
                    subject_json=f'{{"code":"PRIVATE-CARD-{index}"}}', notice_version="fixture", notice_hash="fixture-notice",
                    notice_text="Original confirmation", redemption_code_id=index))
            await db.flush()
            for index, status in enumerate(("queued", "completed", "needs_review"), start=1):
                db.add(RedemptionQueueJob(id=index, public_id=f"PRIVATE-PUBLIC-ID-{index}", token_hash=str(index)*64,
                    token_encrypted=f"PRIVATE-ENCRYPTED-TASK-TOKEN-{index}", redemption_code_id=index, receipt_id=index,
                    confirmation_nonce=f"PRIVATE-CONFIRMATION-NONCE-{index}", request_fingerprint=f"PRIVATE-FINGERPRINT-{index}",
                    payload_encrypted=f"PRIVATE-ENCRYPTED-PAYLOAD-{index}", subject_json=f'{{"code":"PRIVATE-CARD-{index}"}}',
                    email=f"buyer-{index}@example.test", delivery_mode="json", status=status, stage=status,
                    message="已确认，等待系统处理" if status=="queued" else "兑换已完成" if status=="completed" else "执行中断，请核对结果",
                    run_token=f"PRIVATE-WORKER-{index}", claim_token=f"PRIVATE-CLAIM-{index}",
                    delivery_record_id=1 if status=="completed" else None,
                    result_encrypted=f"PRIVATE-ENCRYPTED-RESULT-{index}", ip_address="192.0.2.8",
                    user_agent="PRIVATE-USER-AGENT", created_at=self.created+timedelta(seconds=index),
                    started_at=self.created if status!="queued" else None,
                    finished_at=self.created+timedelta(seconds=index) if status!="queued" else None))
            await db.flush()
            db.add_all([RedemptionQueueEvent(task_id=index, stage="queued", message=f"task {index} confirmed") for index in range(1, 4)])
            await db.commit()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="admin-history-test")
        self.app.include_router(admin_task_history.router, prefix="/admin")
        async def database():
            async with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = database
        self.app.dependency_overrides[require_super_admin_session] = lambda: {"principal_id":1,"role":"super_admin"}
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def snapshot(self):
        async with self.engine.connect() as db:
            return {table.name:[tuple(row) for row in (await db.execute(select(table))).all()] for table in Base.metadata.sorted_tables}

    async def test_list_search_and_filters_preserve_the_original_four_sources(self):
        first = await self.client.get("/admin/json-assets/task-history?page_size=4")
        self.assertEqual(first.status_code, 200, first.text)
        second = await self.client.get("/admin/json-assets/task-history?page_size=4&page=2")
        self.assertEqual(first.json()["total"], 7)
        rows = first.json()["items"]+second.json()["items"]
        self.assertEqual(len({row["key"] for row in rows}), 7)
        self.assertEqual({row["kind"] for row in rows}, {"batch","job","operation","repair","redemption"})
        for kind, identifier in (("batch","1"),("job","1"),("operation","original-operation"),("repair","original-repair")):
            detail = await self.client.get(f"/admin/json-assets/task-history/{kind}/{identifier}")
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["kind"], kind)
        for params, ids in (({"type":"redemption"}, ["3","2","1"]),
                            ({"type":"redemption","status":"needs_review"}, ["3"]),
                            ({"type":"redemption","status":"active"}, ["1"]),
                            ({"q":"buyer-2@example.test"}, ["2"]),
                            ({"type":"redemption","q":"3"}, ["3"]),
                            ({"from":"2026-09-08","to":"2026-09-08"}, ["3","2","1"])):
            response = await self.client.get("/admin/json-assets/task-history", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([row["id"] for row in response.json()["items"]], ids)
        review = (await self.client.get("/admin/json-assets/task-history/redemption/3")).json()
        self.assertEqual((review["title"], review["status_label"], review["active"]), ("前台兑换","待核对",False))

    async def test_every_event_is_retrievable_with_stable_ids_and_no_cross_task_logs(self):
        async with self.Session() as db:
            for index in range(451):
                db.add(RedemptionQueueEvent(task_id=3, stage="validating", message=f"queue event {index}"))
                if index%7==0:
                    db.add(RedemptionQueueEvent(task_id=1, stage="queued", message="other task event"))
            await db.commit()
            expected = list((await db.scalars(select(RedemptionQueueEvent.id).where(RedemptionQueueEvent.task_id==3)
                .order_by(RedemptionQueueEvent.id))).all())
        before_snapshot = await self.snapshot()
        collected, before, page_lengths = [], None, []
        while True:
            response = await self.client.get("/admin/json-assets/task-history/redemption/3", params={"before":before} if before else {})
            self.assertEqual(response.status_code, 200, response.text)
            page = response.json()
            self.assertEqual(page["event_total"], len(expected))
            self.assertEqual(page["actions"], [])
            self.assertEqual(page["children"], [])
            self.assertNotIn("other task event", response.text)
            page_lengths.append(len(page["events"]))
            collected = page["events"]+collected
            if not page["earlier_count"]:
                break
            before = page["events"][0]["id"]
        self.assertEqual(page_lengths, [200,200,52])
        self.assertEqual([event["id"] for event in collected], expected)
        empty = (await self.client.get("/admin/json-assets/task-history/redemption/3?before=1")).json()
        self.assertEqual((empty["events"], empty["earlier_count"], empty["event_total"]), ([],0,452))
        self.assertEqual(await self.snapshot(), before_snapshot)

    async def test_no_decryption_private_fields_or_bearer_links_in_admin_results(self):
        async with self.Session() as db:
            row = await db.get(RedemptionQueueJob, 3)
            row.message = "卡密 PRIVATE-CARD-3；结果请核对"
            db.add(RedemptionQueueEvent(task_id=3, stage="failed", message="code=PRIVATE-CARD-3 task_token=PRIVATE-TASK-TOKEN /redeem/delivery/PRIVATE-DOWNLOAD-TOKEN"))
            await db.commit()
        before = await self.snapshot()
        with patch.object(encryption_service, "decrypt_token", side_effect=AssertionError("admin history must never decrypt")):
            for path in ("?type=redemption", "/redemption/1", "/redemption/2", "/redemption/3"):
                response = await self.client.get("/admin/json-assets/task-history"+path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertNotIn("PRIVATE-", response.text)
                for field in ("token_hash","token_encrypted","task_token","payload_encrypted","subject_json","result_encrypted",
                              "confirmation_nonce","request_fingerprint","run_token","claim_token","redemption_code_id","user_agent"):
                    # Credential labels may occur in redacted event messages, never as returned fields.
                    self.assertNotIn('"'+field+'":', response.text)
            completed = (await self.client.get("/admin/json-assets/task-history/redemption/2")).json()
        self.assertEqual(completed["result"], {"delivery_mode":"json","team_id":None,"redemption_record_id":None,"delivery_record_id":1})
        self.assertEqual((completed["ip"],completed["receipt_id"]), ("192.0.2.8",2))
        self.assertEqual(await self.snapshot(), before)

    async def test_readonly_paths_and_numeric_identifiers(self):
        before = await self.snapshot()
        for identifier in ("task-token","PRIVATE-PUBLIC-ID-1","0","9999","9"*40,"²"):
            response = await self.client.get("/admin/json-assets/task-history/redemption/"+identifier)
            self.assertEqual(response.status_code, 404, response.text)
        for suffix in ("", "/retry", "/cancel", "/resume"):
            response = await self.client.post("/admin/json-assets/task-history/redemption/3"+suffix, json={})
            self.assertIn(response.status_code, (404,405), response.text)
        for index in range(1,4):
            detail = (await self.client.get(f"/admin/json-assets/task-history/redemption/{index}")).json()
            self.assertEqual(detail["actions"], [])
        self.assertEqual(await self.snapshot(), before)

    async def test_admin_session_still_required(self):
        self.app.dependency_overrides.pop(require_super_admin_session)
        for path in ("?type=redemption", "/redemption/1", "/redemption/1/events"):
            response = await self.client.get("/admin/json-assets/task-history"+path)
            self.assertEqual(response.status_code, 401, response.text)


if __name__ == "__main__":
    unittest.main()
