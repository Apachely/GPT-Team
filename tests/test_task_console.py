import json,unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock,Mock,patch
from sqlalchemy import select

import test_workbench as fixtures
from app.models import ProvisioningJob,ProvisioningJobEvent,ProvisioningBatch
from app.register.models import AccountOperation,RegisteredAccount
from app.register.browser import BrowserEngine,BrowserError,web_session_cookie
from app.services import account_operations,task_recovery
from app.utils.time_utils import get_now


class TaskConsoleTests(unittest.IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config
    mailboxes=fixtures.WorkbenchTests.mailboxes
    batch=fixtures.WorkbenchTests.batch
    asyncTearDown=fixtures.WorkbenchTests.asyncTearDown
    asyncSetUp=fixtures.WorkbenchTests.asyncSetUp

    async def test_final_result_deduplicates_message_and_retains_error_severity(self):
        async with self.Session() as db:
            row=AccountOperation(operation_uuid='dedup',operation='join',payload_json='{"account_ids":[7],"workspace_type":"standard"}',status='pending',total=1,cursor=0,created_by=1,idempotency_key='dedup',request_fingerprint='test',results_json='[]',events_json='[]')
            db.add(row);await db.commit();oid=row.id
        async def fail(ids,kind,event,**kwargs):
            event(7,'fixture result')
            return {'success':False,'error':'fixture result'}
        with patch.object(account_operations,'AsyncSessionLocal',self.Session),patch('app.register.join.start_join',fail):
            await account_operations._worker(oid)
        async with self.Session() as db:
            row=await db.get(AccountOperation,oid);events=json.loads(row.events_json)
            self.assertEqual(len(events),1)
            self.assertEqual(events[0]['message'],'fixture result')
            self.assertEqual(events[0]['level'],'ERROR')
            self.assertEqual(row.status,'partial_failed')

    async def test_recovery_preserves_credentials_results_and_pauses_dispatch(self):
        await self.mailboxes(1)
        bid,ids=await self.batch(1)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,ids[0]);job.status='processing';job.lease_owner='old-worker'
            job.lease_expires_at=get_now()+timedelta(minutes=10)
            account=RegisteredAccount(email='case@example.test',oauth_status='running',oauth_run_token='old-oauth',refresh_token='existing-rt',sms_verified='done')
            operation=AccountOperation(operation_uuid='interrupted',operation='add_phone',payload_json='{}',status='running',total=2,cursor=1,created_by=1,idempotency_key='restart',request_fingerprint='test',results_json='[{"id":1,"success":true,"message":"done"}]',events_json='[{"id":1,"message":"started"}]',run_token='old-worker')
            db.add_all([account,operation]);await db.commit()
            aid=account.id;oid=operation.id
        with patch.object(task_recovery,'AsyncSessionLocal',self.Session):
            recovered=await task_recovery.recover_interrupted_tasks()
            second=await task_recovery.recover_interrupted_tasks()
        self.assertEqual(recovered,{'operations':1,'jobs':1,'accounts':1})
        self.assertEqual(second,{'operations':0,'jobs':0,'accounts':0})
        async with self.Session() as db:
            account=await db.get(RegisteredAccount,aid)
            self.assertEqual(account.refresh_token,'existing-rt');self.assertEqual(account.sms_verified,'done')
            self.assertEqual(account.oauth_status,'pending');self.assertIsNone(account.oauth_run_token)
            operation=await db.get(AccountOperation,oid)
            self.assertEqual(operation.status,'failed');self.assertEqual(operation.cursor,1)
            self.assertEqual(len(json.loads(operation.results_json)),1)
            self.assertEqual(json.loads(operation.events_json)[-1]['level'],'WARN')
            self.assertEqual((await db.get(ProvisioningBatch,bid)).state,'paused')
            job=await db.get(ProvisioningJob,ids[0]);self.assertEqual(job.error_code,'INTERRUPTED')
            self.assertIsNone(job.lease_owner)

    async def test_operation_times_are_timezone_aware_and_legacy_timing_is_labelled(self):
        job=AccountOperation(operation_uuid='timing',operation='add_phone',status='running',total=1,cursor=0,results_json='[]',events_json='[{"time":"2026-09-07T13:36:05","message":"start"}]',created_at=get_now())
        result=account_operations._view(job)
        self.assertTrue(result['timing_estimated'])
        self.assertTrue(result['started_at'].endswith('+08:00'))
        job.started_at=get_now();result=account_operations._view(job)
        self.assertFalse(result['timing_estimated'])

    async def test_mailbox_is_primed_before_a_new_challenge(self):
        messages=[];engine=BrowserEngine(event=messages.append)
        prime=Mock()
        await engine._prepare_mailbox(SimpleNamespace(prime=prime))
        prime.assert_called_once();self.assertIn('历史验证码已排除',messages[-1])
        with self.assertRaises(BrowserError):
            await engine._prepare_mailbox(SimpleNamespace(prime=Mock(side_effect=RuntimeError('secret-url'))))

    async def test_rejected_otp_is_not_reported_as_generic_session_timeout(self):
        engine=BrowserEngine()
        engine._visible_first=AsyncMock(return_value=SimpleNamespace(inner_text=AsyncMock(return_value='Your code is incorrect')))
        with self.assertRaises(BrowserError) as raised:await engine._check_login_error(object())
        self.assertEqual(raised.exception.code,'EMAIL_OTP_REJECTED')
        engine._visible_first=AsyncMock(return_value=SimpleNamespace(inner_text=AsyncMock(return_value='We have sent a code')))
        await engine._check_login_error(object())

    def test_session_chunks_must_be_contiguous_and_are_joined_numerically(self):
        key='__Secure-next-auth.session-token'
        self.assertEqual(web_session_cookie([{'name':key+'.1','value':'second'},{'name':key+'.0','value':'first'}]),'firstsecond')
        self.assertEqual(web_session_cookie([{'name':key+'.1','value':'second'}]),'')
        self.assertEqual(web_session_cookie([{'name':key+'.0','value':'a'},{'name':key+'.0','value':'b'}]),'')
        self.assertEqual(web_session_cookie([{'name':key,'value':'whole'}]),'whole')

    async def test_session_api_fallback_checks_the_account_instead_of_ui_text(self):
        engine=BrowserEngine()
        page=SimpleNamespace(context=SimpleNamespace(cookies=AsyncMock(return_value=[])),request=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(ok=True,json=AsyncMock(return_value={'accessToken':'fixture','user':{'email':'case@example.test'}})))))
        self.assertTrue(await engine._session_ready(page,'case@example.test'))
        with self.assertRaises(BrowserError):await engine._session_ready(page,'other@example.test')
