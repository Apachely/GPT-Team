"""Generated CDK settlement and competing requests on file-backed SQLite."""
import asyncio
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.dependencies.auth import require_agent, require_super_admin_session
from app.models import Account, AgentCdk, AgentWallet, CustomerAccount, CustomerWallet, ImportedCdk, RechargeCard, WalletLedger
from app.routes import agent_portal
from app.services.agent_commerce import agent_commerce_service
from app.services.agent_cdk import expire_generated_cdks
from app.services.settings import settings_service
from app.utils.time_utils import get_now
import app.register.models


class GeneratedCdkFundsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.tmp.name) / 'money.sqlite'}", connect_args={"timeout": 20})
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add_all([Account(id=i, username=f"fixture-{i}", email=f"fixture-{i}@example.test", password_hash="unused",
                                role="agent" if i<3 else "super_admin", status="active", distribution_enabled=i==1, cdk_enabled=True)
                        for i in range(1,4)])
            await db.flush()
            (await db.get(Account, 2)).billing_parent_id = 1
            db.add_all([AgentWallet(agent_id=1, balance=1000), AgentWallet(agent_id=2, balance=0),
                        CustomerAccount(customer_id="2", email="customer@example.test", status="active", billing_agent_id=1)])
            await db.commit()
        async def session():
            async with self.Session() as db:
                yield db
        async def issuer():
            return {"principal_id": 1, "role": "agent"}
        async def admin():
            return {"principal_id": 3, "role": "super_admin"}
        async def redeemer(request: Request):
            return {"kind": request.headers.get("X-Test-Kind", "agent"), "canonical_id": "2"}
        app = FastAPI()
        app.include_router(agent_portal.router)
        app.dependency_overrides.update({get_db: session, require_agent: issuer,
                                        require_super_admin_session: admin, agent_portal._require_cdk_redeemer: redeemer})
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        settings_service.clear_cache()
        agent_portal._cdk_account_limiter._buckets.clear()
        agent_portal._cdk_ip_limiter._buckets.clear()

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        self.tmp.cleanup()
        settings_service.clear_cache()

    async def issue(self):
        # Existing prepaid cards remain redeemable after issuance is retired.
        code = "CDK-LEGACY-FUNDS-FIXTURE"
        async with self.Session() as db:
            row = AgentCdk(
                code_hash=agent_portal._cdk_digest(code),
                code_encrypted=agent_portal.encryption_service.encrypt_token(code),
                generated_by_agent_id=1, recipient_type="agent", recipient_account_id="*",
                face_value=300, debit_amount=300, reserved_amount=300,
                idempotency_key="generated-funds-fixture", status="unused",
            )
            db.add(row)
            await db.flush()
            await agent_commerce_service._adjust_wallet(
                db, agent_id=1, amount=-300, ledger_type="cdk_issue",
                idempotency_key="cdk:generated-funds-fixture",
                reference_type="agent_cdk", reference_id=row.id, description="historical fixture",
            )
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            wallet.frozen_amount = wallet.cdk_reserved_amount = 300
            await db.commit()
            return agent_portal._cdk_projection(row, include_plaintext=True)

    async def amounts(self):
        async with self.Session() as db:
            rows = (await db.scalars(select(AgentWallet).order_by(AgentWallet.agent_id))).all()
            return [(w.balance, w.frozen_amount, w.cdk_reserved_amount) for w in rows]

    async def recharge_fixture(self, code="platform-recharge-fixture", **fields):
        async with self.Session() as db:
            card = RechargeCard(code_hash=agent_commerce_service.code_hash(code,
                hmac_secret=agent_portal.settings.effective_encryption_key), amount=200, **fields)
            db.add(card)
            await db.commit()
            return card.id

    async def test_unified_recharge_retry_history_and_namespace_isolation(self):
        card_id = await self.recharge_fixture()
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.frozen_amount = 150
            wallet.cdk_reserved_amount = 100
            await db.commit()
        for attempt in range(2):
            response = await self.client.post('/agent/cdks/redeem', json={'code': 'platform-recharge-fixture'})
            self.assertEqual(response.status_code, 200, response.text)
            receipt = response.json()
            self.assertEqual((receipt['credited_amount'], receipt['debt_offset_amount']), (150, 50))
            self.assertEqual(receipt['idempotent'], bool(attempt))
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (150, 100, 100)])
        history = (await self.client.get('/agent/cdks/redemptions')).json()
        self.assertEqual(history['total'], 1)
        self.assertEqual(history['items'][0]['id'], f'recharge-{card_id}')
        self.assertEqual((await self.client.get(f'/agent/cdks/redemptions/recharge-{card_id}')).status_code, 200)
        for url in ('/agent/cdks/redemptions', f'/agent/cdks/redemptions/recharge-{card_id}'):
            response = await self.client.get(url, headers={'X-Test-Kind': 'customer'})
            if url.endswith('redemptions'):
                self.assertEqual(response.json()['total'], 0)
            else:
                self.assertEqual(response.status_code, 404)
        async with self.Session() as db:
            ledgers = (await db.scalars(select(WalletLedger).where(WalletLedger.ledger_type == 'recharge'))).all()
            self.assertEqual(len(ledgers), 1)

    async def test_unified_recharge_rejects_channel_customer_and_other_owner(self):
        await self.recharge_fixture()
        for payload, headers, status in [
            ({'code': 'platform-recharge-fixture', 'channel_agent_no': 'AG-TEST'}, {}, 404),
            ({'code': 'platform-recharge-fixture'}, {'X-Test-Kind': 'customer'}, 403),
        ]:
            response = await self.client.post('/agent/cdks/redeem', json=payload, headers=headers)
            self.assertEqual(response.status_code, status, response.text)
        await self.recharge_fixture('already-claimed', status='redeemed', redeemed_by_agent_id=1)
        response = await self.client.post('/agent/cdks/redeem', json={'code': 'already-claimed'})
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (0, 0, 0)])

    async def test_unified_recharge_rejects_ambiguous_registration_before_credit(self):
        card = await self.issue()
        await self.recharge_fixture(card['plaintext_code'])
        response = await self.client.post('/agent/cdks/redeem', json={'code': card['plaintext_code']})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(await self.amounts(), [(700, 300, 300), (0, 0, 0)])

    async def test_concurrent_unified_recharge_credits_once(self):
        await self.recharge_fixture()
        responses = await asyncio.gather(*[
            self.client.post('/agent/cdks/redeem', json={'code': 'platform-recharge-fixture'}) for _ in range(2)])
        self.assertTrue(any(response.status_code == 200 for response in responses))
        self.assertTrue(all(response.status_code in (200, 400) for response in responses), [r.text for r in responses])
        retry = await self.client.post('/agent/cdks/redeem', json={'code': 'platform-recharge-fixture'})
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(retry.json()['idempotent'])
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (200, 0, 0)])

    async def test_repeated_receipt_reads_and_post_replays_do_not_credit_again(self):
        card_id = await self.recharge_fixture("receipt-replay-fixture")
        payload = {"code": "receipt-replay-fixture"}
        first = await self.client.post("/agent/cdks/redeem", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["idempotent"])
        for _ in range(8):
            receipt = await self.client.get(f"/agent/cdks/redemptions/recharge-{card_id}")
            self.assertEqual(receipt.status_code, 200, receipt.text)
            self.assertTrue(receipt.json()["item"]["idempotent"])
            replay = await self.client.post("/agent/cdks/redeem", json=payload)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["idempotent"])
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (200, 0, 0)])
        async with self.Session() as db:
            count = await db.scalar(select(func.count(WalletLedger.id)).where(
                WalletLedger.idempotency_key == f"recharge-card:{card_id}"
            ))
            self.assertEqual(count, 1)

    async def test_eight_concurrent_recharge_requests_credit_only_once(self):
        card_id = await self.recharge_fixture("parallel-receipt-fixture")
        responses = await asyncio.gather(*[
            self.client.post("/agent/cdks/redeem", json={"code": "parallel-receipt-fixture"})
            for _ in range(8)
        ])
        self.assertTrue(any(r.status_code == 200 for r in responses))
        self.assertTrue(all(r.status_code in (200, 400) for r in responses),
                        [r.text for r in responses])
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (200, 0, 0)])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id)).where(
                WalletLedger.idempotency_key == f"recharge-card:{card_id}"
            )), 1)

    async def test_mixed_unified_sequence_continues_after_expired_card(self):
        await self.recharge_fixture('expired-recharge', expires_at=get_now() - timedelta(seconds=1))
        await self.recharge_fixture()
        generated = await self.issue()
        statuses = []
        for code in ('expired-recharge', 'platform-recharge-fixture', generated['plaintext_code']):
            statuses.append((await self.client.post('/agent/cdks/redeem', json={'code': code})).status_code)
        self.assertGreaterEqual(statuses[0], 400)
        self.assertEqual(statuses[1:], [200, 200])
        self.assertEqual(await self.amounts(), [(700, 0, 0), (500, 0, 0)])
        self.assertEqual((await self.client.get('/agent/cdks/redemptions')).json()['total'], 2)

    async def test_bearer_issue_recharge_redeem_and_retry_conserve_money(self):
        card = await self.issue()
        self.assertEqual(card['recipient_type'], 'agent')
        self.assertEqual(card['generated_by_agent_id'], 1)
        self.assertEqual(await self.amounts(), [(700,300,300), (0,0,0)])
        async with self.Session() as db:
            await agent_commerce_service._adjust_wallet(db, agent_id=1, amount=200, ledger_type='recharge', idempotency_key='fixture-recharge')
            await db.commit()
        self.assertEqual(await self.amounts(), [(900,300,300), (0,0,0)])
        for _ in range(2):
            response = await self.client.post('/agent/cdks/redeem', json={'code': card['plaintext_code']})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(await self.amounts(), [(900,0,0), (300,0,0)])
        history = (await self.client.get('/agent/cdks/redemptions')).json()
        self.assertEqual(history['total'],1)
        self.assertEqual(history['items'][0]['id'],f"generated-{card['id']}")
        detail = await self.client.get(f"/agent/cdks/redemptions/generated-{card['id']}")
        self.assertEqual(detail.status_code,200)
        denied = await self.client.get(f"/agent/cdks/redemptions/generated-{card['id']}",headers={'X-Test-Kind':'customer'})
        self.assertEqual(denied.status_code,404)
        async with self.Session() as db:
            row = await db.get(AgentCdk, card['id'])
            self.assertEqual((row.generated_by_agent_id,row.redeemed_kind,row.redeemed_account_id), (1,'agent','2'))

    async def test_only_commission_debt_is_repaid_by_recharge(self):
        await self.issue()
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id==1))
            wallet.frozen_amount += 50
            await db.commit()
            await agent_commerce_service._adjust_wallet(db, agent_id=1, amount=200, ledger_type='recharge', idempotency_key='fixture-debt-recharge')
            await db.commit()
        self.assertEqual(await self.amounts(), [(850,300,300), (0,0,0)])

    async def test_refund_and_redeem_race_have_one_settlement(self):
        card = await self.issue()
        responses = await asyncio.gather(
            self.client.post('/agent/cdks/redeem', json={'code':card['plaintext_code']}),
            self.client.post(f"/agent/admin/agent-cdks/{card['id']}/refund"))
        self.assertEqual(sorted(r.status_code for r in responses), [200,409], [r.text for r in responses])
        amounts = await self.amounts()
        self.assertEqual(sum(row[0] for row in amounts),1000)
        self.assertTrue(all(row[1:]==(0,0) for row in amounts))

    async def test_legacy_prepaid_refund_is_exactly_once_and_revokes_code(self):
        card = await self.issue()
        async with self.Session() as db:
            (await db.get(AgentCdk, card["id"])).reserved_amount = 0
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            wallet.frozen_amount = wallet.cdk_reserved_amount = 0
            await db.commit()
        for attempt in range(2):
            result = await self.client.post(f"/agent/admin/agent-cdks/{card['id']}/refund")
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["idempotent"], bool(attempt))
        self.assertEqual(await self.amounts(), [(1000, 0, 0), (0, 0, 0)])
        denied = await self.client.post("/agent/cdks/redeem", json={"code": card["plaintext_code"]})
        self.assertEqual(denied.status_code, 409)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id)).where(
                WalletLedger.idempotency_key == f"cdk-refund:{card['id']}")), 1)

    async def test_legacy_refund_without_matching_debit_cannot_create_money(self):
        card = await self.issue()
        async with self.Session() as db:
            row = await db.get(AgentCdk, card["id"])
            row.reserved_amount = 0
            row.idempotency_key = "missing-original-debit"
            await db.commit()
        result = await self.client.post(f"/agent/admin/agent-cdks/{card['id']}/refund")
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(await self.amounts(), [(700, 300, 300), (0, 0, 0)])

    async def test_grandchild_can_redeem_but_new_distributor_branch_cannot(self):
        card = await self.issue()
        async with self.Session() as db:
            db.add(Account(id=4, username="intermediate", email="middle@example.test", role="agent",
                status="active", password_hash="unused", billing_parent_id=1))
            await db.flush()
            (await db.get(Account, 2)).billing_parent_id = 4
            await db.commit()
        result = await self.client.post("/agent/cdks/redeem", json={"code": card["plaintext_code"]})
        self.assertEqual(result.status_code, 200, result.text)
        from app.services.cdk_scope import require_downstream_recipient
        from app.services.agent_commerce import CommerceError
        async with self.Session() as db:
            (await db.get(Account, 4)).distribution_enabled = True
            await db.flush()
            with self.assertRaises(CommerceError):
                await require_downstream_recipient(db, 1, "agent", "2")

    async def test_concurrent_redeemers_in_distinct_namespaces_cannot_share_card(self):
        card = await self.issue()
        responses = await asyncio.gather(
            self.client.post('/agent/cdks/redeem', json={'code':card['plaintext_code']}),
            self.client.post('/agent/cdks/redeem', json={'code':card['plaintext_code']}, headers={'X-Test-Kind':'customer'}))
        self.assertIn(sorted(r.status_code for r in responses), ([200,403], [200,409]), [r.text for r in responses])
        async with self.Session() as db:
            agents = (await db.scalars(select(AgentWallet))).all()
            customers = (await db.scalars(select(CustomerWallet))).all()
            self.assertEqual(sum(w.balance for w in agents+customers),1000)

    async def test_expiry_releases_funds_once(self):
        card = await self.issue()
        async with self.Session() as db:
            row = await db.get(AgentCdk,card['id'])
            row.expires_at = get_now()-timedelta(seconds=1)
            await db.commit()
            self.assertEqual(await expire_generated_cdks(db),1)
            self.assertEqual(await expire_generated_cdks(db),0)
        self.assertEqual(await self.amounts(),[(1000,0,0),(0,0,0)])

    async def test_replaying_retired_issue_endpoint_never_reserves_more(self):
        original = await self.issue()
        response = await self.client.post('/agent/cdks', json={"face_value_yuan":"3.00"}, headers={"Idempotency-Key":"generated-funds-fixture"})
        self.assertEqual(response.status_code,403,response.text)
        self.assertNotIn(original['plaintext_code'], response.text)
        self.assertEqual(await self.amounts(),[(700,300,300),(0,0,0)])

    async def test_new_issues_reject_outsiders_without_reserving_funds(self):
        for restriction, status in (({'recipient_type':'customer'}, 422),
                                   ({'recipient_account_id':'1'}, 409),
                                   ({'recipient_account_id':'3'}, 409),
                                   ({'recipient_id':'2'}, 422)):
            response = await self.client.post('/agent/cdks', json={'face_value_yuan':'3.00', **restriction},
                headers={'Idempotency-Key':'reject-bound-issue'})
            self.assertEqual(response.status_code,403,response.text)
        self.assertEqual(await self.amounts(),[(1000,0,0),(0,0,0)])
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(AgentCdk.id)))

    async def test_legacy_directed_card_keeps_recipient_kind_and_does_not_rebind(self):
        card = await self.issue()
        async with self.Session() as db:
            row = await db.get(AgentCdk,card['id'])
            row.recipient_type, row.recipient_account_id = 'customer','2'
            await db.commit()
        denied = await self.client.post('/agent/cdks/redeem',json={'code':card['plaintext_code']})
        self.assertEqual(denied.status_code,403,denied.text)
        accepted = await self.client.post('/agent/cdks/redeem',json={'code':card['plaintext_code']},headers={'X-Test-Kind':'customer'})
        self.assertEqual(accepted.status_code,200,accepted.text)
        async with self.Session() as db:
            customer = await db.scalar(select(CustomerAccount).where(CustomerAccount.customer_id=='2'))
            self.assertEqual(customer.billing_agent_id, 1)
            self.assertEqual(await db.scalar(select(CustomerWallet.balance).where(CustomerWallet.customer_id==customer.id)),300)

    async def test_legacy_bearer_cannot_redeem_after_customer_moves_to_platform(self):
        card = await self.issue()
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = None
            (await db.get(AgentCdk, card["id"])).recipient_type = "bearer"
            await db.commit()
        for path in ("/agent/cdks/redeem", "/agent/wallet/cdk/redeem"):
            denied = await self.client.post(path, json={"code": card["plaintext_code"]})
            self.assertEqual(denied.status_code, 409, denied.text)
            self.assertIn("当前下级", denied.text)
        self.assertEqual(await self.amounts(), [(700, 300, 300), (0, 0, 0)])
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentCdk, card["id"])).status, "unused")

    async def test_named_recipient_and_disabled_issuance_keep_history(self):
        card = await self.issue()
        async with self.Session() as db:
            (await db.get(AgentCdk, card["id"])).recipient_account_id = "2"
            (await db.get(Account, 1)).cdk_enabled = False
            await db.commit()
        history = await self.client.get("/agent/cdks")
        self.assertEqual(history.status_code, 403)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentCdk, card["id"])).recipient_account_id, "2")
        denied = await self.client.post("/agent/cdks", json={"face_value_yuan": "1.00"},
                                       headers={"Idempotency-Key": "disabled-issuer-fixture"})
        self.assertEqual(denied.status_code, 403)

    async def test_retired_issuer_plaintext_is_blocked_without_changing_historical_funds(self):
        card = await self.issue()
        before = await self.amounts()
        history = await self.client.get("/agent/cdks")
        self.assertEqual(history.status_code, 403)
        self.assertNotIn(card["plaintext_code"], history.text)
        async with self.Session() as db:
            ledger = await db.scalar(select(WalletLedger).where(WalletLedger.ledger_type == "cdk_issue"))
            self.assertEqual(ledger.reference_id, str(card["id"]))
            (await db.get(Account, 1)).cdk_enabled = False
            (await db.get(Account, 1)).distribution_enabled = False
            await db.commit()
        for _ in range(2):
            response = await self.client.get(f"/agent/cdks/{card['id']}/plaintext")
            self.assertEqual(response.status_code, 403, response.text)
            self.assertNotIn(card["plaintext_code"], response.text)
        self.assertEqual(await self.amounts(), before)

    async def test_plaintext_endpoint_never_reveals_another_issuers_cdk(self):
        card = await self.issue()
        async with self.Session() as db:
            (await db.get(AgentCdk, card["id"])).generated_by_agent_id = 2
            await db.commit()
        response = await self.client.get(f"/agent/cdks/{card['id']}/plaintext")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(card["plaintext_code"], response.text)
        self.assertEqual((await self.client.get("/agent/cdks")).status_code, 403)

    async def test_historical_missing_ciphertext_does_not_return_fake_code(self):
        card = await self.issue()
        before = await self.amounts()
        async with self.Session() as db:
            (await db.get(AgentCdk, card["id"])).code_encrypted = None
            await db.commit()
        response = await self.client.get(f"/agent/cdks/{card['id']}/plaintext")
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(card["plaintext_code"], response.text)
        self.assertEqual(await self.amounts(), before)

    async def test_native_and_unified_redemption_share_one_rate_limit(self):
        for index in range(30):
            path = '/agent/wallet/cdk/redeem' if index%2 else '/agent/cdks/redeem'
            response = await self.client.post(path,json={'code':'missing-code-fixture'})
            self.assertNotEqual(response.status_code,429,response.text)
        for path in ('/agent/wallet/cdk/redeem','/agent/cdks/redeem'):
            response = await self.client.post(path,json={'code':'missing-code-fixture'})
            self.assertEqual(response.status_code,429,response.text)
            self.assertGreater(int(response.headers['Retry-After']),0)

    async def _register_legacy_external(self, code):
        async with self.Session() as db:
            db.add(ImportedCdk(owner_agent_id=1,code_hash=agent_portal.imported_cdk_service._digest(code),
                code_encrypted=agent_portal.encryption_service.encrypt_token(code),import_batch_key='legacy-collision-fixture',
                import_fingerprint='legacy-fixture',purpose='balance',balance_amount=500,status='unused'))
            await db.commit()

    async def test_legacy_cross_namespace_collision_never_consumes_either_card(self):
        card = await self.issue()
        await self._register_legacy_external(card['plaintext_code'])
        for path in ('/agent/wallet/cdk/redeem','/agent/cdks/redeem'):
            response = await self.client.post(path,json={'code':card['plaintext_code']})
            self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(await self.amounts(),[(700,300,300),(0,0,0)])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status)),'unused')
            self.assertEqual(await db.scalar(select(AgentCdk.status)),'unused')

    async def test_retired_generator_cannot_create_a_card_or_debit_wallet(self):
        await self._register_legacy_external('CDK-COLLISION')
        with patch.object(agent_portal.secrets,'token_urlsafe') as generator:
            result = await self.client.post("/agent/cdks", json={"face_value_yuan": "3.00"},
                                            headers={"Idempotency-Key": "retired-fixture"})
            self.assertEqual(result.status_code, 403)
            generator.assert_not_called()
        self.assertEqual(await self.amounts(),[(1000,0,0),(0,0,0)])

    async def test_external_import_cannot_register_platform_generated_namespace(self):
        for code in ('CDK-BLOCKED-FIXTURE','cdk-blocked-fixture'):
            response = await self.client.post('/agent/cdks/import',json={
                'codes':[code],'redemption_kind':'wallet','amount_yuan':'5.00'},
                headers={'Idempotency-Key':'blocked-platform-prefix'})
            self.assertEqual(response.status_code,403,response.text)
        self.assertEqual(await self.amounts(),[(1000,0,0),(0,0,0)])


