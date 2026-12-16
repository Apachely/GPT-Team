"""Exercise product settings over HTTP and the issued-card timer projection."""
import asyncio
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace

import test_agent_admin_pages as fixtures
from app.models import RedemptionCode, AgentOrderItem
from app.utils.order_lifecycle import allocation_lifecycle, summarize_order_delivery
from app.utils.time_utils import get_now


class ProductWarrantyApiTests(unittest.TestCase):
    setUp = fixtures.AgentAdminPageTests.setUp
    _seed = fixtures.AgentAdminPageTests._seed
    tearDown = fixtures.AgentAdminPageTests.tearDown
    _login = fixtures.AgentAdminPageTests._login

    def payload(self, **changes):
        return {"name": "5X warranty", "standard_price": 30000,
            "redemption_policy": "multi_account", "max_redemptions": 5,
            "max_bindings": 1, "warranty_start_mode": "first_success",
            "warranty_duration_hours": 72, "activation_window_hours": 720,
            "seat_type": "premium", "delivery_mode": "invite",
            "seat_allocation_mode": "redeem", "supply_mode": "instant", **changes}

    def test_create_and_edit_both_timing_modes_and_explicit_unlimited(self):
        self._login(1)
        r = self.client.post("/admin/card-products", json=self.payload())
        self.assertEqual(r.status_code, 201, r.text)
        p = r.json()["product"]
        self.assertEqual((p["max_redemptions"], p["max_bindings"], p["warranty_hours"]), (5, 1, 72))
        self.assertTrue(p["has_warranty"])
        self.assertEqual(p["first_redeem_days"], 30)
        r = self.client.patch(f'/admin/card-products/{p["id"]}', json={
            "max_redemptions": None, "warranty_start_mode": "creation", "activation_window_hours": None})
        self.assertEqual(r.status_code, 200, r.text)
        p = self.client.get(f'/admin/card-products/{p["id"]}').json()
        self.assertIsNone(p["max_redemptions"])
        self.assertIsNone(p["activation_window_hours"])
        self.assertIsNone(p["first_redeem_days"])
        self.assertEqual(p["warranty_start_mode"], "creation")

    def test_rejects_missing_quota_invalid_numbers_and_incompatible_modes(self):
        self._login(1)
        cases = [{"max_bindings": 0}, {"max_redemptions": True}, {"max_redemptions": 2.5},
            {"activation_window_hours": None}, {"warranty_duration_hours": 0},
            {"supply_mode": "inventory"}, {"delivery_mode": "json"},
            {"seat_allocation_mode": "order", "valid_hours_after_redeem": 72},
            {"warranty_start_mode": "creation", "activation_window_hours": 720}]
        for changes in cases:
            with self.subTest(changes=changes):
                r = self.client.post("/admin/card-products", json=self.payload(**changes))
                self.assertIn(r.status_code, (409, 422), r.text)
        payload = self.payload()
        del payload["max_redemptions"]
        r = self.client.post("/admin/card-products", json=payload)
        self.assertEqual(r.status_code, 422, r.text)

    def test_conversion_preserves_existing_legacy_card_and_price(self):
        self._login(1)
        async def card_state():
            async with self.Session() as db:
                c = await db.get(RedemptionCode, 1)
                return {k: getattr(c, k) for k in ("code", "redemption_policy", "status", "used_at",
                    "expires_at", "has_warranty", "warranty_hours", "valid_hours_after_redeem")}
        before = asyncio.run(card_state())
        data = self.payload(seat_type="standard")
        for key in ("name", "standard_price"):
            data.pop(key)
        r = self.client.patch("/admin/card-products/1", json=data)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(asyncio.run(card_state()), before)
        p = self.client.get("/admin/card-products/1").json()
        self.assertEqual(p["standard_price"], 1999)
        self.assertEqual(p["max_bindings"], 1)

    def test_agent_cannot_change_product_rules(self):
        self._login(2)
        r = self.client.patch("/admin/card-products/1", json=self.payload())
        self.assertEqual(r.status_code, 403, r.text)

    def test_multi_order_creation_uses_warranty_duration_and_rejects_delay_or_multiple_slots(self):
        self._login(1)
        payload = self.payload(seat_allocation_mode="order", warranty_start_mode="creation", activation_window_hours=None, delivery_delay_minutes=0)
        response = self.client.post("/admin/card-products", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        product = response.json()["product"]
        self.assertEqual((product["seat_allocation_mode"], product["valid_hours_after_redeem"], product["warranty_start_mode"]), ("order", 72, "creation"))
        for invalid in ({"delivery_delay_minutes": 1}, {"max_bindings": 2}):
            with self.subTest(invalid=invalid):
                response = self.client.post("/admin/card-products", json={**payload, **invalid})
                self.assertEqual(response.status_code, 422, response.text)

    def test_multi_mode_change_keeps_existing_card_and_historical_order_snapshot(self):
        self._login(1)
        first = self.client.patch("/admin/card-products/1", json=self.payload(seat_type="standard"))
        self.assertEqual(first.status_code, 200, first.text)
        async def seed_old_card():
            async with self.Session() as db:
                card = await db.get(RedemptionCode, 1)
                card.redemption_policy = "multi_account"
                card.status, card.warranty_state = "used", "active"
                card.max_redemptions, card.used_redemptions, card.max_bindings = 5, 2, 1
                card.warranty_start_mode, card.warranty_duration_hours = "first_success", 72
                card.warranty_started_at = get_now() - timedelta(hours=3)
                card.warranty_deadline = card.warranty_started_at + timedelta(hours=80)
                card.used_at = card.warranty_started_at
                item = await db.get(AgentOrderItem, 1)
                item.product_snapshot_json = json.dumps({"redemption_policy":"multi_account", "seat_allocation_mode":"redeem", "warranty_start_mode":"first_success", "warranty_duration_hours":72})
                await db.commit()
        asyncio.run(seed_old_card())
        async def capture():
            async with self.Session() as db:
                card = await db.get(RedemptionCode, 1)
                item = await db.get(AgentOrderItem, 1)
                return ({column.name: getattr(card, column.name) for column in RedemptionCode.__table__.columns}, item.product_snapshot_json)
        before = asyncio.run(capture())
        response = self.client.patch("/admin/card-products/1", json={"seat_allocation_mode": "order", "warranty_start_mode": "creation", "activation_window_hours": None, "delivery_delay_minutes": 0})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["synchronized_codes"], 0)
        self.assertEqual(asyncio.run(capture()), before)

    def test_ordinary_active_card_retains_original_mode_change_guard(self):
        self._login(1)
        response = self.client.patch("/admin/card-products/1", json={"seat_allocation_mode":"order", "valid_hours_after_redeem":72})
        self.assertEqual(response.status_code, 409, response.text)


