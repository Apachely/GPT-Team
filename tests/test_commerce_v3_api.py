"""Real session/CSRF boundaries for the new commercial endpoints."""
import asyncio
import unittest
from datetime import timedelta

from sqlalchemy import select

from app.models import (Account, AgentChannelProfile, Announcement, AgentOrder, CardProduct, CommerceBenefit,
    CommerceEvent, DistributionGrant, ManualInventoryItem, Setting)
from app.routes import commerce_v3
from tests import test_console_migration as console_fixture
from app.utils.time_utils import get_now


async def seed_v3(Session):
    async with Session() as db:
        db.add_all([
            Setting(key="commerce_v3_enabled", value="true"),
            Setting(key="commerce_v3_activated", value="true"),
            Setting(key="agent_customer_referral_reward_bps", value="500"),
            DistributionGrant(account_id=2, active=True, can_delegate=True, remaining_depth=1, version=1),
            AgentChannelProfile(agent_id=2, enabled=True, contact_type="email", contact_value="upstream@example.test",
                contact_confirmed_at=get_now(), contact_policy_version=1),
            Announcement(title="3.2.0 测试公告", markdown="**会员与分销**\n\n本次公告支持滚动及弹窗。", enabled=True,
                audience="agent", display_mode="both", target_scope="all", sort_order=0),
        ])
        parent = await db.get(Account, 2)
        parent.distribution_enabled = True
        (await db.get(Account, 3)).billing_parent_id = 2
        for order in (await db.scalars(select(AgentOrder))).all():
            order.created_at = get_now() - timedelta(minutes=1)
        await db.commit()


