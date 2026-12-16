import unittest
from datetime import timedelta
from unittest.mock import patch
from sqlalchemy import select
import test_feedback as fixtures
from app.models import CredentialAsset
from app.register.models import RefreshJob
from app.register import refresh
from app.services.json_delivery import JsonDeliveryService
from app.utils.time_utils import get_now


class RepairWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.FeedbackTests.asyncSetUp
    asyncTearDown = fixtures.FeedbackTests.asyncTearDown
    config = fixtures.FeedbackTests.config
    asset = fixtures.FeedbackTests.asset
    token = fixtures.FeedbackTests.token

    async def delivered(self):
        aid, payload, token, *_ = await self.asset(delivery=True)
        async with self.Session() as db:
            await JsonDeliveryService().consume_download(db, token)
        return aid, payload

    async def test_only_valid_file_proof_recovers_existing_task(self):
        aid, payload = await self.delivered()
        jobs = await refresh.create_refresh_jobs([aid], 'test', authorized=True, public=True)
        self.assertEqual(jobs[0]['asset_id'], aid)
        checked = await refresh.verify_uploads([payload])
        self.assertEqual(checked[0]['task']['task_uuid'], jobs[0]['task_uuid'])
        invalid = await refresh.verify_uploads([{'email': payload['email'], 'access_token': 'wrong-token' * 8}])
        self.assertNotIn('task', invalid[0])

    async def test_completed_download_is_recoverable_but_used_or_expired_one_is_not(self):
        aid, payload = await self.delivered()
        async with self.Session() as db:
            job = RefreshJob(task_uuid='completed-proof', asset_id=aid, status='completed', download_token_hash='fixture', download_token_expires_at=get_now()+timedelta(hours=1))
            db.add(job); await db.commit(); jid=job.id
        self.assertIn('task', (await refresh.verify_uploads([payload]))[0])
        async with self.Session() as db:
            job=await db.get(RefreshJob,jid);job.download_token_consumed_at=get_now();await db.commit()
        self.assertNotIn('task', (await refresh.verify_uploads([payload]))[0])
        async with self.Session() as db:
            job=await db.get(RefreshJob,jid);job.download_token_consumed_at=None;job.download_token_expires_at=get_now()-timedelta(seconds=1);await db.commit()
        self.assertNotIn('task', (await refresh.verify_uploads([payload]))[0])

    async def test_old_repair_link_uses_the_shared_workbench(self):
        response=await self.client.get('/refresh')
        self.assertEqual(response.status_code,303)
        self.assertEqual(response.headers['location'],'/?tab=refresh')

    async def test_customer_cancel_requires_the_tasks_token_and_preserves_asset(self):
        aid, _ = await self.delivered()
        job, = await refresh.create_refresh_jobs([aid], 'test', authorized=True, public=True)
        path = '/refresh/cancel/' + job['task_uuid']
        async with self.Session() as db:
            original_payload = (await db.get(CredentialAsset, aid)).payload_encrypted

        for headers in ({}, {'X-Repair-Token': 'wrong-task-token'}):
            response = await self.client.post(path, headers=headers)
            self.assertEqual(response.status_code, 409, response.text)
            async with self.Session() as db:
                row = await db.scalar(select(RefreshJob).where(RefreshJob.task_uuid == job['task_uuid']))
                self.assertEqual(row.status, 'pending')
                self.assertIsNone(row.error_code)

        response = await self.client.post(path, headers={'X-Repair-Token': job['access_token']})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['success'])
        self.assertFalse(response.json()['cancelled_running'])
        async with self.Session() as db:
            row = await db.scalar(select(RefreshJob).where(RefreshJob.task_uuid == job['task_uuid']))
            self.assertEqual((row.status, row.error_code), ('failed', 'CANCELLED_BY_CUSTOMER'))
            asset = await db.get(CredentialAsset, aid)
            self.assertEqual((asset.status, asset.payload_encrypted), ('delivered', original_payload))

        repeated = await self.client.post(path, headers={'X-Repair-Token': job['access_token']})
        self.assertEqual(repeated.status_code, 409, repeated.text)
