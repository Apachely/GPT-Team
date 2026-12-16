"""代理门户路由契约与真实 SQLite 隔离测试。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_agent
from app.models import (
    Account,
    AgentInviteCode,
    AgentLevel,
    AgentPricePolicy,
    AgentPricePolicyItem,
    AgentWallet,
    CardProduct,
    RechargeCard,
    Setting,
    Team,
    TeamSeatPool,
)
from app.routes import agent_portal
from app.services.account_auth import account_session_payload
from app.services.agent_commerce import AgentCommerceService
from app.services.agent_registration import REUSABLE_INVITE_MAX_USES
from app.services.encryption import encryption_service


SECRET = "agent-portal-test-secret"


class AgentPortalRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_self_refund_api_rechecks_owner_permission_and_projection(self):
        from sqlalchemy import func
        from app.models import AgentCodeAllocation, AgentOrderItem, WalletLedger
        async with self.Session() as db:
            result = await agent_portal.agent_commerce_service.purchase_and_generate_codes(
                db, agent_id=1, product_id=1, quantity=2, idempotency_key="api-self-refund", cooldown_seconds=0)
            self.assertTrue(result["success"], result)
            order_id = result["order"].id
            ids = list((await db.scalars(select(AgentCodeAllocation.id).join(AgentOrderItem)
                .where(AgentOrderItem.order_id == order_id).order_by(AgentCodeAllocation.id))).all())
        detail = await self.client.get(f"/agent/orders/{order_id}",
            headers={**self.headers_a, "X-Workspace-Data": "1"})
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertTrue(any(row["can_self_refund"] for row in detail.json()["order"]["delivery_items"]))
        path = f"/agent/orders/{order_id}/allocations/{ids[0]}/refund"
        self.assertEqual((await self.client.post(path, headers=self.headers_b)).status_code, 404)
        async with self.Session() as db:
            (await db.get(Account, 1)).distribution_enabled = False
            await db.commit()
        self.assertEqual((await self.client.post(path, headers=self.headers_a)).status_code, 403)
        async with self.Session() as db:
            (await db.get(Account, 1)).distribution_enabled = True
            await db.commit()
        first = await self.client.post(path, headers=self.headers_a)
        self.assertEqual(first.status_code, 200, first.text)
        retry = await self.client.post(path, headers=self.headers_a)
        self.assertTrue(retry.json()["idempotent"], retry.text)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))
                .where(WalletLedger.ledger_type == "refund")), 1)
        detail = await self.client.get(f"/agent/orders/{order_id}",
            headers={**self.headers_a, "X-Workspace-Data": "1"})
        self.assertFalse(any(row["allocation_id"] == ids[0] for row in detail.json()["order"]["delivery_items"]))

    async def test_disabled_invite_creation_blocks_both_create_and_replacement(self):
        async with self.Session() as db:
            db.add(Setting(key="agent_invite_creation_enabled", value="false"))
            legacy = AgentInviteCode(agent_id=1, invite_type="agent", code_hash="legacy-disabled-switch", depth=2, status="active")
            db.add(legacy)
            await db.commit()
            legacy_id = legacy.id
        create = await self.client.post("/agent/invites", headers=self.headers_a, json={})
        replace = await self.client.post(f"/agent/invites/{legacy_id}/replace", headers=self.headers_a, json={})
        self.assertEqual((create.status_code, replace.status_code), (403, 403))
        page = await self.client.get("/agent/invites", headers=self.headers_a)
        self.assertIn("平台已关闭会员创建邀请码", page.text)
        self.assertNotIn('action="/agent/invites"', page.text)
        modern = await self.client.get("/agent/invites", headers={**self.headers_a, "X-Workspace-Data": "1"})
        self.assertFalse(modern.json()["can_create"])
        self.assertEqual(modern.json()["create_invite_reason"], "平台已关闭会员创建邀请码")
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentInviteCode, legacy_id)).status, "active")

    async def test_terminal_level_creation_is_denied_from_live_account_relationship(self):
        async with self.Session() as db:
            parent = await db.get(Account, 2)
            parent.billing_parent_id = 1
            db.add(Account(id=3, username="third-level", email="third@example.test", role="agent", status="active", password_hash="unused", billing_parent_id=2, distribution_enabled=True))
            db.add(Setting(key="agent_referral_max_depth", value="3"))
            await db.commit()
        response = await self.client.post("/agent/invites", headers={"X-Test-Agent": "3"}, json={})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn("没有权限创建邀请码", response.text)

    async def asyncSetUp(self):
        from app.services.settings import settings_service
        settings_service.clear_cache()
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self.Session = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.exec_driver_sql("PRAGMA foreign_keys=ON")

        async with self.Session() as db:
            db.add_all([
                Account(
                    id=1,
                    agent_uuid="00000000-0000-0000-0000-000000000001",
                    agent_no="AG-AAAA2222",
                    username="agent-a",
                    email="a@example.test",
                    password_hash="test-only",
                    role="agent",
                    status="active",
                    display_name="代理 A",
                    distribution_enabled=True,
                ),
                Account(
                    id=2,
                    agent_uuid="00000000-0000-0000-0000-000000000002",
                    agent_no="AG-BBBB3333",
                    username="agent-b",
                    email="b@example.test",
                    password_hash="test-only",
                    role="agent",
                    status="active",
                    display_name="代理 B",
                    distribution_enabled=True,
                ),
                AgentLevel(
                    rank=0, name="L0", recharge_threshold=0,
                    consumption_threshold=0,
                ),
                CardProduct(
                    id=1, sku="TEAM-TEST", name="测试 Team 卡",
                    standard_price=100, pickup_price=100, supply_mode="instant", validity_days=30,
                    metadata_json=json.dumps({"description": "真实商品说明"}),
                    status="active",
                ),
                AgentWallet(agent_id=1, balance=1_000),
                AgentWallet(agent_id=2, balance=1_000),
            ])
            await db.commit()

        self.app = FastAPI()

        async def override_db():
            async with self.Session() as db:
                yield db

        async def override_agent(request: Request):
            role = request.headers.get("X-Test-Role", "agent")
            if role != "agent":
                raise HTTPException(status_code=403, detail="需要代理账号权限")
            try:
                agent_id = int(request.headers.get("X-Test-Agent", "1"))
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="代理身份无效") from exc
            return {"principal_id": agent_id, "role": "agent", "display_name": f"代理 {agent_id}"}

        self.app.include_router(agent_portal.router)
        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[require_agent] = override_agent
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
        )
        self.headers_a = {"X-Test-Agent": "1"}
        self.headers_b = {"X-Test-Agent": "2"}

    async def asyncTearDown(self):
        from app.services.settings import settings_service
        settings_service.clear_cache()
        await self.client.aclose()
        await self.engine.dispose()

    async def test_plain_member_cannot_use_distributor_pages_or_mutations(self):
        async with self.Session() as db:
            member = await db.get(Account, 1)
            member.distribution_enabled = False
            await db.commit()
        for path in ("/agent/network", "/agent/pricing", "/agent/invites"):
            with self.subTest(path=path):
                self.assertEqual((await self.client.get(path, headers=self.headers_a)).status_code, 403)
        for path, payload in (
            ("/agent/invites", {}),
            ("/agent/pricing", {"product_id": 1, "mode": "fixed", "fixed_price_yuan": "1.00"}),
        ):
            with self.subTest(path=path):
                self.assertEqual((await self.client.post(path, headers=self.headers_a, json=payload)).status_code, 403)

    async def test_distributor_pickup_cost_is_distinct_from_customer_price_floor(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.pickup_price = 90
            child = await db.get(Account, 2)
            child.billing_parent_id = 1
            await db.commit()
        saved = await self.client.post("/agent/pricing", headers=self.headers_a,
            data={"mode": "fixed", "product_id": "1", "fixed_price_yuan": "1.25"})
        self.assertEqual(saved.status_code, 200)
        response = await self.client.get("/agent/pricing",
            headers={**self.headers_b, "X-Workspace-Data": "1"})
        row = response.json()["pricing"][0]
        self.assertEqual(row["agent_price_minor"], 115)
        self.assertEqual(row["minimum_outbound_price_minor"], 125)

    async def test_workbench_dialog_pages_keep_shared_interactions_without_admin_styles(self):
        for path, drawer in (("/agent/support", "agentSupportDrawer"),):
            response = await self.client.get(path, headers=self.headers_a)
            self.assertEqual(response.status_code, 200)
            self.assertIn('/static/js/workspace.js?', response.text)
            self.assertIn('/static/css/agent-workbench.css?', response.text)
            self.assertNotIn('/static/css/workspace.css?', response.text)
            self.assertIn('data-workspace-open="' + drawer + '"', response.text)
            self.assertIn('id="' + drawer + '"', response.text)

        ledger = await self.client.get("/agent/ledger", headers=self.headers_a)
        self.assertEqual(ledger.status_code, 200)
        self.assertIn('href="#balanceRedemption"', ledger.text)
        self.assertIn('id="balanceRedemption"', ledger.text)
        self.assertNotIn('id="agentRechargeDrawer"', ledger.text)

    async def _purchase_for(self, agent_id: int, key: str = "seed-order"):
        service = AgentCommerceService(hmac_secret=SECRET)
        async with self.Session() as db:
            return await service.purchase_and_generate_codes(
                db,
                agent_id=agent_id,
                product_id=1,
                quantity=1,
                idempotency_key=key,
            )

    async def test_agent_cannot_view_or_download_other_agent_order(self):
        result = await self._purchase_for(2, "agent-b-order")
        order_id = result["order"].id

        detail = await self.client.get(f"/agent/orders/{order_id}", headers=self.headers_a)
        download = await self.client.get(
            f"/agent/orders/{order_id}/download", headers=self.headers_a
        )

        self.assertEqual(detail.status_code, 404)
        self.assertEqual(download.status_code, 404)

    async def test_insufficient_balance_is_409(self):
        async with self.Session() as db:
            wallet = await db.get(AgentWallet, 1)
            wallet.balance = 50
            await db.commit()

        response = await self.client.post(
            "/agent/orders",
            headers={**self.headers_a, "Idempotency-Key": "insufficient-route"},
            json={"product_id": 1, "quantity": 1},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"]["code"], "INSUFFICIENT_BALANCE")

    async def test_order_idempotency_returns_same_order(self):
        first = await self.client.post(
            "/agent/orders",
            headers={**self.headers_a, "Idempotency-Key": "route-idempotent"},
            json={"product_id": 1, "quantity": 1},
        )
        second = await self.client.post(
            "/agent/orders",
            headers={**self.headers_a, "Idempotency-Key": "route-idempotent"},
            json={"product_id": 1, "quantity": 1},
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["order_id"], second.json()["order_id"])
        self.assertTrue(second.json()["idempotent"])

    async def test_recharge_and_invite_permission(self):
        service = AgentCommerceService(hmac_secret=SECRET)
        async with self.Session() as db:
            db.add(RechargeCard(
                code_hash=service.code_hash("RC-ROUTE", hmac_secret=SECRET),
                amount=250,
                status="unused",
            ))
            await db.commit()

        with patch.object(
            agent_portal,
            "settings",
            SimpleNamespace(app_name="测试", effective_encryption_key=SECRET),
        ):
            recharge = await self.client.post(
                "/agent/recharge/cards",
                headers=self.headers_a,
                json={"card_code": "RC-ROUTE"},
            )
            missing_recharge = await self.client.post(
                "/agent/recharge/cards",
                headers=self.headers_a,
                json={"card_code": "RC-NOT-FOUND"},
            )
            invite = await self.client.post(
                "/agent/invites",
                headers=self.headers_a,
                data={
                    "max_uses": "2",
                    "expires_days": "30",
                    "csrf_token": "already-validated-by-middleware",
                },
            )

        self.assertEqual(recharge.status_code, 200)
        self.assertEqual(recharge.json()["amount_minor"], 250)
        self.assertEqual(missing_recharge.status_code, 422, missing_recharge.text)
        self.assertIn("充值卡未匹配", missing_recharge.json()["detail"]["message"])
        self.assertEqual(invite.status_code, 200)
        self.assertTrue(invite.json()["invite_code"])

        denied = await self.client.post(
            "/agent/invites",
            headers={**self.headers_a, "X-Test-Role": "user"},
            json={"max_uses": 1},
        )
        self.assertEqual(denied.status_code, 403)

    async def test_download_is_no_store_and_detail_displays_code(self):
        result = await self._purchase_for(1, "download-route")
        order_id = result["order"].id
        code = result["codes"][0]

        detail = await self.client.get(f"/agent/orders/{order_id}", headers=self.headers_a)
        download = await self.client.get(
            f"/agent/orders/{order_id}/download", headers=self.headers_a
        )

        self.assertEqual(detail.status_code, 200)
        self.assertIn(code.encode(), detail.content)
        self.assertIn('data-copy-success="卡密已复制"', detail.text)
        self.assertIn("agent-delivery-meta", detail.text)
        self.assertEqual(download.status_code, 200)
        self.assertIn(code.encode(), download.content)
        self.assertIn("no-store", download.headers.get("cache-control", ""))
        self.assertEqual(download.headers.get("pragma"), "no-cache")

    async def test_order_reserved_card_is_delivered_during_timer_buffer(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode = "order"
            product.delivery_delay_minutes = 30
            product.valid_hours_after_redeem = 4
            db.add(Team(
                id=10,
                email="buffer-owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-buffer",
                current_members=0,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await db.commit()

        result = await self._purchase_for(1, "buffer-visible-order")
        code = result["codes"][0]
        detail = await self.client.get(
            f"/agent/orders/{result['order'].id}", headers=self.headers_a,
        )
        listing = await self.client.get("/agent/orders", headers=self.headers_a)
        products = await self.client.get("/agent/products", headers=self.headers_a)

        self.assertEqual(detail.status_code, 200)
        self.assertIn(code, detail.text)
        self.assertIn("已交付未兑换 · 缓冲期", detail.text)
        self.assertIn("缓冲期内 · 尚未开始计时", detail.text)
        self.assertIn("开始计时", detail.text)
        self.assertIn("缓冲时间", detail.text)
        self.assertIn("30 分钟", detail.text)
        self.assertIn("卡密有效期", detail.text)
        self.assertIn("4 小时", detail.text)
        self.assertIn("席位释放", detail.text)
        self.assertIn("已交付未兑换 · 缓冲期", listing.text)
        self.assertIn("商品采购", products.text)
        self.assertIn("下单即交付，30 分钟缓冲后开始计时", products.text)

    async def test_refunded_order_hides_delivery_and_blocks_download(self):
        result = await self._purchase_for(1, "refunded-portal-order")
        service = AgentCommerceService(hmac_secret=SECRET)
        async with self.Session() as db:
            refund = await service.admin_refund_order(
                db, order_id=result["order"].id,
            )
        self.assertTrue(refund["success"])

        detail = await self.client.get(
            f"/agent/orders/{result['order'].id}", headers=self.headers_a,
        )
        download = await self.client.get(
            f"/agent/orders/{result['order'].id}/download", headers=self.headers_a,
        )
        self.assertEqual(detail.status_code, 200)
        self.assertIn("已退款", detail.text)
        self.assertIn("交付内容已随退款作废", detail.text)
        self.assertNotIn("下载交付文件", detail.text)
        self.assertEqual(download.status_code, 409)
        self.assertIn("订单已退款", download.text)

    async def test_recharge_page_uses_admin_purchase_link(self):
        from app.services.settings import settings_service
        settings_service.clear_cache()
        async with self.Session() as db:
            db.add(Setting(
                key="agent_card_purchase_url",
                value="https://cards.example.test/buy",
            ))
            await db.commit()
        page = await self.client.get("/agent/recharge", headers=self.headers_a)
        self.assertEqual(page.status_code, 200)
        self.assertIn("购买充值卡", page.text)
        self.assertIn("https://cards.example.test/buy", page.text)
        self.assertIn('rel="noopener noreferrer"', page.text)

    async def test_product_catalog_uses_purchase_link_and_hides_category_label(self):
        from app.services.settings import settings_service
        settings_service.clear_cache()
        async with self.Session() as db:
            db.add(Setting(
                key="agent_card_purchase_url",
                value="https://cards.example.test/agent-buy",
            ))
            product = await db.get(CardProduct, 1)
            product.metadata_json = json.dumps({
                "description": "真实商品说明",
                "category_name": "不应展示的内部分类",
            })
            await db.commit()

        page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertEqual(page.status_code, 200)
        self.assertIn("https://cards.example.test/agent-buy", page.text)
        self.assertIn("前往卡网购卡", page.text)
        self.assertIn('target="_blank"', page.text)
        self.assertIn('rel="noopener noreferrer"', page.text)
        self.assertNotIn("不应展示的内部分类", page.text)
        self.assertIn("测试 Team 卡", page.text)

    def test_product_catalog_is_compact_horizontal_scroller(self):
        template = (Path(__file__).resolve().parents[1] / "app/templates/agent/products.html").read_text(encoding="utf-8")
        css = (Path(__file__).resolve().parents[1] / "app/static/css/agent.css").read_text(encoding="utf-8")
        js = (Path(__file__).resolve().parents[1] / "app/static/js/agent.js").read_text(encoding="utf-8")
        self.assertIn("agent-product-tags", template)
        self.assertIn("data-product-seat-type=\"{{ product.inventory_seat_key }}\"", template)
        self.assertIn("data-product-stock-value", template)
        self.assertNotIn("data-product-unredeemed", template)
        self.assertNotIn("data-product-occupied", template)
        self.assertNotIn("已售待兑换", template)
        self.assertNotIn("已兑换占用", template)
        self.assertNotIn("data-seat-pool-note", template)
        self.assertIn("data-product-quantity", template)
        self.assertIn("void refresh();", js)
        self.assertIn("quantity.max = String(maximum)", js)

        dashboard_template = (
            Path(__file__).parents[1] / "app" / "templates" / "agent" / "index.html"
        ).read_text(encoding="utf-8")
        self.assertNotIn("最近邀请码前缀", dashboard_template)
        self.assertNotIn("<code>{{ summary.invite_code", dashboard_template)
        self.assertIn("查看并复制完整邀请码", dashboard_template)
        self.assertIn("display: flex; flex-wrap: nowrap;", css)
        self.assertIn("overflow-x: auto;", css)
        self.assertIn("scroll-snap-type: x proximity;", css)
        self.assertIn("flex: 0 0 clamp(300px, 31vw, 360px);", css)

    async def test_product_catalog_uses_sellable_seats_after_reservations(self):
        async with self.Session() as db:
            db.add(Team(
                id=31,
                email="reserved-owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-reserved",
                current_members=1,
                reserved_members=1,
                max_members=3,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await db.commit()

        page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertEqual(page.status_code, 200)
        # 3 - 1 current - 1 locked = 1 truly distributable seat.
        self.assertIn("当前可兑换席位 1 席", page.text)
        self.assertIn("单次最多开 1000 张", page.text)
        self.assertNotIn("当前可兑换席位 2 席", page.text)

    async def test_premium_product_uses_premium_pool_and_distinct_inventory_key(self):
        async with self.Session() as db:
            db.add(CardProduct(
                id=2,
                sku="TEAM-PREMIUM-TEST",
                name="高级席位测试商品",
                standard_price=300,
                supply_mode="instant",
                validity_days=30,
                seat_type="premium",
                status="active",
            ))
            db.add(Team(
                id=41,
                email="premium-owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-premium",
                current_members=2,
                reserved_members=0,
                max_members=2,
                status="full",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await db.flush()
            db.add(TeamSeatPool(
                team_id=41,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=5,
                remote_member_count=2,
                reserved_count=1,
                enabled=True,
            ))
            await db.commit()

        page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn("高级席位测试商品", page.text)
        self.assertIn("高级席位", page.text)
        self.assertIn("当前可兑换席位 2 席", page.text)
        self.assertIn("单次最多开 1000 张", page.text)
        self.assertIn("2 席", page.text)
        self.assertIn('data-product-seat-type="premium"', page.text)
        self.assertNotIn("兑换后分配：", page.text)

    async def test_product_catalog_uses_sellable_metric_for_each_allocation_mode(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode = "redeem"
            db.add(Team(
                id=32,
                email="mode-owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-mode",
                current_members=1,
                reserved_members=1,
                max_members=3,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await db.commit()

        redeem_page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertEqual(redeem_page.status_code, 200)
        self.assertIn(">当前可兑换席位 1 席</b>", redeem_page.text)
        self.assertIn("单次最多开 1000 张", redeem_page.text)
        self.assertIn('data-inventory-gates-purchase="false"', redeem_page.text)

        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode = "order"
            await db.commit()

        order_page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertEqual(order_page.status_code, 200)
        self.assertIn(">可锁定席位 1 席</b>", order_page.text)
        self.assertIn("单次可开 1 张", order_page.text)
        self.assertIn('data-inventory-gates-purchase="true"', order_page.text)

    async def test_zero_live_seats_allow_redeem_card_purchase_but_not_order_or_json(self):
        headers = {**self.headers_a, "X-Workspace-Data": "1"}
        response = await self.client.get("/agent/products", headers=headers)
        product = response.json()["products"][0]
        self.assertEqual(product["available_seats"], 0)
        self.assertTrue(product["purchase_allowed"])
        self.assertEqual(product["purchase_limit"], 1000)
        self.assertFalse(product["inventory_gates_purchase"])
        page = await self.client.get("/agent/products", headers=self.headers_a)
        self.assertIn('max="1000"', page.text)
        self.assertIn('data-ui-stock-empty="false"', page.text)
        self.assertIn("实际兑换需有可用席位", page.text)
        for mode, delivery in (("order", "invite"), ("redeem", "json")):
            async with self.Session() as db:
                row = await db.get(CardProduct, 1)
                row.seat_allocation_mode, row.delivery_mode = mode, delivery
                await db.commit()
            response = await self.client.get("/agent/products", headers=headers)
            product = response.json()["products"][0]
            self.assertFalse(product["purchase_allowed"])
            self.assertEqual(product["purchase_limit"], 0)
            self.assertTrue(product["inventory_gates_purchase"])

    async def test_templates_only_emit_supported_agent_actions(self):
        result = await self._purchase_for(1, "template-contract-order")
        pages = {
            "dashboard": await self.client.get("/agent", headers=self.headers_a),
            "level": await self.client.get("/agent/level", headers=self.headers_a),
            "recharge": await self.client.get("/agent/recharge", headers=self.headers_a),
            "products": await self.client.get("/agent/products", headers=self.headers_a),
            "pricing": await self.client.get("/agent/pricing", headers=self.headers_a),
            "invites": await self.client.get("/agent/invites", headers=self.headers_a),
            "network": await self.client.get("/agent/network", headers=self.headers_a),
            "profile": await self.client.get("/agent/profile", headers=self.headers_a),
            "order": await self.client.get(
                f"/agent/orders/{result['order'].id}", headers=self.headers_a
            ),
        }
        for response in pages.values():
            self.assertEqual(response.status_code, 200)

        recharge_html = pages["recharge"].text
        self.assertIn('action="/agent/cdks/redeem"', recharge_html)
        self.assertNotIn('action="/agent/recharge/cards"', recharge_html)
        self.assertIn('data-cdk-mode="batch"', recharge_html)
        self.assertNotIn("/agent/recharge/transfer", recharge_html)
        # A purchase card is rendered only when an actual purchase URL is configured;
        # avoid showing a dead "暂未开放" CTA in the customer workspace.
        self.assertNotIn("暂未开放", recharge_html)

        products_html = pages["products"].text
        self.assertIn("真实商品说明", products_html)
        self.assertIn("即时生成", products_html)
        self.assertIn('action="/agent/orders"', products_html)
        self.assertIn('name="quantity"', products_html)
        self.assertNotIn("商品原价", products_html)
        self.assertNotIn("管理员标准价", products_html)
        self.assertTrue("采购并开卡" in products_html or "库存不足" in products_html)
        self.assertNotIn("第一阶段不支持", products_html)
        self.assertNotIn('/agent/products/1"', products_html)

        level_template = (
            Path(__file__).parents[1] / "app" / "templates" / "agent" / "level.html"
        ).read_text(encoding="utf-8")
        self.assertIn("当前成长值", level_template)
        self.assertNotIn("充值进度", level_template)
        self.assertNotIn("充值达标", level_template)
        self.assertNotIn("专属商品价", level_template)
        self.assertIn('aria-label="当前等级权益"', pages["level"].text)
        self.assertIn('id="levelComparisonTitle"', pages["level"].text)
        self.assertIn('id="levelHistoryTitle"', pages["level"].text)
        self.assertIn("等级权益对照", pages["level"].text)
        self.assertIn("成长记录", pages["level"].text)

        invites_html = pages["invites"].text
        self.assertNotIn('name="max_uses"', invites_html)
        self.assertNotIn('name="expires_days"', invites_html)
        self.assertIn("长期有效，停用后停止接受新申请", invites_html)
        self.assertIn('action="/agent/invites"', invites_html)
        self.assertNotIn('name="email"', invites_html)
        self.assertNotIn('name="note"', invites_html)

        profile_html = pages["profile"].text
        self.assertIn("AG-AAAA2222", pages["dashboard"].text)
        self.assertIn("AG-AAAA2222", profile_html)
        self.assertNotIn("00000000-0000-0000-0000-000000000001", pages["dashboard"].text)
        self.assertNotIn("00000000-0000-0000-0000-000000000001", profile_html)
        self.assertIn('name="display_name"', profile_html)

        self.assertNotIn('name="email"', profile_html)
        self.assertNotIn('name="phone"', profile_html)
        self.assertNotIn('name="company_name"', profile_html)
        self.assertNotIn('name="notice_preference"', profile_html)

        order_html = pages["order"].text
        self.assertNotIn(f"/agent/orders/{result['order'].id}/cancel", order_html)
        self.assertNotIn("第一阶段订单使用代理余额采购", order_html)
        self.assertNotIn("Cache-Control", order_html)
        self.assertNotIn("data-secret=", order_html)
        self.assertNotIn("待同步", pages["network"].text)
        self.assertNotIn("等级折扣", pages["pricing"].text)

        missing_transfer = await self.client.post(
            "/agent/recharge/transfer", headers=self.headers_a
        )
        missing_cancel = await self.client.post(
            f"/agent/orders/{result['order'].id}/cancel", headers=self.headers_a
        )
        self.assertEqual(missing_transfer.status_code, 404)
        self.assertEqual(missing_cancel.status_code, 404)

    async def test_dashboard_hides_direct_parent_and_direct_child_count(self):
        async with self.Session() as db:
            agent = await db.get(Account, 1)
            agent.billing_parent_id = 2
            await db.commit()

        dashboard = await self.client.get("/agent", headers=self.headers_a)
        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn("直属上级", dashboard.text)
        self.assertNotIn("代理 B · AG-BBBB3333", dashboard.text)
        self.assertNotIn('class="agent-stat-label">直属下级', dashboard.text)

    async def test_invite_is_reusable_retrievable_and_allows_disable(self):
        response = await self.client.post(
            "/agent/invites",
            headers=self.headers_a,
            json={"max_uses": 3, "expires_days": 14},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        plaintext = payload["invite_code"]
        self.assertTrue(payload["invite_code_persisted"])
        self.assertIn("no-store", response.headers.get("cache-control", ""))

        async with self.Session() as db:
            invite = await db.get(AgentInviteCode, payload["invite_id"])
            self.assertEqual(invite.max_uses, REUSABLE_INVITE_MAX_USES)
            self.assertEqual(invite.consumed_uses, 0)
            self.assertEqual(invite.reserved_uses, 0)
            self.assertIsNone(invite.expires_at)
            self.assertNotEqual(invite.code_encrypted, plaintext)
            self.assertEqual(encryption_service.decrypt_token(invite.code_encrypted), plaintext)
            prefix = invite.code_prefix

        page = await self.client.get("/agent/invites", headers=self.headers_a)
        self.assertEqual(page.status_code, 200)
        self.assertIn(plaintext, page.text)
        self.assertIn(prefix, page.text)
        self.assertIn("0 人", page.text)
        self.assertIn(f'/agent/invites/{payload["invite_id"]}/disable', page.text)

        disabled = await self.client.post(
            f'/agent/invites/{payload["invite_id"]}/disable', headers=self.headers_a
        )
        self.assertEqual(disabled.status_code, 200)
        async with self.Session() as db:
            invite = await db.get(AgentInviteCode, payload["invite_id"])
            self.assertEqual(invite.status, "disabled")
            self.assertIsNotNone(invite.revoked_at)

        invalid = await self.client.post(
            "/agent/invites",
            headers=self.headers_a,
            json={"max_uses": 1, "email": "ignored@example.test"},
        )
        self.assertEqual(invalid.status_code, 422)

    async def test_legacy_invite_can_be_replaced_with_retrievable_code(self):
        async with self.Session() as db:
            legacy = AgentInviteCode(
                agent_id=1,
                invite_type="agent",
                code_hash="legacy-only-digest",
                code_prefix="AG-OLD123",
                code_encrypted=None,
                status="active",
                max_uses=REUSABLE_INVITE_MAX_USES,
                reserved_uses=0,
                consumed_uses=0,
                depth=2,
                root_agent_id=1,
            )
            db.add(legacy)
            await db.commit()
            await db.refresh(legacy)
            legacy_id = legacy.id

        page = await self.client.get("/agent/invites", headers=self.headers_a)
        self.assertIn("旧版本仅保留校验摘要，原邀请码无法恢复", page.text)
        self.assertIn(f'/agent/invites/{legacy_id}/replace', page.text)

        replaced = await self.client.post(
            f"/agent/invites/{legacy_id}/replace", headers=self.headers_a
        )
        self.assertEqual(replaced.status_code, 200)
        async with self.Session() as db:
            legacy = await db.get(AgentInviteCode, legacy_id)
            self.assertEqual(legacy.status, "disabled")
            replacement = (await db.execute(
                select(AgentInviteCode)
                .where(AgentInviteCode.agent_id == 1, AgentInviteCode.id != legacy_id)
                .order_by(AgentInviteCode.id.desc())
                .limit(1)
            )).scalar_one()
            plaintext = encryption_service.decrypt_token(replacement.code_encrypted)

        refreshed = await self.client.get("/agent/invites", headers=self.headers_a)
        self.assertIn(plaintext, refreshed.text)
        self.assertIn("复制", refreshed.text)

    async def test_network_and_pricing_render_real_database_values(self):
        async with self.Session() as db:
            child = await db.get(Account, 2)
            child.billing_parent_id = 1
            db.add(AgentPricePolicy(
                agent_id=1,
                mode="percent",
                value=0,
                percent=0,
                max_markup_bps=0,
                enabled=True,
            ))
            await db.flush()
            policy = (await db.execute(
                select(AgentPricePolicy).where(AgentPricePolicy.agent_id == 1)
            )).scalar_one()
            db.add(AgentPricePolicyItem(
                policy_id=policy.id,
                product_id=1,
                mode="fixed",
                value=110,
                fixed=110,
                max_markup_bps=0,
                enabled=True,
            ))
            await db.commit()

        purchase = await self._purchase_for(2, "network-real-values")
        self.assertTrue(purchase["success"])

        network = await self.client.get("/agent/network", headers=self.headers_a)
        pricing = await self.client.get("/agent/pricing", headers=self.headers_b)
        self.assertEqual(network.status_code, 200)
        self.assertEqual(pricing.status_code, 200)
        self.assertIn("代理 B", network.text)
        self.assertIn("b@example.test", network.text)
        self.assertNotIn("b***@example.test", network.text)
        self.assertIn("AG-BBBB3333", network.text)
        self.assertNotIn("00000000-0000-0000-0000-000000000002", network.text)
        self.assertIn("0.10 积分", network.text)
        self.assertIn("1.10 积分", pricing.text)
        self.assertIn("当前结算价", pricing.text)
        self.assertNotIn("管理员标准价", pricing.text)
        self.assertNotIn("标准价的", pricing.text)
        self.assertNotIn("待同步", network.text)

    async def test_json_numeric_markup_saves_and_reads_back_without_changing_other_agents(self):
        cases = (
            ("fixed", "fixed_price_yuan", 4, 400, "4.00"),
            ("fixed", "fixed_price_yuan", 0, 0, "0.00"),
            ("fixed", "fixed_price_yuan", 1.25, 125, "1.25"),
            ("fixed", "fixed_price_yuan", 0.01, 1, "0.01"),
            ("fixed", "fixed_price_yuan", 0.29, 29, "0.29"),
            ("percent", "markup_percent", 12.5, 1250, "12.50"),
            ("percent", "markup_percent", 0, 0, "0.00"),
            ("fixed", "fixed_price_yuan", "1.25", 125, "1.25"),
            ("percent", "markup_percent", "12.50", 1250, "12.50"),
        )
        for mode, field, value, stored, displayed in cases:
            with self.subTest(mode=mode, value=value):
                saved = await self.client.post(
                    "/agent/pricing", headers=self.headers_a,
                    json={"product_id": 1, "mode": mode, field: value},
                )
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertTrue(saved.json()["success"])
                async with self.Session() as db:
                    policies = list((await db.execute(select(AgentPricePolicy))).scalars())
                    self.assertEqual(len(policies), 1)
                    self.assertEqual(policies[0].agent_id, 1)
                    item = (await db.execute(select(AgentPricePolicyItem))).scalar_one()
                    self.assertEqual(item.pricing_semantics_version, 2)
                    self.assertEqual(item.mode, mode)
                    self.assertEqual(item.value, stored)
                    self.assertEqual(item.fixed_markup_minor, stored if mode == "fixed" else None)
                    self.assertEqual(item.percent_bps, stored if mode == "percent" else None)
                page = await self.client.get(
                    "/agent/pricing", headers={**self.headers_a, "X-Workspace-Data": "1"},
                )
                self.assertEqual(page.status_code, 200, page.text)
                row = page.json()["pricing"][0]
                self.assertEqual(row["outbound_mode"], mode)
                display_field = "outbound_input_value_yuan" if mode == "fixed" else "outbound_percent"
                self.assertEqual(row[display_field], displayed)
                other = await self.client.get(
                    "/agent/pricing", headers={**self.headers_b, "X-Workspace-Data": "1"},
                )
                self.assertFalse(other.json()["pricing"][0]["has_product_override"])

    async def test_invalid_json_numeric_markup_does_not_create_a_policy(self):
        # Raw JSON also exercises non-finite tokens which browsers cannot emit.
        for mode, field in (("fixed", "fixed_price_yuan"), ("percent", "markup_percent")):
            for token in ("true", "false", "-1", "NaN", "Infinity", "-Infinity", "1e100"):
                with self.subTest(mode=mode, token=token):
                    response = await self.client.post(
                        "/agent/pricing",
                        headers={**self.headers_a, "Content-Type": "application/json"},
                        content='{"product_id":1,"mode":"' + mode + '","' + field + '":' + token + '}',
                    )
                    self.assertEqual(response.status_code, 422, response.text)
        too_precise = await self.client.post(
            "/agent/pricing", headers=self.headers_a,
            json={"product_id": 1, "mode": "fixed", "fixed_price_yuan": 1.001},
        )
        self.assertEqual(too_precise.status_code, 422)
        async with self.Session() as db:
            self.assertIsNone((await db.execute(select(AgentPricePolicy))).scalar_one_or_none())

    async def test_json_numeric_markup_keeps_platform_cap_and_access_controls(self):
        async with self.Session() as db:
            db.add(Setting(key="agent_max_markup_bps", value="1250"))
            await db.commit()
        payload = {"product_id": 1, "mode": "percent", "markup_percent": 12.5}
        saved = await self.client.post("/agent/pricing", headers=self.headers_a, json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        over_cap = await self.client.post(
            "/agent/pricing", headers=self.headers_a,
            json={**payload, "markup_percent": 12.51, "max_markup_bps": 10000},
        )
        self.assertEqual(over_cap.status_code, 422)
        self.assertEqual(over_cap.json()["detail"], "加价超过平台允许上限")
        denied = await self.client.post(
            "/agent/pricing", headers={**self.headers_a, "X-Test-Role": "customer"}, json=payload,
        )
        self.assertEqual(denied.status_code, 403)
        async with self.Session() as db:
            db.add(Setting(key="agent_markup_disabled", value="true"))
            await db.commit()
        disabled = await self.client.post("/agent/pricing", headers=self.headers_a, json=payload)
        self.assertEqual(disabled.status_code, 403)
        async with self.Session() as db:
            item = (await db.execute(select(AgentPricePolicyItem))).scalar_one()
            self.assertEqual(item.percent_bps, 1250)

    async def test_agent_can_set_and_reset_downstream_product_pricing_in_points(self):
        async with self.Session() as db:
            child = await db.get(Account, 2)
            child.billing_parent_id = 1
            await db.commit()

        pricing_page = await self.client.get("/agent/pricing", headers=self.headers_a)
        self.assertEqual(pricing_page.status_code, 200)
        self.assertIn("下级定价", pricing_page.text)
        self.assertIn('name="fixed_price_yuan"', pricing_page.text)
        self.assertIn("不再叠加下级等级优惠", pricing_page.text)
        self.assertNotIn('name="markup_percent"', pricing_page.text)

        global_rule = await self.client.post(
            "/agent/pricing",
            headers=self.headers_a,
            data={"mode": "percent", "markup_percent": "10.50"},
        )
        self.assertEqual(global_rule.status_code, 422)
        fixed_rule = await self.client.post(
            "/agent/pricing",
            headers=self.headers_a,
            data={"mode": "fixed", "product_id": "1", "fixed_price_yuan": "1.25"},
        )
        self.assertEqual(fixed_rule.status_code, 200)

        async with self.Session() as db:
            policy = (await db.execute(
                select(AgentPricePolicy)
                .where(AgentPricePolicy.agent_id == 1, AgentPricePolicy.enabled.is_(True))
                .order_by(AgentPricePolicy.id.desc())
                .limit(1)
            )).scalar_one()
            item = (await db.execute(select(AgentPricePolicyItem).where(
                AgentPricePolicyItem.policy_id == policy.id,
                AgentPricePolicyItem.product_id == 1,
            ))).scalar_one()
            self.assertEqual(policy.mode, "percent")
            self.assertEqual(policy.value, 0)
            self.assertEqual(item.mode, "fixed")
            self.assertEqual(item.value, 125)

        owner_page = await self.client.get("/agent/pricing", headers=self.headers_a)
        self.assertIn("最终成交价 1.25 积分（不叠加等级优惠）", owner_page.text)
        child_page = await self.client.get("/agent/pricing", headers=self.headers_b)
        self.assertIn("1.25 积分", child_page.text)
        self.assertIn('min="1.25"', child_page.text)
        self.assertNotIn("管理员标准价", child_page.text)
        async with self.Session() as db:
            child_policy = AgentPricePolicy(
                agent_id=2,
                mode="percent",
                value=0,
                percent=0,
                max_markup_bps=0,
                enabled=True,
            )
            db.add(child_policy)
            await db.flush()
            db.add(AgentPricePolicyItem(
                policy_id=child_policy.id,
                product_id=1,
                mode="fixed",
                value=120,
                fixed=120,
                max_markup_bps=0,
                enabled=True,
            ))
            await db.commit()
        clamped_child_page = await self.client.get("/agent/pricing", headers=self.headers_b)
        self.assertIn("最终成交价 1.25 积分（不叠加等级优惠）", clamped_child_page.text)
        self.assertIn('value="1.25"', clamped_child_page.text)
        below_cost = await self.client.post(
            "/agent/pricing",
            headers=self.headers_b,
            data={"mode": "fixed", "product_id": "1", "fixed_price_yuan": "1.20"},
        )
        self.assertEqual(below_cost.status_code, 400)
        self.assertEqual(below_cost.json()["detail"], "直属下级售价不能低于您的当前采购价")
        reset = await self.client.post(
            "/agent/pricing/1/inherit", headers=self.headers_a
        )
        self.assertEqual(reset.status_code, 200)
        after_reset = await self.client.get("/agent/pricing", headers=self.headers_b)
        self.assertIn("1.00 积分", after_reset.text)

    async def test_profile_only_persists_display_name(self):
        saved = await self.client.post(
            "/agent/profile",
            headers=self.headers_a,
            data={
                "display_name": "新代理名称",
                "csrf_token": "already-validated-by-middleware",
            },
        )
        self.assertEqual(saved.status_code, 200)
        async with self.Session() as db:
            agent = await db.get(Account, 1)
            self.assertEqual(agent.display_name, "新代理名称")
            self.assertEqual(agent.email, "a@example.test")

        ignored_field = await self.client.post(
            "/agent/profile",
            headers=self.headers_a,
            data={"display_name": "不应保存", "phone": "123"},
        )
        self.assertEqual(ignored_field.status_code, 422)
        async with self.Session() as db:
            agent = await db.get(Account, 1)
            self.assertEqual(agent.display_name, "新代理名称")

    async def test_real_session_auth_can_recharge_and_purchase(self):
        service = AgentCommerceService(hmac_secret=SECRET)
        async with self.Session() as db:
            db.add(RechargeCard(
                code_hash=service.code_hash("RC-REAL-SESSION", hmac_secret=SECRET),
                amount=250,
                status="unused",
            ))
            await db.commit()

        real_app = FastAPI()
        real_app.add_middleware(SessionMiddleware, secret_key="agent-portal-session-test")

        async def override_db():
            async with self.Session() as db:
                yield db

        real_app.dependency_overrides[get_db] = override_db
        real_app.include_router(agent_portal.router)

        @real_app.post("/test/login/{account_id}")
        async def login(account_id: int, request: Request):
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                request.session["user"] = account_session_payload(account, "password")
            return {"success": True}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=real_app),
            base_url="http://testserver",
        ) as client:
            login_response = await client.post("/test/login/1")
            self.assertEqual(login_response.status_code, 200)
            with patch.object(
                agent_portal,
                "settings",
                SimpleNamespace(app_name="测试", effective_encryption_key=SECRET),
            ):
                recharge = await client.post(
                    "/agent/recharge/cards", json={"card_code": "RC-REAL-SESSION"}
                )
                purchase = await client.post(
                    "/agent/orders",
                    headers={"Idempotency-Key": "real-session-order"},
                    json={"product_id": 1, "quantity": 1},
                )

        self.assertEqual(recharge.status_code, 200, recharge.text)
        self.assertEqual(purchase.status_code, 200, purchase.text)
        async with self.Session() as db:
            wallet = await db.get(AgentWallet, 1)
            self.assertEqual(wallet.balance, 1_150)


if __name__ == "__main__":
    unittest.main()
