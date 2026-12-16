"""Offline tests for complete history, safe retries and resumable seat waiting."""
import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import func, select

import test_workbench as fixtures
from app.models import ProvisioningJob, ProvisioningJobEvent, RedemptionCode, WarrantyBinding, WarrantyEvent, WarrantyOperation
from app.register.models import AccountOperation, RefreshJob, RegisteredAccount
from app.register import refresh
from app.routes import admin_task_history
from app.services import account_operations, task_recovery
from app.utils.time_utils import get_now


class TaskHistoryTests(unittest.IsolatedAsyncioTestCase):
    config = fixtures.WorkbenchTests.config
    mailboxes = fixtures.WorkbenchTests.mailboxes
    batch = fixtures.WorkbenchTests.batch
    asset = fixtures.WorkbenchTests.asset
    token = fixtures.WorkbenchTests.token
    asyncTearDown = fixtures.WorkbenchTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        self.app.include_router(admin_task_history.router, prefix="/admin")

    async def operation(self, key="operation", ids=None, **values):
        async with self.Session() as db:
            row = AccountOperation(operation_uuid=key, operation="join", payload_json=json.dumps({"account_ids":ids or [1],"workspace_type":"standard"}),
                status="pending", total=len(ids or [1]), cursor=0, created_by=1,idempotency_key=key, request_fingerprint="fixture", results_json="[]", events_json="[]")
            for field, value in values.items():
                setattr(row,field,value)
            db.add(row); await db.commit()
            return row.id

    async def test_admin_cancels_pending_repair_at_task_history_path(self):
        asset_id, *_ = await self.asset()
        async with self.Session() as db:
            job = RefreshJob(task_uuid="admin-cancel-fixture", asset_id=asset_id, status="pending")
            db.add(job)
            await db.commit()
            job_id = job.id
        path = "/admin/json-assets/task-history/repair/admin-cancel-fixture/cancel"
        with patch.object(refresh, "AsyncSessionLocal", self.Session):
            response = await self.client.post(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["success"])
            self.assertEqual(response.json()["task_uuid"], "admin-cancel-fixture")
            self.assertFalse(response.json()["cancelled_running"])
            repeated = await self.client.post(path)
            self.assertEqual(repeated.status_code, 409, repeated.text)
            missing = await self.client.post("/admin/json-assets/task-history/repair/missing-job/cancel")
            self.assertEqual(missing.status_code, 409, missing.text)
        async with self.Session() as db:
            job = await db.get(RefreshJob, job_id)
            self.assertEqual((job.status, job.error_code), ("failed", "CANCELLED_BY_ADMIN"))
            self.assertIsNone(job.run_token)
            self.assertIsNone(job.lease_expires_at)

    async def test_all_sources_pagination_email_search_and_child_drilldown(self):
        await self.mailboxes(2)
        batch, jobs = await self.batch(1)
        async with self.Session() as db:
            from app.models import ProvisioningMailbox
            mailbox = await db.scalar(select(ProvisioningMailbox).where(ProvisioningMailbox.id != (await db.get(ProvisioningJob,jobs[0])).mailbox_id))
            standalone = ProvisioningJob(public_job_id="legacy-job",mailbox_id=mailbox.id,status="completed",stage="completed")
            account = RegisteredAccount(email="needle@example.test")
            db.add_all([standalone,account]);await db.commit(); aid=account.id; standalone_id=standalone.id
        await self.operation("first-operation",[aid])
        asset,*_ = await self.asset(email="needle-asset@example.test")
        async with self.Session() as db:
            db.add(RefreshJob(task_uuid="repair-fixture",asset_id=asset,status="completed"));await db.commit()
        response=await self.client.get("/admin/json-assets/task-history?page_size=2")
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["total"],4)
        second=(await self.client.get("/admin/json-assets/task-history?page_size=2&page=2")).json()
        keys={row["key"] for row in response.json()["items"]+second["items"]}
        self.assertEqual(len(keys),4)
        self.assertTrue({f"batch:{batch}","operation:first-operation","repair:repair-fixture"}.issubset(keys))
        search=(await self.client.get("/admin/json-assets/task-history?q=needle@example.test")).json()
        self.assertEqual([row["key"] for row in search["items"]],["operation:first-operation"])
        response=await self.client.get(f"/admin/json-assets/task-history/batch/{batch}")
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual([child["key"] for child in response.json()["children"]],[f"job:{jobs[0]}"])
        response=await self.client.get("/admin/json-assets/task-history?from=invalid")
        self.assertEqual(response.status_code,422)
        async with self.Session() as db:
            standalone=await db.get(ProvisioningJob,standalone_id)
            standalone.status="retryable_failed";standalone.error_code="WAITING_SEAT";await db.commit()
        response=await self.client.get("/admin/json-assets/task-history?type=authorize&status=waiting_seat")
        self.assertEqual([item["key"] for item in response.json()["items"]],[f"job:{standalone_id}"])
        self.assertEqual(response.json()["items"][0]["status"],"waiting_seat")
        async with self.Session() as db:
            (await db.get(ProvisioningJob,standalone_id)).status="paused";await db.commit()
        response=await self.client.get("/admin/json-assets/task-history?status=paused")
        self.assertEqual([item["key"] for item in response.json()["items"]],[f"job:{standalone_id}"])
        self.assertEqual(response.json()["items"][0]["status"],"paused")

    async def test_warranty_exchange_and_rebind_are_visible_with_sanitized_events(self):
        async with self.Session() as db:
            card = RedemptionCode(code="WARRANTY-HISTORY-1", status="warranty_active", seat_type="premium")
            db.add(card)
            await db.flush()
            operation = WarrantyOperation(
                id="a" * 32, card_id=card.id, nonce="nonce-history-1", token_hash="b" * 64,
                token_encrypted="encrypted-token", kind="replace", status="completed", stage="completed",
                card_version=1, email="history@example.test", seat_type="premium", invite_phase="joined",
                old_released=True, message="换绑完成", finished_at=get_now(),
            )
            db.add(operation)
            db.add_all([
                WarrantyEvent(card_id=card.id, operation_id=operation.id, kind="member_removed",
                              detail_json=json.dumps({"message": "旧成员已解除"})),
                WarrantyEvent(card_id=card.id, operation_id=operation.id, kind="binding_committed",
                              detail_json=json.dumps({"message": "新成员已加入", "token": "do-not-return"})),
            ])
            await db.commit()
        response = await self.client.get("/admin/json-assets/task-history?type=warranty&q=history@example.test")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["key"] for item in response.json()["items"]], ["warranty:" + "a" * 32])
        item = response.json()["items"][0]
        self.assertEqual((item["operation_kind"], item["seat_type"], item["old_released"]), ("replace", "premium", True))
        detail = await self.client.get("/admin/json-assets/task-history/warranty/" + "a" * 32)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(len(detail.json()["events"]), 2)
        self.assertNotIn("do-not-return", detail.text)

    async def test_warranty_close_history_shows_subject_and_safe_card_reference(self):
        async with self.Session() as db:
            card = RedemptionCode(code="WARRANTY-CLOSE-1205", status="destroyed", seat_type="premium")
            db.add(card)
            await db.flush()
            binding = WarrantyBinding(
                card_id=card.id, slot_no=1, email="closed-member@example.test",
                seat_type="premium", state="removed",
            )
            operation = WarrantyOperation(
                id="c" * 32, card_id=card.id, nonce="nonce-history-close",
                token_hash="d" * 64, token_encrypted="encrypted-token",
                kind="close", status="completed", stage="destroyed", card_version=1,
                email=None, message="卡码已销毁，本卡授权已全部解除", finished_at=get_now(),
            )
            db.add_all([binding, operation])
            await db.flush()
            db.add_all([
                WarrantyEvent(
                    card_id=card.id, operation_id=operation.id, kind="close_requested",
                    detail_json=json.dumps({"reason": "管理员清退"}),
                ),
                WarrantyEvent(
                    card_id=card.id, operation_id=operation.id, kind="removal_visibility_confirmed",
                    detail_json=json.dumps({"binding_id": binding.id}),
                ),
                WarrantyEvent(
                    card_id=card.id, operation_id=operation.id, kind="card_destroyed",
                    detail_json="{}",
                ),
            ])
            await db.commit()

        summary = (await self.client.get("/admin/json-assets/task-history?type=warranty")).json()["items"][0]
        self.assertEqual(summary["subject_label"], "closed-member@example.test")
        self.assertTrue(summary["card_ref"].startswith("WARR"))
        self.assertNotEqual(summary["card_ref"], "WARRANTY-CLOSE-1205")

        detail = await self.client.get("/admin/json-assets/task-history/warranty/" + "c" * 32)
        self.assertEqual(detail.status_code, 200, detail.text)
        payload = detail.json()
        self.assertEqual(payload["subject_label"], "closed-member@example.test")
        self.assertTrue(any("已发起卡密清退" in event["message"] for event in payload["events"]))
        self.assertTrue(any("已核实成员已从官方列表移除" in event["message"] for event in payload["events"]))
        self.assertTrue(any("卡密已销毁" in event["message"] for event in payload["events"]))
        self.assertTrue(any(event["subject_email"] == "closed-member@example.test" for event in payload["events"]))
        self.assertNotIn("close_requested", detail.text)
        self.assertNotIn("removal_visibility_confirmed", detail.text)

    async def test_registration_and_operation_history_pagination_retains_every_event(self):
        await self.mailboxes(1)
        _,jobs=await self.batch(1)
        await self.operation(events_json=json.dumps([{"id":i,"message":f"event {i}","account_id":1} for i in range(1,452)]))
        async with self.Session() as db:
            original_events = list((await db.scalars(select(ProvisioningJobEvent.id).where(ProvisioningJobEvent.job_id == jobs[0]))).all())
            self.assertEqual(len(original_events),1)  # create_jobs records the mailbox claim.
            db.add_all([ProvisioningJobEvent(job_id=jobs[0],level="INFO",stage="register",status="processing",message=f"event {i}") for i in range(451)])
            await db.commit()
            expected_job_ids = list((await db.scalars(select(ProvisioningJobEvent.id).where(ProvisioningJobEvent.job_id == jobs[0]).order_by(ProvisioningJobEvent.id))).all())
        for suffix in (f"job/{jobs[0]}","operation/operation"):
            collected=[];before=None
            while True:
                response=await self.client.get("/admin/json-assets/task-history/"+suffix,params={"before":before} if before else {})
                self.assertEqual(response.status_code,200,response.text)
                data=response.json();collected=data["events"]+collected
                if not data["earlier_count"]:break
                before=data["events"][0]["id"]
            expected = expected_job_ids if suffix.startswith("job/") else list(range(1,452))
            self.assertEqual([item["id"] for item in collected],expected)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(ProvisioningJobEvent)),len(expected_job_ids))

    async def test_no_seat_finishes_preserves_success_and_records_failure(self):
        prior=[{"id":1,"success":True,"message":"done"}]
        oid=await self.operation(ids=[1,2],cursor=1,results_json=json.dumps(prior))
        calls=[]
        async def wait(ids,kind,event,**kwargs):
            calls.extend(ids)
            return {"success":0,"waiting":1,"details":[{"id":2,"waiting":True,"result":"等待标准席位"}]}
        with patch("app.register.join.start_join",wait):await account_operations._worker(oid)
        async with self.Session() as db:
            row=await db.get(AccountOperation,oid)
            self.assertEqual(row.status,"failed");self.assertEqual(row.cursor,2)
            outcomes = json.loads(row.results_json)
            self.assertEqual(outcomes[0], prior[0])
            self.assertEqual((outcomes[1]["id"], outcomes[1]["success"]), (2, False))
            self.assertIsNotNone(row.finished_at)
            self.assertIsNone(row.lease_expires_at)
            self.assertIn("没有可用席位", row.error_message)
        # 无席位是终态失败，不再自动重试或重新调用上游。
        self.assertEqual(calls,[2])

    async def test_no_seat_does_not_discard_another_inflight_success(self):
        oid = await self.operation("mixed-no-seat", ids=[1, 2])
        started, failed = asyncio.Event(), asyncio.Event()
        async def join(ids, kind, event, **kwargs):
            if ids[0] == 1:
                started.set()
                await failed.wait()
                await asyncio.sleep(0.05)
                return {"success": 1, "details": [{"id": 1, "result": "joined"}]}
            await started.wait()
            failed.set()
            return {"success": 0, "waiting": 1, "details": [{"id": 2, "waiting": True}]}
        with patch("app.register.join.start_join", join):
            await account_operations._worker(oid)
        async with self.Session() as db:
            row = await db.get(AccountOperation, oid)
            outcomes = {item["id"]: item for item in json.loads(row.results_json)}
            self.assertEqual(row.status, "failed")
            self.assertEqual(row.cursor, 2)
            self.assertTrue(outcomes[1]["success"])
            self.assertFalse(outcomes[2]["success"])
            self.assertIsNone(row.run_token)
            self.assertIsNone(row.lease_expires_at)

    async def test_worker_and_restart_do_not_truncate_stored_history(self):
        oid=await self.operation(events_json=json.dumps([{"id":i,"message":f"before {i}"} for i in range(1,401)]))
        async def complete(ids,kind,event,**kwargs):return {"success":1,"details":[{"id":1,"result":"joined"}]}
        with patch("app.register.join.start_join",complete):await account_operations._worker(oid)
        async with self.Session() as db:
            row=await db.get(AccountOperation,oid);events=json.loads(row.events_json)
            self.assertEqual(len(events),401);self.assertEqual(events[0]["id"],1)
            row.status="running";await db.commit()
        with patch.object(task_recovery,"AsyncSessionLocal",self.Session):await task_recovery.recover_interrupted_tasks()
        async with self.Session() as db:
            events=json.loads((await db.get(AccountOperation,oid)).events_json)
            self.assertEqual(len(events),402);self.assertEqual(events[0]["id"],1)

    async def test_retry_creates_new_id_and_excludes_successful_accounts(self):
        async with self.Session() as db:
            accounts=[RegisteredAccount(email=f"retry-{i}@example.test") for i in range(2)]
            db.add_all(accounts);await db.commit();ids=[item.id for item in accounts]
        original=await self.operation(ids=ids,status="partial_failed",cursor=2,
            results_json=json.dumps([{"id":ids[0],"success":True},{"id":ids[1],"success":False}]))
        response=await self.client.post("/admin/json-assets/task-history/operation/operation/retry",headers={"Idempotency-Key":"retry-key"})
        self.assertEqual(response.status_code,202,response.text)
        again=await self.client.post("/admin/json-assets/task-history/operation/operation/retry",headers={"Idempotency-Key":"retry-key"})
        self.assertEqual(response.json()["key"],again.json()["key"])
        async with self.Session() as db:
            rows=(await db.scalars(select(AccountOperation).order_by(AccountOperation.id))).all()
            self.assertEqual(len(rows),2);self.assertEqual(rows[0].id,original)
            self.assertEqual(rows[0].status,"partial_failed")
            self.assertEqual(json.loads(rows[1].payload_json)["account_ids"],[ids[1]])

    async def test_resume_workspace_preserves_account_credentials_and_prior_events(self):
        await self.mailboxes(1)
        batch_id,jobs=await self.batch(1)
        async with self.Session() as db:
            from app.models import ProvisioningBatch, ProvisioningMailbox
            batch=await db.get(ProvisioningBatch,batch_id);batch.goal="deliver";batch.seat_type="standard"
            job=await db.get(ProvisioningJob,jobs[0]);job.status="paused";job.stage="workspace";job.error_code="WAITING_SEAT"
            mailbox=await db.get(ProvisioningMailbox,job.mailbox_id)
            account=RegisteredAccount(email=mailbox.email_normalized,source_job_id=job.id,oauth_status="completed",
                refresh_token="original-rt",oauth_access_token="original-at",id_token="original-id",join_status="waiting_seat")
            db.add(account);await db.commit();aid=account.id
            events=list((await db.scalars(select(ProvisioningJobEvent.id).where(ProvisioningJobEvent.job_id==job.id))).all())
        detail=(await self.client.get(f"/admin/json-assets/task-history/job/{jobs[0]}")).json()
        self.assertEqual(detail["status"],"paused")
        self.assertTrue(any(action["url"].endswith("/resume-workspace") for action in detail["actions"]))
        responses=await asyncio.gather(*[self.client.post(f"/admin/json-assets/task-history/job/{jobs[0]}/resume-workspace") for _ in range(2)])
        self.assertEqual(sorted(response.status_code for response in responses),[200,409],[(response.status_code,response.text) for response in responses])
        async with self.Session() as db:
            account=await db.get(RegisteredAccount,aid);job=await db.get(ProvisioningJob,jobs[0])
            self.assertEqual((account.refresh_token,account.oauth_access_token,account.id_token),("original-rt","original-at","original-id"))
            self.assertEqual(account.source_job_id,jobs[0]);self.assertIsNone(account.asset_id)
            self.assertEqual((job.status,job.stage),("queued","workspace"))
            current=list((await db.scalars(select(ProvisioningJobEvent.id).where(ProvisioningJobEvent.job_id==job.id).order_by(ProvisioningJobEvent.id))).all())
            self.assertEqual(current[:-1],events)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RegisteredAccount)),1)
            job.status="paused";account.oauth_status="pending";await db.commit()
        response=await self.client.post(f"/admin/json-assets/task-history/job/{jobs[0]}/resume-workspace")
        self.assertEqual(response.status_code,409)

    async def test_pause_releases_only_finished_local_worker_lease(self):
        from app.register import engine
        await self.mailboxes(1)
        _,jobs=await self.batch(1)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jobs[0]);job.status="processing"
            job.lease_owner="local-worker";job.lease_expires_at=get_now()+timedelta(minutes=10)
            await db.commit()
        task=asyncio.create_task(asyncio.Event().wait())
        engine.RUNNING[jobs[0]]=task
        try:
            response=await self.client.post(f"/admin/json-assets/jobs/{jobs[0]}/pause")
            self.assertEqual(response.status_code,200,response.text);self.assertTrue(task.done())
            async with self.Session() as db:
                job=await db.get(ProvisioningJob,jobs[0])
                self.assertEqual(job.status,"paused");self.assertIsNone(job.lease_owner);self.assertIsNone(job.lease_expires_at)
        finally:
            engine.RUNNING.pop(jobs[0],None)
        # A live lease not owned by this process must not be cleared by a UI pause.
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jobs[0]);job.status="processing";job.lease_owner="other-worker"
            job.lease_expires_at=get_now()+timedelta(minutes=10);await db.commit()
        response=await self.client.post(f"/admin/json-assets/jobs/{jobs[0]}/pause")
        self.assertEqual(response.status_code,200,response.text)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jobs[0])
            self.assertEqual(job.status,"paused");self.assertEqual(job.lease_owner,"other-worker")


if __name__ == "__main__":unittest.main()