class WarrantyLifecycleTests(unittest.TestCase):
    def test_unactivated_creation_activated_and_closing_timers(self):
        now = get_now()
        card = SimpleNamespace(redemption_policy="multi_account", status="unused", warranty_state="unactivated",
            used_redemptions=0, warranty_started_at=None, warranty_deadline=None, activation_deadline=now+timedelta(days=30))
        allocation = SimpleNamespace(redemption_code=card, status="allocated")
        lifecycle = allocation_lifecycle(allocation, now=now)
        self.assertEqual(lifecycle["timer_status"], "on_redeem")
        self.assertIsNone(lifecycle["release_at"])
        card.warranty_started_at = now
        card.warranty_deadline = now+timedelta(hours=72)
        card.activation_deadline = None
        self.assertEqual(allocation_lifecycle(allocation, now=now)["timer_status"], "running")
        card.used_redemptions = 1
        allocation.status = "redeemed"
        self.assertEqual(allocation_lifecycle(allocation, now=now)["delivery_status"], "redeemed")
        lifecycle = allocation_lifecycle(allocation, now=now+timedelta(hours=73))
        self.assertEqual(lifecycle["delivery_status"], "closing")
        self.assertEqual(summarize_order_delivery("paid", [lifecycle])[0], "closing")
        card.warranty_state = "destroyed"
        self.assertEqual(allocation_lifecycle(allocation, now=now)["delivery_status"], "expired_redeemed")

    def test_migration_required_is_suspended_and_never_advertised_as_ready(self):
        card = SimpleNamespace(redemption_policy="multi_account", status="unused", warranty_state="migration_required",
            used_redemptions=0, warranty_started_at=None, warranty_deadline=None, activation_deadline=None)
        lifecycle = allocation_lifecycle(SimpleNamespace(redemption_code=card, status="allocated"), now=get_now())
        self.assertEqual(lifecycle["delivery_status"], "migration_required")
        self.assertEqual(lifecycle["timer_status"], "suspended")
        self.assertEqual(summarize_order_delivery("paid", [lifecycle]), ("migration_required", "质保规则待核查"))
