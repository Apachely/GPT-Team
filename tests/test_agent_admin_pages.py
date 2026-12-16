from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app import __version__
from app.database import Base, get_db
from app.models import Account, AgentApplication, AgentCodeAllocation, AgentLevel, AgentOrder, AgentOrderItem, AgentWallet, CardProduct, RechargeCardBatch, RedemptionCode, RedemptionRecord, Setting, Team, WalletLedger
from app.routes import agent_admin
from app.services.account_auth import ROLE_AGENT, ROLE_SUPER_ADMIN, account_session_payload
from app.services.api_keys import api_key_service
from app.utils.time_utils import get_now


class AgentAdminPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        database_path = Path(self.tmp.name) / "agent-admin-pages.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        asyncio.run(self._seed())

        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="agent-admin-pages-test-secret")

        async def override_db():
            async with self.Session() as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        app.include_router(agent_admin.router, prefix="/admin")

        @app.post("/test/login/{account_id}")
        async def login(account_id: int, request: Request):
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                if account is None:
                    return {"success": False}
                request.session["user"] = account_session_payload(account, "password")
                return {"success": True}

        self.app = app
        self.client = TestClient(app)

    async def _seed(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            admin = Account(
                id=1,
                agent_uuid="00000000-0000-0000-0000-000000000101",
                username="page-admin",
                email="page-admin@example.test",
                password_hash="not-used",
                role=ROLE_SUPER_ADMIN,
                status="active",
                display_name="Page Admin",
                session_version=1,
            )
            agent = Account(
                id=2,
                agent_uuid="00000000-0000-0000-0000-000000000102",
                agent_no="AG-PAGE2222",
                username="page-agent",
                email="page-agent@example.test",
                password_hash="not-used",
                role=ROLE_AGENT,
                status="active",
                display_name="Page Agent",
                session_version=1,
            )
            pending_agent = Account(
                id=3,
                agent_uuid="00000000-0000-0000-0000-000000000103",
                username="pending-page-agent",
                email="pending-page-agent@example.test",
                password_hash="not-used",
                role=ROLE_AGENT,
                status="pending",
                display_name="Pending Page Agent",
                session_version=1,
            )
            db.add_all([
                admin,
                agent,
                pending_agent,
                AgentApplication(
                    id=1,
                    account_id=3,
                    username=pending_agent.username,
                    email=pending_agent.email,
                    display_name=pending_agent.display_name,
                    status="pending",
                ),
                AgentWallet(agent_id=2, balance=1234, frozen_amount=0),
                AgentLevel(rank=0, name="基础", discount_bps=10000, recharge_threshold=0, consumption_threshold=0, enabled=True),
                CardProduct(sku="PAGE-TEAM", name="页面测试商品", standard_price=1999, supply_mode="instant", max_markup_bps=10000, status="active"),
                RechargeCardBatch(id=1, batch_no="PAGE-BATCH", amount=500, quantity=0, status="active"),
                AgentOrder(agent_id=2, idempotency_key="page-order-unique", status="paid", total_amount=1999, refunded_amount=0),
            ])
            await db.flush()
            order = (await db.execute(__import__('sqlalchemy').select(AgentOrder).where(AgentOrder.id == 1))).scalar_one()
            product = (await db.execute(__import__('sqlalchemy').select(CardProduct).where(CardProduct.sku == "PAGE-TEAM"))).scalar_one()
            wallet = (await db.execute(__import__('sqlalchemy').select(AgentWallet).where(AgentWallet.agent_id == 2))).scalar_one()
            order_item = AgentOrderItem(order_id=order.id, product_id=product.id, quantity=1, standard_price_snapshot=1999, acquisition_price_snapshot=1999, unit_price=1999, line_total=1999)
            db.add(order_item)
            await db.flush()
            timer_start = get_now() + timedelta(minutes=30)
            delivery_code = RedemptionCode(
                code="ADMIN-TIMER-CARD",
                status="unused",
                available_at=timer_start,
                absolute_expires_at=timer_start + timedelta(hours=4),
                valid_hours_after_redeem=4,
                product_id=product.id,
                created_by_agent_id=agent.id,
            )
            db.add(delivery_code)
            await db.flush()
            db.add(AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=order_item.id,
                redemption_code_id=delivery_code.id,
                status="allocated",
            ))
            db.add(WalletLedger(wallet_id=wallet.id, agent_id=2, amount=-500, balance_before=1734, balance_after=1234, ledger_type="purchase", idempotency_key="page-ledger-purchase", reference_type="agent_order", reference_id="1", description="代理采购 Team 卡"))
            await db.commit()
            await api_key_service.create(db, agent_id=1, name="page key", scopes=["team.read"])

    def tearDown(self):
        self.client.close()
        asyncio.run(self.engine.dispose())
        self.tmp.cleanup()

    def _login(self, account_id: int):
        response = self.client.post(f"/test/login/{account_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"])

    def test_admin_pages_are_reachable_html_and_no_store(self):
        self._login(1)
        paths = [
            "/admin/agents",
            "/admin/agents/applications",
            "/admin/agents/applications/1",
            "/admin/agents/2",
            "/admin/agent-levels",
            "/admin/card-products",
            "/admin/agent-pricing",
            "/admin/agent-orders",
            "/admin/agent-orders/1",
            "/admin/recharge-cards",
            "/admin/wallet-ledger",
            "/admin/agent-invites",
            "/admin/agent-invite-codes",
            "/admin/api-keys",
        ]
        for path in paths:
            response = self.client.get(path, headers={"Accept": "text/html"})
            self.assertEqual(response.status_code, 200, f"{path}: {response.text[:500]}")
            self.assertIn("text/html", response.headers.get("content-type", ""))
            self.assertIn("no-store", response.headers.get("cache-control", "").lower(), path)

    def test_application_auto_review_toggle_is_persisted(self):
        self._login(1)
        listing = self.client.get(
            "/admin/agents/applications", headers={"Accept": "text/html"}
        )
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertIn("data-agent-auto-review", listing.text)
        self.assertIn("新申请进入人工审核", listing.text)

        enabled = self.client.post(
            "/admin/agents/applications/auto-review", json={"enabled": True}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["enabled"])
        listing = self.client.get(
            "/admin/agents/applications", headers={"Accept": "text/html"}
        )
        self.assertIn("新申请自动通过", listing.text)
        self.assertIn("data-agent-auto-review data-url=\"/admin/agents/applications/auto-review\" checked", listing.text)

        disabled = self.client.post(
            "/admin/agents/applications/auto-review", json={"enabled": False}
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["enabled"])
        async def read_setting():
            async with self.Session() as db:
                row = (await db.execute(
                    select(Setting).where(Setting.key == "agent_application_auto_review")
                )).scalar_one_or_none()
                return row.value if row is not None else None
        self.assertEqual(asyncio.run(read_setting()), "false")

    def test_pages_have_real_form_actions_and_no_fake_permissions(self):
        self._login(1)
        checks = {
            "/admin/agents/2": ["/admin/agents/2", "/admin/agents/2/manual-level", "/admin/agents/2/session-version", "/admin/agents/2/balance"],
            "/admin/agent-levels": ["/admin/agent-levels", "/admin/agent-levels/1"],
            "/admin/card-products": ["/admin/card-products", "/admin/card-products/1"],
            "/admin/agent-pricing": ["/admin/agent-pricing/settings"],
            "/admin/recharge-cards": ["/admin/recharge-cards", "/admin/recharge-cards/purchase-link", "/admin/recharge-cards/batches/1/disable"],
            "/admin/agent-orders/1": [
                "/admin/agent-orders/1/refund",
                "/admin/agent-orders/1/allocations/1/refund",
            ],
            "/admin/api-keys": ["/admin/api-keys", "/admin/api-keys/1/rotate", "/admin/api-keys/1/revoke"],
        }
        for path, actions in checks.items():
            response = self.client.get(path, headers={"Accept": "text/html"})
            self.assertEqual(response.status_code, 200, response.text)
            for action in actions:
                self.assertIn(action, response.text, f"missing action {action} in {path}")
        order_detail = self.client.get("/admin/agent-orders/1", headers={"Accept": "text/html"})
        self.assertIn("卡密计时与释放", order_detail.text)
        self.assertIn("ADMIN-TIMER-CARD", order_detail.text)
        self.assertIn("缓冲期内 · 尚未开始计时", order_detail.text)
        self.assertIn("已交付未兑换", order_detail.text)
        self.assertIn("退此卡", order_detail.text)
        detail = self.client.get("/admin/agents/2", headers={"Accept": "text/html"})
        self.assertNotIn("permissions", detail.text.lower())
        self.assertIn("页面测试商品", detail.text)
        self.assertIn("AG-PAGE2222", detail.text)
        self.assertNotIn("00000000-0000-0000-0000-000000000102", detail.text)
        self.assertIn("page-agent@example.test", detail.text)
        self.assertIn("12.34", detail.text)
        listing = self.client.get("/admin/agents", headers={"Accept": "text/html"})
        self.assertIn("AG-PAGE2222", listing.text)
        self.assertNotIn("00000000-0000-0000-0000-000000000102", listing.text)
        self.assertIn("page-agent@example.test", listing.text)
        self.assertIn("agent-admin-filter-panel", listing.text)
        self.assertIn('href="/admin/agents/applications" class="btn btn-secondary"', listing.text)
        application = self.client.get(
            "/admin/agents/applications/1", headers={"Accept": "text/html"}
        )
        self.assertIn("申请详情 APP-000001", application.text)
        self.assertIn("pending-page-agent@example.test", application.text)
        self.assertIn("通过申请", application.text)
        self.assertIn("data-admin-reject", application.text)
        self.assertIn("拒绝原因", application.text)
        self.assertNotIn('{"application":', application.text)

    def test_active_card_refund_uses_safe_destroy_orchestration(self):
        async def mark_card_active():
            async with self.Session() as db:
                code = (await db.execute(
                    select(RedemptionCode).where(RedemptionCode.code == "ADMIN-TIMER-CARD")
                )).scalar_one()
                allocation = (await db.execute(
                    select(AgentCodeAllocation).where(
                        AgentCodeAllocation.redemption_code_id == code.id
                    )
                )).scalar_one()
                team = Team(
                    id=99,
                    email="active-owner@example.test",
                    access_token_encrypted="test-token",
                    account_id="acct-active-refund",
                    current_members=1,
                    max_members=2,
                    status="active",
                    pool_type="normal",
                )
                db.add(team)
                await db.flush()
                code.status = "used"
                code.used_at = get_now()
                code.used_team_id = team.id
                code.used_by_email = "active-card@example.test"
                allocation.status = "redeemed"
                allocation.redeemed_at = code.used_at
                db.add(RedemptionRecord(
                    email="active-card@example.test",
                    code=code.code,
                    team_id=team.id,
                    account_id=team.account_id,
                    status="active",
                ))
                await db.commit()

        asyncio.run(mark_card_active())
        self._login(1)
        detail = self.client.get(
            "/admin/agent-orders/1",
            headers={"Accept": "text/html"},
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertIn("退还使用中的卡密", detail.text)
        self.assertIn("退此卡", detail.text)

        safe_refund = AsyncMock(return_value={
            "success": True,
            "allocation_id": 1,
            "code": "ADMIN-TIMER-CARD",
            "refunded_amount": 1999,
            "total_refunded_amount": 1999,
            "debt_amount": 0,
            "idempotent": False,
        })
        with patch.object(
            agent_admin.redemption_service,
            "destroy_and_refund_agent_allocation",
            new=safe_refund,
        ):
            response = self.client.post(
                "/admin/agent-orders/1/allocations/1/refund"
            )

        self.assertEqual(response.status_code, 200, response.text)
        safe_refund.assert_awaited_once()

    def test_agent_cannot_access_admin_pages(self):
        self._login(2)
        for path in ("/admin/agents", "/admin/agent-pricing", "/admin/agent-orders", "/admin/recharge-cards", "/admin/wallet-ledger", "/admin/epay-recharge-orders", "/admin/agent-invites", "/admin/api-keys"):
            response = self.client.get(path, headers={"Accept": "text/html"})
            self.assertEqual(response.status_code, 403, f"{path}: {response.text}")

    def test_json_compatibility_and_sensitive_no_store(self):
        self._login(1)
        response = self.client.get("/admin/agent-invite-codes", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("items", response.json())
        self.assertIn("no-store", response.headers.get("cache-control", "").lower())
        detail = self.client.get(
            "/admin/agents/applications/1", headers={"Accept": "application/json"}
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["application"]["reference"], "APP-000001")

    def test_level_and_product_forms_use_business_facing_units(self):
        self._login(1)
        levels = self.client.get("/admin/agent-levels", headers={"Accept": "text/html"})
        self.assertEqual(levels.status_code, 200, levels.text)
        self.assertIn("成长值门槛", levels.text)
        self.assertIn("拿货价比例（%）", levels.text)
        self.assertNotIn('name="recharge_threshold_yuan"', levels.text)
        self.assertIn('name="consumption_threshold_yuan"', levels.text)
        self.assertIn('name="discount_percent"', levels.text)
        self.assertNotIn("Rank（", levels.text)
        self.assertNotIn("折扣（bps）", levels.text)
        self.assertNotIn("充值门槛（分）", levels.text)

        products = self.client.get("/admin/card-products", headers={"Accept": "text/html"})
        self.assertEqual(products.status_code, 200, products.text)
        self.assertIn("购买后兑换期限（天）", products.text)
        self.assertIn("兑换后有效天数", products.text)
        self.assertNotIn("最高加价（%）", products.text)
        self.assertIn("留空时系统会生成 TEAM-XXXXXXXX", products.text)
        self.assertIn('name="standard_price_yuan"', products.text)
        self.assertIn("非质保可售席位", products.text)
        self.assertNotIn("seat_inventory.summary.warranty.available if product.has_warranty", products.text)
        self.assertNotIn("供应模式", products.text)
        self.assertNotIn('name="supply_mode" value="inventory"', products.text)
        self.assertNotIn("最大加价（bps）", products.text)

        ledger = self.client.get("/admin/wallet-ledger", headers={"Accept": "text/html"})
        self.assertEqual(ledger.status_code, 200, ledger.text)
        self.assertIn("变动金额（元）", ledger.text)
        self.assertIn("变更后余额（元）", ledger.text)
        self.assertIn("-5.00", ledger.text)
        self.assertIn("12.34", ledger.text)
        self.assertIn("采购扣款", ledger.text)
        self.assertIn("会员订单 #1", ledger.text)
        self.assertIn("全部流水", ledger.text)
        self.assertIn("全部业务", ledger.text)
        self.assertNotIn("金额（分）", ledger.text)
        self.assertNotIn(">purchase<", ledger.text)
        self.assertNotIn("agent_order /", ledger.text)

        detail = self.client.get("/admin/agents/2", headers={"Accept": "text/html"})
        self.assertIn("可用余额（元）", detail.text)
        self.assertIn("累计采购（元）", detail.text)
        self.assertIn("直属上级", detail.text)
        self.assertIn("\u5e73\u53f0\u76f4\u5c5e", detail.text)
        self.assertIn('name="amount_yuan"', detail.text)
        self.assertIn("调账金额（元）", detail.text)
        self.assertNotIn("可用余额（分）", detail.text)
        self.assertNotIn("金额（分，负数为扣减）", detail.text)

        ledger_json = self.client.get("/admin/wallet-ledger", headers={"Accept": "application/json"})
        self.assertEqual(ledger_json.status_code, 200, ledger_json.text)
        self.assertEqual(ledger_json.json()["items"][0]["amount"], -500)
        self.assertEqual(ledger_json.json()["items"][0]["amount_yuan"], "-5.00")
        self.assertEqual(ledger_json.json()["items"][0]["ledger_type_label"], "采购扣款")

        epay = self.client.get("/admin/epay-recharge-orders", headers={"Accept": "application/json"})
        self.assertEqual(epay.status_code, 200, epay.text)
        self.assertIn("items", epay.json())
        self.assertIn("pagination", epay.json())

        pricing = self.client.get("/admin/agent-pricing", headers={"Accept": "text/html"})
        self.assertEqual(pricing.status_code, 200, pricing.text)
        self.assertNotIn('name="max_depth"', pricing.text)
        self.assertNotIn('name="max_markup_percent"', pricing.text)
        self.assertNotIn('name="platform_commission_bps"', pricing.text)
        self.assertIn("邀请返佣比例 (%)", pricing.text)
        self.assertIn("加价金额 / 比例", pricing.text)
        self.assertNotIn("max_depth（", pricing.text)
        self.assertNotIn("max_markup_bps", pricing.text)

        recharge = self.client.get("/admin/recharge-cards", headers={"Accept": "text/html"})
        self.assertEqual(recharge.status_code, 200, recharge.text)
        self.assertIn("永久有效", recharge.text)
        self.assertIn("查看与复制卡号", recharge.text)
        self.assertIn("recharge-card-actions", recharge.text)
        self.assertIn('name="purchase_url"', recharge.text)
        self.assertNotIn('name="card_product_id"', recharge.text)

        css = (Path(__file__).parents[1] / "app" / "static" / "css" / "agent.css").read_text(encoding="utf-8")
        shared_css = (Path(__file__).parents[1] / "app" / "static" / "css" / "sidebar-fixed.css").read_text(encoding="utf-8")
        agent_js = (Path(__file__).parents[1] / "app" / "static" / "js" / "agent.js").read_text(encoding="utf-8")
        self.assertIn(".agent-toast-stack", css)
        self.assertIn("z-index: 21000", css)
        self.assertIn("stack.parentElement !== document.body", agent_js)
        self.assertIn("body.admin-theme .modal-overlay.show", shared_css)
        self.assertIn("z-index: 20000 !important", shared_css)
        self.assertIn(".recharge-card-actions { flex-wrap: nowrap", css)
        self.assertIn(".ui-action-spinner", shared_css)
        self.assertIn("[data-admin-confirm-ok]", agent_js)
        self.assertIn("[data-admin-reject-ok]", agent_js)
        self.assertIn("fastNavigationFamily", agent_js)
        self.assertIn("AgentUI.navigate = fastNavigate", agent_js)
        self.assertNotIn("byId('agentAdminConfirmOk')", agent_js)
        self.assertIn(f'/static/js/agent.js?v={__version__}', detail.text)
        admin_form_handler = agent_js.split("async function handleAdminForm", 1)[1].split("async function handleAdminReveal", 1)[0]
        self.assertIn("data-auto-idempotency", admin_form_handler)
        self.assertIn("Idempotency-Key", admin_form_handler)
        response = self.client.get("/admin/api-keys", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("items", response.json())
        self.assertIn("no-store", response.headers.get("cache-control", "").lower())


    def test_order_search_matches_number_agent_product_and_card_without_exposing_codes(self):
        self._login(1)
        for keyword in ("1", "ord-00000001", "AG-PAGE2222", "Page Agent", "page-agent@example.test", "页面测试", "ADMIN-TIMER-CARD"):
            with self.subTest(keyword=keyword):
                response = self.client.get("/admin/agent-orders", params={"q": keyword})
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual(body["pagination"]["total"], 1)
                self.assertEqual([row["id"] for row in body["items"]], [1])
                row = body["items"][0]
                self.assertEqual((row["agent_id"], row["agent_no"], row["total_amount"]), (2, "AG-PAGE2222", 1999))
                for field in ("order_no", "agent_name", "product_name", "status_label", "created_at"):
                    self.assertTrue(row[field])
                self.assertNotIn("ADMIN-TIMER-CARD", response.text)
                self.assertNotIn("acquisition_price", response.text)
                self.assertIn("no-store", response.headers["cache-control"])

    def test_order_search_escapes_wildcards_and_combines_filters(self):
        self._login(1)
        for params in ({"q": "%"}, {"q": "_"}, {"q": "9" * 100},
                       {"q": "ADMIN-TIMER-CARD", "agent_id": 3}, {"q": "AG-PAGE2222", "status": "refunded"}):
            with self.subTest(params=params):
                response = self.client.get("/admin/agent-orders", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["pagination"]["total"], 0)
                self.assertEqual(response.json()["items"], [])
        self.assertEqual(self.client.get("/admin/agent-orders", params={"q": "x" * 201}).status_code, 422)

    def test_order_search_reaches_older_than_500_and_paginates_stably(self):
        self._login(1)
        async def seed_more():
            async with self.Session() as db:
                created = get_now() + timedelta(seconds=1)
                db.add_all(AgentOrder(agent_id=2, idempotency_key=f"pagination-order-{index}", status="paid",
                    total_amount=100, refunded_amount=0, created_at=created) for index in range(505))
                await db.commit()
        asyncio.run(seed_more())
        first = self.client.get("/admin/agent-orders", params={"per_page": 20}).json()
        second = self.client.get("/admin/agent-orders", params={"per_page": 20, "page": 2}).json()
        self.assertEqual(first["pagination"], {"page": 1, "current_page": 1, "per_page": 20, "total": 506, "total_pages": 26})
        self.assertEqual([row["id"] for row in first["items"]], list(range(506, 486, -1)))
        self.assertEqual([row["id"] for row in second["items"]], list(range(486, 466, -1)))
        found = self.client.get("/admin/agent-orders", params={"q": "ADMIN-TIMER-CARD"}).json()
        self.assertEqual([row["id"] for row in found["items"]], [1])
        self.assertEqual(found["pagination"]["total"], 1)
        html = self.client.get("/admin/agent-orders", params={"q": "AG-PAGE2222", "status": "paid", "per_page": 20}, headers={"Accept": "text/html"})
        self.assertEqual(html.status_code, 200, html.text)
        self.assertIn("q=AG-PAGE2222&amp;status=paid&amp;per_page=20&amp;page=2", html.text)

    def test_order_search_keeps_distinct_order_with_multiple_matching_allocations(self):
        self._login(1)
        async def add_code():
            async with self.Session() as db:
                code = RedemptionCode(code="ADMIN-TIMER-CARD-SECOND", status="unused")
                db.add(code)
                await db.flush()
                db.add(AgentCodeAllocation(agent_id=2, order_item_id=1, redemption_code_id=code.id, status="allocated"))
                await db.commit()
        asyncio.run(add_code())
        result = self.client.get("/admin/agent-orders", params={"q": "ADMIN-TIMER-CARD"}).json()
        self.assertEqual(result["pagination"]["total"], 1)
        self.assertEqual([row["id"] for row in result["items"]], [1])

    def test_order_search_and_detail_require_super_admin(self):
        self._login(2)
        for path in ("/admin/agent-orders?q=ADMIN-TIMER-CARD", "/admin/agent-orders/1", "/admin/agents/2"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 403, response.text)
            self.assertNotIn("ADMIN-TIMER-CARD", response.text)
            self.assertNotIn("1999", response.text)


if __name__ == "__main__":
    unittest.main()
