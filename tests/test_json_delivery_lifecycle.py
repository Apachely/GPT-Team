"""JSON delivery and refund regression checks on an isolated synthetic database."""
import unittest
from datetime import timedelta
from unittest.mock import patch
from sqlalchemy import select
import test_agent_commerce as fixtures
from app.models import (AgentCodeAllocation, AgentOrder, AgentOrderItem, AgentWallet,
    CredentialAsset, RedemptionCode)
from app.register import refresh
from app.register.models import RefreshJob
from app.services.json_delivery import json_delivery_service, encrypt_payload
from app.services.redemption import RedemptionService
from app.utils.time_utils import get_now


class JsonDeliveryLifecycleTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentCommerceTests.asyncSetUp
    asyncTearDown = fixtures.AgentCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents

    async def delivered(self):
        async with self.Session() as db:
            await self._seed_product_and_agents(db, buyer_balance=0)
            order = AgentOrder(agent_id=2, idempotency_key='json-order', status='paid', total_amount=100)
            db.add(order)
            await db.flush()
            item = AgentOrderItem(order_id=order.id, product_id=1, quantity=1, unit_price=100, line_total=100)
            db.add(item)
            code = RedemptionCode(code='SYNTHETIC-JSON-LIFECYCLE', delivery_mode_snapshot='json',
                status='unused', seat_type='standard', valid_hours_after_redeem=24)
            db.add(code)
            await db.flush()
            allocation = AgentCodeAllocation(agent_id=2, order_item_id=item.id,
                redemption_code_id=code.id, status='allocated')
            asset = CredentialAsset(asset_uuid='synthetic-json-lifecycle',
                email_normalized='json@example.invalid', status='ready', seat_type='standard',
                payload_encrypted=encrypt_payload({'email':'json@example.invalid','access_token':'synthetic-only'}),
                payload_fingerprint='synthetic-only')
            db.add_all([allocation, asset])
            await db.flush()
            await json_delivery_service.reserve_asset(db, code, order_id=order.id)
            prepared = await json_delivery_service.prepare_delivery(db, code)
            await db.commit()
            record, _ = await json_delivery_service.consume_download(db, prepared['token'])
            await db.refresh(record)
            original_times = code.used_at, code.valid_until_at, record.delivered_at
            job = RefreshJob(task_uuid='synthetic-refresh-job', asset_id=asset.id,
                delivery_id=record.id, status='completed', ip_hash='card',
                download_token_expires_at=get_now()+timedelta(hours=1))
            token = refresh._download_token(job)
            job.download_token_hash = refresh._hash(token)
            db.add(job)
            await db.commit()
            return order.id, allocation.id, code.id, job.id, token, original_times

    async def test_delivery_updates_allocation_and_refund_completes_once(self):
        oid, aid, cid, _, _, _ = await self.delivered()
        async with self.Session() as db:
            allocation = await db.get(AgentCodeAllocation, aid)
            self.assertEqual(allocation.status, 'redeemed')
        async with self.Session() as db:
            result = await RedemptionService().destroy_and_refund_agent_allocation(oid, aid, db)
            self.assertTrue(result['success'], result)
        async with self.Session() as db:
            retry = await RedemptionService().destroy_and_refund_agent_allocation(oid, aid, db)
            self.assertTrue(retry['success'], retry)
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, cid)).status, 'destroyed')
            self.assertEqual((await db.get(AgentCodeAllocation, aid)).status, 'voided')
            self.assertEqual((await db.scalar(select(AgentWallet).where(AgentWallet.agent_id==2))).balance, 100)

    async def test_legacy_delivered_allocation_can_finish_safe_refund(self):
        oid, aid, _, _, _, _ = await self.delivered()
        async with self.Session() as db:
            allocation = await db.get(AgentCodeAllocation, aid)
            allocation.status = 'allocated'  # Historical state before this fix.
            await db.commit()
        async with self.Session() as db:
            result = await RedemptionService().destroy_and_refund_agent_allocation(oid, aid, db)
            self.assertTrue(result['success'], result)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentCodeAllocation, aid)).status, 'voided')

    async def test_refresh_download_keeps_original_deadline_and_consumes_once(self):
        _, _, cid, jid, token, times = await self.delivered()
        with patch.object(refresh, 'AsyncSessionLocal', self.Session):
            self.assertIsNotNone(await refresh.consume_download(token))
            self.assertIsNone(await refresh.consume_download(token))
        async with self.Session() as db:
            code = await db.get(RedemptionCode, cid)
            self.assertEqual((code.used_at, code.valid_until_at), times[:2])
            self.assertIsNotNone((await db.get(RefreshJob, jid)).download_token_consumed_at)

    async def test_invalid_card_rolls_back_download_claim(self):
        _, _, cid, jid, token, _ = await self.delivered()
        async with self.Session() as db:
            code = await db.get(RedemptionCode, cid)
            code.status = 'destroyed'
            await db.commit()
        with patch.object(refresh, 'AsyncSessionLocal', self.Session):
            self.assertIsNone(await refresh.consume_download(token))
        async with self.Session() as db:
            self.assertIsNone((await db.get(RefreshJob, jid)).download_token_consumed_at)
