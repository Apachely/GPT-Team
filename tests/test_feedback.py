import asyncio
import hashlib
import json
import threading
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

from fastapi import HTTPException
from sqlalchemy import select,func
from starlette.requests import Request

import test_workbench as fixtures
from redemption_fixtures import verify_card
from app.models import CustomerActionReceipt,CredentialDeliveryRecord,CredentialDownloadEvent,CredentialAsset,RedemptionCode,Account,AgentOrder,WalletLedger,WarrantyTicket,Team
from app.register import refresh
from app.register.browser import BrowserEngine,BrowserError
from app.register.models import RefreshJob,AccountOperation
from app.routes import redeem,admin_sms_catalog
from app.services import customer_confirmation as confirmation,admin_notifications,sms_catalog
from app.services.production_config import load_config,public_config
from app.services.json_delivery import encrypt_payload
from app.services.task_stream import snapshot_stream
from app.services.turnstile import TurnstileVerification
from app.utils.time_utils import get_now


class FeedbackTests(unittest.IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config
    asset=fixtures.WorkbenchTests.asset
    token=fixtures.WorkbenchTests.token
    asyncTearDown=fixtures.WorkbenchTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        self.app.include_router(admin_sms_catalog.router)
        p=patch.object(refresh,"AsyncSessionLocal",self.Session);p.start();self.patches.append(p)

    async def preview(self,token,repair=False):
        path=("/refresh/download/" if repair else "/redeem/delivery/")+token
        result=await self.client.get(path,headers={"Accept":"application/json"})
        self.assertEqual(result.status_code,200,result.text)
        return result.json()

    async def test_get_download_never_consumes_or_counts(self):
        _,_,token,rid,_=await self.asset(delivery=True)
        value=await self.preview(token)
        self.assertEqual(value["subject"]["email"],"asset@example.test")
        async with self.Session() as db:
            self.assertIsNone((await db.get(CredentialDeliveryRecord,rid)).delivery_token_consumed_at)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent)),0)

    async def test_download_requires_acceptance_and_bound_file(self):
        aid,payload,token,_,_=await self.asset(delivery=True)
        value=await self.preview(token)
        path="/redeem/delivery/"+token
        self.assertEqual((await self.client.post(path,json={})).status_code,409)
        self.assertEqual((await self.client.post(path,json={"confirmation_token":value["confirmation_token"],"accepted":False})).status_code,409)
        async with self.Session() as db:
            asset=await db.get(CredentialAsset,aid);asset.payload_encrypted=encrypt_payload({**payload,"revision":2});await db.commit()
        self.assertEqual((await self.client.post(path,json={"confirmation_token":value["confirmation_token"],"accepted":True})).status_code,409)

    async def test_download_cannot_use_another_assets_confirmation(self):
        _,_,first,_,_=await self.asset(delivery=True)
        _,_,second,_,_=await self.asset(delivery=True,email="other@example.test")
        value=await self.preview(first)
        result=await self.client.post("/redeem/delivery/"+second,json={"accepted":True,"confirmation_token":value["confirmation_token"]})
        self.assertEqual(result.status_code,409)

    async def test_confirmation_notice_version_change_invalidates_ticket(self):
        _,_,token,_,_=await self.asset(delivery=True)
        value=await self.preview(token)
        with patch.object(confirmation,"notice",return_value=["updated notice"]):
            response=await self.client.post("/redeem/delivery/"+token,json={"accepted":True,"confirmation_token":value["confirmation_token"]})
        self.assertEqual(response.status_code,409)
        with patch.object(confirmation,"VERSION","next-version"):
            response=await self.client.post("/redeem/delivery/"+token,json={"accepted":True,"confirmation_token":value["confirmation_token"]})
        self.assertEqual(response.status_code,409)

    async def test_json_redemption_preview_identifies_reserved_account(self):
        aid,*_=await self.asset()
        from app.services.json_delivery import JsonDeliveryService
        async with self.Session() as db:
            code=RedemptionCode(code="RESERVED-CONFIRM",status="unused",delivery_mode_snapshot="json",seat_type="standard")
            db.add(code);await db.flush();await JsonDeliveryService().reserve_asset(db,code);await db.commit()
        verified = await verify_card(self.client, self.Session, "RESERVED-CONFIRM")
        self.assertEqual(verified.status_code, 200, verified.text)
        response=await self.client.post('/redeem/confirmation',json={'code':'RESERVED-CONFIRM'})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['subject']['asset_id'],aid)
        self.assertEqual(response.json()['subject']['email'],'asset@example.test')
        self.assertIn('asset@example.test',response.json()['notice'][0])

    async def test_confirmation_is_single_use_and_expirable(self):
        _,_,token,_,_=await self.asset(delivery=True)
        data=await self.preview(token)
        req=Request({"type":"http","headers":[],"client":("198.51.100.9",1)})
        async with self.Session() as db:
            with patch('itsdangerous.timed.TimestampSigner.get_timestamp',return_value=1):old=confirmation.preview(data["subject"])
            with self.assertRaises(HTTPException):await confirmation.accept(db,req,data["subject"],old["confirmation_token"],True)
            rid=await confirmation.accept(db,req,data["subject"],data["confirmation_token"],True)
            with self.assertRaises(HTTPException):await confirmation.accept(db,req,data["subject"],data["confirmation_token"],True)
            row=await db.get(CustomerActionReceipt,rid)
            self.assertEqual(row.ip_address,"198.51.100.9")
            self.assertEqual(row.notice_text,"\n".join(data["notice"]))

    async def test_repair_download_has_confirmation_and_same_audit(self):
        aid,_,token,rid,_=await self.asset(delivery=True)
        first=await self.preview(token)
        await self.client.post("/redeem/delivery/"+token,json={"accepted":True,"confirmation_token":first["confirmation_token"]})
        async with self.Session() as db:
            job=RefreshJob(task_uuid="repair-fixture",asset_id=aid,status="completed",email_masked="a***@example.test",ip_hash="public")
            db.add(job);await db.flush();rt=refresh._download_token(job);job.download_token_hash=refresh._hash(rt);job.download_token_expires_at=get_now()+timedelta(hours=1);await db.commit()
        data=await self.preview(rt,True)
        result=await self.client.post("/refresh/download/"+rt,json={"accepted":True,"confirmation_token":data["confirmation_token"]})
        self.assertEqual(result.status_code,200,result.text)
        async with self.Session() as db:
            events=(await db.scalars(select(CredentialDownloadEvent).where(CredentialDownloadEvent.delivery_id==rid))).all()
            self.assertEqual([r.source for r in events],["redemption","repair"])
            self.assertTrue(all(r.outcome=="sent" for r in events))
            receipt=await db.get(CustomerActionReceipt,events[-1].receipt_id)
            self.assertEqual(receipt.content_sha256,hashlib.sha256(result.content).hexdigest())

    async def test_reissue_invalidates_old_link_and_keeps_history(self):
        _,_,token,rid,_=await self.asset(delivery=True)
        data=await self.preview(token)
        await self.client.post("/redeem/delivery/"+token,json={"accepted":True,"confirmation_token":data["confirmation_token"]})
        response=await self.client.post(f"/admin/deliveries/{rid}/reissue",json={"reason":"User lost the original download"})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual((await self.client.get("/redeem/delivery/"+token,headers={"Accept":"application/json"})).status_code,404)
        async with self.Session() as db:self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent)),1)

    async def test_redeem_blocks_direct_call_without_confirmation(self):
        async with self.Session() as db:
            db.add(RedemptionCode(code="INVITE-FIXTURE",status="unused"));await db.commit()
        with patch.object(redeem.turnstile_service,"verify",AsyncMock(return_value=TurnstileVerification(True))),patch.object(redeem.redeem_flow_service,"redeem_and_join_team",AsyncMock()) as business:
            response=await self.client.post('/redeem/confirm',json={"code":"INVITE-FIXTURE","email":"user@example.com"})
            self.assertEqual(response.status_code,409);business.assert_not_awaited()

    async def test_redeem_confirmation_binds_email_and_records_success(self):
        async with self.Session() as db:
            db.add(Team(id=1, email="owner@example.com", access_token_encrypted="fixture",
                        account_id="feedback-workspace", team_name="Synthetic feedback team",
                        status="active", pool_type="normal"))
            db.add(RedemptionCode(code="INVITE-FIXTURE",status="unused"));await db.commit()
        body={"code":"INVITE-FIXTURE","email":"user@example.com"}
        verified = await verify_card(self.client, self.Session, body["code"])
        self.assertEqual(verified.status_code, 200, verified.text)
        result=await self.client.post('/redeem/confirmation',json=body)
        self.assertEqual(result.status_code,200,result.text)
        token=result.json()["confirmation_token"]
        with patch.object(redeem.redeem_flow_service,"select_team_auto",AsyncMock(return_value={"success":True,"team_id":1})), \
             patch.object(redeem.turnstile_service,"verify",AsyncMock(return_value=TurnstileVerification(True))),patch.object(redeem.redeem_flow_service,"redeem_and_join_team",AsyncMock(return_value={"success":True,"message":"done"})) as business:
            bad=await self.client.post('/redeem/confirm',json={**body,"email":"wrong@example.com","accepted":True,"confirmation_token":token})
            self.assertEqual(bad.status_code,409);business.assert_not_awaited()
            good=await self.client.post('/redeem/confirm',json={**body,"accepted":True,"confirmation_token":token})
            self.assertEqual(good.status_code,202,good.text)
            from app.services import redemption_queue
            token=good.json()['task_token']
            for _ in range(100):
                task=await redemption_queue.get_status(token)
                if task['status'] in {'completed','failed','needs_review'}:break
                await asyncio.sleep(0.02)
            self.assertEqual(task['status'],'completed',task)
            business.assert_awaited_once()
        async with self.Session() as db:self.assertEqual((await db.scalar(select(CustomerActionReceipt))).outcome,"succeeded")

    async def test_completed_operation_stream_finishes_and_resumes_without_duplicates(self):
        async with self.Session() as db:
            db.add(AccountOperation(operation_uuid="stream-fixture",operation="join",payload_json="{}",status="completed",total=1,cursor=1,created_by=1,idempotency_key="stream",request_fingerprint="test",events_json='[{"id":1,"message":"done"}]'));await db.commit()
        first=await self.client.get('/admin/json-assets/account-operations/stream-fixture/events')
        self.assertEqual(first.status_code,200,first.text)
        self.assertIn('text/event-stream',first.headers['content-type']);self.assertIn('event: done',first.text)
        revision=next(line[4:] for line in first.text.splitlines() if line.startswith('id: '))
        second=await self.client.get('/admin/json-assets/account-operations/stream-fixture/events',headers={'Last-Event-ID':revision})
        self.assertNotIn('event: snapshot',second.text);self.assertIn('event: done',second.text)

    async def test_repair_stream_requires_proof(self):
        self.assertEqual((await self.client.get('/refresh/events/does-not-exist')).status_code,404)

    async def test_notifications_mark_read_is_per_admin_and_handles_all(self):
        async with self.Session() as db:
            db.add(WarrantyTicket(reason="fixture problem",status="pending"));await db.commit()
            first=await admin_notifications.page(db,1);self.assertEqual(first['unread_count'],1)
            await admin_notifications.mark_read(db,1,[first['items'][0]['key']])
            self.assertEqual((await admin_notifications.page(db,1))['unread_count'],0)
            self.assertEqual((await admin_notifications.page(db,2))['unread_count'],1)
            await admin_notifications.mark_read(db,2)
            self.assertEqual((await admin_notifications.page(db,2))['unread_count'],0)
            db.add(WarrantyTicket(reason="new problem",status="pending"));await db.commit()
            self.assertEqual((await admin_notifications.page(db,1))['unread_count'],1)

    async def test_notification_snapshot_is_bounded_read_only_json(self):
        async with self.Session() as db:
            db.add(WarrantyTicket(reason="snapshot fixture",status="pending"));await db.commit()
        first=await self.client.get('/admin/notifications')
        self.assertEqual(first.status_code,200)
        self.assertIn('application/json',first.headers['content-type'])
        self.assertIn('no-store',first.headers['cache-control'])
        self.assertEqual(first.json()['unread_count'],1)
        second=await self.client.get('/admin/notifications?unread=false')
        self.assertEqual(second.json()['unread_count'],1)
        self.assertEqual((await self.client.get('/admin/notifications?page=0')).status_code,422)

    async def test_sms_apply_uses_saved_key_and_real_quote(self):
        async with self.Session() as db:
            cfg,raw=await sms_catalog.load_config(db,'smsbower')
            profile=await sms_catalog.save_config(db,'smsbower',{'revision':sms_catalog.revision(raw),'api_key':'fixture-sms-key','service':'dr'})
            runtime,rraw=await load_config(db)
        body={'runtime_revision':public_config(runtime,rraw)['revision'],'catalog_revision':profile['revision'],'service':'dr','country':'52','max_price':0.15,'budget':1,'timeout':75,'reuse_phone':True,'reuse_max':2}
        with patch.object(sms_catalog,'vendor_request',AsyncMock(return_value={'52':{'dr':{'cost':0.12,'count':10}}})) as vendor:
            response=await self.client.post('/console-api/sms/smsbower/apply',json=body)
        self.assertEqual(response.status_code,200,response.text)
        self.assertNotIn('fixture-sms-key',response.text)
        async with self.Session() as db:
            actual,_=await load_config(db)
            self.assertEqual(actual.sms_api_key,'fixture-sms-key');self.assertEqual(actual.sms_country,'52')
            self.assertTrue(actual.sms_reuse_phone);self.assertEqual(actual.sms_timeout,75)
        self.assertEqual(vendor.await_args.args[2],'getPrices')
        body['runtime_revision']=response.json()['runtime']['revision'];body['budget']=0.01
        with patch.object(sms_catalog,'vendor_request',AsyncMock(return_value={'52':{'dr':{'cost':0.12,'count':10}}})):
            invalid=await self.client.post('/console-api/sms/smsbower/apply',json=body)
        self.assertEqual(invalid.status_code,422)
        self.assertNotIn('fixture-sms-key',invalid.text)

    async def test_sms_callbacks_use_same_thread_and_release_reentrant_lock(self):
        engine=BrowserEngine();lock=threading.RLock();threads=[]
        await engine._sms_call(lambda:(threads.append(threading.get_ident()),lock.acquire()))
        await engine._sms_call(lambda:(threads.append(threading.get_ident()),lock.release()))
        self.assertEqual(threads[0],threads[1]);engine._close_sms_executor()
        self.assertTrue(lock.acquire(timeout=0.1));lock.release()

    async def test_home_failure_identifies_pre_oauth_step(self):
        events=[];engine=BrowserEngine(event=events.append)
        with self.assertRaises(BrowserError) as raised:await engine._open_home(SimpleNamespace(goto=AsyncMock(side_effect=TimeoutError())))
        self.assertEqual(raised.exception.code,'HOME_UNAVAILABLE');self.assertIn('尚未进入',str(raised.exception))

    async def test_home_uses_committed_response_not_page_resource_load(self):
        engine=BrowserEngine();page=SimpleNamespace(goto=AsyncMock(return_value=SimpleNamespace(status=200)))
        await engine._open_home(page);self.assertEqual(page.goto.await_args.kwargs['wait_until'],'commit')

    def test_access_log_redacts_bearer_links_and_query_values(self):
        import logging
        from app.utils.access_log import SafeAccessLog
        record=logging.LogRecord('uvicorn.access',20,'',0,'%s %s %s %s %s',('ip','POST','/redeem/delivery/private-token?token=secret','1.1',200),None)
        SafeAccessLog().filter(record)
        self.assertNotIn('private-token',record.getMessage());self.assertNotIn('secret',record.getMessage())
        self.assertIn('{token}',record.getMessage())
