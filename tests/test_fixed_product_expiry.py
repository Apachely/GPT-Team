"""Fixed-date products: disposable databases and mocked remote membership only."""
import json
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, func
from fastapi import HTTPException

import test_agent_commerce as fixtures
import test_agent_multi_account_commerce as multi_fixtures
from app.db_migrations import _ensure_fixed_expiry_schema
from app.models import (AgentCodeAllocation, AgentOrderItem, CardProduct, CredentialAsset,
                        CredentialDeliveryRecord, RedemptionCode, RedemptionRecord, SeatReservation,
                        Team, WalletLedger, WarrantyOperation)
from app.services.product_expiry import (apply_product_expiry, apply_card_deadline,
                                        expire_unused_cards, parse_deadline)
from app.services.card_listing import effective_status
from app.services.redemption import RedemptionService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class FixedExpiryMigrationTests(unittest.TestCase):
    def test_additive_migration_is_idempotent_and_never_backfills_old_cards(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE card_products (id INTEGER PRIMARY KEY, valid_hours_after_redeem INTEGER);
                CREATE TABLE redemption_codes (id INTEGER PRIMARY KEY, absolute_expires_at TEXT);
                INSERT INTO card_products VALUES (1, 24);
                INSERT INTO redemption_codes VALUES (1, '2030-01-01 09:00:00');
            """)
            changes = []
            _ensure_fixed_expiry_schema(db.cursor(), changes)
            _ensure_fixed_expiry_schema(db.cursor(), changes)
            self.assertEqual(len(changes), 2)
            self.assertEqual(db.execute("SELECT * FROM card_products").fetchone(), (1, 24, None))
            self.assertEqual(db.execute("SELECT * FROM redemption_codes").fetchone(), (1, "2030-01-01 09:00:00", None))

    def test_timezones_normalize_to_beijing(self):
        self.assertEqual(parse_deadline("2030-01-01T01:00:00Z"), parse_deadline("2030-01-01T09:00:00+08:00"))
        self.assertEqual(parse_deadline("2030-01-01T09:00"), parse_deadline("2030-01-01T09:00:00+08:00"))
        for value in (False, 1, "not-a-date"):
            with self.assertRaises(ValueError):
                parse_deadline(value)

    def test_multi_configuration_cannot_mix_fixed_and_relative_clocks(self):
        from app.services.multi_account_warranty import MultiAccountWarrantyService
        for mode in ("creation", "first_success"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "不能同时"):
                MultiAccountWarrantyService().configure_card(
                    RedemptionCode(code="MIXED-CLOCK", status="unused"),
                    max_redemptions=2, max_bindings=1, warranty_start_mode=mode,
                    warranty_duration_hours=24, fixed_expires_at=get_now() + timedelta(days=2))


class FixedExpiryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentCommerceTests.asyncSetUp
    asyncTearDown = fixtures.AgentCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents

    async def seed(self, **changes):
        self.deadline = (get_now() + timedelta(days=2)).replace(microsecond=0)
        async with self.Session() as db:
            _, _, product = await self._seed_product_and_agents(db, buyer_balance=10000)
            product.valid_hours_after_redeem = 24
            product.warranty_hours = 24
            for key, value in changes.items():
                setattr(product, key, value)
            apply_product_expiry(product, {"expiry_mode": "fixed", "fixed_expires_at": self.deadline})
            await db.commit()
        return product

    async def buy(self, key="fixed-1", expect_success=True):
        async with self.Session() as db:
            result = await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=1, idempotency_key=key)
            self.assertEqual(result["success"], expect_success, result)
            card = await db.scalar(select(RedemptionCode).where(
                RedemptionCode.code == result["codes"][0])) if result.get("codes") else None
        return result, card

    async def team(self):
        async with self.Session() as db:
            row = Team(email="owner@example.test", account_id="fixed-offline-team",
                access_token_encrypted="test-only", status="active", pool_type="normal",
                max_members=10, current_members=1, reserved_members=0, warranty_seat_enabled=False)
            db.add(row)
            await db.commit()
            return row

    async def test_purchases_share_deadline_and_product_edit_does_not_move_issued_cards(self):
        await self.seed()
        first, card = await self.buy()
        with patch("app.services.agent_commerce.get_now", return_value=get_now() + timedelta(hours=1)):
            _, other = await self.buy("fixed-2")
        self.assertEqual(card.fixed_expires_at, other.fixed_expires_at)
        self.assertEqual(card.absolute_expires_at, self.deadline)
        self.assertEqual(card.valid_until_at, self.deadline)
        self.assertIsNone(card.valid_hours_after_redeem)
        async with self.Session() as db:
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == first["order"].id))
            self.assertEqual(parse_deadline(json.loads(item.product_snapshot_json)["fixed_expires_at"]), self.deadline)
            product = await db.get(CardProduct, 1)
            product.fixed_expires_at += timedelta(days=1)
            await db.commit()
        _, newer = await self.buy("fixed-3")
        self.assertEqual(newer.fixed_expires_at, self.deadline + timedelta(days=1))
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, card.id)).fixed_expires_at, self.deadline)

    async def test_expired_product_cannot_debit_but_paid_idempotent_replay_remains(self):
        await self.seed()
        purchase, card = await self.buy()
        with patch("app.services.product_expiry.get_now", return_value=self.deadline):
            failure, _ = await self.buy("after-cutoff", expect_success=False)
            self.assertEqual(failure["error_code"], "PRODUCT_EXPIRED")
            replay, replay_card = await self.buy()
            self.assertTrue(replay["idempotent"])
            self.assertEqual(replay_card.code, card.code)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id)).where(WalletLedger.ledger_type == "purchase")), 1)

    async def test_used_card_without_hours_expires_at_exact_cutoff(self):
        await self.seed(has_warranty=True)
        _, card = await self.buy()
        async with self.Session() as db:
            saved = await db.get(RedemptionCode, card.id)
            saved.used_at, saved.status = get_now(), "used"
            with patch("app.services.redemption.get_now", return_value=self.deadline):
                RedemptionService._sync_code_status_fields(saved)
            self.assertEqual(saved.status, "expired")
            self.assertEqual(saved.valid_until_at, self.deadline)
            await db.commit()
            self.assertEqual(await db.scalar(select(effective_status(self.deadline)).where(RedemptionCode.id == card.id)), "expired")

    async def test_unused_sweep_closes_once_without_refund_or_deletion(self):
        await self.seed()
        _, card = await self.buy()
        with patch("app.services.product_expiry.get_now", return_value=self.deadline):
            async with self.Session() as db:
                self.assertEqual(await expire_unused_cards(db), 1)
                self.assertEqual(await expire_unused_cards(db), 0)
                self.assertEqual((await db.get(RedemptionCode, card.id)).status, "expired")
                allocation = await db.scalar(select(AgentCodeAllocation).where(AgentCodeAllocation.redemption_code_id == card.id))
                self.assertEqual(allocation.status, "expired_unredeemed")
                self.assertEqual(await db.scalar(select(func.count(WalletLedger.id)).where(WalletLedger.ledger_type == "refund")), 0)

    async def test_order_locked_seat_uses_cutoff_without_relative_duration(self):
        await self.seed(seat_allocation_mode="order")
        await self.team()
        _, card = await self.buy()
        from app.services.seat_inventory import seat_inventory_service
        async with self.Session() as db:
            reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
            self.assertEqual(reservation.expires_at, self.deadline)
            with patch("app.services.seat_inventory.get_now", return_value=self.deadline):
                result = await seat_inventory_service.expire_unredeemed(db)
            self.assertEqual(result["released"], 1)
            self.assertEqual((await db.get(RedemptionCode, card.id)).status, "expired")

    async def test_preorder_uses_purchase_deadline_even_after_live_product_changes(self):
        await self.seed(sale_mode="reservation")
        purchase, card = await self.buy()
        self.assertIsNone(card)
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            apply_product_expiry(product, {"expiry_mode": "duration"})
            product.valid_hours_after_redeem = 720
            await db.commit()
            result = await self.service.fulfill_preorder(db, order_id=purchase["order"].id, allow_manual=True)
            self.assertTrue(result["success"], result)
            issued = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == result["codes"][0]))
            self.assertEqual(issued.fixed_expires_at, self.deadline)
            self.assertIsNone(issued.valid_hours_after_redeem)

    async def test_expired_preorder_cannot_issue_dead_card(self):
        await self.seed(sale_mode="reservation")
        purchase, _ = await self.buy()
        async with self.Session() as db:
            with patch("app.services.product_expiry.get_now", return_value=self.deadline):
                result = await self.service.fulfill_preorder(db, order_id=purchase["order"].id, allow_manual=True)
            self.assertFalse(result["success"])
            self.assertEqual(result["error_code"], "PRODUCT_EXPIRED")
            self.assertEqual(await db.scalar(select(func.count(RedemptionCode.id))), 0)

    async def test_legacy_preorder_keeps_relative_duration_after_product_switches_to_fixed(self):
        await self.seed(sale_mode="reservation")
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            apply_product_expiry(product, {"expiry_mode": "duration"})
            product.valid_hours_after_redeem = 24
            product.first_redeem_days = 7
            await db.commit()
        purchase, _ = await self.buy()
        async with self.Session() as db:
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == purchase["order"].id))
            snapshot = json.loads(item.product_snapshot_json)
            for key in ("fixed_expires_at", "redemption_policy", "validity_days", "delivery_delay_minutes", "supply_mode"):
                snapshot.pop(key, None)
            item.product_snapshot_json = json.dumps(snapshot)
            product = await db.get(CardProduct, 1)
            apply_product_expiry(product, {"expiry_mode": "fixed", "fixed_expires_at": self.deadline})
            await db.commit()
            result = await self.service.fulfill_preorder(db, order_id=purchase["order"].id, allow_manual=True)
            self.assertTrue(result["success"], result)
            issued = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == result["codes"][0]))
            self.assertIsNone(issued.fixed_expires_at)
            self.assertIsNone(issued.absolute_expires_at)
            self.assertEqual(issued.valid_hours_after_redeem, 24)
            self.assertAlmostEqual((issued.expires_at - get_now()).total_seconds(), 7 * 86400, delta=10)

    async def test_purchase_crossing_cutoff_rolls_back_debit_and_generated_cards(self):
        await self.seed()
        from app.services.product_expiry import require_sale_open
        calls = 0

        def during_batch(product, now=None):
            nonlocal calls
            calls += 1
            return require_sale_open(product, self.deadline if calls >= 3 else self.deadline - timedelta(seconds=1))

        with patch("app.services.agent_commerce.require_sale_open", side_effect=during_batch):
            result, _ = await self.buy(expect_success=False)
        self.assertEqual(result["error_code"], "PRODUCT_EXPIRED")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(RedemptionCode.id))), 0)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id)).where(WalletLedger.ledger_type == "purchase")), 0)

    async def test_admin_single_and_batch_generation_snapshot_product_deadline(self):
        await self.seed()
        service = RedemptionService()
        async with self.Session() as db:
            first = await service.generate_code_single(db, product_id=1, valid_hours_after_use=900)
            batch = await service.generate_code_batch(db, product_id=1, count=2, valid_hours_after_use=900)
            self.assertTrue(first["success"], first)
            self.assertTrue(batch["success"], batch)
            cards = list((await db.scalars(select(RedemptionCode))).all())
            self.assertEqual(len(cards), 3)
            self.assertTrue(all(c.fixed_expires_at == self.deadline and c.valid_hours_after_redeem is None for c in cards))
            with patch("app.services.product_expiry.get_now", return_value=self.deadline):
                denied = await service.generate_code_single(db, product_id=1)
            self.assertFalse(denied["success"])

    async def test_cleanup_retries_failure_then_closes_once_and_protects_other_grants(self):
        await self.seed()
        team = await self.team()
        _, card = await self.buy()
        async with self.Session() as db:
            row = await db.get(RedemptionCode, card.id)
            row.used_at, row.used_team_id, row.used_by_email, row.status = get_now(), team.id, "member@example.test", "used"
            db.add(RedemptionRecord(code=row.code, email=row.used_by_email, team_id=team.id,
                account_id=team.account_id, status="active"))
            await db.commit()
        service = WarrantyService()
        remove = AsyncMock(return_value={"success": False, "error": "offline retry"})
        with patch("app.services.warranty.get_now", return_value=self.deadline), patch.object(service.team_service, "remove_invite_or_member", remove):
            async with self.Session() as db:
                first = await service.run_warranty_auto_kick(db)
                self.assertEqual(first["failed"], 1, first)
                await db.rollback()
                self.assertNotEqual((await db.get(RedemptionCode, card.id)).status, "destroyed")
                other = RedemptionCode(code="OTHER-VALID-GRANT", status="used", used_at=get_now(),
                    pool_type="normal", absolute_expires_at=self.deadline + timedelta(days=1))
                db.add(other)
                await db.flush()
                db.add(RedemptionRecord(code=other.code, email="member@example.test",
                    team_id=team.id, account_id=team.account_id, status="active"))
                await db.commit()
                second = await service.run_warranty_auto_kick(db)
                self.assertEqual(second["destroyed"], 1, second)
                self.assertEqual(remove.await_count, 1, "Other live grants prevent removing the member")
                third = await service.run_warranty_auto_kick(db)
                self.assertEqual(third["destroyed"], 0)

    async def test_json_delivery_records_cleanup_identity_and_cannot_download_after_cutoff(self):
        await self.seed(delivery_mode="json")
        team = await self.team()
        from app.services.json_delivery import json_delivery_service
        from app.services.json_redownload import resolve_record
        async with self.Session() as db:
            await json_delivery_service.create_asset(db, email="json@example.test",
                payload={"email": "json@example.test", "access_token": "synthetic-token", "plan_type": "team_standard"},
                team_id=team.id, workspace_account_id=team.account_id, seat_type="standard")
            await db.commit()
        _, card = await self.buy()
        async with self.Session() as db:
            code = await db.get(RedemptionCode, card.id)
            delivered = await json_delivery_service.prepare_delivery(db, code)
            await db.commit()
            record = await db.scalar(select(RedemptionRecord).where(RedemptionRecord.code == card.code))
            self.assertEqual(record.email, "json@example.test")
            self.assertEqual(record.account_id, team.account_id)
            self.assertEqual(code.valid_until_at, self.deadline)
            with patch("app.services.json_redownload.get_now", return_value=self.deadline):
                with self.assertRaises(HTTPException) as error:
                    await resolve_record(db, delivered["record"])
                self.assertEqual(error.exception.status_code, 409)
                self.assertIn("到期", error.exception.detail)
        cleanup = WarrantyService()
        remove = AsyncMock(return_value={"success": True})
        with patch("app.services.warranty.get_now", return_value=self.deadline), patch.object(cleanup.team_service, "remove_invite_or_member", remove):
            async with self.Session() as db:
                result = await cleanup.run_warranty_auto_kick(db, fixed_only=True)
                self.assertEqual(result["destroyed"], 1, result)
                self.assertEqual((await db.get(CredentialAsset, delivered["asset"].id)).status, "expired")
                self.assertEqual((await db.get(CredentialDeliveryRecord, delivered["record"].id)).status, "revoked")
        remove.assert_awaited_once()


class FixedMultiExpiryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = multi_fixtures.AgentMultiAccountCommerceTests.asyncSetUp
    asyncTearDown = multi_fixtures.AgentMultiAccountCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents
    product = multi_fixtures.AgentMultiAccountCommerceTests.product
    purchase = multi_fixtures.AgentMultiAccountCommerceTests.purchase
    new_service = multi_fixtures.AgentMultiAccountCommerceTests.new_service
    preview = multi_fixtures.AgentMultiAccountCommerceTests.preview
    submit = multi_fixtures.AgentMultiAccountCommerceTests.submit
    redeem = multi_fixtures.AgentMultiAccountCommerceTests.redeem

    async def test_fixed_multi_redeem_and_replace_do_not_extend_expiry(self):
        deadline = get_now() + timedelta(days=2)
        await self.product(fixed_expires_at=deadline, warranty_start_mode="fixed",
            warranty_duration_hours=None, activation_window_hours=None,
            valid_hours_after_redeem=None, warranty_hours=None)
        _, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "first@example.com")
        async with self.Session() as db:
            state = await self.service.snapshot(db, card.id)
        await self.redeem(card, "second@example.com", state["bindings"][0]["id"])
        async with self.Session() as db:
            saved = await db.get(RedemptionCode, card.id)
            self.assertEqual(saved.warranty_deadline, deadline)
            self.assertEqual(saved.fixed_expires_at, deadline)
            self.assertIsNone(saved.warranty_duration_hours)
            self.assertEqual(saved.used_redemptions, 2)
        self.assertEqual(len(self.gateway.removals), 1)

    async def test_fixed_order_multi_expires_unused_and_releases_reserved_seat(self):
        deadline = get_now() + timedelta(days=2)
        await self.product(fixed_expires_at=deadline, warranty_start_mode="fixed",
            warranty_duration_hours=None, activation_window_hours=None, seat_allocation_mode="order",
            valid_hours_after_redeem=None, warranty_hours=None)
        _, cards = await self.purchase()
        card = cards[0]
        with patch("app.services.multi_account_warranty.get_now", return_value=deadline):
            await self.service.recover()
            async with self.Session() as db:
                operation = await db.scalar(select(WarrantyOperation).where(
                    WarrantyOperation.card_id == card.id, WarrantyOperation.kind == "close"))
                self.assertIsNotNone(operation)
                operation_id = operation.id
            await self.service.process(operation_id)
        async with self.Session() as db:
            saved = await db.get(RedemptionCode, card.id)
            self.assertEqual(saved.warranty_state, "destroyed")
            reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
            self.assertEqual(reservation.status, "expired_unredeemed")
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])
