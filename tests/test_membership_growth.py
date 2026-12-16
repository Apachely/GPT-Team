"""Growth follows fulfilled consumption, independently of the pricing gate."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.database import Base
from app.membership_migration import migrate_consumption_membership
from app.models import (Account, AgentCodeAllocation, AgentCommissionLedger, AgentLevel, AgentOrder, AgentOrderItem,
    AgentWallet, CardProduct, CommerceMembership, QualifiedConsumption, RechargeCard, Setting, WalletLedger)
from app.services.commerce_v3 import commerce_v3
from tests import test_agent_commerce as fixtures
from tests import test_agent_portal as portal_fixtures


class MembershipGrowthTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentCommerceTests.asyncSetUp
    asyncTearDown = fixtures.AgentCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents

    async def seed(self, *, reservation=False):
        async with self.Session() as db:
            await self._seed_product_and_agents(db, standard_price=101, buyer_balance=10000)
            db.add_all([AgentLevel(rank=0, name="Base", consumption_threshold=0, recharge_threshold=0),
                AgentLevel(rank=1, name="Silver", consumption_threshold=200, recharge_threshold=1)])
            if reservation:
                (await db.get(CardProduct, 1)).sale_mode = "reservation"
            await db.commit()

    async def buy(self, *, quantity=3, key="growth-purchase"):
        async with self.Session() as db:
            result = await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=quantity, idempotency_key=key)
            self.assertTrue(result["success"], result)
            return result["order"].id

    async def facts(self):
        async with self.Session() as db:
            account = await db.get(Account, 2)
            membership = await commerce_v3.rank(db, account)
            return {"growth": membership["qualified_amount"], "rank": membership["rank"],
                "wallet": (await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))).balance,
                "gross": account.total_consumption_amount,
                "entries": await db.scalar(select(func.count(QualifiedConsumption.id)))}

    async def test_cdk_recharge_never_awards_growth_or_upgrades(self):
        await self.seed()
        async with self.Session() as db:
            db.add(RechargeCard(code_hash=self.service.code_hash("NO-RECHARGE-GROWTH"), amount=100000, status="unused"))
            await db.commit()
            result = await self.service.redeem_recharge_card(db, agent_id=2, plaintext_code="NO-RECHARGE-GROWTH")
            self.assertTrue(result["success"], result)
        self.assertEqual(await self.facts(), {"growth": 0, "rank": 0, "wallet": 110000, "gross": 0, "entries": 0})

    async def test_legacy_purchase_partial_repeat_and_full_refund(self):
        await self.seed()
        order_id = await self.buy()
        self.assertEqual(await self.facts(), {"growth": 303, "rank": 1, "wallet": 9697, "gross": 303, "entries": 1})
        async with self.Session() as db:
            item_id = await db.scalar(select(AgentOrderItem.id).where(AgentOrderItem.order_id == order_id))
            allocation_id = await db.scalar(select(AgentCodeAllocation.id).where(AgentCodeAllocation.order_item_id == item_id))
            await db.rollback()
            result = await self.service.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id)
            self.assertTrue(result["success"], result)
            repeated = await self.service.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id)
            self.assertTrue(repeated["idempotent"], repeated)
        self.assertEqual((await self.facts())["growth"], 202)
        async with self.Session() as db:
            result = await self.service.admin_refund_order(db, order_id=order_id)
            self.assertTrue(result["success"], result)
            repeated = await self.service.admin_refund_order(db, order_id=order_id)
            self.assertTrue(repeated["idempotent"], repeated)
        self.assertEqual(await self.facts(), {"growth": 0, "rank": 0, "wallet": 10000, "gross": 303, "entries": 3})

    async def test_each_card_refund_has_exact_growth_share(self):
        await self.seed()
        order_id = await self.buy()
        async with self.Session() as db:
            item_id = await db.scalar(select(AgentOrderItem.id).where(AgentOrderItem.order_id == order_id))
            ids = list((await db.scalars(select(AgentCodeAllocation.id).where(AgentCodeAllocation.order_item_id == item_id))).all())
            await db.rollback()
            for allocation_id in reversed(ids):
                result = await self.service.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id)
                self.assertTrue(result["success"], result)
        self.assertEqual((await self.facts())["growth"], 0)
        self.assertEqual((await self.facts())["entries"], 4)

    async def test_partial_then_full_legacy_refund_only_reverses_remaining_commission(self):
        async with self.Session() as db:
            await self._seed_product_and_agents(db, standard_price=101, buyer_balance=10000,
                with_parent=True, parent_markup_bps=333)
        order_id = await self.buy()
        async with self.Session() as db:
            item_id = await db.scalar(select(AgentOrderItem.id).where(AgentOrderItem.order_id == order_id))
            allocation_id = await db.scalar(select(AgentCodeAllocation.id).where(AgentCodeAllocation.order_item_id == item_id))
            self.assertGreater(await db.scalar(select(func.sum(AgentCommissionLedger.amount))), 0)
            await db.rollback()
            self.assertTrue((await self.service.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id))["success"])
            self.assertTrue((await self.service.admin_refund_order(db, order_id=order_id))["success"])
            self.assertEqual(await db.scalar(select(func.sum(AgentCommissionLedger.amount))), 0)
            parent = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            self.assertEqual((parent.balance, parent.frozen_amount), (0, 0))
        self.assertEqual((await self.facts())["growth"], 0)
        self.assertEqual((await self.facts())["wallet"], 10000)

    async def test_failed_refund_rolls_back_wallet_and_growth(self):
        await self.seed()
        order_id = await self.buy()
        before = await self.facts()
        async with self.Session() as db:
            with patch.object(commerce_v3, "consumption", new=AsyncMock(side_effect=RuntimeError("rollback-proof"))):
                with self.assertRaisesRegex(RuntimeError, "rollback-proof"):
                    await self.service.admin_refund_order(db, order_id=order_id)
        self.assertEqual(await self.facts(), before)

    async def test_pending_reservation_has_no_growth_and_refund_is_neutral(self):
        await self.seed(reservation=True)
        order_id = await self.buy()
        self.assertEqual((await self.facts())["growth"], 0)
        async with self.Session() as db:
            result = await self.service.admin_refund_order(db, order_id=order_id)
            self.assertTrue(result["success"], result)
        self.assertEqual((await self.facts())["growth"], 0)

    async def test_repeated_settlement_does_not_duplicate_growth(self):
        await self.seed()
        order_id = await self.buy()
        await self.buy()
        async with self.Session() as db:
            order = await db.get(AgentOrder, order_id)
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == order_id))
            await commerce_v3.settle_legacy_growth(db, order, item)
            await db.commit()
        self.assertEqual((await self.facts())["entries"], 1)

    async def test_topup_qualification_is_disabled_in_both_pricing_modes(self):
        await self.seed()
        async with self.Session() as db:
            setting = Setting(key="commerce_v3_enabled", value="false")
            db.add(setting)
            for enabled in ("false", "true"):
                setting.value = enabled
                await db.flush()
                await commerce_v3.qualify_topup(db, SimpleNamespace(status="redeemed"), source="generated_cdk")
                await commerce_v3.qualify_topup(db, SimpleNamespace(status="redeemed"), source="imported_cdk")
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)

    async def test_manual_rank_is_preserved_while_refund_deducts_growth(self):
        await self.seed()
        order_id = await self.buy()
        async with self.Session() as db:
            (await db.get(Account, 2)).manual_level = 1
            await db.commit()
            self.assertTrue((await self.service.admin_refund_order(db, order_id=order_id))["success"])
        self.assertEqual((await self.facts())["growth"], 0)
        self.assertEqual((await self.facts())["rank"], 1)


class GrowthApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = portal_fixtures.AgentPortalRouteTests.asyncSetUp
    asyncTearDown = portal_fixtures.AgentPortalRouteTests.asyncTearDown

    async def test_growth_records_owner_scope_filter_pagination_and_signs(self):
        async with self.Session() as db:
            db.add_all([QualifiedConsumption(account_id=1, amount=100, event_key=f"growth-{i}", reason="fulfilled") for i in range(12)])
            db.add_all([QualifiedConsumption(account_id=1, amount=-50, event_key="growth-refund", reason="refund"),
                QualifiedConsumption(account_id=2, amount=99999, event_key="other-account", reason="fulfilled")])
            await db.commit()
        response = await self.client.get("/agent/growth", headers=self.headers_a)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["total"], 13)
        self.assertEqual(len(response.json()["items"]), 10)
        self.assertEqual(response.json()["items"][0]["amount_minor"], -50)
        self.assertTrue(all(row["amount_unit"] == "成长值" for row in response.json()["items"]))
        self.assertNotIn("99999", response.text)
        page = await self.client.get("/agent/growth?page=2", headers=self.headers_a)
        self.assertEqual(len(page.json()["items"]), 3)
        negative = await self.client.get("/agent/growth?kind=reversed", headers=self.headers_a)
        self.assertEqual(negative.json()["total"], 1)
        self.assertEqual(negative.json()["items"][0]["label"], "退款扣回")
        invalid = await self.client.get("/agent/growth?kind=private", headers=self.headers_a)
        self.assertEqual(invalid.status_code, 422)

    def test_growth_projection_is_independent_of_wallet_and_recharge(self):
        from app.routes.agent_portal import _level_progress_projection
        account = SimpleNamespace(current_level_rank=0, manual_level=None,
            total_recharge_amount=11000, total_consumption_amount=5000)
        levels = [AgentLevel(rank=0, name="Base", consumption_threshold=0, enabled=True, discount_bps=10000),
            AgentLevel(rank=1, name="Silver", consumption_threshold=30000, enabled=True, discount_bps=9500)]
        progress = _level_progress_projection(account, levels,
            {"rank": 0, "qualified_amount": 4500, "manual": False})
        self.assertEqual(progress["growth_value_minor"], 4500)
        self.assertEqual(progress["growth_target_minor"], 30000)
        self.assertEqual(progress["growth_remaining_minor"], 25500)
        self.assertEqual(progress["growth_unit"], "成长值")
        self.assertEqual(progress["levels"][1]["growth_threshold_minor"], 30000)
        self.assertEqual(progress["total_recharge_minor"], 11000)
        self.assertEqual(progress["total_consumption_minor"], progress["growth_value_minor"])
        self.assertNotIn("balance_minor", progress)


class GrowthMigrationTests(unittest.TestCase):
    def test_additive_reconciliation_preserves_money_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "growth.db"
            engine = create_engine(f"sqlite:///{path}")
            Base.metadata.create_all(engine)
            with Session(engine) as db:
                db.add_all([Account(id=i, username=f"growth{i}", email=f"growth{i}@example.test", password_hash="test",
                    role="agent", status="active", total_recharge_amount=100000, total_consumption_amount=303,
                    current_level_rank=1) for i in (1, 2)])
                db.add_all([AgentLevel(rank=0, name="Base", consumption_threshold=0),
                    AgentLevel(rank=1, name="Silver", consumption_threshold=250),
                    CardProduct(id=1, sku="growth", name="growth", standard_price=101)])
                db.flush()
                db.add_all([AgentWallet(agent_id=1, balance=9000),
                    AgentOrder(id=1, agent_id=1, total_amount=303, refunded_amount=101, status="paid", fulfillment_status="fulfilled", idempotency_key="history"),
                    CommerceMembership(account_id=1, qualified_amount=1100, grace_rank=1),
                    CommerceMembership(account_id=2, qualified_amount=0, grace_rank=1)])
                db.flush()
                db.add(AgentOrderItem(id=1, order_id=1, product_id=1, quantity=3, unit_price=101, line_total=303,
                    acquisition_price_snapshot=100, pricing_snapshot_json='{"version":1}'))
                db.flush()
                db.add_all([QualifiedConsumption(account_id=1, order_item_id=1, amount=300, event_key="legacy-sale", reason="verified_legacy_sale"),
                    QualifiedConsumption(account_id=1, order_item_id=1, amount=-100, event_key="legacy-refund", reason="verified_legacy_refund"),
                    QualifiedConsumption(account_id=1, amount=900, event_key="legacy-topup", reason="downline_topup_redeemed")])
                db.commit()
            engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                tables = ("agent_wallets", "wallet_ledgers", "agent_orders", "agent_order_items")
                before = {t: db.execute(f"SELECT * FROM {t}").fetchall() for t in tables}
                original = db.execute("SELECT * FROM qualified_consumption_ledgers ORDER BY id").fetchall()
                changes = []
                migrate_consumption_membership(db.cursor(), changes)
                self.assertEqual(db.execute("SELECT qualified_amount FROM commerce_memberships WHERE account_id=1").fetchone()[0], 202)
                self.assertEqual(db.execute("SELECT current_level_rank FROM accounts ORDER BY id").fetchall(), [(0,), (0,)])
                self.assertEqual(db.execute("SELECT * FROM qualified_consumption_ledgers WHERE id<=3 ORDER BY id").fetchall(), original)
                for table in tables:
                    self.assertEqual(db.execute(f"SELECT * FROM {table}").fetchall(), before[table])
                count = db.execute("SELECT count(*) FROM qualified_consumption_ledgers").fetchone()[0]
                migrate_consumption_membership(db.cursor(), changes)
                self.assertEqual(db.execute("SELECT count(*) FROM qualified_consumption_ledgers").fetchone()[0], count)
                self.assertEqual(len(changes), 1)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                db.commit()
