import asyncio
import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import jwt
from fastapi import FastAPI
from sqlalchemy import select, func, update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import (Setting, ProvisioningMailbox, ProvisioningJob, ProvisioningBatch, ProvisioningSmsCharge,
                        CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent, RedemptionCode)
from app.register.models import RegisteredAccount
from app.register.service import EngineDb
from app.register import engine, join
from app.routes import register_routes, admin_json_assets, admin_transactions, redeem
from app.services import account_operations, provisioning_batches, asset_readiness, account_workbench, request_limits
from app.services.production_config import ProductionConfig, CONFIG_KEY
from app.services.encryption import encryption_service
from app.services.json_delivery import JsonDeliveryService
from app.services.chatgpt import ChatGPTService
from app.services.download_audit import DownloadResponse
from app.utils.time_utils import get_now


class WorkbenchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"test.db"
        self.engine=create_async_engine("sqlite+aiosqlite:///"+self.path.as_posix(),connect_args={"timeout":10})
        self.Session=async_sessionmaker(self.engine,expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.exec_driver_sql("PRAGMA journal_mode=WAL")
            await db.run_sync(Base.metadata.create_all)
        self.patches=[patch(module+".AsyncSessionLocal",self.Session) for module in
            ("app.database","app.register.service","app.register.engine","app.register.join","app.services.account_operations",
             "app.services.provisioning_batches","app.services.asset_readiness","app.services.redemption_queue")]
        self.wake=AsyncMock()
        self.patches.extend([patch.object(engine,"tick",self.wake),patch.object(account_operations,"tick",AsyncMock())])
        for item in self.patches:item.start()
        self.app=FastAPI()
        self.app.add_middleware(SessionMiddleware,secret_key="workbench-offline-tests")
        self.app.include_router(register_routes.router)
        self.app.include_router(admin_json_assets.router,prefix="/admin")
        self.app.include_router(admin_transactions.router,prefix="/admin")
        self.app.include_router(redeem.router)
        async def db_dependency():
            async with self.Session() as db:yield db
        self.app.dependency_overrides[get_db]=db_dependency
        self.app.dependency_overrides[require_super_admin_session]=lambda:{"principal_id":1,"username":"fixture-admin","role":"super_admin"}
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app,client=("198.51.100.10",12345)),base_url="http://testserver")
        request_limits._windows.clear()
        self.n=0
        await self.config()

    async def asyncTearDown(self):
        from app.services import redemption_queue
        await redemption_queue.shutdown()
        await account_operations.shutdown()
        await engine.shutdown()
        await self.client.aclose()
        for item in reversed(self.patches):item.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def config(self,**changes):
        cfg=ProductionConfig(**{"executor":"browser",**changes})
        async with self.Session() as db:
            row=await db.scalar(select(Setting).where(Setting.key==CONFIG_KEY))
            if row is None:row=Setting(key=CONFIG_KEY)
            row.value=encryption_service.encrypt_token(cfg.model_dump_json())
            db.add(row)
            await db.commit()
        return cfg

    async def mailboxes(self,count,*,duplicate=False):
        self.n+=1
        async with self.Session() as db:
            rows=[ProvisioningMailbox(email_normalized=f"m-{self.n}-{0 if duplicate else i}@example.test",batch_id="FIXTURE",
                verification_url_encrypted=encryption_service.encrypt_token("https://mail.example.test/otp"),
                source_fingerprint=f"mail-{self.n}-{i}",status="pending") for i in range(count)]
            db.add_all(rows)
            await db.commit()
            return [row.id for row in rows]

    async def batch(self,quantity=1,**options):
        self.n+=1
        async with self.Session() as db:
            batch=await provisioning_batches.create_batch(db,{"quantity":quantity,**options},f"request-{self.n}")
            return batch.id,(await db.scalars(select(ProvisioningJob.id).where(ProvisioningJob.execution_batch_id==batch.id).order_by(ProvisioningJob.id))).all()

    def token(self,email="asset@example.test"):
        return jwt.encode({"email":email,"exp":int(time.time())+3600,"https://api.openai.com/profile":{"email":email}},
            "workbench-test-signing-key-not-production",algorithm="HS256")

    async def asset(self,*,status="ready",email="asset@example.test",delivery=False):
        self.n+=1
        payload={"email":email,"access_token":self.token(email),"refresh_token":f"fixture-refresh-{self.n}",
            "id_token":self.token(email),"workspace_type":"standard","account_id":"workspace","plan_type":"team"}
        async with self.Session() as db:
            svc=JsonDeliveryService()
            asset=await svc.create_asset(db,email=email,payload=payload,seat_type="standard",workspace_account_id="workspace")
            asset.status=status
            token=record_id=code_id=None
            if delivery:
                code=RedemptionCode(code=f"DOWNLOAD-{self.n}",status="unused",delivery_mode_snapshot="json",seat_type="standard")
                db.add(code)
                await db.flush()
                await svc.reserve_asset(db,code)
                result=await svc.prepare_delivery(db,code)
                token,record_id,code_id=result["token"],result["record"].id,code.id
            await db.commit()
            return asset.id,payload,token,record_id,code_id

    async def test_create_auto_claims_mailboxes_and_wakes_once(self):
        await self.mailboxes(3)
        payload={"quantity":2,"mode":"parallel","concurrency":2,"start_interval":7,"goal":"authorize","proxy_mode":"direct","sms_platform":"disabled"}
        first=await self.client.post("/admin/json-assets/jobs",json=payload,headers={"Idempotency-Key":"same-click"})
        self.assertEqual(first.status_code,200,first.text)
        self.wake.assert_awaited_once()
        again=await self.client.post("/admin/json-assets/jobs",json=payload,headers={"Idempotency-Key":"same-click"})
        self.assertEqual(first.json()["batch_id"],again.json()["batch_id"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(ProvisioningJob.id))),2)
            self.assertEqual(await db.scalar(select(func.count(ProvisioningMailbox.id)).where(ProvisioningMailbox.status=="pending")),1)

    async def test_duplicate_email_sources_are_not_two_available_accounts(self):
        await self.mailboxes(2,duplicate=True)
        async with self.Session() as db:
            available=(await db.scalars(JsonDeliveryService.available_mailboxes())).all()
            self.assertEqual(len(available),1)
        await self.batch()
        async with self.Session() as db:
            self.assertEqual((await db.scalars(JsonDeliveryService.available_mailboxes())).all(),[])

    async def test_serial_and_parallel_dispatch_limits_and_interval(self):
        await self.mailboxes(4)
        batch,ids=await self.batch(3,mode="parallel",concurrency=2,start_interval=60)
        service=EngineDb()
        self.assertTrue(await service.lease_job(ids[0],"one"))
        self.assertFalse(await service.lease_job(ids[1],"two"))
        async with self.Session() as db:
            await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==batch).values(next_dispatch_at=get_now()-timedelta(seconds=1)))
            await db.commit()
        self.assertTrue(await service.lease_job(ids[1],"two"))
        async with self.Session() as db:
            await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==batch).values(next_dispatch_at=None))
            await db.commit()
        self.assertFalse(await service.lease_job(ids[2],"three"))
        other,other_ids=await self.batch(1,mode="serial",concurrency=8)
        self.assertIn(other_ids[0],[item["job_id"] for item in await service.pick_queued_jobs(20)])
        async with self.Session() as db:self.assertEqual((await db.get(ProvisioningBatch,other)).concurrency,1)

    async def test_pause_resume_cancel_preserves_started_mailboxes(self):
        mailbox_ids=await self.mailboxes(2)
        batch,ids=await self.batch(2)
        async with self.Session() as db:await provisioning_batches.control_batch(db,batch,"pause")
        self.assertEqual(await EngineDb().pick_queued_jobs(),[])
        async with self.Session() as db:await provisioning_batches.control_batch(db,batch,"resume")
        self.assertTrue(await EngineDb().lease_job(ids[0],"one"))
        async with self.Session() as db:await provisioning_batches.control_batch(db,batch,"cancel")
        async with self.Session() as db:
            started=await db.get(ProvisioningJob,ids[0])
            cancelled=await db.get(ProvisioningJob,ids[1])
            self.assertEqual((started.status,started.mailbox_id),("processing",mailbox_ids[0]))
            self.assertEqual((cancelled.status,cancelled.error_code,cancelled.attempt_count,cancelled.mailbox_id),
                ("paused","BATCH_CANCELLED",0,mailbox_ids[1]))
            mailboxes=(await db.scalars(select(ProvisioningMailbox).where(ProvisioningMailbox.id.in_(mailbox_ids)))).all()
            self.assertEqual({row.id for row in mailboxes},set(mailbox_ids))
            self.assertEqual((await db.get(ProvisioningMailbox,cancelled.mailbox_id)).status,"pending")
            # Cancellation retains the paused task and its source. That source
            # cannot enter another batch while the retained task still owns it.
            self.assertEqual((await db.scalars(JsonDeliveryService.available_mailboxes())).all(),[])
            self.assertEqual(await db.scalar(select(func.count(ProvisioningJob.id))),2)
        self.assertEqual(await EngineDb().pick_queued_jobs(),[])

    async def test_batch_snapshot_is_unchanged_after_default_changes(self):
        await self.mailboxes(1)
        _,ids=await self.batch(mode="parallel",concurrency=2)
        await self.config(concurrency=9)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,ids[0])
            snapshot=ProductionConfig.model_validate_json(encryption_service.decrypt_token(job.runtime_config_encrypted))
            self.assertEqual(snapshot.concurrency,2)

    async def test_deliver_can_queue_without_manually_configured_workspace_pool(self):
        await self.mailboxes(1)
        response=await self.client.post("/admin/json-assets/jobs",json={"quantity":1,"goal":"deliver"})
        self.assertEqual(response.status_code,200)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(ProvisioningJob.id))),1)
            self.assertEqual((await db.scalar(select(ProvisioningJob))).status,"queued")
            self.assertEqual(len((await db.scalars(JsonDeliveryService.available_mailboxes())).all()),0)

    async def test_sms_budget_hold_blocks_extra_rent_and_refunds_once(self):
        await self.config(sms_platform="smsbower",sms_api_key="fixture-key",sms_service="dr",sms_country="52",sms_max_price=1,sms_budget=1.5)
        await self.mailboxes(2)
        bid,ids=await self.batch(2,mode="parallel",concurrency=2)
        self.assertTrue(await EngineDb().lease_job(ids[0],"one"))
        self.assertTrue(await EngineDb().lease_job(ids[1],"two"))
        first=provisioning_batches.SmsBudget({"job_id":ids[0],"attempt_count":1,"execution_batch_id":bid})
        second=provisioning_batches.SmsBudget({"job_id":ids[1],"attempt_count":1,"execution_batch_id":bid})
        await first.reserve(1)
        with self.assertRaises(Exception):await second.reserve(1)
        await first.update("refunded")
        await first.update("refunded")
        await second.reserve(1)
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningBatch,bid)).sms_allocated_units,10000)
            self.assertEqual(await db.scalar(select(func.count(ProvisioningSmsCharge.id))),2)

    async def test_workbench_merges_account_and_source_job_without_duplicates(self):
        mids=await self.mailboxes(2)
        _,ids=await self.batch(2)
        async with self.Session() as db:
            mailbox=await db.get(ProvisioningMailbox,mids[0])
            db.add(RegisteredAccount(email=mailbox.email_normalized,source_job_id=ids[0],access_token="fixture",oauth_status="pending"))
            await db.commit()
        response=await self.client.get("/admin/json-assets/workbench")
        self.assertEqual(response.status_code,200,response.text)
        result=response.json()
        self.assertEqual(result["json_total"],2)
        self.assertEqual({row["kind"] for row in result["json_accounts"]},{"account","job"})
        self.assertNotIn('"access_token":"fixture"',response.text)

    async def test_unmatched_quarantined_import_is_visible_in_workbench(self):
        aid,*_=await self.asset(status="quarantined")
        async with self.Session() as db:result=await account_workbench.page(db,status="attention")
        self.assertEqual(result["json_accounts"][0]["asset_id"],aid)

    async def test_download_counts_sent_and_denied_and_ignores_forwarded_ip(self):
        aid,payload,token,rid,_=await self.asset(delivery=True)
        preview=(await self.client.get(f"/redeem/delivery/{token}",headers={"Accept":"application/json"})).json()
        first=await self.client.post(f"/redeem/delivery/{token}",json={"confirmation_token":preview["confirmation_token"],"accepted":True},headers={"X-Forwarded-For":"203.0.113.99","User-Agent":"Workbench-QA"})
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(first.json()["accounts"][0]["credentials"]["email"],payload["email"])
        self.assertIn("no-store",first.headers["cache-control"])
        self.assertEqual((await self.client.post(f"/redeem/delivery/{token}",json={})).status_code,409)
        response=await self.client.get(f"/admin/deliveries/{rid}/downloads")
        self.assertEqual(response.status_code,200,response.text)
        rows=response.json()["rows"]
        self.assertEqual([row["outcome"] for row in rows],["denied","sent"])
        self.assertEqual(rows[1]["ip"],"198.51.100.10")
        self.assertEqual(rows[1]["bytes_returned"],len(first.content))
        import hashlib
        self.assertEqual(rows[1]["content_sha256"],hashlib.sha256(first.content).hexdigest())
        self.assertNotIn(token,response.text)
        self.assertNotIn(payload["refresh_token"],response.text)

    async def test_concurrent_download_counts_each_separately_confirmed_response(self):
        _,_,token,rid,_=await self.asset(delivery=True)
        previews=[(await self.client.get(f"/redeem/delivery/{token}",headers={"Accept":"application/json"})).json() for _ in range(2)]
        responses=await asyncio.gather(*[self.client.post(f"/redeem/delivery/{token}",json={"accepted":True,"confirmation_token":p["confirmation_token"]}) for p in previews])
        self.assertEqual(sorted(item.status_code for item in responses),[200,200])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(CredentialDownloadEvent.id)).where(CredentialDownloadEvent.delivery_id==rid,CredentialDownloadEvent.outcome=="sent")),2)

    async def test_failed_response_is_not_counted_as_sent(self):
        aid,_,_,rid,_=await self.asset(delivery=True)
        async with self.Session() as db:
            event=CredentialDownloadEvent(delivery_id=rid,asset_id=aid,outcome="prepared",http_status=200)
            db.add(event)
            await db.commit()
            eid=event.id
        response=DownloadResponse(bind=self.engine,event_id=eid,content=b"fixture")
        async def send(message):raise OSError("disconnected")
        with self.assertRaises(OSError):await response({"type":"http"},AsyncMock(),send)
        async with self.Session() as db:self.assertEqual((await db.get(CredentialDownloadEvent,eid)).outcome,"failed")

    async def test_download_log_is_admin_only_and_invalid_tokens_do_not_fill_it(self):
        _,_,_,rid,_=await self.asset(delivery=True)
        self.assertEqual((await self.client.get("/redeem/delivery/not-a-real-token")).status_code,404)
        self.app.dependency_overrides.pop(require_super_admin_session)
        self.assertIn((await self.client.get(f"/admin/deliveries/{rid}/downloads")).status_code,{401,403})
        async with self.Session() as db:self.assertEqual(await db.scalar(select(func.count(CredentialDownloadEvent.id))),0)

    async def test_ready_import_requires_live_rt_and_seat_checks(self):
        aid,_,*_=await self.asset(status="quarantined")
        response={"success":True,"access_token":self.token(),"refresh_token":"rotated-fixture","id_token":self.token()}
        with patch.object(ChatGPTService,"refresh_access_token_with_refresh_token",AsyncMock(return_value=response)),patch.object(ChatGPTService,"close",AsyncMock()),patch.object(asset_readiness,"resolve_import",AsyncMock(return_value=("asset@example.test","standard","workspace","provider"))) as check:
            result=await asset_readiness.verify_assets([aid])
        self.assertEqual(result["success"],1,result)
        self.assertTrue(check.call_args.kwargs["require_live"])
        async with self.Session() as db:
            asset=await db.get(CredentialAsset,aid)
            self.assertEqual(asset.status,"ready")
            self.assertNotIn("rotated-fixture",asset.payload_encrypted)
            self.assertIsNotNone(asset.last_validated_at)

    async def test_invalid_rt_remains_quarantined(self):
        aid,_,*_=await self.asset(status="quarantined")
        with patch.object(ChatGPTService,"refresh_access_token_with_refresh_token",AsyncMock(return_value={"success":False})),patch.object(ChatGPTService,"close",AsyncMock()):
            self.assertEqual((await asset_readiness.verify_assets([aid]))["failed"],1)
        async with self.Session() as db:self.assertEqual((await db.get(CredentialAsset,aid)).status,"quarantined")

    async def test_pipeline_failure_after_registration_never_reregisters(self):
        await self.mailboxes(1)
        bid,ids=await self.batch()
        async with self.Session() as db:
            await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id==bid).values(goal="deliver",seat_type="standard"))
            await db.commit()
        service=EngineDb("worker")
        job=(await service.pick_queued_jobs())[0]
        await service.lease_job(ids[0],"worker")
        job.update(lease_owner="worker",attempt_count=1)
        tokens={"email":job["email"],"access_token":"web-fixture","session_token":"session-fixture","oauth_status":"completed",
            "oauth_access_token":"oauth-fixture","refresh_token":"refresh-fixture","id_token":"id-fixture"}
        with patch.object(engine.BrowserEngine,"register",AsyncMock(return_value=tokens)) as register, \
             patch("app.register.protocol_oauth.run_protocol_oauth",AsyncMock(return_value=tokens)) as oauth, \
             patch.object(join,"start_join",AsyncMock(side_effect=RuntimeError("fixture failure"))) as start_join:
            await engine._run_job(job)
            register.assert_awaited_once()
            oauth.assert_awaited_once()
            start_join.assert_awaited_once()
        async with self.Session() as db:
            row=await db.get(ProvisioningJob,ids[0])
            self.assertEqual((row.status,row.error_code),("manual_required","WORKSPACE_PENDING"))
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))),1)
            account=await db.scalar(select(RegisteredAccount).where(RegisteredAccount.source_job_id==row.id))
            account_id=account.id
            self.assertEqual((account.access_token,account.refresh_token),("web-fixture","refresh-fixture"))
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))),0)
        self.assertEqual(await service.pick_queued_jobs(),[])
        # An explicit retry must resume that same saved account, even when the
        # first workspace attempt ended unexpectedly and required verification.
        async with self.Session() as db:
            row=await db.get(ProvisioningJob,ids[0])
            row.status,row.next_retry_at="retryable_failed",None
            await db.commit()
        job=(await service.pick_queued_jobs())[0]
        self.assertTrue(await service.lease_job(ids[0],"worker"))
        job.update(lease_owner="worker",attempt_count=2)
        with patch.object(engine.BrowserEngine,"register",AsyncMock()) as register, \
             patch("app.register.protocol_oauth.run_protocol_oauth",AsyncMock()) as oauth, \
             patch.object(join,"start_join",AsyncMock(side_effect=RuntimeError("fixture failure"))) as start_join:
            await engine._run_job(job)
            register.assert_not_awaited()
            oauth.assert_not_awaited()
            self.assertEqual(start_join.call_args.args,([account_id],"standard"))
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))),1)
            self.assertEqual((await db.get(RegisteredAccount,account_id)).refresh_token,"refresh-fixture")
            self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))),0)

    async def test_cancelled_batch_cannot_be_restarted_through_legacy_routes(self):
        await self.mailboxes(1)
        bid,ids=await self.batch()
        async with self.Session() as db:await provisioning_batches.control_batch(db,bid,"cancel")
        for action in ("start","retry"):
            self.assertEqual((await self.client.post(f"/admin/json-assets/jobs/{ids[0]}/{action}")).status_code,409)

    async def test_nested_token_rotation_is_saved_for_download_consumers(self):
        aid,payload,*_=await self.asset(status="quarantined")
        from app.services.json_delivery import encrypt_payload,decrypt_payload
        payload["tokens"]={name:payload[name] for name in ("access_token","refresh_token","id_token")}
        async with self.Session() as db:
            await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid).values(payload_encrypted=encrypt_payload(payload)))
            await db.commit()
        fresh={"success":True,"access_token":self.token(),"refresh_token":"rotated-nested-fixture","id_token":self.token()}
        with patch.object(ChatGPTService,"refresh_access_token_with_refresh_token",AsyncMock(return_value=fresh)),patch.object(ChatGPTService,"close",AsyncMock()),patch.object(asset_readiness,"resolve_import",AsyncMock(return_value=("asset@example.test","standard","workspace","provider"))):
            self.assertEqual((await asset_readiness.verify_assets([aid]))["success"],1)
        async with self.Session() as db:
            clean=decrypt_payload((await db.get(CredentialAsset,aid)).payload_encrypted)
            self.assertEqual(clean["tokens"]["refresh_token"],"rotated-nested-fixture")

    async def test_source_access_token_from_other_account_is_not_sellable(self):
        aid,payload,*_=await self.asset(status="quarantined")
        from app.services.json_delivery import encrypt_payload
        payload["access_token"]=self.token("other@example.test")
        async with self.Session() as db:
            await db.execute(update(CredentialAsset).where(CredentialAsset.id==aid).values(payload_encrypted=encrypt_payload(payload)))
            await db.commit()
        fresh={"success":True,"access_token":self.token(),"refresh_token":"rotated-fixture","id_token":self.token()}
        with patch.object(ChatGPTService,"refresh_access_token_with_refresh_token",AsyncMock(return_value=fresh)),patch.object(ChatGPTService,"close",AsyncMock()):
            self.assertEqual((await asset_readiness.verify_assets([aid]))["failed"],1)
        async with self.Session() as db:self.assertEqual((await db.get(CredentialAsset,aid)).status,"quarantined")

    async def test_executor_disabled_does_not_claim_sources(self):
        await self.mailboxes(1)
        await self.config(executor="unconfigured")
        self.assertEqual((await self.client.post("/admin/json-assets/jobs",json={"quantity":1})).status_code,422)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(ProvisioningJob.id))),0)

    async def test_oauth_retry_retains_account_and_keeps_other_queued_work_dispatchable(self):
        await self.mailboxes(2)
        bid,ids=await self.batch(2)
        service=EngineDb("worker")
        job=(await service.pick_queued_jobs())[0]
        await service.lease_job(ids[0],"worker")
        job.update(lease_owner="worker",attempt_count=1)
        tokens={"email":job["email"],"access_token":"fixture","oauth_status":"pending","oauth_error_code":"SMS_UNAVAILABLE"}
        with patch.object(engine.BrowserEngine,"register",AsyncMock(return_value=tokens)), \
             patch("app.register.protocol_oauth.run_protocol_oauth",AsyncMock(return_value={
                 "oauth_status":"pending","oauth_error":"temporary authorization unavailable"})):
            await engine._run_job(job)
        async with self.Session() as db:
            batch=await db.get(ProvisioningBatch,bid)
            self.assertEqual(batch.state,"active")
            self.assertIn("temporary authorization unavailable",batch.pause_reason)
            first=await db.get(ProvisioningJob,ids[0])
            self.assertEqual((first.status,first.error_code),("retryable_failed","OAUTH_PENDING"))
            self.assertIsNone(first.finished_at)
            self.assertIsNotNone(first.next_retry_at)
            self.assertEqual((await db.get(ProvisioningJob,ids[1])).status,"queued")
            self.assertEqual(await db.scalar(select(func.count(RegisteredAccount.id))),1)
            account=await db.scalar(select(RegisteredAccount).where(RegisteredAccount.source_job_id==ids[0]))
            self.assertEqual(account.access_token,"fixture")
        self.assertEqual([item["job_id"] for item in await service.pick_queued_jobs()],[ids[1]])

    async def test_existing_imported_account_is_not_an_unused_mailbox(self):
        mids=await self.mailboxes(1)
        async with self.Session() as db:email=(await db.get(ProvisioningMailbox,mids[0])).email_normalized
        await self.asset(email=email,status="quarantined")
        async with self.Session() as db:self.assertEqual((await db.scalars(JsonDeliveryService.available_mailboxes())).all(),[])

    async def test_historical_downloads_are_not_fabricated(self):
        _,_,_,rid,_=await self.asset(delivery=True)
        async with self.Session() as db:
            await db.execute(update(CredentialDeliveryRecord).where(CredentialDeliveryRecord.id==rid).values(delivery_token_consumed_at=get_now(),status="delivered"))
            await db.commit()
        result=(await self.client.get(f"/admin/deliveries/{rid}/downloads")).json()
        self.assertTrue(result["historical_details_missing"])
        self.assertEqual(result["rows"],[])