class CommerceV3APITests(unittest.TestCase):
    def setUp(self):
        self.fixture = console_fixture.ConsoleMigrationTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        self.fixture.app.include_router(commerce_v3.router)
        asyncio.run(seed_v3(self.fixture.Session))

    def tearDown(self):
        self.fixture.tearDown()

    def test_quote_requires_session_and_csrf(self):
        self.client.cookies.clear()
        self.client.headers.pop("X-CSRF-Token", None)
        response = self.client.post("/agent/commerce/quotes", json={"product_id": 1, "quantity": 1})
        self.assertIn(response.status_code, (401, 403))
        self.fixture.login_as(3)
        self.client.headers["X-CSRF-Token"] = "incorrect"
        self.assertEqual(self.client.post("/agent/commerce/quotes",
            json={"product_id": 1, "quantity": 1}, headers={"Origin": "http://testserver"}).status_code, 403)
        self.fixture.login_as(3)
        self.assertEqual(self.client.post("/agent/commerce/quotes",
            json={"product_id": 1, "quantity": 1}, headers={"Origin": "https://untrusted.example"}).status_code, 403)

    def test_ordinary_user_cannot_grant_price_or_reset(self):
        self.fixture.login_as(3)
        for path, payload in [
            ("/agent/commerce/grants", {"account_id": 2}),
            ("/admin/commerce/grants", {"account_id": 3}),
            ("/agent/pricing", {"product_id": 1, "mode": "fixed", "fixed_price_yuan": 1}),
            ("/agent/pricing/1/inherit", {}),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, json=payload).status_code, 403)

    def test_quote_private_projection_and_order(self):
        self.fixture.login_as(3)
        response = self.client.post("/agent/commerce/quotes", json={"product_id": 1, "quantity": 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        quote = response.json()
        self.assertNotIn("snapshot", quote)
        order = self.client.post("/agent/orders", json={
            "product_id": 1, "quantity": 1, "quote_id": quote["quote_id"],
        }, headers={"Idempotency-Key": "v3-api-order"})
        self.assertEqual(order.status_code, 200, order.text)
        response = self.client.get("/agent/commerce/state")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["membership"]["qualified_amount"], 1000)
        self.assertTrue(response.json()["events"])

    def test_event_stream_is_account_scoped_and_replayable(self):
        async def events():
            async with self.fixture.Session() as db:
                db.add_all([
                    CommerceEvent(account_id=2, event_key="private-2", kind="test", payload={"secret": "only-2"}),
                    CommerceEvent(account_id=3, event_key="private-3", kind="test", payload={"value": "only-3"}),
                ])
                await db.commit()
        asyncio.run(events())
        self.fixture.login_as(3)
        response = self.client.get("/agent/commerce/state")
        data = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("only-2", response.text)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(self.client.get(f"/agent/commerce/state?after={data['cursor']}").json()["events"], [])
        self.assertEqual(self.client.get("/agent/commerce/state?after=0").json()["events"], data["events"])

    def test_announcement_modes_and_profile_preserve_distributor(self):
        self.fixture.login_as(2)
        notices = self.client.get("/agent/announcements").json()["announcements"]
        self.assertEqual(notices[0]["display_mode"], "both")
        profile = self.client.get("/agent/profile", headers=console_fixture.DATA_HEADERS)
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertTrue(profile.json()["agent_summary"]["distribution_enabled"])
        self.assertFalse(profile.json()["agent_summary"]["can_delegate"])

    def test_admin_grant_conflict_and_no_descendant_escalation(self):
        self.fixture.login_as(2)
        response = self.client.post("/agent/commerce/grants", json={"account_id": 3, "can_delegate": True})
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/agent/commerce/grants", json={"account_id": 3, "expected_version": 0})
        self.assertEqual(response.status_code, 403, response.text)
        self.fixture.login_as(1)
        response = self.client.post("/admin/commerce/grants", json={"account_id": 3, "expected_version": 0})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["grant"]["can_delegate"])
        self.assertIsNone(response.json()["grant"]["parent_id"])
        response = self.client.post("/admin/commerce/grants", json={"account_id": 3, "expected_version": 0})
        self.assertEqual(response.status_code, 409)

    def test_removed_settings_cannot_be_written_and_five_percent_is_exact(self):
        self.fixture.login_as(1)
        for payload in ({"max_depth": 5}, {"platform_commission_bps": 500}):
            result = self.client.post("/admin/agent-pricing/settings", json=payload)
            self.assertEqual(result.status_code, 422, result.text)
        result = self.client.post("/admin/agent-pricing/settings",
            json={"customer_referral_reward_percent": 5})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["settings"]["customer_referral_reward_bps"], 500)
        self.assertEqual(result.json()["settings"]["customer_referral_reward_percent"], "5")

    def test_generic_account_editor_cannot_bypass_platform_grant_flow(self):
        self.fixture.login_as(1)
        result = self.client.patch("/admin/agents/3", json={"distribution_enabled": True})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIsNone(self.client.get("/admin/commerce/grants/3").json()["grant"])

    def test_admin_pickup_discount_and_displayed_markup_not_absolute_sale(self):
        self.fixture.login_as(1)
        result = self.client.patch("/admin/card-products/1", json={
            "metadata": {"pickup_discount_bps": 8000}, "pickup_price_yuan": "",
        })
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["product"]["pickup_price"], 800)
        self.fixture.login_as(2)
        for value in (-1, "-0.01", "NaN", "Infinity"):
            result = self.client.post("/agent/pricing", json={
                "product_id": 1, "mode": "fixed", "fixed_price_yuan": value})
            self.assertEqual(result.status_code, 422, result.text)
        result = self.client.post("/agent/pricing", json={
            "product_id": 1, "mode": "fixed", "fixed_price_yuan": 2})
        self.assertEqual(result.status_code, 200, result.text)
        quote = self.client.post("/agent/commerce/quotes", json={"product_id": 1, "quantity": 1})
        self.assertEqual(quote.json()["unit_price_minor"], 800)
        self.assertEqual(quote.json()["qualified_minor"], 800)
        self.fixture.login_as(3)
        quote = self.client.post("/agent/commerce/quotes", json={"product_id": 1, "quantity": 1})
        self.assertEqual(quote.json()["unit_price_minor"], 1200)
        self.fixture.login_as(1)
        response = self.client.get("/admin/agent-pricing", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200, response.text[:1000])
        policies = response.json()["policies"]
        item = next(p for p in policies if p["agent_id"] == 2 and p["product_id"] == 1)
        self.assertEqual(item["mode_label"], "固定金额加价")
        self.assertEqual(item["value_label"], "2.00 元")
        self.assertNotIn("直属下级售价", item["mode_label"])

    def test_financial_fields_cannot_be_tampered_and_no_cash_withdrawal_endpoint(self):
        self.fixture.login_as(3)
        for extra in ({"unit_price": 1}, {"total": 1}, {"wholesale": True}, {"discount_bps": 0}):
            response = self.client.post("/agent/commerce/quotes", json={
                "product_id": 1, "quantity": 1, **extra})
            self.assertEqual(response.status_code, 422, response.text)
        for path in ("/agent/wallet/withdraw", "/agent/withdrawals", "/agent/payouts"):
            self.assertIn(self.client.post(path, json={"amount": 100}).status_code, (404, 405))

    def test_paused_rule_never_falls_back_to_unquoted_legacy_sale(self):
        async def pause():
            async with self.fixture.Session() as db:
                (await db.scalar(select(Setting).where(Setting.key == "commerce_v3_enabled"))).value = "false"
                await db.commit()
        asyncio.run(pause())
        self.fixture.login_as(3)
        response = self.client.post("/agent/orders", json={"product_id": 1, "quantity": 1},
            headers={"Idempotency-Key": "paused-no-fallback"})
        self.assertGreaterEqual(response.status_code, 400)
        self.assertTrue(self.client.get("/agent/commerce/state").json()["enabled"])
        self.assertFalse(self.client.get("/agent/commerce/state").json()["quotes_allowed"])

    def test_opening_adjustment_permission_version_and_idempotency(self):
        self.fixture.login_as(3)
        payload = {"amount_minor": 500, "reason": "核对历史交付凭据", "expected_version": 0,
                   "event_id": "opening-test-0001"}
        self.assertEqual(self.client.post("/admin/commerce/memberships/3/opening-adjustment", json=payload).status_code, 403)
        self.fixture.login_as(1)
        first = self.client.post("/admin/commerce/memberships/3/opening-adjustment", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(self.client.post("/admin/commerce/memberships/3/opening-adjustment", json=payload).json()["idempotent"])
        changed = {**payload, "amount_minor": 1000}
        self.assertEqual(self.client.post("/admin/commerce/memberships/3/opening-adjustment", json=changed).status_code, 409)
        info = self.client.get("/admin/commerce/memberships/3").json()
        self.assertEqual(info["membership"]["qualified_amount"], 500)
        self.assertEqual(len(info["items"]), 1)

    def test_reconciliation_admin_only_and_pricing_scope(self):
        self.fixture.login_as(3)
        self.assertEqual(self.client.get("/admin/commerce/reconciliation").status_code, 403)
        self.fixture.login_as(1)
        result = self.client.get("/admin/commerce/reconciliation")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["passed"])
        async def restrict():
            async with self.fixture.Session() as db:
                (await db.scalar(select(DistributionGrant).where(
                    DistributionGrant.account_id == 2))).product_ids = []
                await db.commit()
        asyncio.run(restrict())
        self.fixture.login_as(2)
        result = self.client.get("/agent/pricing", headers=console_fixture.DATA_HEADERS)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["pricing"], [])

    def test_manual_delivery_defers_reward_and_consumption(self):
        from app.services.encryption import encryption_service
        async def seed():
            async with self.fixture.Session() as db:
                product = await db.get(CardProduct, 1)
                product.product_type, product.delivery_type = "manual", "manual_text"
                db.add(ManualInventoryItem(product_id=1,
                    payload_encrypted=encryption_service.encrypt_token("manual-fixture-only")))
                await db.commit()
        asyncio.run(seed())
        self.fixture.login_as(3)
        quote = self.client.post("/agent/commerce/quotes", json={"product_id": 1, "quantity": 1}).json()
        result = self.client.post("/agent/orders", json={"product_id": 1, "quantity": 1, "quote_id": quote["quote_id"]},
            headers={"Idempotency-Key": "manual-delivery-v3"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.client.get("/agent/commerce/state").json()["membership"]["qualified_amount"], 0)
        self.fixture.login_as(1)
        order_id = result.json()["order_id"]
        result = self.client.post(f"/admin/agent-orders/{order_id}/manual-fulfill", json={})
        self.assertEqual(result.status_code, 200, result.text)
        info = self.client.get("/admin/commerce/memberships/3").json()
        self.assertEqual(info["membership"]["qualified_amount"], 1000)
        async def count():
            async with self.fixture.Session() as db:
                return list((await db.scalars(select(CommerceBenefit))).all())
        self.assertEqual(len(asyncio.run(count())), 1)
        check = self.client.get("/admin/commerce/reconciliation").json()
        self.assertTrue(check["passed"], check)
