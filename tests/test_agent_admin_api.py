from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.models import (
    Account,
    AgentApplication,
    AgentCodeAllocation,
    AgentInviteCode,
    AgentInviteUse,
    AgentLevel,
    AgentOrder,
    AgentOrderItem,
    AgentReferral,
    AgentWallet,
    ApiKey,
    CardProduct,
    ImportedCdk,
    ManualInventoryItem,
    RechargeCard,
    RedemptionCode,
    RedemptionRecord,
    Setting,
    TeamImportTask,
    Team,
    WalletLedger,
)
from app.routes import admin, agent_admin, agent_auth, scoped_api
from app.services.account_auth import ROLE_AGENT, ROLE_SUPER_ADMIN, account_service, account_session_payload
from app.services.agent_registration import REUSABLE_INVITE_MAX_USES, agent_registration_service
from app.services.agent_number import is_agent_no
from app.services.api_keys import api_key_service, scoped_api_rate_limiter
from app.services.encryption import encryption_service
from app.services.imported_cdk import imported_cdk_service
from app.utils.time_utils import get_now
from app.utils.redaction import fingerprint


class AgentAdminApiTests(unittest.TestCase):
    def test_fixed_expiry_product_api_normalizes_and_preserves_history(self):
        self._login(self.admin_id)
        deadline = (get_now() + timedelta(days=2)).replace(microsecond=0)
        body = {"name": "Unified cutoff", "standard_price": 100,
                "expiry_mode": "fixed", "fixed_expires_at": deadline.isoformat(),
                "valid_hours_after_redeem": 24, "first_redeem_days": 30,
                "seat_allocation_mode": "order", "delivery_delay_minutes": 20}
        response = self.client.post("/admin/card-products", json=body)
        self.assertEqual(response.status_code, 201, response.text)
        row = response.json()["product"]
        self.assertEqual(row["expiry_mode"], "fixed")
        self.assertEqual(row["fixed_expires_at"], deadline.isoformat() + "+08:00")
        self.assertIsNone(row["valid_hours_after_redeem"])
        self.assertIsNone(row["first_redeem_days"])
        self.assertEqual(row["delivery_delay_minutes"], 0)
        self.assertIn("统一到期", row["valid_duration_label"])
        product_id = row["id"]

        async def issued():
            async with self.Session() as db:
                card = RedemptionCode(code="FIXED-API-ISSUED", product_id=product_id,
                    status="unused", fixed_expires_at=deadline, absolute_expires_at=deadline)
                db.add(card)
                await db.commit()
                return card.id
        card_id = asyncio.run(issued())
        edited = self.client.patch(f"/admin/card-products/{product_id}",
            json={"fixed_expires_at": (deadline + timedelta(days=1)).isoformat()})
        self.assertEqual(edited.status_code, 200, edited.text)
        async def check():
            async with self.Session() as db:
                self.assertEqual((await db.get(RedemptionCode, card_id)).fixed_expires_at, deadline)
        asyncio.run(check())
        back = self.client.patch(f"/admin/card-products/{product_id}",
            json={"expiry_mode": "duration", "valid_hours_after_redeem": 24})
        self.assertEqual(back.status_code, 200, back.text)
        self.assertIsNone(back.json()["product"]["fixed_expires_at"])

    def test_fixed_expiry_product_api_rejects_missing_past_invalid_and_manual_deadlines(self):
        self._login(self.admin_id)
        for changes in ({}, {"fixed_expires_at": "invalid"},
                        {"fixed_expires_at": (get_now() - timedelta(seconds=1)).isoformat()},
                        {"product_type": "manual", "fulfillment_mode": "manual",
                         "fixed_expires_at": (get_now() + timedelta(days=1)).isoformat()}):
            response = self.client.post("/admin/card-products", json={
                "name": "Invalid fixed date", "standard_price": 100, "expiry_mode": "fixed", **changes})
            self.assertEqual(response.status_code, 422, response.text)

    def test_fixed_multi_expiry_api_does_not_require_hidden_duration(self):
        self._login(self.admin_id)
        response = self.client.post("/admin/card-products", json={
            "name": "Fixed multi account", "standard_price": 100,
            "expiry_mode": "fixed", "fixed_expires_at": (get_now() + timedelta(days=2)).isoformat(),
            "redemption_policy": "multi_account", "max_redemptions": 5, "max_bindings": 1,
            "warranty_start_mode": "fixed", "warranty_duration_hours": None,
            "activation_window_hours": None, "seat_allocation_mode": "order"})
        self.assertEqual(response.status_code, 201, response.text)
        row = response.json()["product"]
        self.assertEqual(row["warranty_start_mode"], "fixed")
        self.assertIsNone(row["warranty_duration_hours"])
        self.assertIsNone(row["valid_hours_after_redeem"])

    def test_product_inventory_and_workspace_controls_validate_and_persist(self):
        async def seed():
            async with self.Session() as db:
                team = Team(email="scope@example.test", access_token_encrypted="fixture",
                            status="active", pool_type="normal", max_members=6, current_members=1)
                db.add(team)
                await db.commit()
                return team.id
        team_id = asyncio.run(seed())
        self._login(self.admin_id)
        options = self.client.get("/admin/card-products/team-options")
        self.assertEqual(options.status_code, 200, options.text)
        self.assertEqual(options.json()["items"][0]["id"], team_id)
        created = self.client.post("/admin/card-products", json={
            "name": "Scoped manual cap", "standard_price": 100,
            "sellable_inventory_mode": "manual", "sellable_inventory_limit": 3,
            "workspace_policy": {"team_ids": [team_id, team_id]},
        })
        self.assertEqual(created.status_code, 201, created.text)
        product = created.json()["product"]
        self.assertEqual(product["workspace_team_ids"], [team_id])
        self.assertEqual(product["sellable_inventory_limit"], 3)
        url = f"/admin/card-products/{product['id']}"
        for payload in (
            {"sellable_inventory_mode": "invalid"},
            {"sellable_inventory_limit": -1},
            {"workspace_policy": {"team_ids": [999999]}},
            {"workspace_policy": {"team_ids": [True]}},
        ):
            with self.subTest(payload=payload):
                invalid = self.client.patch(url, json=payload)
                self.assertEqual(invalid.status_code, 422, invalid.text)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual(detail["sellable_inventory"], 3)
        self.assertEqual(detail["workspace_team_ids"], [team_id])
        saved = self.client.patch(url, json={
            "sellable_inventory_mode": "auto", "workspace_policy": {"team_ids": []},
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["product"]["workspace_policy"], {})
        self.assertEqual(saved.json()["product"]["sellable_inventory_mode"], "auto")
        self._login(self.agent_id)
        self.assertEqual(self.client.get("/admin/card-products/team-options").status_code, 403)
        self.assertEqual(self.client.patch(url, json={"sellable_inventory_limit": 99}).status_code, 403)

    def test_catalog_sales_are_actual_settled_order_quantities(self):
        async def seed():
            async with self.Session() as db:
                product = CardProduct(sku="SALES-TEST", name="Sales test", standard_price=100, status="active")
                db.add(product)
                await db.flush()
                for n, status in enumerate(["paid", "paid", "partially_refunded", "refunded", "cancelled", "pending"]):
                    order = AgentOrder(agent_id=self.agent_id, idempotency_key=f"catalog-{n}",
                                       request_fingerprint="same-legitimate-payload", status=status, total_amount=200)
                    order.items.append(AgentOrderItem(product_id=product.id, quantity=2, unit_price=100, line_total=200))
                    db.add(order)
                await db.commit()
        asyncio.run(seed())
        self._login(self.admin_id)
        response = self.client.get("/admin/card-products?q=SALES-TEST", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["sales_quantity"], 8)

    def test_payment_configuration_requires_super_admin_and_never_returns_secret(self):
        from app.config import settings
        self._login(self.agent_id)
        response = self.client.post("/admin/settings/epay", json={"enabled": False, "merchant_secret": "secret-test-only"})
        self.assertIn(response.status_code, (401, 403))
        self._login(self.admin_id)
        with patch.object(settings, "epay_gateway_url", ""), patch.object(settings, "epay_key", ""):
            response = self.client.post("/admin/settings/epay", json={"enabled": False, "merchant_secret": "secret-test-only"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("secret-test-only", response.text)
        self.assertTrue(response.json()["config"]["key_configured"])

    def test_online_recharge_limit_is_admin_only_and_validated_on_save(self):
        from app.config import settings
        self._login(self.agent_id)
        payload = {"enabled": False, "max_amount_points": "250.25"}
        self.assertIn(self.client.post("/admin/settings/epay", json=payload).status_code, (401, 403))
        self._login(self.admin_id)
        with patch.object(settings, "epay_min_amount_minor", 100):
            saved = self.client.post("/admin/settings/epay", json=payload)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["config"]["max_amount_points"], "250.25")
            for value in ("0", "-1", "0.99", "1.001", "1000000.01", None):
                with self.subTest(value=value):
                    invalid = self.client.post("/admin/settings/epay", json={**payload, "max_amount_points": value})
                    self.assertEqual(invalid.status_code, 422, invalid.text)
        unchanged = self.client.post("/admin/settings/epay", json={"enabled": False})
        self.assertEqual(unchanged.status_code, 200, unchanged.text)
        self.assertEqual(unchanged.json()["config"]["max_amount_points"], "250.25")

    def test_manual_product_create_edit_are_independent_of_team_delivery_settings(self):
        self._login(self.admin_id)
        with patch.object(agent_admin.settings_service, "is_delivery_mode_allowed", new=AsyncMock(return_value=False)) as allowed:
            created = self.client.post("/admin/card-products", json={
                "name": "Manual file inventory", "standard_price_yuan": "55.00",
                "product_type": "manual", "fulfillment_mode": "manual",
                "fulfillment_trigger": "admin_release", "delivery_type": "manual_file",
                "redemption_policy": "standard", "sale_mode": "instant",
            })
            self.assertEqual(created.status_code, 201, created.text)
            item = created.json()["product"]
            self.assertEqual((item["standard_price"], item["delivery_type"], item["fulfillment_mode"]), (5500, "manual_file", "manual"))
            updated = self.client.patch(f"/admin/card-products/{item['id']}", json={
                "name": "Updated manual file inventory", "delivery_mode": "invite",
                "delivery_type": "manual_text", "standard_price_yuan": "60.00",
            })
            self.assertEqual(updated.status_code, 200, updated.text)
            current = self.client.get(f"/admin/card-products/{item['id']}").json()
            self.assertEqual((current["name"], current["standard_price"], current["delivery_type"]), ("Updated manual file inventory", 6000, "manual_text"))
            allowed.assert_not_awaited()
            rejected = self.client.post("/admin/card-products", json={
                "name": "Team still obeys delivery settings", "standard_price": 100, "product_type": "team",
            })
            self.assertEqual(rejected.status_code, 409, rejected.text)
            allowed.assert_awaited_once()

    def test_http_manual_fulfill_reservation_closes_read_transaction_and_is_idempotent(self):
        async def seed():
            async with self.Session() as db:
                product = CardProduct(sku="HTTP-RESERVATION", name="HTTP reservation", standard_price=100,
                    sale_mode="reservation", fulfillment_mode="manual", fulfillment_trigger="admin_release", status="active")
                db.add_all([product, Team(email="http-reservation@example.test", access_token_encrypted="test-encrypted",
                    team_name="HTTP reservation", current_members=0, reserved_members=0, max_members=6, status="active")])
                await db.commit()
                purchased = await agent_admin.agent_commerce_service.purchase_and_generate_codes(
                    db, agent_id=self.agent_id, product_id=product.id, quantity=1, idempotency_key="http-reservation-purchase")
                self.assertTrue(purchased["success"], purchased)
                return purchased["order"].id
        order_id = asyncio.run(seed())
        self._login(self.admin_id)
        response = self.client.post(f"/admin/agent-orders/{order_id}/manual-fulfill")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["codes"]), 1)
        retry = self.client.post(f"/admin/agent-orders/{order_id}/manual-fulfill")
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(retry.json()["idempotent"])
        self.assertEqual(retry.json()["codes"], response.json()["codes"])
        async def verify():
            async with self.Session() as db:
                order = await db.get(AgentOrder, order_id)
                allocations = list((await db.scalars(select(AgentCodeAllocation).join(
                    AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id
                ).where(AgentOrderItem.order_id == order_id))).all())
                wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == self.agent_id))
                self.assertEqual((order.fulfillment_status, len(allocations), wallet.balance), ("fulfilled", 1, 0))
        asyncio.run(verify())

    def test_http_manual_fulfill_instant_inventory_still_delivers_once(self):
        async def seed():
            async with self.Session() as db:
                product = CardProduct(sku="HTTP-MANUAL", name="HTTP manual inventory", standard_price=100,
                    product_type="manual", fulfillment_mode="manual", delivery_type="manual_text", status="active")
                db.add(product)
                await db.flush()
                db.add(ManualInventoryItem(product_id=product.id, payload_encrypted="test-encrypted", status="in_stock"))
                await db.commit()
                purchased = await agent_admin.agent_commerce_service.purchase_and_generate_codes(
                    db, agent_id=self.agent_id, product_id=product.id, quantity=1, idempotency_key="http-manual-purchase")
                self.assertTrue(purchased["success"], purchased)
                return purchased["order"].id
        order_id = asyncio.run(seed())
        self._login(self.admin_id)
        with patch.object(agent_admin.encryption_service, "decrypt_token", return_value="Manual fulfillment payload"):
            response = self.client.post(f"/admin/agent-orders/{order_id}/manual-fulfill")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["payload"], "Manual fulfillment payload")
        retry = self.client.post(f"/admin/agent-orders/{order_id}/manual-fulfill")
        self.assertEqual(retry.status_code, 409, retry.text)
        async def verify():
            async with self.Session() as db:
                order = await db.get(AgentOrder, order_id)
                inventory = await db.scalar(select(ManualInventoryItem))
                self.assertEqual((order.fulfillment_status, inventory.status), ("fulfilled", "delivered"))
        asyncio.run(verify())

    def test_pickup_price_is_admin_only_validated_and_preserves_default_mode(self):
        self._login(self.admin_id)
        created = self.client.post("/admin/card-products", json={
            "name": "Pickup price test", "standard_price": 101,
        })
        self.assertEqual(created.status_code, 201, created.text)
        item = created.json()["product"]
        product_id = item["id"]
        self.assertEqual(item["pickup_price"], 91)
        self.assertTrue(item["pickup_price_is_default"])
        saved = self.client.post(f"/admin/card-products/{product_id}", json={"pickup_price_yuan": "0.80"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["product"]["pickup_price"], 80)
        invalid = self.client.post(f"/admin/card-products/{product_id}", json={"pickup_price_yuan": "1.02"})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        cleared = self.client.post(f"/admin/card-products/{product_id}", json={"pickup_price_yuan": ""})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertTrue(cleared.json()["product"]["pickup_price_is_default"])
        self._login(self.agent_id)
        denied = self.client.post(f"/admin/card-products/{product_id}", json={"pickup_price": 1})
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_agent_with_application_is_archived_and_keeps_review_link(self):
        self._login(self.admin_id)
        created = self.client.post('/admin/agents', json={
            'username':'review-history', 'email':'review-history@example.test',
            'password':'strong-password',
        })
        self.assertEqual(created.status_code, 201, created.text)
        agent_id = created.json()['agent_id']
        async def seed():
            async with self.Session() as db:
                app = AgentApplication(account_id=agent_id, email='review-history@example.test', status='approved')
                db.add(app)
                await db.commit()
                return app.id
        application_id = asyncio.run(seed())
        response = self.client.post(f'/admin/agents/{agent_id}/delete')
        self.assertEqual(response.status_code, 200, response.text)
        async def verify():
            async with self.Session() as db:
                account = await db.get(Account, agent_id)
                app = await db.get(AgentApplication, application_id)
                return account.status, app.account_id, app.status
        self.assertEqual(asyncio.run(verify()), ('deleted', agent_id, 'approved'))

    def test_external_cdk_owner_is_archived_even_without_wallet_history(self):
        self._login(self.admin_id)
        created = self.client.post("/admin/agents", json={
            "username": "cdk-owner", "email": "cdk-owner@example.test", "password": "strong-password",
        })
        self.assertEqual(created.status_code, 201, created.text)
        account_id = created.json()["agent_id"]
        async def seed():
            async with self.Session() as db:
                db.add(ImportedCdk(owner_agent_id=account_id, code_hash="owner-code-hash",
                    code_encrypted="encrypted", import_batch_key="owner-batch", import_fingerprint="owner-fingerprint",
                    purpose="balance", balance_amount=100, quantity=1, status="unused"))
                await db.commit()
        asyncio.run(seed())
        response = self.client.post(f"/admin/agents/{account_id}/delete")
        self.assertEqual(response.status_code, 200, response.text)
        async def verify():
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                cdk = await db.scalar(select(ImportedCdk))
                self.assertIsNotNone(account)
                self.assertEqual((account.status, cdk.owner_agent_id, cdk.status), ("deleted", account_id, "unused"))
        asyncio.run(verify())

    def test_external_product_cdk_redeemer_is_archived_and_identity_cannot_be_reused(self):
        self._login(self.admin_id)
        payload = {"username": "cdk-redeemer", "email": "cdk-redeemer@example.test", "password": "strong-password"}
        created = self.client.post("/admin/agents", json=payload)
        self.assertEqual(created.status_code, 201, created.text)
        account_id = created.json()["agent_id"]
        async def seed_and_redeem():
            async with self.Session() as db:
                owner = await db.get(Account, self.agent_id)
                owner.distribution_enabled = True
                owner.cdk_enabled = True
                recipient = await db.get(Account, account_id)
                recipient.distribution_enabled = False
                recipient.billing_parent_id = owner.id
                product = CardProduct(sku="CDK-IDENTITY", name="Identity protection", standard_price=100, status="active")
                db.add(product)
                await db.commit()
                imported = await imported_cdk_service.import_codes(db, owner_agent_id=self.agent_id,
                    codes=["External-Identity-001"], purpose="product", product_id=product.id,
                    idempotency_key="identity-import")
                self.assertTrue(imported["success"], imported)
                redeemed = await imported_cdk_service.redeem(db, code="External-Identity-001",
                    redeemer_kind="agent", redeemer_id=account_id)
                self.assertTrue(redeemed["success"], redeemed)
                self.assertEqual(len(redeemed["codes"]), 1)
                return redeemed["order_id"]
        with patch.object(imported_cdk_service, "_digest", return_value="d" * 64), \
             patch.object(encryption_service, "encrypt_token", return_value="encrypted"), \
             patch.object(encryption_service, "decrypt_token", return_value="External-Identity-001"):
            order_id = asyncio.run(seed_and_redeem())
            response = self.client.post(f"/admin/agents/{account_id}/delete")
            self.assertEqual(response.status_code, 200, response.text)
            replacement = self.client.post("/admin/agents", json=payload)
            self.assertEqual(replacement.status_code, 201, replacement.text)
            replacement_id = replacement.json()["agent_id"]
            self.assertGreater(replacement_id, account_id)
            async def verify():
                async with self.Session() as db:
                    account = await db.get(Account, account_id)
                    cdk = await db.scalar(select(ImportedCdk))
                    order = await db.get(AgentOrder, order_id)
                    self.assertEqual(account.status, "deleted")
                    self.assertEqual((cdk.redeemed_kind, cdk.redeemed_account_id, cdk.order_id), ("agent", str(account_id), order_id))
                    self.assertEqual(order.agent_id, self.agent_id)
                    await db.rollback()
                    denied = await imported_cdk_service.redeem(db, code="External-Identity-001",
                        redeemer_kind="agent", redeemer_id=replacement_id)
                    self.assertEqual(denied["error_code"], "CDK_UNAVAILABLE")
                    self.assertNotIn("codes", denied)
            asyncio.run(verify())

    def test_review_pending_account_cannot_bypass_using_editor_or_enable(self):
        app_id, account_id, _, _ = asyncio.run(self._seed_application("991"))
        self._login(self.admin_id)
        for path, payload in (
            (f"/admin/agents/{account_id}", {"status": "active"}),
            (f"/admin/agents/{account_id}", {"status": "disabled"}),
            (f"/admin/agents/{account_id}/enable", {}),
            (f"/admin/agents/{account_id}/disable", {}),
        ):
            response = self.client.post(path, json=payload)
            self.assertEqual(response.status_code, 409, response.text)
        async def reject():
            async with self.Session() as db:
                await agent_registration_service.reject_application(db, app_id, "test rejection")
        asyncio.run(reject())
        response = self.client.post(f"/admin/agents/{account_id}/enable", json={})
        self.assertEqual(response.status_code, 409, response.text)

    def test_manual_agent_creation_builds_referral_and_obeys_depth(self):
        self._login(self.admin_id)
        payload = {"username": "manual-child", "email": "manual-child@example.test", "password": "Password123!", "billing_parent_id": self.agent_id}
        created = self.client.post("/admin/agents", json=payload)
        self.assertEqual(created.status_code, 201, created.text)
        async def inspect():
            async with self.Session() as db:
                child = await db.get(Account, created.json()["agent_id"])
                referral = await db.scalar(select(AgentReferral).where(AgentReferral.agent_id == child.id))
                self.assertEqual((child.billing_parent_id, referral.billing_parent_id, referral.depth, referral.root_agent_id), (2, 2, 2, 2))
                db.add(Setting(key="agent_referral_max_depth", value="1"))
                await db.commit()
        asyncio.run(inspect())
        denied = self.client.post("/admin/agents", json={**payload, "username": "too-deep", "email": "too-deep@example.test"})
        self.assertEqual(denied.status_code, 422, denied.text)

    def test_invite_creation_switch_defaults_and_persists_in_channel_settings(self):
        self._login(self.admin_id)
        self.assertTrue(self.client.get("/admin/agent-pricing").json()["settings"]["invite_creation_enabled"])
        disabled = self.client.post("/admin/agent-pricing/settings", json={"invite_creation_enabled": False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["settings"]["invite_creation_enabled"])
        updated = self.client.post("/admin/agent-pricing/settings", json={"max_depth": 3})
        self.assertFalse(updated.json()["settings"]["invite_creation_enabled"])

    def test_editor_persists_distribution_and_cdk_switches(self):
        self._login(self.admin_id)
        granted = self.client.patch(
            f"/admin/agents/{self.agent_id}",
            json={"distribution_enabled": True, "cdk_enabled": True},
        )
        self.assertEqual(granted.status_code, 200, granted.text)
        self.assertTrue(granted.json()["agent"]["distribution_enabled"])
        self.assertTrue(granted.json()["agent"]["cdk_enabled"])

        async def read_flags(expected_distribution, expected_cdk):
            async with self.Session() as db:
                row = await db.get(Account, self.agent_id)
                self.assertEqual(bool(row.distribution_enabled), expected_distribution)
                self.assertEqual(bool(row.cdk_enabled), expected_cdk)

        asyncio.run(read_flags(True, True))

        # The two switches are independent: revoking CDK must not revoke the
        # distribution grant, and vice versa.
        revoked = self.client.patch(
            f"/admin/agents/{self.agent_id}",
            json={"distribution_enabled": False, "cdk_enabled": False},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertFalse(revoked.json()["agent"]["distribution_enabled"])
        self.assertFalse(revoked.json()["agent"]["cdk_enabled"])
        asyncio.run(read_flags(False, False))

        cdk_only = self.client.patch(f"/admin/agents/{self.agent_id}", json={"cdk_enabled": True})
        self.assertEqual(cdk_only.status_code, 200, cdk_only.text)
        self.assertFalse(cdk_only.json()["agent"]["distribution_enabled"])
        self.assertTrue(cdk_only.json()["agent"]["cdk_enabled"])
        asyncio.run(read_flags(False, True))

    def test_granting_distribution_allocates_missing_agent_no(self):
        async def clear_number():
            async with self.Session() as db:
                row = await db.get(Account, self.agent_id)
                row.agent_no = None
                await db.commit()
        asyncio.run(clear_number())

        self._login(self.admin_id)
        # A PATCH that changes nothing about the switches must not allocate one.
        untouched = self.client.patch(f"/admin/agents/{self.agent_id}", json={"display_name": "Existing Agent"})
        self.assertEqual(untouched.status_code, 200, untouched.text)
        async def read_number():
            async with self.Session() as db:
                return (await db.get(Account, self.agent_id)).agent_no
        self.assertIsNone(asyncio.run(read_number()))

        granted = self.client.patch(f"/admin/agents/{self.agent_id}", json={"distribution_enabled": True})
        self.assertEqual(granted.status_code, 200, granted.text)
        self.assertTrue(granted.json()["agent"]["distribution_enabled"])
        self.assertIsNotNone(granted.json()["agent"]["agent_no"])
        self.assertTrue(str(granted.json()["agent"]["agent_no"]).startswith("AG-"))

    def test_agent_list_reports_real_direct_customer_counts(self):
        self._login(self.admin_id)
        # create two children under the existing agent
        for name in ("child-one", "child-two"):
            created = self.client.post("/admin/agents", json={
                "username": name, "email": f"{name}@example.test",
                "password": "Password123!", "billing_parent_id": self.agent_id,
            })
            self.assertEqual(created.status_code, 201, created.text)

        listed = self.client.get("/admin/agents?per_page=200", headers={"accept": "application/json"})
        self.assertEqual(listed.status_code, 200, listed.text)
        rows = {int(r["id"]): r for r in listed.json()["items"]}
        parent = rows[self.agent_id]
        self.assertEqual(parent["direct_customer_count"], 2, parent)
        self.assertEqual(parent["descendant_count"], 2, parent)
        # a leaf must read zero rather than inherit anything
        leaves = [r for r in rows.values() if r["username"] in ("child-one", "child-two")]
        self.assertEqual(len(leaves), 2)
        for leaf in leaves:
            self.assertEqual(leaf["direct_customer_count"], 0, leaf)

        # detail page must agree with the list
        detail = self.client.get(f"/admin/agents/{self.agent_id}", headers={"accept": "application/json"})
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertEqual(body["agent"]["direct_customer_count"], 2, body["agent"])
        self.assertEqual(body["agent"]["direct_descendant_count"], 2, body["agent"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        database_path = Path(self.tmp.name) / "agent-admin.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        asyncio.run(self._create_schema_and_seed())
        scoped_api_rate_limiter.clear()
        self.scoped_session_patch = patch.object(
            scoped_api, "AsyncSessionLocal", self.Session
        )
        self.scoped_session_patch.start()

        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="agent-admin-api-test-secret")

        async def override_db():
            async with self.Session() as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        app.include_router(admin.router)
        app.include_router(scoped_api.router, prefix="/api")

        @app.post("/test/login/{account_id}")
        async def test_login(account_id: int, request: Request):
            async with self.Session() as db:
                account = await db.get(Account, account_id)
                if account is None:
                    return {"success": False}
                request.session["user"] = account_session_payload(account, "password")
                return {"success": True}

        self.app = app
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        self.scoped_session_patch.stop()
        asyncio.run(self.engine.dispose())
        self.tmp.cleanup()

    async def _create_schema_and_seed(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        async with self.Session() as db:
            admin = Account(
                id=1,
                agent_uuid="00000000-0000-0000-0000-000000000001",
                username="root-admin",
                email="root@example.test",
                password_hash="not-used",
                role=ROLE_SUPER_ADMIN,
                status="active",
                display_name="Root Admin",
                session_version=1,
            )
            agent = Account(
                id=2,
                agent_uuid="00000000-0000-0000-0000-000000000002",
                agent_no="AG-APX22222",
                username="existing-agent",
                email="existing@example.test",
                password_hash="not-used",
                role=ROLE_AGENT,
                status="active",
                display_name="Existing Agent",
                session_version=1,
            )
            db.add_all([admin, agent])
            await db.flush()
            db.add(AgentWallet(agent_id=2, balance=100, frozen_amount=0))
            await db.commit()
        self.admin_id = 1
        self.agent_id = 2

    def _login(self, account_id: int):
        response = self.client.post(f"/test/login/{account_id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"])

    async def _seed_application(self, suffix: str, *, max_uses: int = 1):
        async with self.Session() as db:
            raw_invite = f"INVITE-{suffix}"
            invite = AgentInviteCode(
                agent_id=None,
                invite_type="admin",
                code_hash=agent_registration_service.invite_hash(raw_invite),
                code_prefix=raw_invite[:9],
                status="active",
                max_uses=max_uses,
                reserved_uses=1,
                consumed_uses=0,
                depth=1,
                expires_at=get_now() + timedelta(days=1),
            )
            account = Account(
                agent_uuid=f"10000000-0000-0000-0000-{int(suffix):012d}",
                username=f"pending-{suffix}",
                email=f"pending-{suffix}@example.test",
                password_hash="not-used",
                role=ROLE_AGENT,
                status="pending",
                display_name=f"Pending {suffix}",
                session_version=1,
            )
            db.add_all([invite, account])
            await db.flush()
            application = AgentApplication(
                account_id=account.id,
                username=account.username,
                email=account.email,
                display_name=account.display_name,
                invite_code_id=invite.id,
                status="pending",
                metadata_json=json.dumps({"invite_code_id": invite.id}),
            )
            db.add(application)
            await db.flush()
            usage = AgentInviteUse(
                invite_code_id=invite.id,
                application_id=application.id,
                account_id=account.id,
                email=account.email,
                status="reserved",
                reserved_at=get_now(),
            )
            db.add(usage)
            await db.commit()
            return application.id, account.id, invite.id, usage.id

    async def _api_key(self, scopes, *, expires_at=None, ip_allowlist=None):
        async with self.Session() as db:
            row, raw, _principal = await api_key_service.create(
                db,
                agent_id=self.admin_id,
                name="test key",
                scopes=scopes,
                expires_at=expires_at,
                ip_allowlist=ip_allowlist,
            )
            return row.id, raw

    async def _api_key_for(self, agent_id, scopes):
        async with self.Session() as db:
            _row, raw, _principal = await api_key_service.create(
                db,
                agent_id=agent_id,
                name="scoped test key",
                scopes=scopes,
            )
            return raw

    def test_redemptions_api_is_agent_scoped_and_redacts_codes(self):
        async def seed():
            async with self.Session() as db:
                other = Account(
                    id=3,
                    agent_uuid="00000000-0000-0000-0000-000000000003",
                    agent_no="AG-OTHER3333",
                    username="other-agent",
                    email="other@example.test",
                    password_hash="not-used",
                    role=ROLE_AGENT,
                    status="active",
                )
                team_a = Team(
                    id=301,
                    email="team-a@example.test",
                    access_token_encrypted="encrypted-a",
                    account_id="account-a",
                    team_name="Team A",
                )
                team_b = Team(
                    id=302,
                    email="team-b@example.test",
                    access_token_encrypted="encrypted-b",
                    account_id="account-b",
                    team_name="Team B",
                )
                product = CardProduct(id=301, sku="REDEEM-API-TEST", name="兑换查询测试商品", standard_price=100)
                order_a = AgentOrder(agent_id=self.agent_id, idempotency_key="redemption-api-a", total_amount=100)
                order_b = AgentOrder(agent_id=other.id, idempotency_key="redemption-api-b", total_amount=100)
                item_a = AgentOrderItem(order=order_a, product=product, quantity=1, standard_price_snapshot=100, acquisition_price_snapshot=100, unit_price=100, line_total=100)
                item_b = AgentOrderItem(order=order_b, product=product, quantity=1, standard_price_snapshot=100, acquisition_price_snapshot=100, unit_price=100, line_total=100)
                code_a = RedemptionCode(code="SECRET-AGENT-A", status="used", product=product, used_team_id=team_a.id)
                code_b = RedemptionCode(code="SECRET-AGENT-B", status="used", product=product, used_team_id=team_b.id)
                record_a = RedemptionRecord(email="buyer-a@example.test", code=code_a.code, team_id=team_a.id, account_id="account-a", status="active")
                record_b = RedemptionRecord(email="buyer-b@example.test", code=code_b.code, team_id=team_b.id, account_id="account-b", status="active")
                db.add_all([
                    other, team_a, team_b, product, order_a, order_b, item_a, item_b,
                    code_a, code_b, record_a, record_b,
                ])
                await db.flush()
                db.add_all([
                    AgentCodeAllocation(agent_id=self.agent_id, order_item_id=item_a.id, redemption_code_id=code_a.id, status="redeemed"),
                    AgentCodeAllocation(agent_id=other.id, order_item_id=item_b.id, redemption_code_id=code_b.id, status="redeemed"),
                ])
                await db.commit()

        asyncio.run(seed())
        api_key = asyncio.run(self._api_key_for(self.agent_id, ["redemptions.read"]))
        response = self.client.get(
            "/api/v1/redemptions",
            headers={"X-Admin-API-Key": api_key},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["pagination"]["total"], 1)
        self.assertEqual(len(payload["items"]), 1)
        item = payload["items"][0]
        self.assertEqual(item["team_id"], 301)
        self.assertEqual(item["code_fingerprint"], fingerprint("SECRET-AGENT-A", purpose="redemption-code"))
        self.assertNotIn("SECRET-AGENT-A", response.text)
        self.assertNotIn("SECRET-AGENT-B", response.text)

    def test_redemptions_api_requires_its_dedicated_scope(self):
        _key_id, api_key = asyncio.run(self._api_key(["team.read"]))
        response = self.client.get(
            "/api/v1/redemptions",
            headers={"X-Admin-API-Key": api_key},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn("redemptions.read", response.text)

    def test_agent_cannot_call_super_admin_routes(self):
        self._login(self.agent_id)
        response = self.client.get("/admin/agents", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 403, response.text)

    def test_admin_created_agent_gets_short_unique_public_number(self):
        self._login(self.admin_id)
        response = self.client.post(
            "/admin/agents",
            json={
                "username": "short-number-agent",
                "email": "short-number@example.test",
                "password": "strong-password",
                "display_name": "Short Number Agent",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

        async def read_agent():
            async with self.Session() as db:
                return (await db.execute(
                    select(Account).where(Account.username == "short-number-agent")
                )).scalar_one()

        created = asyncio.run(read_agent())
        self.assertTrue(is_agent_no(created.agent_no))
        self.assertNotEqual(created.agent_no, created.agent_uuid)
        self.assertNotEqual(created.agent_no, "AG-APX22222")

    def test_agent_can_be_disabled_reenabled_and_empty_accounts_can_be_deleted(self):
        self._login(self.admin_id)

        disabled = self.client.post(f"/admin/agents/{self.agent_id}/disable")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        disabled_page = self.client.get("/admin/agents", headers={"Accept": "text/html"})
        self.assertEqual(disabled_page.status_code, 200, disabled_page.text)
        self.assertIn("/admin/agents/2/enable", disabled_page.text)
        self.assertNotIn("/admin/agents/2/disable", disabled_page.text)
        enabled = self.client.post(f"/admin/agents/{self.agent_id}/enable")
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertIn("可以正常登录", enabled.json()["message"])

        protected = self.client.post(f"/admin/agents/{self.agent_id}/delete")
        self.assertEqual(protected.status_code, 409, protected.text)
        self.assertIn("余额", protected.json()["detail"])

        created = self.client.post(
            "/admin/agents",
            json={
                "username": "empty-agent",
                "email": "empty-agent@example.test",
                "password": "strong-password",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        empty_agent_id = created.json()["agent_id"]

        deleted = self.client.post(f"/admin/agents/{empty_agent_id}/delete")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["redirect"], "/admin/agents")

        async def verify():
            async with self.Session() as db:
                account = await db.get(Account, empty_agent_id)
                wallet = (
                    await db.execute(
                        select(AgentWallet).where(AgentWallet.agent_id == empty_agent_id)
                    )
                ).scalar_one_or_none()
                reenabled = await db.get(Account, self.agent_id)
                return account, wallet, reenabled.status, reenabled.session_version

        account, wallet, account_status, session_version = asyncio.run(verify())
        self.assertIsNone(account)
        self.assertIsNone(wallet)
        self.assertEqual(account_status, "active")
        self.assertEqual(session_version, 3)

        page = self.client.get("/admin/agents", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn("/admin/agents/2/disable", page.text)
        self.assertNotIn("/admin/agents/2/delete", page.text)
        self.assertIn("暂不能删除", page.text)
        self.assertIn("请先结清可用余额和冻结余额", page.text)

    def test_agent_with_history_is_archived_without_deleting_ledger(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/agents",
            json={
                "username": "history-agent",
                "email": "history-agent@example.test",
                "password": "strong-password",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        agent_id = created.json()["agent_id"]

        async def seed_history():
            async with self.Session() as db:
                wallet = (await db.execute(
                    select(AgentWallet).where(AgentWallet.agent_id == agent_id)
                )).scalar_one()
                db.add(WalletLedger(
                    wallet_id=wallet.id,
                    agent_id=agent_id,
                    amount=0,
                    balance_before=0,
                    balance_after=0,
                    ledger_type="adjustment",
                    idempotency_key=f"archive-test-{agent_id}",
                    description="保留审计记录",
                ))
                await db.commit()

        asyncio.run(seed_history())
        deleted = self.client.post(f"/admin/agents/{agent_id}/delete")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertIn("历史订单和账本已保留", deleted.json()["message"])

        async def verify():
            async with self.Session() as db:
                account = await db.get(Account, agent_id)
                ledger_count = len((await db.execute(
                    select(WalletLedger).where(WalletLedger.agent_id == agent_id)
                )).scalars().all())
                return account, ledger_count

        account, ledger_count = asyncio.run(verify())
        self.assertIsNotNone(account)
        self.assertEqual(account.status, "deleted")
        self.assertEqual(ledger_count, 1)
        listing = self.client.get("/admin/agents", headers={"Accept": "text/html"})
        self.assertNotIn("history-agent@example.test", listing.text)

    def test_application_approval_consumes_and_rejection_releases_invite(self):
        approve_app, approve_account, approve_invite, approve_use = asyncio.run(
            self._seed_application("11")
        )
        reject_app, reject_account, reject_invite, reject_use = asyncio.run(
            self._seed_application("12")
        )
        self._login(self.admin_id)

        notify = AsyncMock()
        with patch.object(agent_admin.mail_service, "send_application_result", new=notify):
            approved = self.client.post(
                f"/admin/agents/applications/{approve_app}/approve",
                json={"note": "verified"},
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            missing_reason = self.client.post(
                f"/admin/agents/applications/{reject_app}/reject",
                json={},
            )
            self.assertEqual(missing_reason.status_code, 422, missing_reason.text)
            self.assertIn("拒绝原因", missing_reason.text)
            rejected = self.client.post(
                f"/admin/agents/applications/{reject_app}/reject",
                json={"reason": "not eligible"},
            )
            self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(notify.await_count, 2)
        self.assertTrue(notify.await_args_list[0].kwargs["approved"])
        self.assertFalse(notify.await_args_list[1].kwargs["approved"])
        self.assertEqual(notify.await_args_list[1].kwargs["reason"], "not eligible")

        async def verify():
            async with self.Session() as db:
                approved_account = await db.get(Account, approve_account)
                approved_application = await db.get(AgentApplication, approve_app)
                approved_code = await db.get(AgentInviteCode, approve_invite)
                approved_usage = await db.get(AgentInviteUse, approve_use)
                approved_wallet = (
                    await db.execute(select(AgentWallet).where(AgentWallet.agent_id == approve_account))
                ).scalar_one_or_none()

                rejected_account_row = await db.get(Account, reject_account)
                rejected_application = await db.get(AgentApplication, reject_app)
                rejected_code = await db.get(AgentInviteCode, reject_invite)
                rejected_usage = await db.get(AgentInviteUse, reject_use)
                return (
                    approved_account,
                    approved_application,
                    approved_code,
                    approved_usage,
                    approved_wallet,
                    rejected_account_row,
                    rejected_application,
                    rejected_code,
                    rejected_usage,
                )

        (
            approved_account,
            approved_application,
            approved_code,
            approved_usage,
            approved_wallet,
            rejected_account_row,
            rejected_application,
            rejected_code,
            rejected_usage,
        ) = asyncio.run(verify())
        self.assertEqual(approved_account.status, "active")
        self.assertEqual(approved_application.status, "approved")
        self.assertEqual(approved_application.review_note, "verified")
        self.assertEqual(approved_code.reserved_uses, 0)
        self.assertEqual(approved_code.consumed_uses, 1)
        self.assertEqual(approved_code.status, "consumed")
        self.assertEqual(approved_usage.status, "consumed")
        self.assertIsNotNone(approved_wallet)

        self.assertEqual(rejected_account_row.status, "disabled")
        self.assertEqual(rejected_application.status, "rejected")
        self.assertEqual(rejected_application.review_note, "not eligible")
        self.assertEqual(rejected_code.reserved_uses, 0)
        self.assertEqual(rejected_code.consumed_uses, 0)
        self.assertEqual(rejected_code.status, "active")
        self.assertEqual(rejected_usage.status, "released")

    def test_balance_adjustment_appends_immutable_ledger(self):
        self._login(self.admin_id)
        response = self.client.post(
            f"/admin/agents/{self.agent_id}/balance",
            headers={"Idempotency-Key": "adjust-once-123"},
            json={"amount": 250, "description": "support credit"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["balance_minor"], 350)

        replay = self.client.post(
            f"/admin/agents/{self.agent_id}/balance",
            headers={"Idempotency-Key": "adjust-once-123"},
            json={"amount": 250, "description": "support credit"},
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()["balance_minor"], 350)

        async def verify():
            async with self.Session() as db:
                wallet = (
                    await db.execute(select(AgentWallet).where(AgentWallet.agent_id == self.agent_id))
                ).scalar_one()
                rows = list(
                    (
                        await db.execute(
                            select(WalletLedger).where(
                                WalletLedger.agent_id == self.agent_id,
                                WalletLedger.ledger_type == "admin_adjust",
                            )
                        )
                    ).scalars().all()
                )
                return wallet.balance, rows

        balance, rows = asyncio.run(verify())
        self.assertEqual(balance, 350)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].amount, 250)
        self.assertEqual(rows[0].balance_after, 350)

    def test_balance_adjustment_accepts_yuan_from_admin_form(self):
        self._login(self.admin_id)
        response = self.client.post(
            f"/admin/agents/{self.agent_id}/balance",
            headers={"Idempotency-Key": "adjust-yuan-123"},
            data={"amount_yuan": "2.50", "description": "按元调账"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["balance_minor"], 350)
        self.assertEqual(response.json()["balance_yuan"], "3.50")

        async def verify():
            async with self.Session() as db:
                row = (await db.execute(
                    select(WalletLedger).where(WalletLedger.idempotency_key == "admin:adjust-yuan-123")
                )).scalar_one()
                return row.amount, row.balance_after

        self.assertEqual(asyncio.run(verify()), (250, 350))

    def test_admin_password_reset_is_immediately_login_ready(self):
        self._login(self.admin_id)
        agent_auth._rate_attempts[("login", "203.0.113.10", "existing-agent")] = (
            10,
            agent_auth.time.monotonic(),
        )
        response = self.client.post(
            f"/admin/agents/{self.agent_id}/reset-password",
            data={"new_password": "NewPassword-2026"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("可立即使用新密码登录", response.json()["message"])
        self.assertFalse(any(key[2] == "existing-agent" for key in agent_auth._rate_attempts))

        async def verify_login():
            async with self.Session() as db:
                account = await account_service.authenticate_password(
                    db,
                    "existing-agent",
                    "NewPassword-2026",
                    allowed_roles={ROLE_AGENT},
                )
                return account.id

        self.assertEqual(asyncio.run(verify_login()), self.agent_id)

    def test_product_crud_requires_integer_minor_units(self):
        self._login(self.admin_id)
        invalid = self.client.post(
            "/admin/card-products",
            json={"sku": "FLOAT", "name": "Float Price", "standard_price": 10.5},
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)

        created = self.client.post(
            "/admin/card-products",
            json={"sku": "TEAM-30", "name": "Team 30", "standard_price": 1999, "validity_days": 30},
        )
        self.assertEqual(created.status_code, 201, created.text)
        product_id = created.json()["product"]["id"]
        self.assertEqual(created.json()["product"]["standard_price"], 1999)

        updated = self.client.patch(
            f"/admin/card-products/{product_id}",
            json={"standard_price": 2199},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["product"]["standard_price"], 2199)
        toggled = self.client.post(f"/admin/card-products/{product_id}/toggle")
        self.assertEqual(toggled.status_code, 200, toggled.text)
        self.assertEqual(toggled.json()["status"], "disabled")
        deleted = self.client.delete(f"/admin/card-products/{product_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)

    def test_admin_forms_accept_business_units_and_generate_internal_values(self):
        self._login(self.admin_id)

        first_level = self.client.post(
            "/admin/agent-levels",
            data={
                "name": "白银代理",
                "recharge_threshold_yuan": "1000.50",
                "consumption_threshold_yuan": "3000",
                "discount_percent": "90",
                "enabled": "true",
            },
        )
        self.assertEqual(first_level.status_code, 201, first_level.text)
        second_level = self.client.post(
            "/admin/agent-levels",
            data={
                "name": "黄金代理",
                "recharge_threshold_yuan": "5000",
                "consumption_threshold_yuan": "10000",
                "discount_percent": "82.5",
                "enabled": "true",
            },
        )
        self.assertEqual(second_level.status_code, 201, second_level.text)

        product = self.client.post(
            "/admin/card-products",
            data={
                "name": "表单商品",
                "standard_price_yuan": "199.99",
                "redeem_deadline_days": "45",
                "valid_days_after_redeem": "30",
                "has_warranty": "true",
                "warranty_days": "7",
                "supply_mode": "instant",
                "status": "active",
            },
        )
        self.assertEqual(product.status_code, 201, product.text)
        item = product.json()["product"]
        self.assertRegex(item["sku"], r"^TEAM-[A-HJ-NP-Z2-9]{8}$")
        self.assertEqual(item["standard_price"], 19999)
        self.assertEqual(item["first_redeem_days"], 45)
        self.assertEqual(item["validity_days"], 45)
        self.assertEqual(item["valid_hours_after_redeem"], 720)
        self.assertEqual(item["warranty_hours"], 168)
        self.assertEqual(item["max_markup_bps"], 0)
        self.assertEqual(item["supply_mode"], "instant")
        self.assertEqual(item["status"], "active")

        retired_level_price = self.client.post(
            "/admin/product-level-prices",
            data={
                "product_id": str(item["id"]),
                "level_id": "1",
                "price_yuan": "123.45",
            },
        )
        self.assertEqual(retired_level_price.status_code, 410, retired_level_price.text)

        async def verify_levels():
            async with self.Session() as db:
                return list((await db.execute(select(AgentLevel).order_by(AgentLevel.rank))).scalars().all())

        levels = asyncio.run(verify_levels())
        self.assertEqual([row.rank for row in levels], [0, 1, 2])
        self.assertEqual(levels[0].recharge_threshold, 0)
        self.assertEqual(levels[0].consumption_threshold, 0)
        self.assertEqual(levels[0].discount_bps, 10000)
        self.assertEqual(levels[1].recharge_threshold, 100050)
        self.assertEqual(levels[1].consumption_threshold, 300000)
        self.assertEqual(levels[1].discount_bps, 9000)
        self.assertEqual(levels[2].discount_bps, 8250)

    def test_card_product_duration_accepts_hours_and_days(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/card-products",
            data={
                "name": "12 小时商品",
                "standard_price_yuan": "9.90",
                "valid_duration_value": "12",
                "valid_duration_unit": "hours",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        product = created.json()["product"]
        self.assertEqual(product["valid_hours_after_redeem"], 12)
        self.assertEqual(product["valid_duration_label"], "12 小时")

        updated = self.client.patch(
            f"/admin/card-products/{product['id']}",
            data={"valid_duration_value": "3", "valid_duration_unit": "days"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        product = updated.json()["product"]
        self.assertEqual(product["valid_hours_after_redeem"], 72)
        self.assertEqual(product["valid_duration_label"], "3 天")

    def test_product_duration_edit_preserves_issued_card_snapshot(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/card-products",
            data={
                "name": "活动记录同步商品",
                "standard_price_yuan": "9.90",
                "valid_duration_value": "2",
                "valid_duration_unit": "hours",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        product_id = created.json()["product"]["id"]
        current_use = get_now() - timedelta(hours=1)

        async def seed_and_verify(expected_only=False):
            async with self.Session() as db:
                if not expected_only:
                    team = Team(
                        id=701,
                        email="owner-701@example.test",
                        access_token_encrypted="token",
                        account_id="account-701",
                        team_name="Duration Sync Team",
                        current_members=1,
                        max_members=5,
                        status="active",
                        pool_type="normal",
                    )
                    db.add(team)
                    await db.flush()
                    code = RedemptionCode(
                        code="PRODUCT-ACTIVE-TIME-SYNC",
                        status="expired",
                        product_id=product_id,
                        used_at=current_use - timedelta(hours=20),
                        used_by_email="active-sync@example.test",
                        used_team_id=701,
                        valid_hours_after_redeem=2,
                        valid_until_at=current_use - timedelta(hours=18),
                    )
                    db.add_all([
                        code,
                        RedemptionRecord(
                            email="active-sync@example.test",
                            code=code.code,
                            team_id=701,
                            account_id="account-701",
                            redeemed_at=current_use,
                            status="active",
                        ),
                    ])
                    await db.commit()
                    return None
                code = (await db.execute(
                    select(RedemptionCode).where(
                        RedemptionCode.code == "PRODUCT-ACTIVE-TIME-SYNC"
                    )
                )).scalar_one()
                return (
                    code.status,
                    code.used_at,
                    code.valid_until_at,
                    code.valid_hours_after_redeem,
                )

        asyncio.run(seed_and_verify())
        updated = self.client.patch(
            f"/admin/card-products/{product_id}",
            data={"valid_duration_value": "4", "valid_duration_unit": "hours"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["synchronized_codes"], 0)

        status_value, used_at, valid_until, valid_hours = asyncio.run(seed_and_verify(True))
        self.assertEqual(status_value, "expired")
        self.assertEqual(valid_hours, 2)
        self.assertEqual(used_at, current_use - timedelta(hours=20))
        self.assertEqual(valid_until, current_use - timedelta(hours=18))

    def test_product_duration_edit_preserves_active_and_terminal_history(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/card-products",
            data={
                "name": "终态跳过商品",
                "standard_price_yuan": "9.90",
                "valid_duration_value": "2",
                "valid_duration_unit": "hours",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        product_id = created.json()["product"]["id"]
        current_use = get_now() - timedelta(hours=1)
        closed_use = get_now() - timedelta(days=2)

        async def seed():
            async with self.Session() as db:
                team = Team(
                    id=702,
                    email="owner-702@example.test",
                    access_token_encrypted="token",
                    account_id="account-702",
                    team_name="Duration Terminal Team",
                    current_members=2,
                    max_members=5,
                    status="active",
                    pool_type="normal",
                )
                db.add(team)
                await db.flush()
                active_code = RedemptionCode(
                    code="PRODUCT-ACTIVE-EXPIRED-SYNC",
                    status="expired",
                    product_id=product_id,
                    used_at=current_use - timedelta(hours=20),
                    used_by_email="active-expired@example.test",
                    used_team_id=team.id,
                    valid_hours_after_redeem=2,
                    valid_until_at=current_use - timedelta(hours=18),
                )
                closed_code = RedemptionCode(
                    code="PRODUCT-CLOSED-TERMINAL-SKIP",
                    status="expired",
                    product_id=product_id,
                    used_at=closed_use,
                    used_by_email="closed@example.test",
                    used_team_id=team.id,
                    valid_hours_after_redeem=2,
                    valid_until_at=closed_use + timedelta(hours=2),
                )
                db.add_all([
                    active_code,
                    closed_code,
                    RedemptionRecord(
                        email="active-expired@example.test",
                        code=active_code.code,
                        team_id=team.id,
                        account_id=team.account_id,
                        redeemed_at=current_use,
                        status="active",
                    ),
                    RedemptionRecord(
                        email="closed@example.test",
                        code=closed_code.code,
                        team_id=team.id,
                        account_id=team.account_id,
                        redeemed_at=closed_use,
                        status="revoked",
                        revoked_at=closed_use + timedelta(hours=1),
                    ),
                ])
                await db.commit()

        async def verify():
            async with self.Session() as db:
                rows = list((await db.execute(
                    select(RedemptionCode).where(
                        RedemptionCode.code.in_((
                            "PRODUCT-ACTIVE-EXPIRED-SYNC",
                            "PRODUCT-CLOSED-TERMINAL-SKIP",
                        ))
                    ).order_by(RedemptionCode.code)
                )).scalars().all())
                return {row.code: row for row in rows}

        asyncio.run(seed())
        updated = self.client.patch(
            f"/admin/card-products/{product_id}",
            data={"valid_duration_value": "4", "valid_duration_unit": "hours"},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["synchronized_codes"], 0)

        rows = asyncio.run(verify())
        active_code = rows["PRODUCT-ACTIVE-EXPIRED-SYNC"]
        closed_code = rows["PRODUCT-CLOSED-TERMINAL-SKIP"]
        self.assertEqual(active_code.status, "expired")
        self.assertEqual(active_code.valid_hours_after_redeem, 2)
        self.assertEqual(active_code.valid_until_at, current_use - timedelta(hours=18))
        self.assertEqual(closed_code.status, "expired")
        self.assertEqual(closed_code.valid_hours_after_redeem, 2)
        self.assertEqual(closed_code.valid_until_at, closed_use + timedelta(hours=2))

    def test_product_allocation_mode_cannot_change_with_live_cards(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/card-products",
            data={
                "name": "不可切模式商品",
                "standard_price_yuan": "9.90",
                "valid_duration_value": "12",
                "valid_duration_unit": "hours",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        product_id = created.json()["product"]["id"]

        async def seed_code():
            async with self.Session() as db:
                db.add(RedemptionCode(
                    code="PRODUCT-MODE-SWITCH-BLOCKED",
                    status="unused",
                    product_id=product_id,
                    valid_hours_after_redeem=12,
                ))
                await db.commit()

        asyncio.run(seed_code())
        response = self.client.patch(
            f"/admin/card-products/{product_id}",
            data={"seat_allocation_mode": "order"},
        )

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("不能切换席位占用模式", response.text)

    def test_card_product_can_be_created_for_premium_seats(self):
        self._login(1)
        created = self.client.post(
            "/admin/card-products",
            data={
                "name": "高级席位商品",
                "standard_price_yuan": "29.90",
                "seat_type": "premium",
                "valid_duration_value": "4",
                "valid_duration_unit": "hours",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        payload = created.json()
        self.assertTrue(payload["reload"])
        self.assertEqual(payload["product"]["seat_type"], "premium")
        self.assertEqual(payload["product"]["seat_type_label"], "高级席位")

    def test_admin_generated_premium_code_is_unreserved_until_redeem(self):
        self._login(1)
        created = self.client.post(
            "/admin/codes/generate",
            json={
                "type": "single",
                "seat_type": "premium",
                "valid_hours_after_use": 4,
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["seat_type"], "premium")

        async def verify():
            async with self.Session() as db:
                row = (await db.execute(
                    select(RedemptionCode).where(
                        RedemptionCode.code == created.json()["code"]
                    )
                )).scalar_one()
                return row.seat_type, row.status

        self.assertEqual(asyncio.run(verify()), ("premium", "unused"))

    def test_pricing_settings_use_business_units_and_take_effect_without_restart(self):
        self._login(self.admin_id)
        response = self.client.post(
            "/admin/agent-pricing/settings",
            data={"max_depth": "3"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertFalse(payload["restart_required"])
        self.assertEqual(payload["settings"]["max_depth"], 3)
        self.assertEqual(payload["settings"]["max_markup_bps"], 0)

        async def verify():
            async with self.Session() as db:
                rows = list((await db.execute(select(Setting).where(
                    Setting.key.in_({"agent_referral_max_depth", "agent_max_markup_bps"})
                ))).scalars().all())
                limits = await agent_admin.agent_commerce_service.effective_pricing_settings(db)
                return {row.key: row.value for row in rows}, limits

        values, limits = asyncio.run(verify())
        self.assertEqual(values["agent_referral_max_depth"], "3")
        self.assertEqual(values["agent_max_markup_bps"], "0")
        self.assertEqual(limits, {"max_depth": 3, "max_markup_bps": 0, "markup_disabled": False})

    def test_invitation_cashback_settings_accept_percent_units_and_zero(self):
        self._login(self.admin_id)
        for percent, expected_bps in (("0.02", 2), ("3.25", 325), ("0", 0)):
            saved = self.client.post("/admin/agent-pricing/settings", json={"customer_referral_reward_percent": percent})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["settings"]["customer_referral_reward_bps"], expected_bps)
            current = self.client.get("/admin/agent-pricing", headers={"Accept": "application/json"})
            self.assertEqual(current.json()["settings"]["customer_referral_reward_percent"], percent)
            async def verify():
                async with self.Session() as db:
                    return await agent_admin.agent_commerce_service._customer_referral_reward_bps(db)
            self.assertEqual(asyncio.run(verify()), expected_bps)
        for invalid in ("-0.01", "100.01", "0.001"):
            rejected = self.client.post("/admin/agent-pricing/settings", json={"customer_referral_reward_percent": invalid})
            self.assertEqual(rejected.status_code, 422, rejected.text)
        self._login(self.agent_id)
        denied = self.client.post("/admin/agent-pricing/settings", json={"customer_referral_reward_percent": "99"})
        self.assertEqual(denied.status_code, 403, denied.text)

    def test_admin_configures_safe_agent_recharge_card_purchase_link(self):
        self._login(self.admin_id)
        invalid = self.client.post(
            "/admin/recharge-cards/purchase-link",
            data={"purchase_url": "javascript:alert(1)"},
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)

        saved = self.client.post(
            "/admin/recharge-cards/purchase-link",
            data={"purchase_url": "https://cards.example.test/buy"},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        page = self.client.get(
            "/admin/recharge-cards", headers={"Accept": "text/html"},
        )
        self.assertIn("https://cards.example.test/buy", page.text)

        async def verify():
            async with self.Session() as db:
                row = (await db.execute(select(Setting).where(
                    Setting.key == "agent_card_purchase_url"
                ))).scalar_one()
                return row.value

        self.assertEqual(asyncio.run(verify()), "https://cards.example.test/buy")

    def test_system_settings_separates_redeem_and_agent_purchase_channels(self):
        self._login(self.admin_id)
        credentials = self.client.post(
            "/admin/settings/card-purchase",
            json={
                "redeem_card_purchase_url": "https://redeem.example.test/buy",
                "agent_card_purchase_url": "https://user:secret@cards.example.test/buy",
            },
        )
        self.assertEqual(credentials.status_code, 400, credentials.text)

        invalid = self.client.post(
            "/admin/settings/card-purchase",
            json={
                "redeem_card_purchase_url": "javascript:alert(1)",
                "agent_card_purchase_url": "https://agent.example.test/buy",
            },
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)

        saved = self.client.post(
            "/admin/settings/card-purchase",
            json={
                "redeem_card_purchase_url": "https://redeem.example.test/buy",
                "agent_card_purchase_url": "https://agent.example.test/buy",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["success"])

        identity = self.client.post(
            "/admin/settings/site-identity",
            json={"site_name": "测试运营台", "site_logo": "/static/brand/black-cat-logo.png"},
        )
        self.assertEqual(identity.status_code, 200, identity.text)

        settings_page = self.client.get("/admin/settings")
        self.assertEqual(settings_page.status_code, 200, settings_page.text)
        self.assertIn('value="settings-card-purchase"', settings_page.text)
        self.assertIn('id="settings-card-purchase"', settings_page.text)
        self.assertIn('id="redeemCardPurchaseUrl"', settings_page.text)
        self.assertIn('id="agentCardPurchaseUrl"', settings_page.text)
        self.assertIn("https://redeem.example.test/buy", settings_page.text)
        self.assertIn("https://agent.example.test/buy", settings_page.text)

        async def verify():
            async with self.Session() as db:
                rows = list((await db.execute(select(Setting).where(
                    Setting.key.in_({"redeem_card_purchase_url", "agent_card_purchase_url"})
                ))).scalars().all())
                return {row.key: row.value for row in rows}

        self.assertEqual(asyncio.run(verify()), {
            "redeem_card_purchase_url": "https://redeem.example.test/buy",
            "agent_card_purchase_url": "https://agent.example.test/buy",
        })

    def test_admin_form_money_rejects_more_than_two_decimal_places(self):
        self._login(self.admin_id)
        response = self.client.post(
            "/admin/card-products",
            data={"name": "错误金额", "standard_price_yuan": "1.999"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("最多保留两位小数", response.text)

    def test_admin_invite_is_reusable_and_can_be_copied_again(self):
        self._login(self.admin_id)
        response = self.client.post("/admin/agent-invite-codes", data={})
        self.assertEqual(response.status_code, 201, response.text)
        payload = response.json()
        plaintext = payload["code"]
        self.assertTrue(payload["invite_code_persisted"])

        async def verify():
            async with self.Session() as db:
                return (await db.execute(
                    select(AgentInviteCode).where(AgentInviteCode.invite_type == "admin")
                )).scalar_one()

        row = asyncio.run(verify())
        self.assertEqual(row.max_uses, REUSABLE_INVITE_MAX_USES)
        self.assertIsNone(row.expires_at)
        self.assertNotEqual(row.code_encrypted, plaintext)
        self.assertEqual(encryption_service.decrypt_token(row.code_encrypted), plaintext)

        page = self.client.get("/admin/agent-invites", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn(plaintext, page.text)
        self.assertNotIn('name="max_uses"', page.text)
        self.assertNotIn('name="expires_at"', page.text)

    def test_settings_embeds_all_system_tools_without_overview_navigation(self):
        self._login(self.admin_id)
        response = self.client.get("/admin/settings", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers.get("cache-control", ""))
        self.assertNotIn("工具概览", response.text)
        for target in ("settings-agent-invites", "settings-api-keys", "settings-smtp"):
            self.assertIn(f'value="{target}"', response.text)
            self.assertIn(f'id="{target}"', response.text)
        self.assertIn("创建管理员邀请码", response.text)
        self.assertIn("创建 API Key", response.text)
        self.assertIn("X-Admin-API-Key", response.text)
        self.assertIn("POST /api/v1/teams/import", response.text)
        self.assertIn("Idempotency-Key", response.text)
        self.assertIn("保存 SMTP 配置", response.text)
        self.assertIn('name="profile"', response.text)
        self.assertIn("高级设置", response.text)
        self.assertNotIn('name="scopes"', response.text)
        self.assertNotIn('href="/admin/agent-invites" class="settings-subnav-item', response.text)
        self.assertNotIn('href="/admin/api-keys" class="settings-subnav-item', response.text)
        self.assertNotIn('href="/admin/smtp" class="settings-subnav-item', response.text)

    def test_recharge_cards_are_encrypted_and_can_be_copied_again(self):
        self._login(self.admin_id)
        response = self.client.post(
            "/admin/recharge-cards",
            json={"amount": 500, "quantity": 2, "expiry_mode": "permanent"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store, no-cache, no-transform")
        payload = response.json()
        self.assertTrue(payload["codes_persisted"])
        self.assertIsNone(payload["batch"]["expires_at"])
        codes = payload["codes"]
        self.assertEqual(len(codes), 2)

        listing = self.client.get("/admin/recharge-cards")
        self.assertEqual(listing.status_code, 200, listing.text)
        listing_text = listing.text
        for code in codes:
            self.assertNotIn(code, listing_text)

        async def verify():
            async with self.Session() as db:
                return list((await db.execute(select(RechargeCard))).scalars().all())

        rows = asyncio.run(verify())
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(len(row.code_hash), 64)
            self.assertNotIn(row.code_hash, codes)
            self.assertIsNotNone(row.code_encrypted)
            self.assertIn(encryption_service.decrypt_token(row.code_encrypted), codes)
            self.assertIsNone(row.expires_at)

        revealed = self.client.get(
            f"/admin/recharge-cards/batches/{payload['batch']['id']}/cards"
        )
        self.assertEqual(revealed.status_code, 200, revealed.text)
        self.assertCountEqual(revealed.json()["codes"], codes)
        self.assertTrue(revealed.json()["recharge_card_list"])

        html = self.client.get(
            "/admin/recharge-cards", headers={"Accept": "text/html"}
        )
        self.assertEqual(html.status_code, 200, html.text)
        self.assertIn("永久有效", html.text)
        self.assertIn("查看与复制卡号", html.text)
        self.assertNotIn('name="card_product_id"', html.text)

    def test_recharge_card_stats_count_redeemed_cards_as_used(self):
        self._login(self.admin_id)
        response = self.client.post(
            "/admin/recharge-cards",
            json={"amount": 100, "quantity": 3, "expiry_mode": "permanent"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        batch_id = response.json()["batch"]["id"]

        async def redeem_one():
            async with self.Session() as db:
                card = (await db.execute(
                    select(RechargeCard)
                    .where(RechargeCard.batch_id == batch_id)
                    .order_by(RechargeCard.id)
                )).scalars().first()
                self.assertIsNotNone(card)
                card.status = "redeemed"
                card.redeemed_by_agent_id = self.agent_id
                card.redeemed_at = get_now()
                await db.commit()

        asyncio.run(redeem_one())
        listing = self.client.get("/admin/recharge-cards")
        self.assertEqual(listing.status_code, 200, listing.text)
        item = next(row for row in listing.json()["items"] if row["id"] == batch_id)
        self.assertEqual(item["unused_count"], 2)
        self.assertEqual(item["used_count"], 1)
        self.assertEqual(listing.json()["stats"]["used"], 1)

        html = self.client.get(
            "/admin/recharge-cards", headers={"Accept": "text/html"}
        )
        from html.parser import HTMLParser
        class PlainText(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parts = []
            def handle_data(self, value):
                self.parts.append(value)
        parser = PlainText()
        parser.feed(html.text)
        self.assertIn("已使用1", "".join("".join(parser.parts).split()))

    def test_api_key_scope_idempotency_status_revocation_expiry_and_safe_import(self):
        _read_key_id, read_key = asyncio.run(self._api_key(["team.read"]))
        import_key_id, import_key = asyncio.run(self._api_key(["team.import"]))
        _status_key_id, status_key = asyncio.run(self._api_key(["team.status"]))

        denied = self.client.post(
            "/api/v1/teams/import",
            headers={"X-Admin-API-Key": read_key, "Idempotency-Key": "scope-denied-1"},
            json={"import_type": "single", "access_token": "secret-access-token"},
        )
        self.assertEqual(denied.status_code, 403, denied.text)

        fake_result = {
            "success": True,
            "team_id": 88,
            "email": "owner@example.test",
            "message": "imported",
            "access_token": "must-not-leak",
            "refresh_token": "must-not-leak-either",
        }
        importer = AsyncMock(return_value=fake_result)
        request_headers = {
            "X-Admin-API-Key": import_key,
            "Idempotency-Key": "safe-import-1",
        }
        request_body = {"import_type": "single", "access_token": "secret-access-token"}
        with (
            patch.object(scoped_api, "AsyncSessionLocal", self.Session),
            patch.object(scoped_api.team_service, "import_team_single", new=importer),
        ):
            imported = self.client.post(
                "/api/v1/teams/import", headers=request_headers, json=request_body
            )
            replay = self.client.post(
                "/api/v1/teams/import", headers=request_headers, json=request_body
            )
        self.assertEqual(imported.status_code, 202, imported.text)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(imported.json()["mode"], "asynchronous")
        self.assertEqual(imported.json()["status"], "pending")
        self.assertEqual(replay.json()["task_id"], imported.json()["task_id"])
        self.assertTrue(replay.json()["idempotent_replay"])
        self.assertEqual(importer.await_count, 1)
        final_status = self.client.get(
            f"/api/v1/teams/import/{imported.json()['task_id']}",
            headers={"X-Admin-API-Key": status_key},
        )
        self.assertEqual(final_status.status_code, 200, final_status.text)
        self.assertEqual(final_status.json()["status"], "completed")
        self.assertEqual(final_status.json()["result_id"], "team:88")
        for response in (imported, replay, final_status):
            self.assertNotIn("secret-access-token", response.text)
            self.assertNotIn("must-not-leak", response.text)
            self.assertNotIn("access_token", response.text)
            self.assertNotIn("refresh_token", response.text)

        conflict = self.client.post(
            "/api/v1/teams/import",
            headers=request_headers,
            json={"import_type": "single", "access_token": "different-secret-token"},
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

        status_response = self.client.get(
            f"/api/v1/teams/import/{imported.json()['task_id']}",
            headers={"X-Admin-API-Key": status_key},
        )
        self.assertEqual(status_response.status_code, 200, status_response.text)
        self.assertEqual(status_response.json()["task_id"], imported.json()["task_id"])
        self.assertEqual(status_response.json()["status"], "completed")
        self.assertNotIn("secret-access-token", status_response.text)
        read_status_response = self.client.get(
            f"/api/v1/teams/import/{imported.json()['task_id']}",
            headers={"X-Admin-API-Key": read_key},
        )
        self.assertEqual(read_status_response.status_code, 200, read_status_response.text)
        self.assertEqual(read_status_response.json()["task_id"], imported.json()["task_id"])

        async def revoke_and_expire():
            async with self.Session() as db:
                await api_key_service.revoke(db, import_key_id)
            async with self.Session() as db:
                _row, raw, _principal = await api_key_service.create(
                    db,
                    agent_id=self.admin_id,
                    name="expired later",
                    scopes=["team.import"],
                    expires_at=get_now() + timedelta(hours=1),
                )
                _row.expires_at = get_now() - timedelta(seconds=1)
                await db.commit()
                return raw

        expired_key = asyncio.run(revoke_and_expire())
        revoked = self.client.post(
            "/api/v1/teams/import",
            headers={"X-Admin-API-Key": import_key, "Idempotency-Key": "revoked-key-1"},
            json={"import_type": "single", "access_token": "token"},
        )
        self.assertEqual(revoked.status_code, 401, revoked.text)
        expired = self.client.post(
            "/api/v1/teams/import",
            headers={"X-Admin-API-Key": expired_key, "Idempotency-Key": "expired-key-1"},
            json={"import_type": "single", "access_token": "token"},
        )
        self.assertEqual(expired.status_code, 401, expired.text)

        async def verify_storage():
            async with self.Session() as db:
                keys = list((await db.execute(select(ApiKey))).scalars().all())
                tasks = list((await db.execute(select(TeamImportTask))).scalars().all())
                return keys, tasks

        keys, tasks = asyncio.run(verify_storage())
        self.assertTrue(all(len(row.key_hash) == 64 for row in keys))
        self.assertTrue(all(row.key_hash not in {read_key, import_key, expired_key} for row in keys))
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].task_id, imported.json()["task_id"])
        self.assertNotIn("secret-access-token", tasks[0].request_fingerprint)
        self.assertNotIn("secret-access-token", tasks[0].result_summary_json or "")
        self.assertIsNone(tasks[0].request_payload_encrypted)

    def test_scoped_import_accepts_raw_access_token_body(self):
        _key_id, import_key = asyncio.run(self._api_key(["team.import"]))
        importer = AsyncMock(return_value={
            "success": True,
            "team_id": 91,
            "email": "raw-at@example.test",
            "message": "imported",
        })
        with patch.object(scoped_api.team_service, "import_team_single", new=importer):
            response = self.client.post(
                "/api/v1/teams/import",
                headers={
                    "X-Admin-API-Key": import_key,
                    "Idempotency-Key": "raw-at-import-1",
                    "Content-Type": "text/plain",
                },
                content="raw-access-token-value",
            )
        self.assertEqual(response.status_code, 202, response.text)
        importer.assert_awaited_once()
        self.assertEqual(importer.await_args.kwargs["access_token"], "raw-access-token-value")
        self.assertNotIn("raw-access-token-value", response.text)

    def test_scoped_import_recognizes_full_team_json_without_envelope(self):
        body = json.dumps({
            "access_token": "raw-access-token-value",
            "email": "owner@example.test",
            "account_id": "workspace-15",
            "type": "codex",
        }).encode("utf-8")

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "headers": [(b"content-type", b"application/json")],
            },
            receive,
        )
        payload = asyncio.run(scoped_api.parse_scoped_team_import_request(request))

        self.assertEqual(payload.import_type, "json")
        self.assertIn('"account_id": "workspace-15"', payload.content)

    def test_scoped_team_status_api_returns_safe_database_snapshot(self):
        _key_id, status_key = asyncio.run(self._api_key(["team.status"]))

        async def seed_team():
            async with self.Session() as db:
                team = Team(
                    email="team-owner@example.test",
                    access_token_encrypted="must-not-leak",
                    account_id="workspace-status-1",
                    team_name="Status Team",
                    plan_type="team",
                    subscription_plan="team_plan",
                    current_members=1,
                    reserved_members=2,
                    max_members=6,
                    status="active",
                    pool_type="normal",
                    seat_source="real",
                    warranty_seat_enabled=True,
                    last_sync=get_now(),
                )
                db.add(team)
                await db.commit()
                await db.refresh(team)
                return team.id

        team_id = asyncio.run(seed_team())
        headers = {"X-Admin-API-Key": status_key}
        listing = self.client.get("/api/v1/teams", headers=headers)
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertIn("success", listing.json())
        item = next(row for row in listing.json()["items"] if row["team_id"] == team_id)
        self.assertEqual(item["status"], "active")
        self.assertEqual(item["validity"], "normal")
        self.assertTrue(item["is_valid"])
        self.assertEqual(item["redeemable_seats"], 5)
        self.assertEqual(item["sellable_seats"], 3)
        self.assertEqual(item["reserved_members"], 2)
        self.assertNotIn("must-not-leak", listing.text)
        self.assertNotIn("access_token", listing.text)
        self.assertEqual(listing.headers.get("cache-control"), "no-store, no-cache, no-transform")

        detail = self.client.get(f"/api/v1/teams/{team_id}/status", headers=headers)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["team"]["team_id"], team_id)
        self.assertEqual(detail.json()["team"]["status_label"], "正常")
        self.assertNotIn("must-not-leak", detail.text)

    def test_concurrent_idempotent_import_creates_and_executes_only_once(self):
        _key_id, import_key = asyncio.run(
            self._api_key(["team.import", "team.status"])
        )
        request_headers = {
            "X-Admin-API-Key": import_key,
            "Idempotency-Key": "concurrent-safe-import-1",
        }
        request_body = {
            "import_type": "single",
            "access_token": "concurrent-secret-token",
        }
        first_started = threading.Event()
        allow_finish = threading.Event()
        import_calls = 0
        calls_lock = threading.Lock()

        async def delayed_import(**_kwargs):
            nonlocal import_calls
            with calls_lock:
                import_calls += 1
            first_started.set()
            await asyncio.to_thread(allow_finish.wait, 5)
            return {"success": True, "team_id": 91}

        def submit():
            with TestClient(self.app) as client:
                return client.post(
                    "/api/v1/teams/import",
                    headers=request_headers,
                    json=request_body,
                )

        with patch.object(
            scoped_api.team_service, "import_team_single", new=delayed_import
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(submit)
                self.assertTrue(first_started.wait(5), "首个导入任务未开始执行")
                second = pool.submit(submit)
                second_response = second.result(timeout=10)
                allow_finish.set()
                first_response = first.result(timeout=10)

        self.assertEqual(first_response.status_code, 202, first_response.text)
        self.assertEqual(second_response.status_code, 202, second_response.text)
        self.assertEqual(
            first_response.json()["task_id"], second_response.json()["task_id"]
        )
        self.assertEqual(import_calls, 1)
        self.assertEqual(
            sorted([
                first_response.json()["idempotent_replay"],
                second_response.json()["idempotent_replay"],
            ]),
            [False, True],
        )

        task_id = first_response.json()["task_id"]
        completed = self.client.get(
            f"/api/v1/teams/import/{task_id}",
            headers={"X-Admin-API-Key": import_key},
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "completed")

        async def verify_tasks():
            async with self.Session() as db:
                return list(
                    (await db.execute(select(TeamImportTask))).scalars().all()
                )

        tasks = asyncio.run(verify_tasks())
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].task_id, task_id)
        self.assertIsNone(tasks[0].request_payload_encrypted)
        self.assertNotIn("concurrent-secret-token", tasks[0].result_summary_json or "")

    def test_import_payload_is_encrypted_while_pending_and_status_is_agent_scoped(self):
        _key_id, import_key = asyncio.run(
            self._api_key(["team.import", "team.status"])
        )

        async def add_other_agent_and_key():
            async with self.Session() as db:
                other = Account(
                    agent_uuid="00000000-0000-0000-0000-000000000003",
                    username="other-agent",
                    email="other@example.test",
                    password_hash="not-used",
                    role=ROLE_AGENT,
                    status="active",
                    display_name="Other Agent",
                    session_version=1,
                )
                db.add(other)
                await db.flush()
                _row, raw, _principal = await api_key_service.create(
                    db,
                    agent_id=other.id,
                    name="other status key",
                    scopes=["team.status"],
                )
                return raw

        other_status_key = asyncio.run(add_other_agent_and_key())
        started = threading.Event()
        allow_finish = threading.Event()

        async def delayed_import(**_kwargs):
            started.set()
            await asyncio.to_thread(allow_finish.wait, 5)
            return {"success": True, "team_id": 92}

        def submit():
            with TestClient(self.app) as client:
                return client.post(
                    "/api/v1/teams/import",
                    headers={
                        "X-Admin-API-Key": import_key,
                        "Idempotency-Key": "encrypted-pending-1",
                    },
                    json={
                        "import_type": "single",
                        "access_token": "pending-plain-token",
                    },
                )

        with patch.object(
            scoped_api.team_service, "import_team_single", new=delayed_import
        ):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(submit)
                self.assertTrue(started.wait(5), "后台导入未进入 running")

                async def pending_storage():
                    async with self.Session() as db:
                        return (
                            await db.execute(select(TeamImportTask))
                        ).scalar_one()

                pending_task = asyncio.run(pending_storage())
                self.assertEqual(pending_task.status, "running")
                self.assertIsNotNone(pending_task.request_payload_encrypted)
                self.assertNotIn(
                    "pending-plain-token", pending_task.request_payload_encrypted
                )
                decrypted_payload = json.loads(
                    scoped_api.encryption_service.decrypt_token(
                        pending_task.request_payload_encrypted
                    )
                )
                self.assertEqual(
                    decrypted_payload,
                    {
                        "access_token": "pending-plain-token",
                        "account_id": None,
                        "client_id": None,
                        "content": None,
                        "email": None,
                        "id_token": None,
                        "import_type": "single",
                        "refresh_token": None,
                        "session_token": None,
                    },
                )

                hidden = self.client.get(
                    f"/api/v1/teams/import/{pending_task.task_id}",
                    headers={"X-Admin-API-Key": other_status_key},
                )
                self.assertEqual(hidden.status_code, 404, hidden.text)
                allow_finish.set()
                accepted = future.result(timeout=10)

        self.assertEqual(accepted.status_code, 202, accepted.text)
        self.assertEqual(accepted.json()["status"], "pending")

    def test_resume_pending_tasks_and_fail_unreadable_payload_safely(self):
        _key_id, import_key = asyncio.run(
            self._api_key(["team.import", "team.status"])
        )

        async def seed_recovery_tasks():
            async with self.Session() as db:
                key = (
                    await db.execute(
                        select(ApiKey).where(ApiKey.key_hash.is_not(None))
                    )
                ).scalars().first()
                payload = scoped_api.ScopedTeamImportRequest(
                    import_type="single", access_token="restart-secret-token"
                )
                serialized = scoped_api._serialized_request(payload)
                good = TeamImportTask(
                    task_id="00000000-0000-0000-0000-000000000101",
                    owner_key_id=key.id,
                    agent_id=key.agent_id,
                    status="running",
                    idempotency_key="restart-good-1",
                    request_fingerprint=scoped_api._request_fingerprint(payload),
                    request_payload_encrypted=scoped_api.encryption_service.encrypt_token(
                        serialized
                    ),
                )
                bad = TeamImportTask(
                    task_id="00000000-0000-0000-0000-000000000102",
                    owner_key_id=key.id,
                    agent_id=key.agent_id,
                    status="pending",
                    idempotency_key="restart-bad-1",
                    request_fingerprint="safe-fingerprint",
                    request_payload_encrypted="not-fernet-ciphertext",
                )
                db.add_all([good, bad])
                await db.commit()
                return good.task_id, bad.task_id

        good_task_id, bad_task_id = asyncio.run(seed_recovery_tasks())
        importer = AsyncMock(return_value={"success": True, "team_id": 93})

        async def resume_and_wait():
            resumed_count = await scoped_api.resume_pending_import_tasks()
            await scoped_api.shutdown_import_tasks()
            return resumed_count

        with patch.object(scoped_api.team_service, "import_team_single", new=importer):
            resumed = asyncio.run(resume_and_wait())
        self.assertEqual(resumed, 2)
        self.assertEqual(importer.await_count, 1)

        for task_id, expected_status in (
            (good_task_id, "completed"),
            (bad_task_id, "failed"),
        ):
            response = self.client.get(
                f"/api/v1/teams/import/{task_id}",
                headers={"X-Admin-API-Key": import_key},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["status"], expected_status)
            self.assertNotIn("restart-secret-token", response.text)
            self.assertNotIn("not-fernet-ciphertext", response.text)

        async def verify_recovery_storage():
            async with self.Session() as db:
                return list(
                    (
                        await db.execute(
                            select(TeamImportTask).where(
                                TeamImportTask.task_id.in_([good_task_id, bad_task_id])
                            )
                        )
                    ).scalars().all()
                )

        rows = asyncio.run(verify_recovery_storage())
        self.assertTrue(all(row.request_payload_encrypted is None for row in rows))

    def test_import_exception_is_persisted_and_logged_without_secrets(self):
        _key_id, api_key = asyncio.run(
            self._api_key(["team.import", "team.status"])
        )
        submitted_token = "submitted-exception-token"
        remote_secret = "remote-exception-secret"
        importer = AsyncMock(side_effect=RuntimeError(remote_secret))
        with (
            patch.object(scoped_api.team_service, "import_team_single", new=importer),
            patch.object(scoped_api.logger, "error") as error_log,
        ):
            accepted = self.client.post(
                "/api/v1/teams/import",
                headers={
                    "X-Admin-API-Key": api_key,
                    "Idempotency-Key": "safe-exception-1",
                },
                json={"import_type": "single", "access_token": submitted_token},
            )
        self.assertEqual(accepted.status_code, 202, accepted.text)
        status_response = self.client.get(
            f"/api/v1/teams/import/{accepted.json()['task_id']}",
            headers={"X-Admin-API-Key": api_key},
        )
        self.assertEqual(status_response.status_code, 200, status_response.text)
        self.assertEqual(status_response.json()["status"], "failed")
        self.assertEqual(status_response.json()["error"], "Team 导入执行失败")

        logged = " ".join(
            str(value)
            for call in error_log.call_args_list
            for value in (*call.args, *call.kwargs.values())
        )
        for exposed in (submitted_token, remote_secret):
            self.assertNotIn(exposed, accepted.text)
            self.assertNotIn(exposed, status_response.text)
            self.assertNotIn(exposed, logged)

        async def stored_task():
            async with self.Session() as db:
                return (
                    await db.execute(
                        select(TeamImportTask).where(
                            TeamImportTask.task_id == accepted.json()["task_id"]
                        )
                    )
                ).scalar_one()

        task = asyncio.run(stored_task())
        self.assertIsNone(task.request_payload_encrypted)
        self.assertNotIn(submitted_token, task.result_summary_json or "")
        self.assertNotIn(remote_secret, task.result_summary_json or "")

    def test_api_key_ip_allowlist_listing_and_rotation(self):
        self._login(self.admin_id)
        created = self.client.post(
            "/admin/api-keys",
            json={
                "agent_id": self.admin_id,
                "name": "restricted",
                "scopes": ["team.import", "team.status"],
                "ip_allowlist": ["203.0.113.5", "2001:db8::/64"],
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        old_key = created.json()["api_key"]
        old_key_id = created.json()["key"]["id"]
        self.assertEqual(
            created.json()["key"]["ip_allowlist"],
            ["2001:db8::/64", "203.0.113.5/32"],
        )

        listing = self.client.get("/admin/api-keys")
        self.assertEqual(listing.status_code, 200, listing.text)
        listed = next(item for item in listing.json()["items"] if item["id"] == old_key_id)
        self.assertEqual(listed["ip_allowlist"], created.json()["key"]["ip_allowlist"])
        self.assertNotIn(old_key, listing.text)

        blocked = self.client.get(
            "/api/v1/teams/import/unknown-task",
            headers={"X-Admin-API-Key": old_key},
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)

        rotated = self.client.post(
            f"/admin/api-keys/{old_key_id}/rotate",
            json={"revoke_old": True},
        )
        self.assertEqual(rotated.status_code, 201, rotated.text)
        new_key = rotated.json()["api_key"]
        self.assertNotEqual(new_key, old_key)
        self.assertEqual(rotated.json()["old_key"]["status"], "revoked")
        self.assertEqual(
            rotated.json()["key"]["ip_allowlist"],
            created.json()["key"]["ip_allowlist"],
        )
        self.assertNotIn(old_key, rotated.text)
        listing_after_revoke = self.client.get("/admin/api-keys")
        self.assertEqual(listing_after_revoke.status_code, 200, listing_after_revoke.text)
        self.assertNotIn(old_key_id, [item["id"] for item in listing_after_revoke.json()["items"]])

        old_denied = self.client.get(
            "/api/v1/teams/import/unknown-task",
            headers={"X-Admin-API-Key": old_key},
        )
        self.assertEqual(old_denied.status_code, 401, old_denied.text)
        with TestClient(self.app, client=("203.0.113.5", 50000)) as allowed_client:
            allowed = allowed_client.get(
                "/api/v1/teams/import/unknown-task",
                headers={"X-Admin-API-Key": new_key},
            )
        self.assertEqual(allowed.status_code, 404, allowed.text)

        kept = self.client.post(
            f"/admin/api-keys/{rotated.json()['key']['id']}/rotate",
            json={"revoke_old": False},
        )
        self.assertEqual(kept.status_code, 201, kept.text)
        self.assertEqual(kept.json()["old_key"]["status"], "active")
        newest_key = kept.json()["api_key"]
        with TestClient(self.app, client=("203.0.113.5", 50000)) as allowed_client:
            for usable_key in (new_key, newest_key):
                usable = allowed_client.get(
                    "/api/v1/teams/import/unknown-task",
                    headers={"X-Admin-API-Key": usable_key},
                )
                self.assertEqual(usable.status_code, 404, usable.text)

    def test_api_key_profile_maps_simple_use_case_to_scopes(self):
        self._login(self.admin_id)
        created = self.client.post("/admin/api-keys", json={"profile": "read"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["key"]["name"], "只读查询")
        self.assertEqual(created.json()["key"]["scopes"], ["team.read", "team.status"])

        invalid = self.client.post("/admin/api-keys", json={"profile": "unknown"})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertIn("用途无效", invalid.text)

    def test_scoped_api_rate_limit_is_per_key_and_ip(self):
        _key_id, status_key = asyncio.run(self._api_key(["team.status"]))
        previous_max = scoped_api_rate_limiter.max_requests
        previous_window = scoped_api_rate_limiter.window_seconds
        scoped_api_rate_limiter.max_requests = 2
        scoped_api_rate_limiter.window_seconds = 60
        scoped_api_rate_limiter.clear()
        try:
            for _ in range(2):
                response = self.client.get(
                    "/api/v1/teams/import/missing",
                    headers={"X-Admin-API-Key": status_key},
                )
                self.assertEqual(response.status_code, 404, response.text)
            limited = self.client.get(
                "/api/v1/teams/import/missing",
                headers={"X-Admin-API-Key": status_key},
            )
            self.assertEqual(limited.status_code, 429, limited.text)
            self.assertGreaterEqual(int(limited.headers["retry-after"]), 1)

            _other_id, other_key = asyncio.run(self._api_key(["team.status"]))
            other = self.client.get(
                "/api/v1/teams/import/missing",
                headers={"X-Admin-API-Key": other_key},
            )
            self.assertEqual(other.status_code, 404, other.text)
        finally:
            scoped_api_rate_limiter.max_requests = previous_max
            scoped_api_rate_limiter.window_seconds = previous_window
            scoped_api_rate_limiter.clear()


if __name__ == "__main__":
    unittest.main()
