"""A used card may download only its existing asset, without new fulfillment."""
import asyncio
import hashlib
from datetime import timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import test_workbench as fixtures
from security_fixtures import sign_in_fixture_admin
from redemption_fixtures import verify_card
from sqlalchemy import func, select

from app.models import (Account, AgentOrder, AssetReservation, CredentialAsset, CredentialDeliveryRecord,
                        CredentialDownloadEvent, CustomerActionReceipt, RedemptionCode, RedemptionQueueJob)
from app.register import refresh
from app.register.models import RefreshJob, RegisteredAccount
from app.services import json_redownload
from app.services.json_delivery import JsonDeliveryError, JsonDeliveryService, _token_hash, encrypt_payload
from app.services.turnstile import TurnstileVerification
from app.utils.time_utils import get_now


class JsonRedownloadTests(IsolatedAsyncioTestCase):
    config = fixtures.WorkbenchTests.config
    asset = fixtures.WorkbenchTests.asset
    token = fixtures.WorkbenchTests.token

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        await sign_in_fixture_admin(self.client, self.Session)
        extra = [patch('app.routes.redeem.turnstile_service.verify', AsyncMock(return_value=TurnstileVerification(True))),
                 patch.object(refresh, 'AsyncSessionLocal', self.Session)]
        self.patches.extend(extra)
        for item in extra:
            item.start()

    async def asyncTearDown(self):
        await fixtures.WorkbenchTests.asyncTearDown(self)

    async def verify(self, cid):
        async with self.Session() as db:
            code = (await db.get(RedemptionCode, cid)).code
        return await verify_card(self.client, self.Session, code)

    async def preview(self, url):
        response = await self.client.get(url, headers={'Accept': 'application/json'})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def download(self, url, preview=None, *, format_name=None):
        preview = preview or await self.preview(url)
        data = {'accepted': True, 'confirmation_token': preview['confirmation_token']}
        if format_name is not None:
            data['format'] = format_name
        return await self.client.post(url, json=data)

    async def facts(self):
        async with self.engine.connect() as db:
            return {model.__tablename__: [tuple(row) for row in (await db.execute(select(model.__table__))).all()]
                    for model in (RedemptionCode, CredentialAsset, AssetReservation, RedemptionQueueJob, RegisteredAccount, RefreshJob)}

    async def test_verify_used_pending_card_is_read_only_and_never_redeems(self):
        aid, payload, old_token, did, cid = await self.asset(delivery=True)
        before = await self.facts()
        with patch('app.routes.redeem.redeem_flow_service.verify_code_and_get_teams', AsyncMock(side_effect=AssertionError('must not reallocate'))):
            result = await self.verify(cid)
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertTrue(data['valid'] and data['redownload'])
        self.assertEqual(data['asset_preview']['email'], payload['email'])
        self.assertIn('+', data['download_expires_at'])
        self.assertIn('no-store', result.headers['cache-control'])
        self.assertEqual(await self.facts(), before)
        async with self.Session() as db:
            record = await db.get(CredentialDeliveryRecord, did)
            self.assertEqual(record.delivery_token_hash, _token_hash(old_token))
            self.assertIsNone(record.delivery_token_consumed_at)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)
        downloaded = await self.download(data['download_url'])
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        self.assertEqual(downloaded.json()['accounts'][0]['credentials']['email'], payload['email'])

    async def test_legacy_consumed_link_repeats_without_resetting_first_times(self):
        aid, payload, token, did, cid = await self.asset(delivery=True)
        url = '/redeem/delivery/' + token
        first = await self.download(url)
        self.assertEqual(first.status_code, 200, first.text)
        async with self.Session() as db:
            record = await db.get(CredentialDeliveryRecord, did)
            first_times = record.delivery_token_consumed_at, record.delivered_at
        before = await self.facts()
        for _ in range(2):
            response = await self.download(url)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual({k: v for k, v in response.json().items() if k != 'exported_at'},
                             {k: v for k, v in first.json().items() if k != 'exported_at'})
        self.assertEqual(await self.facts(), before)
        async with self.Session() as db:
            record = await db.get(CredentialDeliveryRecord, did)
            self.assertEqual((record.delivery_token_consumed_at, record.delivered_at), first_times)
            events = (await db.scalars(select(CredentialDownloadEvent).order_by(CredentialDownloadEvent.id))).all()
            self.assertEqual(len(events), 3)
            self.assertEqual({(row.asset_id, row.delivery_id, row.outcome) for row in events}, {(aid, did, 'sent')})
            self.assertEqual(len({row.receipt_id for row in events}), 3)
            self.assertTrue(all(row.ip_address == '198.51.100.10' and row.bytes_returned == len(first.content) for row in events))

    async def test_two_tabs_and_concurrent_downloads_keep_independent_receipts(self):
        aid, _, old_token, did, cid = await self.asset(delivery=True)
        urls = [(await self.verify(cid)).json()['download_url'] for _ in range(2)]
        urls.append('/redeem/delivery/' + old_token)
        previews = [await self.preview(url) for url in urls]
        responses = await asyncio.gather(*(self.download(url, preview) for url, preview in zip(urls, previews)))
        self.assertEqual([r.status_code for r in responses], [200, 200, 200], [r.text for r in responses])
        self.assertEqual(len({tuple(r.json()['accounts'][0]['credentials'][field] for field in ('email', 'access_token', 'refresh_token')) for r in responses}), 1)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent).where(CredentialDownloadEvent.outcome == 'sent')), 3)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDeliveryRecord)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueJob)), 0)

    async def test_expired_old_link_can_recover_without_modifying_old_token_history(self):
        aid, payload, token, did, cid = await self.asset(delivery=True)
        async with self.Session() as db:
            record = await db.get(CredentialDeliveryRecord, did)
            record.delivery_token_expires_at = get_now() - timedelta(days=1)
            record.delivery_token_consumed_at = get_now() - timedelta(days=2)
            record.delivered_at = record.delivery_token_consumed_at
            record.status = 'delivered'
            await db.commit()
            original = record.delivery_token_hash, record.delivery_token_expires_at, record.delivery_token_consumed_at, record.delivered_at
        self.assertEqual((await self.client.get('/redeem/delivery/' + token)).status_code, 404)
        result = await self.verify(cid)
        self.assertEqual(result.status_code, 200, result.text)
        response = await self.download(result.json()['download_url'])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['accounts'][0]['credentials']['email'], payload['email'])
        async with self.Session() as db:
            record = await db.get(CredentialDeliveryRecord, did)
            self.assertEqual((record.delivery_token_hash, record.delivery_token_expires_at, record.delivery_token_consumed_at, record.delivered_at), original)

    async def test_receipt_replay_and_cross_card_receipt_are_denied_and_audited(self):
        aid, _, token, did, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        preview = await self.preview(url)
        self.assertEqual((await self.download(url, preview)).status_code, 200)
        self.assertEqual((await self.download(url, preview)).status_code, 409)
        aid2, _, _, did2, cid2 = await self.asset(delivery=True, email='other@example.test')
        url2 = (await self.verify(cid2)).json()['download_url']
        self.assertEqual((await self.download(url2, await self.preview(url))).status_code, 409)
        async with self.Session() as db:
            events = (await db.scalars(select(CredentialDownloadEvent).order_by(CredentialDownloadEvent.id))).all()
            self.assertEqual([(e.asset_id, e.outcome) for e in events], [(aid, 'sent'), (aid, 'denied'), (aid2, 'denied')])

    async def test_proof_tampering_or_asset_rebinding_cannot_select_another_json(self):
        aid, _, _, did, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        token = url.rsplit('/', 1)[1]
        head, signature = token.rsplit('.', 1)
        changed = head + '.' + ('A' if signature[0] != 'A' else 'B') + signature[1:]
        self.assertEqual((await self.client.get('/redeem/delivery/' + changed)).status_code, 404)
        aid2, _, *_ = await self.asset(email='other@example.test')
        async with self.Session() as db:
            (await db.get(CredentialDeliveryRecord, did)).asset_id = aid2
            await db.commit()
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.assertEqual((await self.verify(cid)).status_code, 409)

    async def test_administrator_token_rotation_invalidates_existing_proofs(self):
        _, _, token, did, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        async with self.Session() as db:
            (await db.get(CredentialDeliveryRecord, did)).delivery_token_hash = _token_hash('explicit-admin-rotation')
            await db.commit()
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.assertEqual((await self.client.get('/redeem/delivery/' + token)).status_code, 404)
        self.assertEqual((await self.download((await self.verify(cid)).json()['download_url'])).status_code, 200)

    async def test_expired_signed_proof_is_denied_with_exact_original_audit_binding(self):
        aid, _, _, did, cid = await self.asset(delivery=True)
        with patch.object(json_redownload, 'time', SimpleNamespace(time=lambda: 1)):
            url = (await self.verify(cid)).json()['download_url']
        response = await self.client.post(url, json={})
        self.assertEqual(response.status_code, 404)
        async with self.Session() as db:
            event = await db.scalar(select(CredentialDownloadEvent))
            self.assertEqual((event.delivery_id, event.asset_id, event.outcome), (did, aid, 'denied'))

    async def test_revoked_expired_quarantined_or_refunded_entitlements_cannot_download(self):
        aid, _, token, did, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        for model, ident, field, value, restored in [
                (RedemptionCode, cid, 'status', 'expired', 'used'),
                (RedemptionCode, cid, 'valid_until_at', get_now()-timedelta(seconds=1), None),
                (CredentialDeliveryRecord, did, 'status', 'revoked', 'pending'),
                (CredentialAsset, aid, 'status', 'quarantined', 'delivered')]:
            async with self.Session() as db:
                setattr(await db.get(model, ident), field, value)
                await db.commit()
            self.assertIn((await self.client.get(url)).status_code, (404, 409))
            async with self.Session() as db:
                setattr(await db.get(model, ident), field, restored)
                await db.commit()
        async with self.Session() as db:
            account = Account(username='refund-agent', email='refund@example.test', password_hash='fixture', role='agent')
            db.add(account)
            await db.flush()
            order = AgentOrder(agent_id=account.id, idempotency_key='redownload-refund', status='refunded', total_amount=10, refunded_amount=10)
            db.add(order)
            await db.flush()
            (await db.get(CredentialDeliveryRecord, did)).order_id = order.id
            await db.commit()
        self.assertEqual((await self.verify(cid)).status_code, 409)
        self.assertEqual((await self.client.get(url)).status_code, 409)
        self.assertEqual((await self.client.get('/redeem/delivery/' + token)).status_code, 409)

    async def test_refreshed_same_asset_requires_fresh_confirmation_and_returns_current_payload(self):
        aid, payload, _, did, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        preview = await self.preview(url)
        updated = {**payload, 'refresh_token': 'fixture-updated-same-account'}
        async with self.Session() as db:
            (await db.get(CredentialAsset, aid)).payload_encrypted = encrypt_payload(updated)
            await db.commit()
        self.assertEqual((await self.download(url, preview)).status_code, 409)
        fresh = await self.download(url)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(fresh.json()['accounts'][0]['credentials']['email'], payload['email'])
        self.assertEqual(fresh.json()['accounts'][0]['credentials']['refresh_token'], updated['refresh_token'])

    async def test_absolute_expiry_cannot_be_bypassed_by_a_later_cached_deadline(self):
        _, _, token, _, cid = await self.asset(delivery=True)
        url = (await self.verify(cid)).json()['download_url']
        async with self.Session() as db:
            code = await db.get(RedemptionCode, cid)
            code.absolute_expires_at = get_now() - timedelta(seconds=1)
            code.valid_until_at = get_now() + timedelta(days=1)
            await db.commit()
        self.assertEqual((await self.verify(cid)).status_code, 409)
        self.assertEqual((await self.client.get(url)).status_code, 409)
        self.assertEqual((await self.client.get('/redeem/delivery/' + token)).status_code, 409)

    async def test_mismatched_payload_email_and_post_preview_revision_are_rejected(self):
        aid, payload, token, _, _ = await self.asset(delivery=True)
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, aid)
            revision = hashlib.sha256(asset.payload_encrypted.encode()).hexdigest()
            asset.payload_encrypted = encrypt_payload({**payload, 'refresh_token': 'fixture-changed'})
            await db.commit()
            with self.assertRaisesRegex(JsonDeliveryError, '文件已更新'):
                await JsonDeliveryService().consume_download(db, token, expected_revision=revision)
            asset.payload_encrypted = encrypt_payload({**payload, 'email': 'wrong@example.test'})
            await db.commit()
            with self.assertRaisesRegex(JsonDeliveryError, '不一致'):
                await JsonDeliveryService().consume_download(db, token)

    async def test_refresh_job_download_remains_one_use(self):
        aid, _, token, did, cid = await self.asset(delivery=True)
        self.assertEqual((await self.download('/redeem/delivery/' + token)).status_code, 200)
        async with self.Session() as db:
            job = RefreshJob(task_uuid='one-use-refresh', asset_id=aid, delivery_id=did, status='completed',
                             download_token_expires_at=get_now()+timedelta(hours=1), ip_hash='card')
            db.add(job)
            await db.flush()
            repair_token = refresh._download_token(job)
            job.download_token_hash = refresh._hash(repair_token)
            await db.commit()
        url = '/refresh/download/' + repair_token
        preview = await self.preview(url)
        self.assertTrue(any('一次性' in line for line in preview['notice']))
        self.assertEqual((await self.download(url, preview)).status_code, 200)
        self.assertEqual((await self.client.get(url)).status_code, 404)
        self.assertEqual((await self.download('/redeem/delivery/' + token)).status_code, 200)

    async def test_cpa_and_sub2api_keep_original_account_and_nested_oauth_tokens(self):
        aid, payload, token, did, cid = await self.asset(delivery=True)
        other_id, other_payload, _, _, _ = await self.asset(email='not-this-card@example.test')
        stored = {key: value for key, value in payload.items() if key not in {'refresh_token', 'id_token'}}
        stored['oauth'] = {
            'email': payload['email'], 'refresh_token': payload['refresh_token'],
            'id_token': payload['id_token'], 'account_id': 'personal-oauth-workspace',
        }
        async with self.Session() as db:
            (await db.get(CredentialAsset, aid)).payload_encrypted = encrypt_payload(stored)
            await db.commit()
            original_bytes = (await db.get(CredentialAsset, aid)).payload_encrypted
            other_bytes = (await db.get(CredentialAsset, other_id)).payload_encrypted

        urls = ['/redeem/delivery/' + token, (await self.verify(cid)).json()['download_url']]
        for format_name in ('cpa', 'sub2api'):
            for url in urls:
                with self.subTest(format=format_name, signed='.' in url.rsplit('/', 1)[1]):
                    response = await self.download(url, format_name=format_name)
                    self.assertEqual(response.status_code, 200, response.text)
                    document = response.json()
                    self.assertEqual(set(document), {'exported_at', 'proxies', 'accounts'})
                    self.assertEqual(document['proxies'], [])
                    self.assertEqual(len(document['accounts']), 1)
                    account = document['accounts'][0]
                    self.assertEqual((account['platform'], account['type']), ('openai', 'oauth'))
                    self.assertEqual(account['name'], payload['email'])
                    self.assertNotIn('expires_at', account)
                    credentials = account['credentials']
                    self.assertIsInstance(credentials['expires_at'], int)
                    self.assertGreater(credentials['expires_at'], 0)
                    self.assertEqual(set(credentials), {
                        'access_token', 'refresh_token', 'id_token', 'chatgpt_account_id',
                        'chatgpt_user_id', 'client_id', 'email', 'expires_at', 'model_mapping',
                        'organization_id', 'plan_type', 'token_type',
                    })
                    if format_name == 'cpa':
                        self.assertIn('.codex.cpa.json', response.headers['content-disposition'])
                    else:
                        self.assertIn('sub2api-', response.headers['content-disposition'])
                    for field in ('email', 'access_token', 'refresh_token', 'id_token', 'plan_type'):
                        self.assertEqual(credentials[field], payload[field])
                    self.assertEqual(credentials['chatgpt_account_id'], payload['account_id'])
                    self.assertNotEqual(credentials['refresh_token'], other_payload['refresh_token'])
                    self.assertIn('no-store', response.headers['cache-control'])

        async with self.Session() as db:
            self.assertEqual((await db.get(CredentialAsset, aid)).payload_encrypted, original_bytes)
            self.assertEqual((await db.get(CredentialAsset, other_id)).payload_encrypted, other_bytes)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDeliveryRecord)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionQueueJob)), 0)
            events = (await db.scalars(select(CredentialDownloadEvent))).all()
            self.assertEqual(len(events), 4)
            self.assertEqual({(event.asset_id, event.delivery_id, event.outcome) for event in events}, {(aid, did, 'sent')})

    async def test_both_export_formats_reject_cross_card_confirmation_without_download(self):
        aid, _, _, _, cid = await self.asset(delivery=True)
        other_id, _, _, other_did, other_cid = await self.asset(delivery=True, email='second-card@example.test')
        first_url = (await self.verify(cid)).json()['download_url']
        other_url = (await self.verify(other_cid)).json()['download_url']
        for format_name in ('cpa', 'sub2api'):
            response = await self.download(other_url, await self.preview(first_url), format_name=format_name)
            self.assertEqual(response.status_code, 409, response.text)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)
            events = (await db.scalars(select(CredentialDownloadEvent))).all()
            self.assertEqual(len(events), 2)
            self.assertEqual({(event.asset_id, event.delivery_id, event.outcome) for event in events}, {(other_id, other_did, 'denied')})
            self.assertNotEqual(aid, other_id)

    async def test_missing_rt_rejects_both_formats_before_confirming_or_consuming_delivery(self):
        aid, payload, token, did, cid = await self.asset(delivery=True)
        incomplete = {key: value for key, value in payload.items() if key != 'refresh_token'}
        async with self.Session() as db:
            (await db.get(CredentialAsset, aid)).payload_encrypted = encrypt_payload(incomplete)
            await db.commit()
        before = await self.facts()
        urls = ['/redeem/delivery/' + token, (await self.verify(cid)).json()['download_url']]
        for format_name in ('cpa', 'sub2api'):
            for url in urls:
                preview = await self.preview(url)
                response = await self.download(url, preview, format_name=format_name)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn('refresh_token', response.json()['detail'])
                # The same confirmation remains unconsumed after a rejected export.
                repeated = await self.download(url, preview, format_name=format_name)
                self.assertEqual(repeated.status_code, 409, repeated.text)
                self.assertIn('refresh_token', repeated.json()['detail'])
        self.assertEqual(await self.facts(), before)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 0)
            delivery = await db.get(CredentialDeliveryRecord, did)
            self.assertIsNone(delivery.delivery_token_consumed_at)
            self.assertIsNone(delivery.delivered_at)
            events = (await db.scalars(select(CredentialDownloadEvent))).all()
            self.assertEqual(len(events), 8)
            self.assertEqual({(event.asset_id, event.delivery_id, event.outcome) for event in events}, {(aid, did, 'denied')})
            self.assertTrue(all(event.receipt_id is None for event in events))

    async def test_missing_rt_preserves_repair_token_and_confirmation_until_valid_export(self):
        aid, payload, token, did, _ = await self.asset(delivery=True)
        initial = await self.download('/redeem/delivery/' + token)
        self.assertEqual(initial.status_code, 200, initial.text)
        incomplete = {key: value for key, value in payload.items() if key != 'refresh_token'}
        async with self.Session() as db:
            job = RefreshJob(task_uuid='missing-rt-repair', asset_id=aid, delivery_id=did, status='completed',
                             download_token_expires_at=get_now() + timedelta(hours=1), ip_hash='card')
            db.add(job)
            await db.flush()
            repair_token = refresh._download_token(job)
            job.download_token_hash = refresh._hash(repair_token)
            job_id = job.id
            (await db.get(CredentialAsset, aid)).payload_encrypted = encrypt_payload(incomplete)
            await db.commit()
        url = '/refresh/download/' + repair_token
        preview = await self.preview(url)
        for format_name in ('cpa', 'sub2api'):
            response = await self.download(url, preview, format_name=format_name)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn('refresh_token', response.json()['detail'])
        async with self.Session() as db:
            job = await db.get(RefreshJob, job_id)
            self.assertIsNone(job.download_token_consumed_at)
            self.assertEqual(job.download_token_hash, refresh._hash(repair_token))
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent).where(CredentialDownloadEvent.outcome == 'sent')), 1)
            events = (await db.scalars(select(CredentialDownloadEvent).where(CredentialDownloadEvent.source == 'repair'))).all()
            self.assertEqual(len(events), 2)
            self.assertEqual({(event.asset_id, event.delivery_id, event.source, event.outcome) for event in events}, {(aid, did, 'repair', 'denied')})
            self.assertTrue(all(event.receipt_id is None for event in events))
            (await db.get(CredentialAsset, aid)).payload_encrypted = encrypt_payload(payload)
            await db.commit()
        response = await self.download(url, format_name='sub2api')
        self.assertEqual(response.status_code, 200, response.text)
        credentials = response.json()['accounts'][0]['credentials']
        for field in ('email', 'access_token', 'refresh_token', 'id_token'):
            self.assertEqual(credentials[field], payload[field])
        self.assertEqual(credentials['chatgpt_account_id'], payload['account_id'])
        async with self.Session() as db:
            self.assertIsNotNone((await db.get(RefreshJob, job_id)).download_token_consumed_at)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 2)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent).where(CredentialDownloadEvent.outcome == 'sent')), 2)
        self.assertEqual((await self.client.get(url)).status_code, 404)