class GeneratedCdkMigrationTests(unittest.TestCase):
    def test_upgrade_preserves_available_balance_and_separates_debt_idempotently(self):
        from app.db_migrations import _ensure_wallet_cdk_reserves
        with sqlite3.connect(':memory:') as db:
            db.executescript('''
                CREATE TABLE agent_wallets(id INTEGER PRIMARY KEY,agent_id INTEGER,balance INTEGER,frozen_amount INTEGER);
                CREATE TABLE agent_cdks(id INTEGER PRIMARY KEY,generated_by_agent_id INTEGER,debit_amount INTEGER,
                    idempotency_key TEXT,status TEXT,recipient_type TEXT);
                CREATE TABLE wallet_ledgers(agent_id INTEGER,idempotency_key TEXT,ledger_type TEXT,description TEXT,amount INTEGER);
                CREATE TABLE agent_commission_ledgers(to_agent_id INTEGER,commission_type TEXT,amount INTEGER);
                INSERT INTO agent_wallets VALUES(1,1,700,400),(2,2,800,200),(3,3,900,10);
                INSERT INTO agent_cdks VALUES(1,1,300,'held','unused','customer'),(2,2,200,'prepaid','unused','customer');
                INSERT INTO wallet_ledgers VALUES(1,'cdk:held','cdk_issue','发行 CDK，面值已冻结',-300),
                    (2,'cdk:prepaid','cdk_issue','发行代理 CDK',-200),(1,'rev','commission_reversal','',-20);
                INSERT INTO agent_commission_ledgers VALUES(1,'commission_reversal',-120),(2,'commission_reversal',-200);
            ''')
            _ensure_wallet_cdk_reserves(db.cursor())
            once=db.execute('SELECT balance,frozen_amount,cdk_reserved_amount,funds_review_required FROM agent_wallets ORDER BY id').fetchall()
            self.assertEqual(once,[(700,400,300,0),(800,200,0,0),(900,10,0,1)])
            self.assertEqual(db.execute('SELECT reserved_amount FROM agent_cdks ORDER BY id').fetchall(),[(300,),(0,)])
            _ensure_wallet_cdk_reserves(db.cursor())
            self.assertEqual(db.execute('SELECT balance,frozen_amount,cdk_reserved_amount,funds_review_required FROM agent_wallets ORDER BY id').fetchall(),once)
