"""Agent purchases and multi-account grants share one durable financial lifecycle.

Every test uses a disposable SQLite database and an offline membership gateway.
No production database, upstream invitation, or removal endpoint is contacted.
"""

import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

import test_agent_commerce as commerce_fixtures
import test_multi_account_warranty as warranty_fixtures
from app.database import get_db
from app.models import (
    AgentCodeAllocation, AgentCommissionLedger, AgentOrder, AgentOrderItem,
    AgentWallet, CardProduct, RedemptionCode, RedemptionRecord, SeatReservation,
    Team, TeamSeatPool, WalletLedger, WarrantyOperation, WarrantySeatHold,
)
from app.services.agent_commerce import AgentCommerceService
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.utils.time_utils import get_now


class AgentMultiAccountCommerceTests(unittest.IsolatedAsyncioTestCase):
    new_service = warranty_fixtures.MultiAccountWarrantyTests.new_service
    preview = warranty_fixtures.MultiAccountWarrantyTests.preview
    submit = warranty_fixtures.MultiAccountWarrantyTests.submit
    redeem = warranty_fixtures.MultiAccountWarrantyTests.redeem
    state = warranty_fixtures.MultiAccountWarrantyTests.state
    active_bindings = warranty_fixtures.MultiAccountWarrantyTests.active_bindings
    _account = staticmethod(commerce_fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = commerce_fixtures.AgentCommerceTests._seed_product_and_agents

    async def asyncSetUp(self):
        await warranty_fixtures.MultiAccountWarrantyTests.asyncSetUp(self)
        self.commerce = AgentCommerceService(hmac_secret=b"offline-agent-warranty-tests")
        self.purchase_sequence = 0
        settings_service.clear_cache()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await warranty_fixtures.MultiAccountWarrantyTests.asyncTearDown(self)

    async def product(self, *, with_parent=False, **changes):
        async with self.Session() as db:
            _, _, product = await self._seed_product_and_agents(
                db, buyer_balance=10_000, with_parent=with_parent,
                parent_markup_bps=2_000 if with_parent else None,
            )
            terms = {
                "redemption_policy": "multi_account", "max_redemptions": 5,
                "max_bindings": 1, "warranty_start_mode": "first_success",
                "warranty_duration_hours": 72, "activation_window_hours": 30 * 24,
                "has_warranty": True, "warranty_hours": 72,
                "valid_hours_after_redeem": 72, "first_redeem_days": 30,
                "supply_mode": "instant", "delivery_mode": "invite",
                "seat_allocation_mode": "redeem", "seat_type": "standard",
                **changes,
            }
            for key, value in terms.items():
                setattr(product, key, value)
            await db.commit()
        return product

    async def purchase(self, quantity=1, *, key=None):
        self.purchase_sequence += 1
        async with self.Session() as db:
            result = await self.commerce.purchase_and_generate_codes(
                db, agent_id=2, product_id=1, quantity=quantity,
                idempotency_key=key or f"offline-purchase-{self.purchase_sequence}",
            )
            self.assertTrue(result["success"], result)
            cards = list((await db.scalars(select(RedemptionCode).where(
                RedemptionCode.code.in_(result["codes"])
            ).order_by(RedemptionCode.id))).all())
        return result, cards

    async def allocation(self, card):
        async with self.Session() as db:
            return await db.scalar(select(AgentCodeAllocation).where(
                AgentCodeAllocation.redemption_code_id == card.id))

    async def refund(self, order_id, card=None):
        allocation = await self.allocation(card) if card is not None else None
        async with self.Session() as db:
            if allocation is None:
                return await self.commerce.admin_refund_order(db, order_id=order_id)
            return await self.commerce.admin_refund_allocation(
                db, order_id=order_id, allocation_id=allocation.id)

    async def authorize_self_refunds(self):
        from app.models import Account
        async with self.Session() as db:
            buyer = await db.get(Account, 2)
            buyer.distribution_enabled = True
            await db.commit()

    async def self_refund(self, order_id, card, agent_id=2):
        allocation = await self.allocation(card)
        async with self.Session() as db:
            return await self.commerce.agent_refund_allocation(
                db, agent_id=agent_id, order_id=order_id, allocation_id=allocation.id)

    async def test_agent_unused_self_refund_is_owned_authorized_and_idempotent(self):
        await self.product()
        purchase, cards = await self.purchase(2)
        denied = await self.self_refund(purchase["order"].id, cards[0])
        self.assertEqual(denied["error_code"], "SELF_REFUND_FORBIDDEN")
        await self.authorize_self_refunds()
        other = await self.self_refund(purchase["order"].id, cards[0], agent_id=999)
        self.assertEqual(other["error_code"], "ALLOCATION_NOT_FOUND")
        before = await self.balance()
        first = await self.self_refund(purchase["order"].id, cards[0])
        retry = await self.self_refund(purchase["order"].id, cards[0])
        self.assertTrue(first["success"], first)
        self.assertTrue(retry["idempotent"], retry)
        self.assertEqual(await self.balance(), before + first["refunded_amount"])
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        second = await self.self_refund(purchase["order"].id, cards[1])
        self.assertTrue(second["success"], second)
        self.assertEqual(await self.balance(), 10_000)

    async def test_self_refund_rejects_every_abnormal_or_used_card(self):
        await self.product()
        changes = [
            {"status": "used"}, {"status": "expired"}, {"status": "destroyed"},
            {"used_at": get_now()}, {"used_redemptions": 1}, {"used_by_email": "used@example.test"},
            {"redeeming_token": "pending-task"}, {"reserved_redemptions": 1},
            {"warranty_state": "closing"}, {"warranty_state": "migration_required"},
            {"activation_deadline": get_now() - timedelta(seconds=1)},
            {"expires_at": get_now() - timedelta(seconds=1)},
        ]
        purchase, cards = await self.purchase(len(changes))
        await self.authorize_self_refunds()
        before = await self.balance()
        for card, change in zip(cards, changes):
            with self.subTest(change=change):
                async with self.Session() as db:
                    saved = await db.get(RedemptionCode, card.id)
                    for key, value in change.items():
                        setattr(saved, key, value)
                    await db.commit()
                result = await self.self_refund(purchase["order"].id, card)
                self.assertFalse(result["success"], result)
        self.assertEqual(await self.balance(), before)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_self_refund_rejects_restored_unused_card_with_historical_usage(self):
        await self.product(redemption_policy="standard")
        purchase, cards = await self.purchase()
        await self.authorize_self_refunds()
        async with self.Session() as db:
            team_id = await db.scalar(select(Team.id).limit(1))
            db.add(RedemptionRecord(code=cards[0].code, email="history@example.test", team_id=team_id,
                                    account_id="offline-history", status="revoked"))
            await db.commit()
        result = await self.self_refund(purchase["order"].id, cards[0])
        self.assertFalse(result["success"], result)

    async def test_self_refund_parallel_requests_credit_once(self):
        await self.product()
        purchase, cards = await self.purchase()
        await self.authorize_self_refunds()
        results = await asyncio.gather(*(self.self_refund(purchase["order"].id, cards[0]) for _ in range(3)))
        self.assertTrue(all(result["success"] for result in results), results)
        self.assertEqual(sum(not result["idempotent"] for result in results), 1)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)

    async def test_self_refund_reverses_original_price_growth_and_commission_once(self):
        from app.models import Account, QualifiedConsumption
        await self.product(with_parent=True)
        purchase, cards = await self.purchase(2)
        order_id = purchase["order"].id
        await self.authorize_self_refunds()
        async def facts():
            async with self.Session() as db:
                return {
                    "growth": await db.scalar(select(func.sum(QualifiedConsumption.amount))
                        .where(QualifiedConsumption.account_id == 2)),
                    "commission": await db.scalar(select(func.sum(AgentCommissionLedger.amount))
                        .where(AgentCommissionLedger.order_id == order_id)),
                    "wallet": await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)),
                }
        before = await facts()
        self.assertGreater(before["growth"], 0)
        self.assertGreater(before["commission"], 0)
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).standard_price = 999
            await db.commit()
        first = await self.self_refund(order_id, cards[0])
        self.assertTrue(first["success"], first)
        partial = await facts()
        self.assertEqual(partial["wallet"] - before["wallet"], first["refunded_amount"])
        self.assertEqual(partial["growth"], before["growth"] // 2)
        self.assertEqual(partial["commission"], before["commission"] // 2)
        self.assertTrue((await self.self_refund(order_id, cards[0]))["idempotent"])
        self.assertEqual(await facts(), partial)
        self.assertTrue((await self.self_refund(order_id, cards[1]))["success"])
        self.assertEqual(await facts(), {"growth": 0, "commission": 0, "wallet": 10000})
        async with self.Session() as db:
            (await db.get(Account, 2)).distribution_enabled = False
            await db.commit()
        self.assertEqual((await self.self_refund(order_id, cards[0]))["error_code"], "SELF_REFUND_FORBIDDEN")

    async def balance(self, agent_id=2):
        async with self.Session() as db:
            return await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == agent_id))

    async def count(self, model, *conditions):
        async with self.Session() as db:
            return await db.scalar(select(func.count()).select_from(model).where(*conditions))

    async def close_card(self, card, reason="manual"):
        async with self.Session() as db:
            result = await self.service.close(db, await db.get(RedemptionCode, card.id), reason)
        if result.get("operation_id"):
            await self.service.process(result["operation_id"])
        return await self.state(card)

    async def legacy_refund(self, order_id, card):
        allocation = await self.allocation(card)
        with patch("app.services.agent_commerce.agent_commerce_service", self.commerce), \
                patch("app.services.multi_account_warranty.multi_account_warranty_service", self.service), \
                patch("app.services.team.team_service.remove_invite_or_member", AsyncMock()) as legacy_remove:
            async with self.Session() as db:
                result = await RedemptionService().destroy_and_refund_agent_allocation(
                    order_id, allocation.id, db)
            legacy_remove.assert_not_called()
        return result

    async def legacy_internal_destroy(self, order_id, card, reason):
        with patch("app.services.agent_commerce.agent_commerce_service", self.commerce), \
                patch("app.services.multi_account_warranty.multi_account_warranty_service", self.service), \
                patch("app.services.team.team_service.remove_invite_or_member", AsyncMock()) as legacy_remove:
            async with self.Session() as db:
                result = await RedemptionService()._destroy_code_and_dependencies_locked(
                    card.code, db, preconfirmed_targets=set(), reason=reason, order_id=order_id)
            legacy_remove.assert_not_called()
        return result

    async def assert_no_refund(self, order_id, card):
        before = await self.balance()
        for selected in (None, card):
            with self.subTest(endpoint="order" if selected is None else "allocation"):
                result = await self.refund(order_id, selected)
                self.assertFalse(result["success"], result)
        self.assertEqual(await self.balance(), before)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_quantity_one_issues_one_complete_five_use_card_without_starting_clock(self):
        await self.product()
        result, cards = await self.purchase()
        self.assertEqual(len(cards), 1)
        self.assertEqual(len(result["codes"]), 1)
        card = cards[0]
        self.assertEqual((card.redemption_policy, card.max_redemptions, card.max_bindings),
                         ("multi_account", 5, 1))
        self.assertEqual((card.used_redemptions, card.reserved_redemptions), (0, 0))
        self.assertEqual((card.warranty_start_mode, card.warranty_duration_hours), ("first_success", 72))
        self.assertIsNone(card.warranty_started_at)
        self.assertIsNone(card.warranty_deadline)
        self.assertEqual(card.activation_deadline - card.created_at, timedelta(days=30))
        self.assertEqual(result["order"].total_amount, 100)
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(await self.count(SeatReservation), 0)
        self.assertEqual(await self.count(WarrantyOperation), 0)
        self.assertEqual(self.gateway.invites, [])

    async def test_quantity_five_has_five_independent_cards_and_one_idempotent_debit(self):
        await self.product()
        result, cards = await self.purchase(5, key="five-independent-cards")
        retry, retry_cards = await self.purchase(5, key="five-independent-cards")
        self.assertTrue(retry["idempotent"])
        self.assertEqual(result["codes"], retry["codes"])
        self.assertEqual(len({card.code for card in cards}), 5)
        self.assertEqual(len(retry_cards), 5)
        self.assertEqual(result["order"].total_amount, 500)
        self.assertEqual(await self.balance(), 9_500)
        self.assertEqual(await self.count(AgentCodeAllocation), 5)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "purchase"), 1)
        await self.redeem(cards[0], "first-card@example.com")
        for index, card in enumerate(cards):
            current, _ = await self.state(card)
            self.assertEqual((current.max_redemptions, current.max_bindings), (5, 1))
            self.assertEqual(current.used_redemptions, 1 if index == 0 else 0)
            self.assertEqual((await self.allocation(card)).status, "redeemed" if index == 0 else "allocated")
        self.assertEqual(await self.balance(), 9_500)

    async def test_creation_policy_starts_at_issue_and_supports_explicit_unlimited_uses(self):
        await self.product(warranty_start_mode="creation", activation_window_hours=None,
                           max_redemptions=None)
        _, cards = await self.purchase()
        card = cards[0]
        self.assertIsNone(card.max_redemptions)
        self.assertIsNone(card.activation_deadline)
        self.assertEqual(card.warranty_started_at, card.created_at)
        self.assertEqual(card.warranty_deadline - card.created_at, timedelta(hours=72))
        original_deadline = card.warranty_deadline
        await self.redeem(card, "creation-first@example.com")
        binding = (await self.active_bindings(card))[0]
        await self.redeem(card, "creation-second@example.com", binding.id)
        current, snapshot = await self.state(card)
        self.assertEqual(current.warranty_deadline, original_deadline)
        self.assertEqual(current.used_redemptions, 2)
        self.assertIsNone(snapshot["remaining_redemptions"])

    async def test_premium_agent_product_keeps_premium_seats_through_purchase_and_replacement(self):
        await self.product(seat_type="premium")
        async with self.Session() as db:
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                                manual_limit=1, remote_member_count=0, reserved_count=0))
            await db.commit()
        _, cards = await self.purchase()
        card = cards[0]
        self.assertEqual(card.seat_type, "premium")
        self.assertEqual((await self.allocation(card)).seat_type, "premium")
        await self.redeem(card, "premium-agent-first@example.com")
        binding = (await self.active_bindings(card))[0]
        self.assertEqual(binding.seat_type, "premium")
        await self.redeem(card, "premium-agent-second@example.com", binding.id)
        self.assertEqual(self.gateway.invites, [
            (1, "premium-agent-first@example.com", "premium"),
            (1, "premium-agent-second@example.com", "premium"),
        ])
        async with self.Session() as db:
            team = await db.get(Team, 1)
            pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == 1))
            self.assertEqual((team.current_members, team.reserved_members), (1, 0))
            self.assertEqual((pool.remote_member_count, pool.reserved_count), (1, 0))
        self.assertEqual((await self.state(card))[0].used_redemptions, 2)
        self.assertEqual(await self.balance(), 9_900)

    async def test_invalid_or_incompatible_product_is_rejected_without_financial_side_effects(self):
        await self.product()
        invalid_changes = (
            {"max_redemptions": 0}, {"max_bindings": 0}, {"warranty_duration_hours": 0},
            {"warranty_start_mode": "legacy"}, {"activation_window_hours": None},
            {"activation_window_hours": 0},
            {"warranty_start_mode": "creation", "activation_window_hours": 720},
            {"has_warranty": False}, {"seat_allocation_mode": "order"},
            {"delivery_mode": "json"}, {"supply_mode": "inventory"},
        )
        for index, changes in enumerate(invalid_changes):
            with self.subTest(changes=changes):
                async with self.Session() as db:
                    product = await db.get(CardProduct, 1)
                    previous = {key: getattr(product, key) for key in changes}
                    for key, value in changes.items():
                        setattr(product, key, value)
                    await db.commit()
                async with self.Session() as db:
                    result = await self.commerce.purchase_and_generate_codes(
                        db, agent_id=2, product_id=1, quantity=1,
                        idempotency_key=f"invalid-config-{index}")
                self.assertFalse(result["success"], result)
                self.assertEqual(await self.balance(), 10_000)
                for model in (AgentOrder, AgentOrderItem, AgentCodeAllocation, RedemptionCode, WalletLedger):
                    self.assertEqual(await self.count(model), 0, model.__name__)
                async with self.Session() as db:
                    product = await db.get(CardProduct, 1)
                    for key, value in previous.items():
                        setattr(product, key, value)
                    await db.commit()

    async def test_product_edit_changes_future_cards_only_and_order_keeps_issued_terms(self):
        await self.product()
        first_order, first_cards = await self.purchase()
        first = first_cards[0]
        async with self.Session() as db:
            first_item = await db.scalar(select(AgentOrderItem).where(
                AgentOrderItem.order_id == first_order["order"].id))
            frozen = first_item.product_snapshot_json
            terms = json.loads(frozen)
            expected = {"redemption_policy": "multi_account", "max_redemptions": 5,
                        "max_bindings": 1, "warranty_start_mode": "first_success",
                        "warranty_duration_hours": 72, "activation_window_hours": 720,
                        "seat_type": "standard"}
            self.assertEqual({key: terms.get(key) for key in expected}, expected)
            product = await db.get(CardProduct, 1)
            product.max_redemptions, product.max_bindings = 9, 2
            product.warranty_start_mode, product.warranty_duration_hours = "creation", 48
            product.activation_window_hours = None
            await db.commit()
        _, future_cards = await self.purchase()
        current, _ = await self.state(first)
        self.assertEqual((current.max_redemptions, current.max_bindings), (5, 1))
        self.assertEqual((current.warranty_start_mode, current.warranty_duration_hours), ("first_success", 72))
        self.assertEqual(current.activation_deadline, first.activation_deadline)
        self.assertEqual((future_cards[0].max_redemptions, future_cards[0].max_bindings), (9, 2))
        self.assertEqual((future_cards[0].warranty_start_mode, future_cards[0].warranty_duration_hours), ("creation", 48))
        async with self.Session() as db:
            snapshot = await db.scalar(select(AgentOrderItem.product_snapshot_json).where(
                AgentOrderItem.order_id == first_order["order"].id))
            self.assertEqual(snapshot, frozen)
        await self.redeem(first, "original-policy@example.com")

    async def test_first_success_redeems_allocation_and_five_replacements_share_original_clock(self):
        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        before_success = get_now()
        original_start = original_deadline = None
        for index in range(5):
            bindings = await self.active_bindings(card)
            await self.redeem(card, f"use-{index}@example.com", bindings[0].id if bindings else None)
            current, snapshot = await self.state(card)
            if index == 0:
                original_start, original_deadline = current.warranty_started_at, current.warranty_deadline
                self.assertGreaterEqual(original_start, before_success)
                self.assertLessEqual(original_start, get_now())
                self.assertEqual(original_deadline - original_start, timedelta(hours=72))
            self.assertEqual((current.warranty_started_at, current.warranty_deadline),
                             (original_start, original_deadline))
            self.assertEqual(current.used_redemptions, index + 1)
            self.assertEqual(snapshot["binding_count"], 1)
            self.assertEqual((await self.allocation(card)).status, "redeemed")
        with self.assertRaises(HTTPException) as denied:
            await self.preview(card, "sixth-use@example.com", (await self.active_bindings(card))[0].id)
        self.assertEqual(denied.exception.status_code, 409)
        self.assertEqual(len(self.gateway.invites), 5)
        self.assertEqual(len(self.gateway.removals), 4)
        self.assertEqual(await self.count(RedemptionRecord), 5)
        self.assertEqual(await self.balance(), 9_900)

    async def test_failed_first_invitation_preserves_unstarted_clock_and_unused_allocation(self):
        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        self.gateway.invite_result = {"success": False, "uncertain": False, "error": "offline rejection"}
        result = await self.submit(await self.preview(card, "rejected@example.com"))
        await self.service.process(result["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertIsNone(current.warranty_started_at)
        self.assertEqual((await self.allocation(card)).status, "allocated")
        self.gateway.invite_result = {"success": True, "status": "invited"}
        await self.redeem(card, "successful@example.com")
        current, _ = await self.state(card)
        self.assertEqual(current.used_redemptions, 1)
        self.assertIsNotNone(current.warranty_started_at)

    async def test_single_unused_refund_permanently_closes_one_card_and_reverses_one_commission(self):
        await self.product(with_parent=True)
        result, cards = await self.purchase(2)
        card = cards[0]
        original_version = card.warranty_version
        stale_confirmation = await self.preview(card, "stale-after-refund@example.com")
        refund = await self.legacy_refund(result["order"].id, card)
        retry = await self.refund(result["order"].id, card)
        self.assertTrue(refund["success"], refund)
        self.assertEqual(refund["refunded_amount"], 120)
        self.assertTrue(retry["success"], retry)
        self.assertTrue(retry["idempotent"])
        current, snapshot = await self.state(card)
        self.assertEqual((current.status, current.warranty_state), ("destroyed", "destroyed"))
        self.assertGreater(current.warranty_version, original_version)
        self.assertIsNotNone(current.warranty_closed_at)
        self.assertTrue(current.warranty_close_reason)
        self.assertFalse(snapshot["can_redeem"])
        self.assertEqual((await self.allocation(card)).status, "voided")
        self.assertEqual((await self.allocation(cards[1])).status, "allocated")
        self.assertEqual(await self.balance(), 9_880)
        self.assertEqual(await self.balance(1), 20)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        self.assertEqual(await self.count(AgentCommissionLedger,
            AgentCommissionLedger.commission_type == "commission_reversal"), 1)
        with self.assertRaises(HTTPException):
            await self.submit(stale_confirmation)
        self.assertEqual(self.gateway.invites, [])
        await self.redeem(cards[1], "remaining-card@example.com")

    async def test_whole_unused_order_refund_closes_every_card_and_is_idempotent(self):
        await self.product()
        result, cards = await self.purchase(5)
        refund = await self.refund(result["order"].id)
        retry = await self.refund(result["order"].id)
        self.assertTrue(refund["success"], refund)
        self.assertEqual(refund["refunded_amount"], 500)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(await self.balance(), 10_000)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        for card in cards:
            current, _ = await self.state(card)
            self.assertEqual((current.status, current.warranty_state), ("destroyed", "destroyed"))
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
            self.assertEqual((await self.allocation(card)).status, "voided")

    async def test_queued_confirmation_blocks_both_refund_paths_before_first_invitation(self):
        await self.product()
        result, cards = await self.purchase()
        card = cards[0]
        queued = await self.submit(await self.preview(card, "queued@example.com"))
        current, _ = await self.state(card)
        self.assertEqual(current.status, "unused")
        self.assertIsNone(current.used_at)
        self.assertIsNone(current.redeeming_token)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        await self.assert_no_refund(result["order"].id, card)
        self.assertEqual((await self.allocation(card)).status, "allocated")
        await self.service.process(queued["operation_id"])
        self.assertEqual((await self.state(card))[0].used_redemptions, 1)

    async def test_remote_invitation_in_flight_blocks_refund_and_keeps_one_reserved_use(self):
        await self.product()
        result, cards = await self.purchase()
        card = cards[0]
        self.gateway.invite_release = asyncio.Event()
        queued = await self.submit(await self.preview(card, "in-flight@example.com"))
        running = asyncio.create_task(self.service.process(queued["operation_id"]))
        try:
            await asyncio.wait_for(self.gateway.invite_started.wait(), 10)
            await self.assert_no_refund(result["order"].id, card)
            current, _ = await self.state(card)
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
            self.assertEqual(await self.count(WarrantySeatHold, WarrantySeatHold.state == "reserved"), 1)
        finally:
            self.gateway.invite_release.set()
            await asyncio.wait_for(running, 10)
        self.assertEqual((await self.state(card))[0].used_redemptions, 1)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_unknown_invitation_is_not_refundable_while_outcome_needs_review(self):
        """邀请结果未知期间不可退款；后台自动核查，不占用人工通道。"""
        await self.product()
        result, cards = await self.purchase()
        card = cards[0]
        self.gateway.invite_result = {"success": False, "uncertain": True, "error": "offline timeout"}
        queued = await self.submit(await self.preview(card, "uncertain@example.com"))
        await self.service.process(queued["operation_id"])
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, queued["operation_id"])
            self.assertEqual(operation.status, "queued")
            self.assertEqual(operation.stage, "awaiting_invite_visibility")
        await self.assert_no_refund(result["order"].id, card)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_cancelled_unstarted_confirmation_allows_one_safe_refund(self):
        await self.product()
        result, cards = await self.purchase()
        card = cards[0]
        confirmation = await self.preview(card, "cancelled@example.com")
        queued = await self.submit(confirmation)
        async with self.Session() as db:
            cancelled = await self.service.cancel(db, confirmation[0], queued["operation_token"])
        self.assertEqual(cancelled["status"], "cancelled")
        refund = await self.refund(result["order"].id, card)
        self.assertTrue(refund["success"], refund)
        await self.service.process(queued["operation_id"])
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(await self.balance(), 10_000)
        self.assertEqual((await self.state(card))[0].warranty_state, "destroyed")

    async def test_used_card_refunds_after_destroying_all_its_bindings(self):
        await self.product()
        result, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "already-consumed@example.com")
        refund = await self.legacy_refund(result["order"].id, card)
        self.assertTrue(refund["success"], refund)
        current, _ = await self.state(card)
        self.assertEqual(current.used_redemptions, 1)
        self.assertEqual(current.status, "destroyed")
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual(await self.count(RedemptionRecord, RedemptionRecord.status == "active"), 0)
        self.assertEqual((await self.allocation(card)).status, "voided")
        self.assertEqual(await self.balance(), 10_000)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        self.assertEqual(await self.count(RedemptionRecord), 1)

    async def test_real_legacy_refund_wrapper_refunds_unused_card_once_without_remote_destruction(self):
        await self.product()
        purchase, cards = await self.purchase()
        card = cards[0]
        result = await self.legacy_refund(purchase["order"].id, card)
        self.assertTrue(result["success"], result)
        self.assertTrue(result["destroyed"], result)
        self.assertTrue(result["refunded"], result)
        retry = await self.legacy_refund(purchase["order"].id, card)
        self.assertTrue(retry["success"], retry)
        self.assertTrue(retry["idempotent"], retry)
        current, _ = await self.state(card)
        self.assertEqual((current.status, current.warranty_state), ("destroyed", "destroyed"))
        self.assertEqual((await self.allocation(card)).status, "voided")
        self.assertEqual(await self.balance(), 10_000)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        self.assertEqual(await self.count(WarrantyOperation, WarrantyOperation.kind == "close"), 0)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_real_legacy_refund_wrapper_rejects_queued_but_refunds_consumed_card(self):
        await self.product()
        purchase, cards = await self.purchase(2)
        queued_card, used_card = cards
        await self.redeem(used_card, "wrapper-used@example.com")
        queued = await self.submit(await self.preview(queued_card, "wrapper-queued@example.com"))

        queued_result = await self.legacy_refund(purchase["order"].id, queued_card)
        self.assertFalse(queued_result["success"], queued_result)
        self.assertFalse(queued_result["destroyed"], queued_result)
        self.assertFalse(queued_result["refunded"], queued_result)
        queued_current, _ = await self.state(queued_card)
        self.assertEqual((queued_current.status, queued_current.warranty_state),
                         ("unused", "inactive"))
        self.assertEqual(queued_current.used_redemptions, 0)
        self.assertEqual((await self.allocation(queued_card)).status, "allocated")

        used_result = await self.legacy_refund(purchase["order"].id, used_card)
        self.assertTrue(used_result["success"], used_result)
        self.assertTrue(used_result["destroyed"], used_result)
        self.assertTrue(used_result["refunded"], used_result)
        used_current, _ = await self.state(used_card)
        self.assertEqual((used_current.status, used_current.warranty_state),
                         ("destroyed", "destroyed"))
        self.assertEqual(used_current.used_redemptions, 1)
        self.assertEqual((await self.allocation(used_card)).status, "voided")
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        self.assertEqual(await self.count(
            WarrantyOperation, WarrantyOperation.kind == "close"), 1)
        self.assertNotIn((1, "wrapper-used@example.com"), self.gateway.members)

        await self.service.process(queued["operation_id"])
        self.assertEqual((await self.state(queued_card))[0].used_redemptions, 1)

    async def test_internal_legacy_refund_destruction_rejects_without_changing_new_cards(self):
        await self.product()
        purchase, cards = await self.purchase(2)
        await self.redeem(cards[1], "internal-used@example.com")
        for card in cards:
            with self.subTest(card=card.id):
                before, _ = await self.state(card)
                result = await self.legacy_internal_destroy(
                    purchase["order"].id, card, "admin_allocation_refund")
                self.assertFalse(result["success"], result)
                current, _ = await self.state(card)
                self.assertEqual((current.status, current.warranty_state, current.warranty_version),
                                 (before.status, before.warranty_state, before.warranty_version))
        self.assertEqual(await self.balance(), 9_800)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)
        self.assertEqual(await self.count(WarrantyOperation, WarrantyOperation.kind == "close"), 0)
        self.assertEqual(self.gateway.removals, [])
        self.assertIn((1, "internal-used@example.com"), self.gateway.members)

    async def test_internal_legacy_manual_destruction_uses_new_closure_without_automatic_refund(self):
        await self.product()
        purchase, cards = await self.purchase()
        card = cards[0]
        result = await self.legacy_internal_destroy(purchase["order"].id, card, "admin_code_destroyed")
        self.assertTrue(result["success"], result)
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "closing")
        self.assertEqual(await self.balance(), 9_900)
        await self.service.process(result["operation_id"])
        self.assertEqual((await self.state(card))[0].warranty_state, "destroyed")
        self.assertEqual((await self.allocation(card)).status, "expired_unredeemed")
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_whole_order_with_one_reserved_card_rolls_back_all_cards_and_money(self):
        await self.product()
        result, cards = await self.purchase(3)
        await self.submit(await self.preview(cards[-1], "last-card-reserved@example.com"))
        refund = await self.refund(result["order"].id)
        self.assertFalse(refund["success"], refund)
        self.assertEqual(await self.balance(), 9_700)
        for card in cards:
            self.assertEqual((await self.allocation(card)).status, "allocated")
            self.assertEqual((await self.state(card))[0].status, "unused")
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_independent_confirmations_cannot_overbook_the_single_binding(self):
        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        second_worker = self.new_service()
        first = await self.preview(card, "parallel-one@example.com")
        second = await self.preview(card, "parallel-two@example.com", service=second_worker)
        results = await asyncio.gather(self.submit(first), self.submit(second, service=second_worker),
                                       return_exceptions=True)
        accepted = [value for value in results if isinstance(value, dict) and value.get("success")]
        rejected = [value for value in results if isinstance(value, HTTPException)]
        self.assertEqual(len(accepted), 1, results)
        self.assertEqual(len(rejected), 1, results)
        self.assertEqual(rejected[0].status_code, 409)
        current, snapshot = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        self.assertEqual(snapshot["binding_count"], 1)
        await second_worker.process(accepted[0]["operation_id"])
        self.assertEqual((await self.state(card))[0].used_redemptions, 1)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_two_agent_cards_cannot_reserve_the_last_physical_seat_twice(self):
        await self.product()
        result, cards = await self.purchase(2)
        async with self.Session() as db:
            from app.models import Setting
            # Both workers must reach seat allocation instead of the one-slot dispatcher.
            db.add(Setting(key="redemption_concurrency", value="2"))
            team = await db.get(Team, 1)
            team.max_members = 2
            await db.commit()
        first = await self.submit(await self.preview(cards[0], "last-seat-winner@example.com"))
        second = await self.submit(await self.preview(cards[1], "last-seat-other@example.com"))
        self.gateway.invite_release = asyncio.Event()
        running = asyncio.create_task(self.service.process(first["operation_id"]))
        try:
            await asyncio.wait_for(self.gateway.invite_started.wait(), 10)
            await self.new_service().process(second["operation_id"])
            async with self.Session() as db:
                operation = await db.get(WarrantyOperation, second["operation_id"])
                self.assertEqual(operation.status, "failed", operation.message)
                team = await db.get(Team, 1)
                self.assertEqual((team.current_members, team.reserved_members), (1, 1))
            self.assertEqual(await self.count(WarrantySeatHold, WarrantySeatHold.state == "reserved"), 1)
            current, _ = await self.state(cards[1])
            self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
            refunded = await self.refund(result["order"].id, cards[1])
            self.assertTrue(refunded["success"], refunded)
        finally:
            self.gateway.invite_release.set()
            await asyncio.wait_for(running, 10)
        self.assertEqual(self.gateway.invites, [(1, "last-seat-winner@example.com", "standard")])
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual((await self.allocation(cards[0])).status, "redeemed")
        self.assertEqual((await self.allocation(cards[1])).status, "voided")

    async def test_refund_racing_confirmation_has_exactly_one_winner_and_no_double_spend(self):
        await self.product()
        result, cards = await self.purchase(4)
        order_id = result["order"].id
        refunds = grants = 0
        for index, card in enumerate(cards):
            with self.subTest(card=index):
                confirmation = await self.preview(card, f"race-{index}@example.com")
                barrier = asyncio.Event()

                async def submit_after_barrier():
                    await barrier.wait()
                    return await self.submit(confirmation, service=self.new_service())

                async def refund_after_barrier():
                    await barrier.wait()
                    return await self.refund(order_id, card)

                actions = [submit_after_barrier, refund_after_barrier]
                if index % 2:
                    actions.reverse()
                tasks = [asyncio.create_task(action()) for action in actions]
                barrier.set()
                values = await asyncio.gather(*tasks, return_exceptions=True)
                submitted, refunded = values if index % 2 == 0 else list(reversed(values))
                self.assertIsInstance(refunded, dict, values)
                submitted_ok = isinstance(submitted, dict) and submitted.get("success", False)
                refunded_ok = refunded.get("success", False)
                self.assertEqual(int(submitted_ok) + int(refunded_ok), 1, values)
                if submitted_ok:
                    grants += 1
                    await self.service.process(submitted["operation_id"])
                    self.assertEqual((await self.state(card))[0].used_redemptions, 1)
                    self.assertEqual((await self.allocation(card)).status, "redeemed")
                else:
                    refunds += 1
                    self.assertIsInstance(submitted, HTTPException, values)
                    self.assertEqual((await self.state(card))[0].warranty_state, "destroyed")
                    self.assertEqual((await self.allocation(card)).status, "voided")
        self.assertEqual(await self.balance(), 9_600 + 100 * refunds)
        self.assertEqual(len(self.gateway.invites), grants)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), refunds)
        self.assertEqual(await self.count(RedemptionRecord), grants)

    async def test_activation_window_expiry_finishes_unused_allocation_without_crediting_wallet(self):
        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        async with self.Session() as db:
            stored = await db.get(RedemptionCode, card.id)
            stored.activation_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.service.tick()
        await asyncio.gather(*self.service._tasks.values())
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual(current.used_redemptions, 0)
        self.assertEqual((await self.allocation(card)).status, "expired_unredeemed")
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_success_clock_expiry_finishes_used_allocation_and_preserves_financial_history(self):
        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "expires-used@example.com")
        async with self.Session() as db:
            stored = await db.get(RedemptionCode, card.id)
            stored.warranty_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        await self.service.tick()
        await asyncio.gather(*self.service._tasks.values())
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual(current.used_redemptions, 1)
        self.assertEqual((await self.allocation(card)).status, "expired_redeemed")
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(await self.count(RedemptionRecord), 1)
        self.assertEqual(await self.count(RedemptionRecord, RedemptionRecord.status == "active"), 0)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)
        self.assertEqual(self.gateway.removals, [(1, "expires-used@example.com")])

    async def test_manual_destruction_finishes_unused_allocation_without_refund(self):
        await self.product()
        _, cards = await self.purchase()
        current, _ = await self.close_card(cards[0])
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual((await self.allocation(cards[0])).status, "expired_unredeemed")
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_closed_unused_single_refund_is_idempotent_and_keeps_sibling(self):
        await self.product()
        purchase, cards = await self.purchase(2)
        await self.close_card(cards[0], "expired")
        before = await self.balance()
        for attempt in range(2):
            result = await self.legacy_refund(purchase["order"].id, cards[0])
            self.assertTrue(result["success"], result)
            if attempt:
                self.assertTrue(result["idempotent"])
        self.assertEqual(await self.balance(), before + 100)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 1)
        self.assertEqual((await self.allocation(cards[0])).status, "voided")
        self.assertEqual((await self.allocation(cards[1])).status, "allocated")
        current, _ = await self.state(cards[0])
        self.assertEqual((current.status, current.warranty_state, current.used_redemptions),
                         ("destroyed", "destroyed", 0))
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_closed_unused_refund_rejects_reserved_quota_or_history(self):
        await self.product()
        purchase, cards = await self.purchase()
        await self.close_card(cards[0], "expired")
        async with self.Session() as db:
            card = await db.get(RedemptionCode, cards[0].id)
            card.reserved_redemptions = 1
            await db.commit()
        result = await self.legacy_refund(purchase["order"].id, cards[0])
        self.assertFalse(result["success"], result)
        self.assertEqual(await self.count(WalletLedger, WalletLedger.ledger_type == "refund"), 0)

    async def test_refund_display_requires_ledger_and_filters_exclude_manual_destruction(self):
        from app.utils.refund_status import refunded_order_allocations
        await self.product()
        purchase, cards = await self.purchase(3)
        await self.close_card(cards[0], "expired")
        await self.close_card(cards[1], "manual")
        await self.legacy_refund(purchase["order"].id, cards[0])
        # Manual disablement must never be mistaken for a payment.
        async with self.Session() as db:
            allocation = await db.get(AgentCodeAllocation, (await self.allocation(cards[1])).id)
            allocation.status = "voided"
            await db.commit()
        with patch("app.services.multi_account_warranty.multi_account_warranty_service", self.service):
            async with self.Session() as db:
                service = RedemptionService()
                result = await service.get_all_codes(db)
                self.assertTrue(result["success"], result)
                shown = {row["id"]: row for row in result["codes"]}
                self.assertEqual(shown[cards[0].id]["display_status"], "refunded")
                self.assertEqual(shown[cards[0].id]["display_status_label"], "已退款")
                self.assertEqual(shown[cards[1].id]["display_status"], "destroyed")
                for field in ("status", "display_status"):
                    filtered = await service.get_all_codes(db, **{field: "refunded"})
                    self.assertEqual([r["id"] for r in filtered["codes"]], [cards[0].id])
                destroyed = await service.get_all_codes(db, status="destroyed")
                self.assertEqual([r["id"] for r in destroyed["codes"]], [cards[1].id])
                self.assertEqual(await refunded_order_allocations(db, purchase["order"].id),
                                 {(await self.allocation(cards[0])).id})

    async def test_standard_product_keeps_single_use_purchase_and_refund_contract(self):
        await self.product(redemption_policy="standard", max_redemptions=None, max_bindings=None,
                           warranty_start_mode=None, warranty_duration_hours=None,
                           activation_window_hours=None, has_warranty=False)
        result, cards = await self.purchase(2)
        self.assertEqual(len(cards), 2)
        self.assertTrue(all(card.redemption_policy == "standard" for card in cards))
        self.assertEqual(await self.balance(), 9_800)
        refund = await self.refund(result["order"].id, cards[0])
        self.assertTrue(refund["success"], refund)
        self.assertEqual(await self.balance(), 9_900)
        self.assertEqual((await self.allocation(cards[1])).status, "allocated")

    async def test_ordinary_single_and_batch_generation_cannot_bypass_multi_product_purchase(self):
        await self.product()
        legacy = RedemptionService()
        configs = (None, {"max_redemptions": 5, "max_bindings": 1,
                         "warranty_start_mode": "creation", "warranty_duration_hours": 72})
        for config in configs:
            for batch in (False, True):
                with self.subTest(batch=batch, explicit_policy=config is not None):
                    async with self.Session() as db:
                        options = {"product_id": 1, "multi_account_config": config}
                        if batch:
                            result = await legacy.generate_code_batch(db, 5, **options)
                        else:
                            result = await legacy.generate_code_single(db, code="NO-ORDER-BYPASS", **options)
                    self.assertFalse(result["success"], result)
                    self.assertIn("代理采购", result["error"])
                    for model in (RedemptionCode, AgentOrder, AgentOrderItem, AgentCodeAllocation, WalletLedger):
                        self.assertEqual(await self.count(model), 0, model.__name__)
                    self.assertEqual(await self.balance(), 10_000)
        self.assertEqual(self.gateway.invites, [])

    async def test_ordinary_generation_still_accepts_standard_product_without_agent_purchase(self):
        await self.product(redemption_policy="standard", max_redemptions=None, max_bindings=None,
                           warranty_start_mode=None, warranty_duration_hours=None,
                           activation_window_hours=None)
        legacy = RedemptionService()
        async with self.Session() as db:
            options = {"product_id": 1, "has_warranty": True, "warranty_hours": 72,
                       "valid_hours_after_use": 72, "seat_type": "premium"}
            single = await legacy.generate_code_single(db, code="STANDARD-LINKED-PRODUCT", **options)
            batch = await legacy.generate_code_batch(db, 2, **options)
            self.assertTrue(single["success"], single)
            self.assertTrue(batch["success"], batch)
            cards = list((await db.scalars(select(RedemptionCode))).all())
        self.assertEqual(len(cards), 3)
        for card in cards:
            self.assertEqual((card.product_id, card.redemption_policy, card.seat_type), (1, "standard", "premium"))
            self.assertEqual((card.warranty_hours, card.valid_hours_after_redeem), (72, 72))
        self.assertEqual(await self.balance(), 10_000)
        self.assertEqual(await self.count(AgentOrder), 0)
        self.assertEqual(await self.count(WalletLedger), 0)

    async def test_order_projection_uses_sold_card_terms_before_use_after_use_and_after_product_edit(self):
        from app.routes.agent_portal import _order_projection

        await self.product()
        purchase, cards = await self.purchase()
        card, order_id = cards[0], purchase["order"].id
        original_clock = None
        for stage in ("unactivated", "redeemed", "product_edited"):
            with self.subTest(stage=stage):
                if stage == "redeemed":
                    await self.redeem(card, "order-projection@example.com")
                if stage == "product_edited":
                    async with self.Session() as db:
                        product = await db.get(CardProduct, 1)
                        product.max_redemptions, product.max_bindings = 9, 3
                        product.warranty_start_mode, product.warranty_duration_hours = "creation", 48
                        product.activation_window_hours = None
                        product.warranty_hours = product.valid_hours_after_redeem = 48
                        await db.commit()
                with patch("app.services.multi_account_warranty.multi_account_warranty_service", self.service):
                    async with self.Session() as db:
                        order = await db.scalar(select(AgentOrder).where(AgentOrder.id == order_id).options(
                            selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
                            selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations)
                                .selectinload(AgentCodeAllocation.redemption_code),
                        ))
                        shown = await _order_projection(db, order, include_codes=True)
                self.assertEqual(shown["quantity"], 1)
                self.assertEqual(shown["codes"], [card.code])
                self.assertEqual(len(shown["delivery_items"]), 1)
                item = shown["delivery_items"][0]
                expected = {"redemption_policy": "multi_account", "max_redemptions": 5,
                            "max_bindings": 1, "warranty_start_mode": "first_success",
                            "warranty_duration_hours": 72,
                            "used_redemptions": 0 if stage == "unactivated" else 1,
                            "remaining_redemptions": 5 if stage == "unactivated" else 4}
                self.assertEqual({key: item[key] for key in expected}, expected)
                self.assertEqual({key: item["warranty"][key] for key in expected}, expected)
                self.assertEqual(item["valid_hours"], 72)
                self.assertEqual(item["timer_status"], "on_redeem" if stage == "unactivated" else "running")
                if stage == "unactivated":
                    self.assertIsNone(item["warranty_started_at"])
                    self.assertIsNone(item["warranty_deadline"])
                    self.assertIsNotNone(item["activation_deadline"])
                else:
                    clock = (item["warranty_started_at"], item["warranty_deadline"])
                    self.assertTrue(all(clock))
                    if original_clock is None:
                        original_clock = clock
                    self.assertEqual(clock, original_clock)
                    self.assertIsNone(item["activation_deadline"])

    async def test_admin_order_refund_flags_follow_unused_queued_used_and_destroyed_card(self):
        from app.routes.agent_admin import get_agent_order

        await self.product()
        purchase, cards = await self.purchase()
        card, order_id = cards[0], purchase["order"].id
        request = Request({"type": "http", "method": "GET", "path": f"/admin/agent-orders/{order_id}",
                           "headers": [(b"accept", b"application/json")], "query_string": b""})
        queued = None
        for stage in ("unused", "queued", "used", "destroyed"):
            with self.subTest(stage=stage):
                if stage == "queued":
                    queued = await self.submit(await self.preview(card, "admin-refund-flags@example.com"))
                elif stage == "used":
                    await self.service.process(queued["operation_id"])
                elif stage == "destroyed":
                    await self.close_card(card)
                with patch("app.services.multi_account_warranty.multi_account_warranty_service", self.service):
                    async with self.Session() as db:
                        response = await get_agent_order(order_id, request, db=db,
                                                        principal={"role": "super_admin", "account_id": 1})
                self.assertEqual(response.status_code, 200)
                shown = json.loads(response.body)["order"]
                allocation = shown["items"][0]["allocations"][0]
                entire_order_allowed = stage == "unused"
                refundable = stage in ("unused", "used")
                self.assertEqual(shown["can_refund_entire_order"], entire_order_allowed)
                self.assertEqual(shown["refundable_count"], int(refundable))
                self.assertEqual(allocation["refundable"], refundable)
                self.assertEqual(allocation["entire_order_refundable"], entire_order_allowed)
                self.assertEqual(allocation["refund_requires_destroy"], stage == "used")
                self.assertEqual((allocation["max_redemptions"], allocation["max_bindings"],
                                  allocation["warranty_duration_hours"]), (5, 1, 72))
                self.assertEqual(allocation["used_redemptions"], 1 if stage in ("used", "destroyed") else 0)
                self.assertEqual(allocation["reserved_redemptions"], 1 if stage == "queued" else 0)
        self.assertEqual(await self.balance(), 9_900)

    async def test_redeem_verify_http_accepts_second_redemption_of_redeemed_agent_allocation(self):
        from app.routes import redeem
        from app.services import multi_account_warranty, request_limits
        from redemption_fixtures import verify_card
        from starlette.middleware.sessions import SessionMiddleware

        await self.product()
        _, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "verify-first@example.com")
        self.assertEqual((await self.allocation(card)).status, "redeemed")
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="terms-commerce-synthetic")
        app.include_router(redeem.router)

        async def database_dependency():
            async with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = database_dependency
        request_limits._windows.clear()
        try:
            with patch.object(multi_account_warranty, "multi_account_warranty_service", self.service), \
                    patch("app.routes.multi_account_warranty.service", self.service), \
                    patch.object(redeem, "_enforce_turnstile", AsyncMock()):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://testserver") as client:
                    verified = await verify_card(client, self.Session, card.code)
                    self.assertEqual(verified.status_code, 200, verified.text)
                    payload = verified.json()
                    self.assertTrue(payload["success"], payload)
                    self.assertTrue(payload["warranty"]["can_redeem"], payload)
                    self.assertEqual(payload["warranty"]["used_redemptions"], 1)
                    binding = payload["warranty"]["bindings"][0]
                    token_payload = {"warranty_session_token": payload["warranty_session_token"]}
                    preview = await client.post("/redeem/warranty/confirmation", json={
                        **token_payload, "email": "verify-second@example.com", "old_binding_id": binding["id"],
                    })
                    self.assertEqual(preview.status_code, 200, preview.text)
                    submitted = await client.post("/redeem/warranty/confirm", json={
                        **token_payload, "confirmation_token": preview.json()["confirmation_token"],
                        "accepted": True,
                    })
                    self.assertIn(submitted.status_code, (200, 202), submitted.text)
                    await self.service.process(submitted.json()["operation_id"])
        finally:
            request_limits._windows.clear()
        self.assertEqual((await self.state(card))[0].used_redemptions, 2)
        self.assertEqual((await self.allocation(card)).status, "redeemed")
        self.assertEqual(await self.balance(), 9_900)
