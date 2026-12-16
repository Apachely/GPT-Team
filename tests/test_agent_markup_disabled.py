"""Server-side uniform pricing, switch persistence and immutable order refunds."""
import unittest

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.dependencies.auth import require_agent, require_super_admin_session
from app.models import (Account, AgentCommissionLedger, AgentLevel, AgentOrderItem,
    AgentPricePolicy, AgentPricePolicyItem, AgentWallet, CardProduct, Setting, WalletLedger)
from app.routes import agent_admin, agent_portal
from app.services.agent_commerce import AgentCommerceService
from app.services.settings import settings_service


class AgentMarkupDisabledTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
            await db.exec_driver_sql("PRAGMA foreign_keys=ON")
        self.service = AgentCommerceService(hmac_secret="fixture-hmac")
        settings_service.clear_cache()
        async with self.Session() as db:
            db.add_all([Account(id=1, username="parent", email="parent@example.test", password_hash="fixture",
                                role="agent", status="active", current_level_rank=0, distribution_enabled=True),
                        Account(id=2, username="buyer", email="buyer@example.test", password_hash="fixture",
                                role="agent", status="active", billing_parent_id=1, current_level_rank=3),
                        AgentLevel(rank=0, name="Base", discount_bps=10000),
                        AgentLevel(rank=3, name="Legacy", discount_bps=9000),
                        CardProduct(id=1, sku="FIXTURE", name="Fixture", standard_price=100,
                                    supply_mode="instant", status="active", validity_days=30)])
            await db.flush()
            db.add_all([AgentWallet(agent_id=1, balance=0), AgentWallet(agent_id=2, balance=1000),
                        AgentPricePolicy(id=1, agent_id=1, mode="percent", value=0, percent=0, enabled=True)])
            await db.flush()
            db.add(AgentPricePolicyItem(id=1, policy_id=1, product_id=1, mode="fixed", value=140,
                                       fixed=140, enabled=True))
            await db.commit()
        self.app = FastAPI()
        self.app.include_router(agent_admin.router, prefix="/admin")
        self.app.include_router(agent_portal.router)
        async def database():
            async with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = database
        self.app.dependency_overrides[require_super_admin_session] = lambda: {
            "principal_id": 99, "role": "super_admin", "username": "fixture-admin"}
        self.app.dependency_overrides[require_agent] = lambda: {"principal_id": 2, "role": "agent"}
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://fixture")

    async def asyncTearDown(self):
        await self.client.aclose()
        settings_service.clear_cache()
        await self.engine.dispose()

    async def switch(self, enabled):
        async with self.Session() as db:
            setting = await db.scalar(select(Setting).where(Setting.key == "agent_markup_disabled"))
            if setting is None:
                setting = Setting(key="agent_markup_disabled")
                db.add(setting)
            setting.value = "true" if enabled else "false"
            await db.commit()

    async def price(self):
        async with self.Session() as db:
            result = await self.service.get_agent_price(db, agent_id=2, product_id=1)
            self.assertTrue(result["success"], result)
            return result

    async def test_switch_defaults_off_and_restores_preserved_fixed_policy(self):
        # The legacy 140 price preserves its 40 markup; this member still
        # receives their personal 90 base price while the markup is enabled.
        self.assertEqual((await self.price())["unit_price"], 130)
        await self.switch(True)
        self.assertEqual((await self.price())["unit_price"], 90)
        async with self.Session() as db:
            row = await db.get(AgentPricePolicyItem, 1)
            self.assertEqual((row.value, row.fixed, row.enabled), (140, 140, True))
        await self.switch(False)
        self.assertEqual((await self.price())["unit_price"], 130)

    async def test_disabled_uses_platform_base_price_even_if_legacy_rank_and_parent_are_invalid(self):
        await self.switch(True)
        async with self.Session() as db:
            parent = await db.get(Account, 1)
            parent.status = "disabled"
            await db.commit()
        result = await self.price()
        self.assertEqual(result["unit_price"], 90)
        self.assertEqual(result["upstream_prices"], {2: 90})

    async def test_disabled_bypasses_legacy_percent_rules_without_erasing_them(self):
        await self.switch(True)
        async with self.Session() as db:
            item = await db.get(AgentPricePolicyItem, 1)
            item.mode, item.value, item.percent, item.fixed = "percent", 3500, 3500, None
            await db.commit()
        self.assertEqual((await self.price())["unit_price"], 90)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentPricePolicyItem, 1)).percent, 3500)

    async def test_purchase_debits_platform_price_and_never_creates_new_parent_commission(self):
        await self.switch(True)
        async with self.Session() as db:
            result = await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=2, idempotency_key="uniform-purchase")
            self.assertTrue(result["success"], result)
            self.assertEqual(result["order"].total_amount, 180)
            wallets = {row.agent_id: row.balance for row in (await db.scalars(select(AgentWallet))).all()}
            self.assertEqual(wallets, {1: 0, 2: 820})
            self.assertEqual(await db.scalar(select(func.count(AgentCommissionLedger.id))), 0)
            item = await db.scalar(select(AgentOrderItem))
            self.assertEqual((item.unit_price, item.markup_bps_snapshot), (90, 0))

    async def test_old_order_replay_and_refund_keep_original_amount_and_reverse_original_commission(self):
        async with self.Session() as db:
            original = await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=2, idempotency_key="before-switch")
        self.assertTrue(original["success"], original)
        self.assertEqual(original["order"].total_amount, 260)
        await self.switch(True)
        async with self.Session() as db:
            replay = await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=2, idempotency_key="before-switch")
            self.assertTrue(replay["idempotent"])
            self.assertEqual(replay["order"].total_amount, 260)
            refund = await self.service.admin_refund_order(db, order_id=original["order"].id)
            self.assertTrue(refund["success"], refund)
            wallets = {row.agent_id: row.balance for row in (await db.scalars(select(AgentWallet))).all()}
            self.assertEqual(wallets, {1: 0, 2: 1000})
            item = await db.scalar(select(AgentOrderItem))
            self.assertEqual(item.unit_price, 130)
            commissions = (await db.scalars(select(AgentCommissionLedger).order_by(AgentCommissionLedger.id))).all()
            self.assertEqual(sum(row.amount for row in commissions), 0)

    async def test_agent_cannot_write_or_reset_price_policy_via_direct_post_while_disabled(self):
        await self.switch(True)
        for path, payload in [("/agent/pricing", {"mode": "fixed", "product_id": 1, "fixed_price": 999}),
                              ("/agent/pricing/1/inherit", {})]:
            response = await self.client.post(path, json=payload)
            self.assertEqual(response.status_code, 403, response.text)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AgentPricePolicy.id))), 1)
            self.assertEqual((await db.get(AgentPricePolicyItem, 1)).value, 140)

    async def test_admin_can_toggle_without_other_fields_and_old_client_keeps_switch_enabled(self):
        response = await self.client.post("/admin/agent-pricing/settings", json={"markup_disabled": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["settings"]["markup_disabled"])
        self.assertEqual((await self.price())["unit_price"], 90)
        old_client = await self.client.post("/admin/agent-pricing/settings", json={"max_depth": 2})
        self.assertEqual(old_client.status_code, 200, old_client.text)
        self.assertTrue(old_client.json()["settings"]["markup_disabled"])
        off = await self.client.post("/admin/agent-pricing/settings", json={"markup_disabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["settings"]["markup_disabled"])
        self.assertEqual((await self.price())["unit_price"], 130)
