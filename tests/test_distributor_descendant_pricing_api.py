"""Real catalog, quote and checkout contracts for indirect customers."""
import asyncio
import unittest

from sqlalchemy import select

from app.models import Account, AgentCommissionLedger, AgentOrder, AgentWallet, CardProduct
from tests import test_commerce_v3_api as fixtures
from tests.test_console_migration import DATA_HEADERS


class DistributorDescendantPricingAPITests(unittest.TestCase):
    tearDown = fixtures.CommerceV3APITests.tearDown

    def setUp(self):
        fixtures.CommerceV3APITests.setUp(self)

        async def seed():
            async with self.fixture.Session() as db:
                template = await db.get(Account, 3)
                for account_id, parent_id in ((40, 3), (41, 40)):
                    db.add(Account(id=account_id, username=f"descendant-{account_id}",
                        email=f"descendant-{account_id}@example.test",
                        password_hash=template.password_hash, role="agent", status="active",
                        billing_parent_id=parent_id, must_change_password=False, session_version=1))
                    await db.flush()
                    db.add(AgentWallet(agent_id=account_id, balance=10000))
                (await db.get(CardProduct, 1)).pickup_price = 800
                await db.commit()
        asyncio.run(seed())
        self.fixture.login_as(2)
        result = self.client.post("/agent/pricing", json={
            "product_id": 1, "mode": "fixed", "fixed_price_yuan": 2})
        self.assertEqual(result.status_code, 200, result.text)

    def test_catalog_quotes_channel_and_checkout_agree_for_each_depth(self):
        for account_id in (3, 40, 41):
            with self.subTest(account_id=account_id):
                self.fixture.login_as(account_id)
                catalog = self.client.get("/agent/products", headers=DATA_HEADERS)
                self.assertEqual(catalog.status_code, 200, catalog.text)
                product = next(p for p in catalog.json()["products"] if p["id"] == 1)
                self.assertEqual(product["price_minor"], 1200)
                self.assertIsNone(catalog.json()["purchase_channel"]["source_agent_id"])
                self.assertEqual(catalog.json()["purchase_channel"]["source_kind"], "platform")
                channels = self.client.get("/agent/commerce/channels")
                self.assertEqual(channels.status_code, 200, channels.text)
                self.assertEqual([c["id"] for c in channels.json()["channels"]], [2])
                response = self.client.post("/agent/commerce/quotes",
                    json={"product_id": 1, "quantity": 1})
                self.assertEqual(response.status_code, 200, response.text)
                quote = response.json()
                self.assertEqual((quote["unit_price_minor"], quote["channel_id"]), (1200, 2))
        order = self.client.post("/agent/orders", json={
            "product_id": 1, "quantity": 1, "quote_id": quote["quote_id"],
        }, headers={"Idempotency-Key": "descendant-api-purchase"})
        self.assertEqual(order.status_code, 200, order.text)

        async def inspect():
            async with self.fixture.Session() as db:
                row = await db.get(AgentOrder, order.json()["order_id"])
                wallets = dict((await db.execute(select(AgentWallet.agent_id, AgentWallet.balance)
                    .where(AgentWallet.agent_id.in_((2, 3, 40, 41))))).all())
                commissions = list((await db.execute(select(
                    AgentCommissionLedger.to_agent_id, AgentCommissionLedger.commission_type,
                    AgentCommissionLedger.amount).where(AgentCommissionLedger.order_id == row.id))).all())
                return row.total_amount, wallets, commissions
        total, wallets, commissions = asyncio.run(inspect())
        self.assertEqual(total, 1200)
        self.assertEqual(wallets, {2: 10400, 3: 10000, 40: 10050, 41: 8800})
        self.assertCountEqual(commissions, [(2, "commission", 400), (40, "referral_reward", 50)])

    def test_explicit_channel_cannot_select_an_ordinary_or_unrelated_account(self):
        self.fixture.login_as(41)
        for channel_id in (3, 40, 999):
            response = self.client.post("/agent/commerce/quotes",
                json={"product_id": 1, "quantity": 1, "channel_id": channel_id})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["detail"]["error_code"], "CHANNEL_MISMATCH")
        accepted = self.client.post("/agent/commerce/quotes",
            json={"product_id": 1, "quantity": 1, "channel_id": 2})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["unit_price_minor"], 1200)

    def test_admin_promotion_moves_descendant_pricing_to_new_distributor(self):
        self.fixture.login_as(1)
        result = self.client.post("/admin/commerce/grants", json={"account_id": 40})
        self.assertEqual(result.status_code, 200, result.text)
        self.fixture.login_as(41)
        response = self.client.get("/agent/commerce/channels")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([c["id"] for c in response.json()["channels"]], [40])
        quote = self.client.post("/agent/commerce/quotes",
            json={"product_id": 1, "quantity": 1})
        self.assertEqual(quote.status_code, 200, quote.text)
        self.assertEqual((quote.json()["channel_id"], quote.json()["unit_price_minor"]), (40, 1000))

    def test_descendant_old_quote_cannot_survive_channel_reassignment(self):
        self.fixture.login_as(41)
        quote = self.client.post("/agent/commerce/quotes",
            json={"product_id": 1, "quantity": 1})
        self.assertEqual(quote.status_code, 200, quote.text)
        self.fixture.login_as(1)
        grant = self.client.post("/admin/commerce/grants", json={"account_id": 40})
        self.assertEqual(grant.status_code, 200, grant.text)
        self.fixture.login_as(41)
        order = self.client.post("/agent/orders", json={
            "product_id": 1, "quantity": 1, "quote_id": quote.json()["quote_id"],
        }, headers={"Idempotency-Key": "stale-descendant-channel"})
        self.assertEqual(order.status_code, 400, order.text)
        self.assertEqual(order.json()["detail"]["code"], "CHANNEL_MISMATCH")

        async def balance():
            async with self.fixture.Session() as db:
                return await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 41))
        self.assertEqual(asyncio.run(balance()), 10000)
