"""Current-tree order visibility and filter-consistent financial summaries."""
from datetime import timedelta
import json
import unittest

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.dependencies.auth import require_agent
from app.models import Account, AgentCodeAllocation, AgentCommissionLedger, AgentOrder, AgentOrderItem, AgentReferral, CardProduct, ManualInventoryItem, RedemptionCode
from app.routes import agent_portal
from app.services.encryption import encryption_service
from app.services.settings import settings_service
from app.utils.time_utils import get_now


class DistributorOrdersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            for account_id, parent, distributor in ((1, None, True), (2, 1, False), (3, 2, False), (4, None, True), (5, 4, False)):
                db.add(Account(id=account_id, username=f"user-{account_id}", display_name=f"客户 {account_id}", agent_no=f"AG-TEST{account_id}", password_hash="unused", email=f"u{account_id}@example.test", role="agent", status="active", billing_parent_id=parent, distribution_enabled=distributor))
            db.add(CardProduct(id=1, name="明细商品", sku="TEST", standard_price=100, status="active"))
            db.add(AgentReferral(agent_id=5, billing_parent_id=1, root_agent_id=1, depth=1, referral_code="old-relation", status="active"))
            await db.commit()
        self.app = FastAPI()
        self.app.include_router(agent_portal.router)
        async def override_db():
            async with self.Session() as db:
                yield db
        async def override_agent(request: Request):
            return {"principal_id": int(request.headers.get("X-Test-Agent", "1")), "role": "agent"}
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[require_agent] = override_agent
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")
        self.headers = {"X-Workspace-Data": "1"}

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        settings_service.clear_cache()

    async def order(self, owner, *, total=100, refunded=0, status="paid", created=None, parts=1, secret=False):
        async with self.Session() as db:
            order = AgentOrder(agent_id=owner, idempotency_key=f"order-{owner}-{get_now().isoformat()}", total_amount=total, refunded_amount=refunded, status=status, created_at=created or get_now())
            db.add(order)
            await db.flush()
            for index in range(parts):
                item = AgentOrderItem(order_id=order.id, product_id=1, quantity=1, unit_price=total // parts, line_total=total // parts, product_snapshot_json=json.dumps({"name": "下单商品名称"}))
                db.add(item)
                await db.flush()
                if secret:
                    code = RedemptionCode(code=f"PRIVATE-CODE-{order.id}-{index}", status="unused")
                    db.add(code)
                    await db.flush()
                    db.add(AgentCodeAllocation(agent_id=owner, order_item_id=item.id, redemption_code_id=code.id, status="allocated"))
                    db.add(ManualInventoryItem(product_id=1, order_item_id=item.id, status="delivered", payload_kind="text", payload_encrypted=encryption_service.encrypt_token("PRIVATE-MANUAL-PAYLOAD")))
            await db.commit()
            return order.id

    async def listing(self, query="", viewer=1, params=None):
        return await self.client.get(f"/agent/orders{query}", params=params, headers={**self.headers, "X-Test-Agent": str(viewer)})

    async def test_customer_card_search_runs_before_pagination(self):
        owned = await self.order(2, secret=True, parts=2, total=600)
        await self.order(4, secret=True)
        for _ in range(21):
            await self.order(2)
        for keyword in (f"PRIVATE-CODE-{owned}-1", f"  private-code-{owned}-1  "):
            with self.subTest(keyword=keyword):
                result = await self.listing(viewer=2, params={"q": keyword})
                self.assertEqual(result.status_code, 200, result.text)
                data = result.json()
                self.assertEqual([row["id"] for row in data["orders"]], [owned])
                self.assertEqual(data["pagination"]["total"], 1)
                self.assertEqual(data["order_stats"]["net_minor"], 600)
                self.assertNotIn("codes", data["orders"][0])
                self.assertNotIn("PRIVATE-MANUAL-PAYLOAD", result.text)
        second_page = (await self.listing(viewer=2, params={"q": f"PRIVATE-CODE-{owned}-", "page": 2})).json()
        self.assertEqual(second_page["orders"], [])
        self.assertEqual(second_page["pagination"]["total"], 1)
        self.assertEqual(second_page["order_stats"]["order_count"], 1)

    async def test_distributor_card_search_preserves_order_scopes(self):
        orders = {owner: await self.order(owner, secret=True) for owner in range(1, 6)}
        for scope, visible in (("own", {1}), ("customers", {2, 3}), ("all", {1, 2, 3})):
            for owner, order_id in orders.items():
                with self.subTest(scope=scope, owner=owner):
                    result = await self.listing(params={"scope": scope, "q": f"PRIVATE-CODE-{order_id}-0"})
                    self.assertEqual(result.status_code, 200, result.text)
                    data = result.json()
                    expected = [order_id] if owner in visible else []
                    self.assertEqual([row["id"] for row in data["orders"]], expected)
                    self.assertEqual(data["pagination"]["total"], len(expected))
                    self.assertEqual(data["order_stats"]["order_count"], len(expected))
                    for row in data["orders"]:
                        self.assertNotIn("codes", row)
                        if owner != 1:
                            self.assertFalse(row["can_download"])
                            self.assertFalse(row["can_cancel"])
        other = await self.listing(viewer=2, params={"q": f"PRIVATE-CODE-{orders[3]}-0"})
        self.assertEqual(other.json()["orders"], [])
        denied = await self.listing(viewer=2, params={"scope": "all", "q": f"PRIVATE-CODE-{orders[3]}-0"})
        self.assertEqual(denied.status_code, 403)

    async def test_card_search_does_not_retain_old_distributor_access(self):
        child = await self.order(2, secret=True)
        params = {"scope": "customers", "q": f"PRIVATE-CODE-{child}-0"}
        self.assertEqual([row["id"] for row in (await self.listing(params=params)).json()["orders"]], [child])
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = 4
            await db.commit()
        self.assertEqual((await self.listing(params=params)).json()["orders"], [])
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = 1
            (await db.get(Account, 1)).distribution_enabled = False
            await db.commit()
        self.assertEqual((await self.listing(params=params)).status_code, 403)

    async def test_card_search_deduplicates_items_and_keeps_other_filters(self):
        start = get_now().replace(hour=0, minute=0, second=0, microsecond=0)
        owned = await self.order(2, secret=True, parts=2, total=800, refunded=200, created=start)
        async with self.Session() as db:
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == owned).order_by(AgentOrderItem.id))
            code = RedemptionCode(code=f"PRIVATE-CODE-{owned}-extra", status="used")
            db.add(code)
            await db.flush()
            db.add(AgentCodeAllocation(agent_id=2, order_item_id=item.id, redemption_code_id=code.id, status="redeemed"))
            await db.commit()
        params = {"scope": "customers", "q": f"PRIVATE-CODE-{owned}-", "status": "partially_refunded",
                  "start_date": start.date().isoformat(), "end_date": start.date().isoformat()}
        data = (await self.listing(params=params)).json()
        self.assertEqual([row["id"] for row in data["orders"]], [owned])
        self.assertEqual(data["pagination"]["total"], 1)
        self.assertEqual((data["order_stats"]["sales_minor"], data["order_stats"]["refund_minor"], data["order_stats"]["net_minor"]), (800, 200, 600))
        self.assertEqual((await self.listing(params={**params, "status": "refunded"})).json()["orders"], [])
        tomorrow = (start + timedelta(days=1)).date().isoformat()
        self.assertEqual((await self.listing(params={**params, "start_date": tomorrow, "end_date": tomorrow})).json()["orders"], [])
        used_card = (await self.listing(viewer=2, params={"q": code.code})).json()
        self.assertEqual([row["id"] for row in used_card["orders"]], [owned])

    async def test_card_search_treats_wildcards_as_literal_text(self):
        literal = await self.order(2, secret=True)
        await self.order(2, secret=True)
        async with self.Session() as db:
            code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == f"PRIVATE-CODE-{literal}-0"))
            code.code = "LITERAL%_CARD\\END"
            await db.commit()
        for keyword in ("%", "_", "\\", "LITERAL%_CARD\\END"):
            with self.subTest(keyword=keyword):
                data = (await self.listing(viewer=2, params={"q": keyword})).json()
                self.assertEqual([row["id"] for row in data["orders"]], [literal])
                self.assertEqual(data["pagination"]["total"], 1)
        missing = (await self.listing(viewer=2, params={"q": "' OR 1=1 --"})).json()
        self.assertEqual(missing["orders"], [])

    async def test_legacy_order_search_accepts_cards_and_advertises_them(self):
        owned = await self.order(2, secret=True)
        response = await self.client.get("/agent/orders", params={"q": f"PRIVATE-CODE-{owned}-0"}, headers={"X-Test-Agent": "2"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(f'data-order-id="{owned}"', response.text)
        self.assertIn('placeholder="订单号 / 卡密 / 商品 / 客户"', response.text)

    async def test_current_tree_scopes_exclude_other_and_moved_accounts(self):
        own = await self.order(1)
        child = await self.order(2)
        nested = await self.order(3)
        other = await self.order(4)
        moved = await self.order(5)
        self.assertEqual([row["id"] for row in (await self.listing()).json()["orders"]], [own])
        customers = (await self.listing("?scope=customers")).json()
        self.assertEqual({row["id"] for row in customers["orders"]}, {child, nested})
        self.assertTrue(all(not row["is_own"] and not row["can_download"] for row in customers["orders"]))
        self.assertEqual({row["id"] for row in (await self.listing("?scope=all")).json()["orders"]}, {own, child, nested})
        for forbidden in (other, moved):
            self.assertEqual((await self.client.get(f"/agent/orders/{forbidden}", headers=self.headers)).status_code, 404)
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = 4
            await db.commit()
        self.assertEqual((await self.listing("?scope=customers")).json()["orders"], [])
        self.assertEqual((await self.client.get(f"/agent/orders/{nested}", headers=self.headers)).status_code, 404)

    async def test_ordinary_and_revoked_distributor_cannot_expand_order_access(self):
        child = await self.order(2)
        for scope in ("customers", "all"):
            self.assertEqual((await self.listing(f"?scope={scope}", viewer=2)).status_code, 403)
        async with self.Session() as db:
            (await db.get(Account, 1)).distribution_enabled = False
            await db.commit()
        self.assertEqual((await self.listing("?scope=all")).status_code, 403)
        self.assertEqual((await self.client.get(f"/agent/orders/{child}", headers=self.headers)).status_code, 404)
        self.assertEqual((await self.listing("?scope=invalid")).status_code, 422)

    async def test_deleted_intermediate_and_independent_distributor_stop_order_visibility(self):
        order_id = await self.order(3)
        for changes in ({"status": "deleted"}, {"status": "active", "distribution_enabled": True}):
            async with self.Session() as db:
                account = await db.get(Account, 2)
                for key, value in changes.items():
                    setattr(account, key, value)
                await db.commit()
            self.assertEqual((await self.listing("?scope=customers")).json()["orders"], [])
            self.assertEqual((await self.client.get(f"/agent/orders/{order_id}", headers=self.headers)).status_code, 404)

    async def test_customer_detail_is_read_only_and_own_secret_delivery_is_unchanged(self):
        child = await self.order(2, secret=True)
        detail = await self.client.get(f"/agent/orders/{child}", headers=self.headers)
        self.assertEqual(detail.status_code, 200, detail.text)
        projection = detail.json()["order"]
        self.assertFalse(projection["is_own"])
        self.assertFalse(projection["can_download"])
        self.assertFalse(projection["can_cancel"])
        self.assertEqual(projection["delivery_items"], [])
        self.assertEqual(projection["manual_delivery_items"], [])
        self.assertNotIn("codes", projection)
        self.assertNotIn("PRIVATE-", detail.text)
        self.assertEqual(projection["items"][0]["product_name"], "下单商品名称")
        html = await self.client.get(f"/agent/orders/{child}")
        self.assertIn('aria-label="客户订单明细"', html.text)
        self.assertNotIn("data-agent-download", html.text)
        self.assertEqual((await self.client.get(f"/agent/orders/{child}/download")).status_code, 404)
        self.assertEqual((await self.client.post(f"/agent/orders/{child}/cancel", json={})).status_code, 404)
        own = await self.client.get(f"/agent/orders/{child}", headers={**self.headers, "X-Test-Agent": "2"})
        self.assertTrue(own.json()["order"]["is_own"])
        self.assertIn("PRIVATE-CODE", own.text)
        self.assertIn("PRIVATE-MANUAL-PAYLOAD", own.text)

    async def test_statistics_deduplicate_items_and_use_all_filtered_pages(self):
        start = get_now().replace(hour=0, minute=0, second=0, microsecond=0)
        partial = await self.order(2, total=1000, refunded=200, parts=2, created=start)
        await self.order(3, total=500, refunded=500, status="refunded", created=start + timedelta(hours=1))
        await self.order(2, total=900, status="pending", created=start)
        await self.order(2, total=800, refunded=800, status="cancelled", created=start)
        await self.order(2, total=9999, created=start - timedelta(seconds=1))
        await self.order(2, total=8888, created=start + timedelta(days=1))
        for _ in range(20):
            await self.order(2, total=100, created=start + timedelta(hours=2))
        async with self.Session() as db:
            for amount, kind, key in ((120, "commission", "c1"), (-20, "commission_reversal", "c1:allocation:1:reversal"), (9, "referral_reward", "r1"), (-9, "commission_reversal", "r1:reversal")):
                db.add(AgentCommissionLedger(order_id=partial, from_agent_id=2, to_agent_id=1, amount=amount, commission_type=kind, idempotency_key=key))
            await db.commit()
        day = start.date().isoformat()
        result = await self.listing(f"?scope=customers&start_date={day}&end_date={day}&page=2")
        self.assertEqual(result.status_code, 200, result.text)
        data = result.json()
        self.assertEqual(len(data["orders"]), 4)
        stats = data["order_stats"]
        self.assertEqual((stats["order_count"], stats["paid_order_count"], stats["refunded_order_count"]), (24, 22, 2))
        self.assertEqual((stats["sales_minor"], stats["refund_minor"], stats["net_minor"]), (3500, 700, 2800))
        self.assertEqual((stats["today_order_count"], stats["today_net_minor"], stats["commission_net_minor"]), (22, 2800, 100))
        filtered = (await self.listing(f"?scope=customers&start_date={day}&end_date={day}&status=partially_refunded")).json()
        self.assertEqual([row["id"] for row in filtered["orders"]], [partial])
        self.assertEqual(filtered["order_stats"]["net_minor"], 800)
        html = await self.client.get(f"/agent/orders?scope=customers&start_date={day}&end_date={day}&status=paid&q=明细商品")
        self.assertEqual(html.status_code, 200, html.text)
        self.assertIn("scope=customers", html.text)
        self.assertIn(f"start_date={day}", html.text)

    async def test_date_validation_and_cyclic_tree_are_bounded(self):
        for query in ("?start_date=2026-02-30", "?start_date=20260914", "?end_date=9999-12-31", "?start_date=2026-09-15&end_date=2026-09-14"):
            self.assertEqual((await self.listing(query)).status_code, 422)
        async with self.Session() as db:
            (await db.get(Account, 1)).billing_parent_id = 3
            await db.commit()
            self.assertEqual(await agent_portal._current_order_customer_ids(db, 1), [2, 3])
