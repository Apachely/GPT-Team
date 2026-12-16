"""Administrator adjustments remain atomic, attributed and replay-safe."""
import asyncio
import unittest
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentWallet, CommerceEvent, WalletLedger
from tests import test_console_migration as fixture


class WalletAdjustmentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.ConsoleMigrationTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        self.fixture.login_as(1)

    def tearDown(self):
        self.fixture.tearDown()

    def adjust(self, key="local-adjustment-001", **changes):
        return self.client.post("/admin/agents/2/balance",
            headers={"Idempotency-Key": key},
            json={"amount": -100, "description": "核对原始订单后补扣差额",
                  "order_id": 1, "reason_code": "negative_markup_recovery",
                  "batch_id": "local-fixture-001", **changes})

    def test_attributed_list_filters_totals_and_replay(self):
        first = self.adjust()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["idempotent"])
        self.assertTrue(self.adjust().json()["idempotent"])
        page = self.client.get("/admin/wallet-adjustments?agent_id=2&actor_id=1&order_id=1&reason_code=negative_markup_recovery")
        self.assertEqual(page.status_code, 200, page.text)
        result = page.json()
        self.assertEqual(result["total"], 1)
        row = result["items"][0]
        self.assertEqual((row["actor_id"], row["agent_id"], row["order_id"]), (1, 2, 1))
        self.assertEqual(row["balance_after"], row["balance_before"] - 100)
        self.assertEqual(row["batch_id"], "local-fixture-001")
        self.assertTrue(row["evidence_complete"])
        self.assertEqual(result["summary"], {"net_minor": -100, "credit_minor": 0, "debit_minor": 100})
        self.assertEqual(self.client.get("/admin/wallet-adjustments?order_id=2").json()["total"], 0)
        self.assertIn("no-store", page.headers["cache-control"])
        for changed in ({"description": "不同的核账说明"}, {"order_id": 2}, {"amount": -200},
                        {"batch_id": "different-batch"}, {"reason_code": "manual"}):
            self.assertEqual(self.adjust(**changed).status_code, 409)

    def test_permission_reason_and_link_validation(self):
        for changes in ({"description": ""}, {"amount": 0}, {"amount": 100},
                        {"order_id": None}, {"reason_code": "unknown"}):
            self.assertEqual(self.adjust(**changes).status_code, 422)
        self.assertEqual(self.adjust(order_id=99999).status_code, 404)
        self.fixture.login_as(2)
        self.assertEqual(self.client.get("/admin/wallet-adjustments").status_code, 403)
        self.assertEqual(self.adjust().status_code, 403)
        self.client.cookies.clear()
        self.assertIn(self.client.get("/admin/wallet-adjustments", follow_redirects=False).status_code, (401, 403, 303, 307))

    def test_evidence_failure_rolls_back_money_and_retry_can_succeed(self):
        async def balance():
            async with self.fixture.Session() as db:
                wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
                return wallet.balance
        before = asyncio.run(balance())
        original = AsyncSession.add
        def fail_event(session, instance, **kwargs):
            if isinstance(instance, CommerceEvent) and instance.kind == "wallet_adjusted":
                raise RuntimeError("fixture evidence write failed")
            return original(session, instance, **kwargs)
        with patch.object(AsyncSession, "add", fail_event):
            with self.assertRaisesRegex(RuntimeError, "evidence write failed"):
                self.adjust()
        self.assertEqual(asyncio.run(balance()), before)
        self.assertEqual(self.client.get("/admin/wallet-adjustments").json()["total"], 0)
        self.assertEqual(self.adjust().status_code, 200)
        self.assertEqual(asyncio.run(balance()), before - 100)

    def test_legacy_adjustments_show_existing_actor_without_inventing_metadata(self):
        async def seed():
            async with self.fixture.Session() as db:
                wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
                db.add(WalletLedger(wallet_id=wallet.id, agent_id=2, amount=0,
                    balance_before=wallet.balance, balance_after=wallet.balance,
                    ledger_type="admin_adjust", idempotency_key="legacy-adjustment-fixture",
                    reference_type="admin_adjust", reference_id="1", description="历史校正"))
                await db.commit()
        asyncio.run(seed())
        row = self.client.get("/admin/wallet-adjustments").json()["items"][0]
        self.assertEqual(row["actor_id"], 1)
        self.assertFalse(row["evidence_complete"])
        self.assertIsNone(row["order_id"])
        self.assertEqual(row["reason"], "历史校正")

    def test_insufficient_balance_does_not_create_adjustment_or_negative_wallet(self):
        response = self.adjust(amount=-100000000)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.client.get("/admin/wallet-adjustments").json()["total"], 0)
