from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from itsdangerous import URLSafeSerializer
from app.config import settings
from app.models import CredentialAsset, CredentialDeliveryRecord, RedemptionCode
from app.register import refresh
from app.register.models import RefreshJob
from app.utils.time_utils import get_now
import test_card_repair as helpers


class LegacyRepairTokenTests(IsolatedAsyncioTestCase):
    asyncSetUp = helpers.CardRepairTests.asyncSetUp
    asyncTearDown = helpers.CardRepairTests.asyncTearDown
    config = helpers.CardRepairTests.config
    asset = helpers.CardRepairTests.asset
    token = helpers.CardRepairTests.token
    mailboxes = helpers.CardRepairTests.mailboxes
    delivered = helpers.CardRepairTests.delivered
    preview = helpers.CardRepairTests.preview
    submit = helpers.CardRepairTests.submit

    async def legacy_completed(self):
        aid, payload, did, cid, code = await self.delivered()
        submitted = await self.submit(code, await self.preview(code))
        self.assertEqual(submitted.status_code, 202, submitted.text)
        with patch.object(refresh, "_refresh_payload", AsyncMock(return_value=payload)):
            await refresh._refresh_one(1)
        async with self.Session() as db:
            job = await db.get(RefreshJob, 1)
            claims = {"job": job.task_uuid, "asset": aid}
            old_access = URLSafeSerializer(settings.effective_session_secret_key,
                                          salt="credential-repair:task").dumps(claims)
            old_download = URLSafeSerializer(settings.effective_session_secret_key,
                                            salt="credential-repair:download").dumps(claims)
            job.download_token_hash = refresh._hash(old_download)
            await db.commit()
            return job.task_uuid, old_access, old_download, code, aid, did, cid

    async def test_old_task_access_cannot_read_or_cancel_task(self):
        task, access, _, *_ = await self.legacy_completed()
        self.assertIsNone(await refresh.get_job_status(task, access))
        with self.assertRaisesRegex(ValueError, "^任务不存在$"):
            await refresh.customer_cancel_job(task, access)

    async def test_old_download_hash_is_not_sufficient_for_preview_or_consumption(self):
        _, _, download, *_ = await self.legacy_completed()
        response = await self.client.get("/refresh/download/" + download,
                                         headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertIsNone(await refresh.consume_download(download))
        async with self.Session() as db:
            self.assertIsNone((await db.get(RefreshJob, 1)).download_token_consumed_at)

    async def test_owner_gets_new_job_instead_of_unusable_legacy_completed_result(self):
        old_task, _, _, code, *_ = await self.legacy_completed()
        response = await self.submit(code, await self.preview(code))
        self.assertEqual(response.status_code, 202, response.text)
        self.assertNotEqual(response.json()["job"]["task_uuid"], old_task)

    async def test_unbound_legacy_delivery_respects_revocation_and_absolute_expiry(self):
        aid, _, did, cid, _ = await self.delivered()
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, aid)
            delivery = await db.get(CredentialDeliveryRecord, did)
            delivery.revoked_at = get_now()
            await db.commit()
            self.assertFalse(await refresh._public_delivery_allowed(db, asset))
            delivery.revoked_at = None
            code = await db.get(RedemptionCode, cid)
            code.valid_until_at = get_now() + timedelta(days=1)
            code.absolute_expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
            self.assertFalse(await refresh._public_delivery_allowed(db, asset))
