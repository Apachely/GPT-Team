import json,unittest
from datetime import timedelta
from unittest.mock import AsyncMock,patch
from sqlalchemy import text

import test_workbench as fixtures
from app.models import ProvisioningJob
from app.register.models import RegisteredAccount
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now


class TaskAuditTests(unittest.IsolatedAsyncioTestCase):
    config=fixtures.WorkbenchTests.config
    mailboxes=fixtures.WorkbenchTests.mailboxes
    batch=fixtures.WorkbenchTests.batch
    asyncSetUp=fixtures.WorkbenchTests.asyncSetUp
    asyncTearDown=fixtures.WorkbenchTests.asyncTearDown

    async def seed(self):
        await self.mailboxes(1)
        bid,ids=await self.batch(1)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,ids[0]);job.status='manual_required'
            db.add(RegisteredAccount(email='audit@example.test',source_job_id=job.id,password_set='0',
                chatgpt_password='unused-generated-secret',access_token='web-at-secret',session_token='web-st-secret',
                oauth_access_token='',refresh_token=None,id_token=None,oauth_status='pending'))
            await db.commit()
        return bid,ids[0]

    async def test_summary_contains_flags_without_credential_values(self):
        bid,jid=await self.seed()
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        self.assertEqual(response.status_code,200)
        audit=response.json()['audit'];account=audit['account']
        self.assertEqual(audit['batch']['id'],bid)
        self.assertEqual(account['password_set'],'0')
        self.assertTrue(account['password_recorded'])
        self.assertEqual(account['credentials'],{'access_token':True,'session_token':True,'oauth_access_token':False,'refresh_token':False,'id_token':False})
        for secret in ('unused-generated-secret','web-at-secret','web-st-secret'):
            self.assertNotIn(secret,response.text)

    async def test_summary_does_not_decrypt_stored_account_credentials(self):
        _,jid=await self.seed()
        async with self.Session() as db:
            await db.execute(text("UPDATE registered_accounts SET access_token='enc:v1:invalid-ciphertext'"));await db.commit()
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        self.assertEqual(response.status_code,200)
        self.assertTrue(response.json()['audit']['account']['credentials']['access_token'])
        self.assertNotIn('invalid-ciphertext',response.text)

    async def test_snapshot_allowlist_hides_url_credentials_and_unknown_fields(self):
        _,jid=await self.seed()
        values={'executor':'browser','concurrency':3,'email_timeout':120,'max_attempts':2,'retry_delay':20,
            'proxy_mode':'dynamic','dynamic_proxy_url':'https://sensitive-user:secret-password@proxy.example.test/gen?api_key=secret-query',
            'sms_api_key':'secret-sms-key','nested':{'access_token':'secret-nested'}}
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jid);job.runtime_config_encrypted=encryption_service.encrypt_token(json.dumps(values));await db.commit()
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        snapshot=response.json()['audit']['snapshot']
        self.assertEqual(snapshot['state'],'recorded')
        self.assertEqual(snapshot['proxy_source_host'],'proxy.example.test')
        self.assertEqual(snapshot['proxy_endpoint_state'],'not_recorded')
        self.assertEqual(snapshot['profile_state'],'not_recorded')
        self.assertEqual(snapshot['concurrency'],3)
        for secret in ('sensitive-user','secret-password','secret-query','secret-sms-key','secret-nested'):
            self.assertNotIn(secret,response.text)

    async def test_missing_or_unreadable_snapshot_never_uses_current_defaults(self):
        _,jid=await self.seed()
        await self.config(concurrency=9,proxy_mode='static',proxy_url='http://current.example.test:8080')
        for raw,state in ((None,'missing'),('broken-snapshot','unreadable')):
            async with self.Session() as db:
                job=await db.get(ProvisioningJob,jid);job.runtime_config_encrypted=raw;await db.commit()
            response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json()['audit']['snapshot']['state'],state)
            self.assertIsNone(response.json()['audit']['snapshot']['proxy_mode'])
            self.assertNotIn('current.example.test',response.text)

    async def test_verification_expiry_metadata_has_no_plaintext_code(self):
        _,jid=await self.seed()
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jid);job.email_otp_encrypted=encryption_service.encrypt_token('478123')
            job.email_otp_received_at=get_now();job.email_otp_expires_at=get_now()+timedelta(minutes=5);await db.commit()
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        metadata=response.json()['verification']
        self.assertTrue(metadata['available'])
        self.assertGreater(metadata['expires_in_seconds'],290)
        self.assertTrue(metadata['received_at'].endswith('+08:00'))
        self.assertTrue(metadata['expires_at'].endswith('+08:00'))
        self.assertNotIn('478123',response.text)
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jid);job.email_otp_expires_at=get_now()-timedelta(seconds=1);await db.commit()
        expired=(await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')).json()['verification']
        self.assertFalse(expired['available']);self.assertEqual(expired['expires_in_seconds'],0)

    async def test_lookup_is_read_only_and_account_is_bound_to_source_job(self):
        _,jid=await self.seed()
        await self.mailboxes(1);_,other=await self.batch(1)
        async with self.Session() as db:
            before=(await db.get(ProvisioningJob,jid)).updated_at
        await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        async with self.Session() as db:
            self.assertEqual((await db.get(ProvisioningJob,jid)).updated_at,before)
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={other[0]}')
        self.assertIsNone(response.json()['audit']['account'])

    async def test_summary_requires_admin_authentication(self):
        _,jid=await self.seed()
        from app.dependencies.auth import require_super_admin_session
        self.app.dependency_overrides.pop(require_super_admin_session)
        response=await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')
        self.assertEqual(response.status_code,401)
        self.assertNotIn('credentials',response.text)

    async def test_logged_in_admin_can_read_current_code_without_password_prompt(self):
        _,jid=await self.seed()
        async with self.Session() as db:
            job=await db.get(ProvisioningJob,jid);job.email_otp_encrypted=encryption_service.encrypt_token('478123')
            job.email_otp_received_at=get_now();job.email_otp_expires_at=get_now()+timedelta(minutes=5);await db.commit()
        from app.services.account_auth import account_service
        with patch.object(account_service,'authenticate_password',AsyncMock()) as authenticate:
            response=await self.client.post(f'/admin/json-assets/jobs/{jid}/verification-code',json={})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['otp'],'478123')
        self.assertEqual(response.json()['job_id'],jid)
        self.assertIn('no-store',response.headers['cache-control'])
        authenticate.assert_not_awaited()
        self.assertNotIn('478123',(await self.client.get(f'/admin/json-assets/logs/live?job_id={jid}')).text)
        from app.dependencies.auth import require_super_admin_session
        self.app.dependency_overrides.pop(require_super_admin_session)
        self.assertEqual((await self.client.post(f'/admin/json-assets/jobs/{jid}/verification-code',json={})).status_code,401)
