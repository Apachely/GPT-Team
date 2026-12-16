import asyncio
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch
import test_workbench as fixtures
from security_fixtures import sign_in_fixture_admin
from sqlalchemy import select,func,update
from app.models import CredentialAsset,CredentialDeliveryRecord,CredentialDownloadEvent,RedemptionCode,CustomerActionReceipt,AgentOrder,Account,ProvisioningJob
from app.register.models import RefreshJob
from app.register import refresh
from app.services import card_repair
from app.services.json_delivery import JsonDeliveryService
from app.services.turnstile import TurnstileVerification
from app.utils.time_utils import get_now


class CardRepairTests(IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config
    asset=fixtures.WorkbenchTests.asset
    token=fixtures.WorkbenchTests.token
    mailboxes=fixtures.WorkbenchTests.mailboxes

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        await sign_in_fixture_admin(self.client, self.Session)
        self.patches.extend([patch.object(refresh,'AsyncSessionLocal',self.Session),patch.object(refresh,'start_refresh_jobs',AsyncMock()),
            patch('app.routes.redeem.turnstile_service.verify',AsyncMock(return_value=TurnstileVerification(True)))])
        for p in self.patches[-3:]:p.start()

    async def asyncTearDown(self):
        await refresh.shutdown()
        await fixtures.WorkbenchTests.asyncTearDown(self)

    async def delivered(self,**kwargs):
        aid,payload,token,did,cid=await self.asset(delivery=True,**kwargs)
        async with self.Session() as db:
            await JsonDeliveryService().consume_download(db,token)
            code=(await db.get(RedemptionCode,cid)).code
        return aid,payload,did,cid,code

    async def preview(self,code):
        response=await self.client.post('/refresh/card/verify',json={'code':code})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    async def submit(self,code,preview):
        return await self.client.post('/refresh/card/confirm',json={'code':code,'confirmation_token':preview['confirmation_token'],'accepted':True})

    async def test_card_lookup_is_read_only_and_has_no_credentials(self):
        aid,payload,did,cid,code=await self.delivered()
        data=await self.preview(code)
        self.assertEqual(data['subject']['delivery_id'],did)
        self.assertEqual(data['subject']['email'],payload['email'])
        self.assertNotIn('access_token',data)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RefreshJob)),0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)),0)

    async def test_lookup_rejects_wrong_code_invite_and_unredeemed(self):
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':'not-present'})).status_code,404)
        async with self.Session() as db:
            db.add(RedemptionCode(code='INVITE',status='used'));await db.commit()
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':'INVITE'})).status_code,409)
        *_,cid=await self.asset(delivery=True)
        async with self.Session() as db:code=(await db.get(RedemptionCode,cid)).code
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':code})).status_code,409)

    async def test_order_refund_expiry_and_quarantine_block_repair(self):
        aid,_,did,cid,code=await self.delivered()
        async with self.Session() as db:
            row=await db.get(RedemptionCode,cid);row.valid_until_at=get_now()-timedelta(seconds=1);await db.commit()
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':code})).status_code,409)
        async with self.Session() as db:
            row=await db.get(RedemptionCode,cid);row.valid_until_at=None;asset=await db.get(CredentialAsset,aid);asset.status='quarantined';await db.commit()
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':code})).status_code,409)
        async with self.Session() as db:
            asset=await db.get(CredentialAsset,aid);asset.status='delivered'
            account=Account(username='fixture-agent',email='fixture-agent@example.test',password_hash='not-real',role='agent');db.add(account);await db.flush()
            order=AgentOrder(agent_id=account.id,idempotency_key='fixture',status='refunded',total_amount=100,refunded_amount=100);db.add(order);await db.flush()
            record=await db.get(CredentialDeliveryRecord,did);record.order_id=order.id;await db.commit()
        self.assertEqual((await self.client.post('/refresh/card/verify',json={'code':code})).status_code,409)

    async def test_confirmation_required_and_cannot_switch_card(self):
        *_,code=await self.delivered()
        first=await self.preview(code)
        *_,other=await self.delivered(email='second@example.test')
        self.assertEqual((await self.submit(other,first)).status_code,409)
        self.assertEqual((await self.client.post('/refresh/card/confirm',json={'code':code,'accepted':True})).status_code,409)
        self.assertEqual((await self.client.post('/refresh/card/confirm',json={'code':code,'confirmation_token':first['confirmation_token'],'accepted':False})).status_code,409)

    async def test_confirmation_is_idempotent_and_audited(self):
        aid,_,did,cid,code=await self.delivered()
        data=await self.preview(code)
        first=await self.submit(code,data);self.assertEqual(first.status_code,202,first.text)
        replay=await self.submit(code,data);self.assertEqual(replay.status_code,202,replay.text)
        self.assertEqual(first.json()['job']['task_uuid'],replay.json()['job']['task_uuid'])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RefreshJob)),1)
            receipt=await db.scalar(select(CustomerActionReceipt))
            self.assertEqual(receipt.delivery_id,did);self.assertEqual(receipt.redemption_code_id,cid)
            self.assertEqual(receipt.ip_address,'198.51.100.10');self.assertEqual(receipt.repair_job_id,1)
            self.assertIn('不重新消费卡密',receipt.notice_text)

    async def test_concurrent_confirmations_create_only_one_task(self):
        *_,code=await self.delivered()
        previews=[await self.preview(code),await self.preview(code)]
        responses=await asyncio.gather(*(self.submit(code,p) for p in previews))
        self.assertTrue(all(r.status_code==202 for r in responses))
        async with self.Session() as db:self.assertEqual(await db.scalar(select(func.count()).select_from(RefreshJob)),1)

    async def test_finish_updates_receipt_and_download_keeps_delivery_link(self):
        await self._assert_repair_download('cpa')

    async def test_sub2api_repair_download_keeps_one_time_delivery_audit(self):
        await self._assert_repair_download('sub2api')

    async def _assert_repair_download(self, fmt):
        aid,payload,did,_,code=await self.delivered()
        submitted=await self.submit(code,await self.preview(code));self.assertEqual(submitted.status_code,202,submitted.text)
        desc=submitted.json()['job']
        with patch.object(refresh,'_refresh_payload',AsyncMock(return_value=payload)):
            await refresh._refresh_one(1)
        async with self.Session() as db:
            receipt=await db.scalar(select(CustomerActionReceipt));self.assertEqual(receipt.outcome,'succeeded')
        state=await refresh.get_job_status(desc['task_uuid'],desc['access_token'])
        self.assertEqual(state['status'],'completed')
        recovered=await self.submit(code,await self.preview(code));self.assertEqual(recovered.json()['job']['task_uuid'],desc['task_uuid'])
        token=state['download_token'];preview=(await self.client.get('/refresh/download/'+token,headers={'Accept':'application/json'})).json()
        legacy=await self.client.get('/refresh/download/'+token,headers={'Accept':'text/html'},follow_redirects=False)
        self.assertEqual(legacy.status_code,303)
        self.assertTrue(legacy.headers['location'].startswith('/#download='))
        self.assertIn('no-store',legacy.headers['cache-control'])
        response=await self.client.post('/refresh/download/'+token,json={'accepted':True,'confirmation_token':preview['confirmation_token'],'format':fmt})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(len(response.json()['accounts']),1)
        self.assertEqual(response.json()['accounts'][0]['credentials']['email'],payload['email'])
        self.assertEqual(response.json()['accounts'][0]['type'],'oauth')
        async with self.Session() as db:
            event=await db.scalar(select(CredentialDownloadEvent));self.assertEqual(event.delivery_id,did);self.assertEqual(event.outcome,'sent')
            receipt=await db.get(CustomerActionReceipt,event.receipt_id);self.assertEqual(receipt.repair_job_id,1)

    async def test_failed_worker_receipt_and_revoked_status_do_not_claim_success(self):
        aid,payload,did,_,code=await self.delivered()
        response=await self.submit(code,await self.preview(code));desc=response.json()['job']
        with patch.object(refresh,'_refresh_payload',AsyncMock(side_effect=ValueError('fixture failure'))):await refresh._refresh_one(1)
        async with self.Session() as db:
            receipt=await db.scalar(select(CustomerActionReceipt));self.assertEqual(receipt.outcome,'failed')
            record=await db.get(CredentialDeliveryRecord,did);record.status='revoked';await db.commit()
        self.assertIsNone(await refresh.get_job_status(desc['task_uuid'],desc['access_token']))

    async def test_legacy_upload_paths_cannot_bypass_confirmation(self):
        self.assertEqual((await self.client.post('/refresh/verify',json={'payloads':[]})).status_code,404)
        self.assertEqual((await self.client.post('/refresh/repair',json={'tickets':[]})).status_code,404)

    async def test_advanced_display_fields_do_not_break_batch_creation(self):
        await self.mailboxes(2)
        for value in (False,True):
            response=await self.client.post('/admin/json-assets/jobs',json={'quantity':1,'goal':'register','_advanced':value,'_group':'task'})
            self.assertEqual(response.status_code,200,response.text)
        async with self.Session() as db:self.assertEqual(await db.scalar(select(func.count()).select_from(ProvisioningJob)),2)

    async def test_unknown_batch_field_has_readable_error_without_input_leak(self):
        response=await self.client.post('/admin/json-assets/jobs',json={'quantity':1,'unexpected_key':'secret-that-must-not-echo'})
        self.assertEqual(response.status_code,422)
        self.assertNotIn('secret-that-must-not-echo',response.text)
        self.assertNotIn('pydantic',response.text)
