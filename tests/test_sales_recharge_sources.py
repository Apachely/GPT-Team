from datetime import datetime, timedelta
import json
import unittest

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Account, AgentWallet, WalletLedger
from app.routes.agent_admin import sales_stats
from app.utils.ledger_display import recharge_source, reference_type_label


class RechargeSourceTests(unittest.TestCase):
    def test_only_explicit_sources_can_be_classified(self):
        for kind, ref, expected in (
            ("recharge", "epay_recharge", "online"),
            ("recharge", "recharge_card", "cdk"),
            ("cdk_redeem", "agent_cdk", "cdk"),
            ("external_cdk_credit", "imported_cdk", "cdk"),
            ("recharge", None, "other"), ("recharge", "future_gateway", "other"),
            ("refund", "epay_recharge", None), ("admin_adjust", "recharge_card", None),
            ("cdk_redeem", None, None), ("external_cdk_debit", "imported_cdk", None),
        ):
            with self.subTest(kind=kind, ref=ref):
                self.assertEqual(recharge_source(kind, ref), expected)
        self.assertEqual(reference_type_label("epay_recharge"), "在线充值")


class SalesRechargeSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.day = datetime(2026, 9, 24)
        self.records = (
            ("recharge", "epay_recharge", 10000, 0),
            ("recharge", "epay_recharge", 20000, 1),
            ("recharge", "recharge_card", 30000, 0),
            ("cdk_redeem", "agent_cdk", 40000, 0),
            ("external_cdk_credit", "imported_cdk", 50000, 1),
            ("recharge", None, 6000, 0),
            ("recharge", "future_gateway", 7000, 1),
            ("refund", "epay_recharge", -5000, 1),
            ("commission_debt_repayment", "epay_recharge", -1000, 1),
            ("recharge", "recharge_card", 0, 0),
            ("recharge", "epay_recharge", 99000, -1),
            ("recharge", "epay_recharge", 98000, 2),
        )
        async with self.Session() as db:
            db.add(Account(id=1, username="source-fixture", email="source@example.test",
                           password_hash="fixture", role="agent", status="active"))
            wallet = AgentWallet(id=1, agent_id=1, balance=1000000)
            db.add(wallet)
            await db.flush()
            balance = 1000000
            for index, (kind, ref, amount, day) in enumerate(self.records):
                db.add(WalletLedger(wallet_id=1, agent_id=1, amount=amount,
                    balance_before=balance, balance_after=balance + amount, ledger_type=kind,
                    idempotency_key=f"source-{index}", reference_type=ref, reference_id=str(index),
                    created_at=self.day + timedelta(days=day)))
                balance += amount
            wallet.balance = balance
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def report(self, start="2026-09-24", end="2026-09-25"):
        async with self.Session() as db:
            before = list((await db.execute(select(
                WalletLedger.id, WalletLedger.amount, WalletLedger.balance_after,
                WalletLedger.ledger_type, WalletLedger.reference_type))).all())
            balance = (await db.get(AgentWallet, 1)).balance
            response = await sales_stats(start_date=start, end_date=end, db=db, principal={})
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertFalse(db.new or db.dirty or db.deleted)
            self.assertEqual(before, list((await db.execute(select(
                WalletLedger.id, WalletLedger.amount, WalletLedger.balance_after,
                WalletLedger.ledger_type, WalletLedger.reference_type))).all()))
            self.assertEqual((await db.get(AgentWallet, 1)).balance, balance)
            return json.loads(response.body)

    async def test_online_cards_and_unknown_sources_are_disjoint(self):
        data = await self.report()
        summary = data["summary"]
        for source, amount, count_key, count in (
            ("online", 30000, "online_recharge_count", 2),
            ("cdk", 120000, "cdk_redeemed_count", 3),
            ("other", 13000, "other_recharge_count", 2),
        ):
            key = f"{source}_recharge_amount"
            self.assertEqual(summary[key], amount)
            self.assertEqual(summary[f"{key}_minor"], amount)
            self.assertEqual(summary[count_key], count)
            self.assertEqual(sum(row[key] for row in data["trend"]), amount)
        self.assertEqual(summary["cdk_fee_amount"], 216)
        self.assertEqual(summary["ledger_inflow_amount"], 163000)
        self.assertEqual(summary["ledger_outflow_amount"], 6000)
        self.assertEqual(summary["ledger_net_amount"], 157000)

    async def test_empty_days_and_date_boundaries_do_not_reclassify_payments(self):
        data = await self.report("2026-09-25", "2026-09-25")
        self.assertEqual(data["summary"]["online_recharge_amount"], 20000)
        self.assertEqual(data["summary"]["cdk_recharge_amount"], 50000)
        empty = await self.report("2026-09-27", "2026-09-28")
        self.assertEqual(len(empty["trend"]), 2)
        for source in ("online", "cdk", "other"):
            self.assertEqual(empty["summary"][f"{source}_recharge_amount"], 0)
            self.assertTrue(all(row[f"{source}_recharge_amount"] == 0 for row in empty["trend"]))
