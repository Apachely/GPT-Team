"""New issue modes use disposable SQLite and synthetic membership effects only."""
import asyncio
import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select

import test_agent_multi_account_commerce as fixtures
from app.models import AgentOrder, AgentOrderItem, CardProduct, RedemptionCode, SeatReservation, Team, TeamSeatPool, WarrantyEvent, WarrantyOperation
from app.services.seat_inventory import seat_inventory_service
from app.services.multi_account_warranty import TeamGateway
from app.utils.time_utils import get_now


class OrderReservedWarrantyTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentMultiAccountCommerceTests.asyncSetUp
    asyncTearDown = fixtures.AgentMultiAccountCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentMultiAccountCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentMultiAccountCommerceTests._seed_product_and_agents
    new_service = fixtures.AgentMultiAccountCommerceTests.new_service
    preview = fixtures.AgentMultiAccountCommerceTests.preview
    submit = fixtures.AgentMultiAccountCommerceTests.submit
    redeem = fixtures.AgentMultiAccountCommerceTests.redeem
    state = fixtures.AgentMultiAccountCommerceTests.state
    active_bindings = fixtures.AgentMultiAccountCommerceTests.active_bindings
    product = fixtures.AgentMultiAccountCommerceTests.product
    purchase = fixtures.AgentMultiAccountCommerceTests.purchase
    allocation = fixtures.AgentMultiAccountCommerceTests.allocation
    refund = fixtures.AgentMultiAccountCommerceTests.refund
    legacy_refund = fixtures.AgentMultiAccountCommerceTests.legacy_refund
    balance = fixtures.AgentMultiAccountCommerceTests.balance
    count = fixtures.AgentMultiAccountCommerceTests.count
    close_card = fixtures.AgentMultiAccountCommerceTests.close_card
    assert_no_refund = fixtures.AgentMultiAccountCommerceTests.assert_no_refund

    async def ordered_product(self, *, capacity=1):
        product = await self.product(seat_type="premium", seat_allocation_mode="order",
            warranty_start_mode="creation", activation_window_hours=None, delivery_delay_minutes=0)
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.warranty_seat_enabled = False
            team.warranty_standard_enabled, team.warranty_premium_enabled = False, True
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                manual_limit=capacity, remote_member_count=0, reserved_count=0))
            await db.commit()
        return product

    async def inventory(self):
        async with self.Session() as db:
            pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == 1))
            return pool.remote_member_count, pool.reserved_count

    async def reservation(self, card):
        async with self.Session() as db:
            return await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))

    async def test_standard_redeem_zero_physical_seats_still_issues_without_reservation(self):
        await self.product(redemption_policy="standard", has_warranty=False)
        async with self.Session() as db:
            team = await db.get(Team, 1)
            team.max_members, team.current_members, team.status = 1, 1, "full"
            await db.commit()
        _, cards = await self.purchase(3)
        self.assertEqual(len(cards), 3)
        self.assertEqual(await self.count(SeatReservation), 0)
        self.assertTrue(all(card.used_at is None and card.absolute_expires_at is None for card in cards))
        async with self.Session() as db:
            self.assertEqual((await db.get(Team, 1)).reserved_members, 0)

    async def test_order_locks_last_premium_seat_and_starts_fixed_clock_once(self):
        await self.ordered_product()
        order, cards = await self.purchase(key="one-seat")
        retry, retry_cards = await self.purchase(key="one-seat")
        card = cards[0]
        self.assertTrue(retry["idempotent"])
        self.assertEqual(card.id, retry_cards[0].id)
        self.assertEqual(card.warranty_start_mode, "creation")
        self.assertEqual(card.warranty_started_at, card.created_at)
        self.assertEqual(card.warranty_deadline - card.created_at, timedelta(hours=72))
        self.assertIsNone(card.activation_deadline)
        self.assertEqual(await self.inventory(), (0, 1))
        self.assertEqual(await self.count(WarrantyEvent, WarrantyEvent.kind == "order_seat_reserved"), 1)
        async with self.Session() as db:
            snapshot = json.loads(await db.scalar(select(AgentOrderItem.product_snapshot_json)))
            self.assertEqual(snapshot["order_warranty_reservation_version"], 1)
        async with self.Session() as db:
            rejected = await self.commerce.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=1, idempotency_key="oversell")
        self.assertFalse(rejected["success"])
        self.assertEqual(await self.balance(), 9900)
        self.assertEqual(await self.count(AgentOrder), 1)

    async def test_batch_without_enough_premium_resources_rolls_back_entire_purchase(self):
        await self.ordered_product()
        async with self.Session() as db:
            result = await self.commerce.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=2, idempotency_key="batch-no-capacity")
        self.assertFalse(result["success"])
        self.assertEqual(await self.balance(), 10000)
        self.assertEqual(await self.count(AgentOrder), 0)
        self.assertEqual(await self.count(SeatReservation), 0)
        self.assertEqual(await self.count(RedemptionCode), 0)
        self.assertEqual(await self.inventory(), (0, 0))

    async def test_first_use_consumes_own_full_pool_reservation_and_replacement_never_restarts_clock(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        deadline = card.warranty_deadline
        await self.redeem(card, "first@example.com")
        reservation = await self.reservation(card)
        self.assertEqual(reservation.status, "redeemed")
        first_consumed_at = reservation.redeemed_at
        self.assertEqual(await self.inventory(), (1, 0))
        binding = (await self.active_bindings(card))[0]
        await self.redeem(card, "replacement@example.com", binding.id)
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_deadline, deadline)
        self.assertEqual(current.used_redemptions, 2)
        self.assertEqual(await self.inventory(), (1, 0))
        self.assertEqual((await self.reservation(card)).redeemed_at, first_consumed_at)
        self.assertEqual(len(self.gateway.invites), 2)
        self.assertEqual(len(self.gateway.removals), 1)

    async def test_definite_first_failure_keeps_purchased_seat_for_retry(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        self.gateway.invite_result = {"success": False, "uncertain": False}
        operation = await self.submit(await self.preview(card, "rejected@example.com"))
        await self.service.process(operation["operation_id"])
        self.assertEqual(await self.inventory(), (0, 1))
        self.assertEqual((await self.reservation(card)).status, "reserved")
        self.assertEqual((await self.state(card))[0].used_redemptions, 0)
        self.gateway.invite_result = {"success": True, "status": "invited"}
        await self.redeem(card, "retry@example.com")
        self.assertEqual(await self.inventory(), (1, 0))

    async def test_queued_cancel_retains_purchase_hold_then_refund_releases_it_once(self):
        await self.ordered_product()
        purchase, cards = await self.purchase()
        card = cards[0]
        confirmation = await self.preview(card, "cancelled@example.com")
        operation = await self.submit(confirmation)
        async with self.Session() as db:
            await self.service.cancel(db, confirmation[0], operation["operation_token"])
        self.assertEqual(await self.inventory(), (0, 1))
        self.assertTrue((await self.refund(purchase["order"].id, card))["success"])
        self.assertTrue((await self.refund(purchase["order"].id, card))["success"])
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual(await self.balance(), 10000)

    async def test_unused_close_releases_purchase_hold_without_remote_actions(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        await self.close_card(cards[0], "expired")
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual((await self.reservation(cards[0])).status, "expired_unredeemed")
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_expired_unused_order_reservation_keeps_production_refund_compatibility(self):
        await self.ordered_product()
        purchase, cards = await self.purchase()
        await self.close_card(cards[0], "expired")
        self.assertEqual((await self.reservation(cards[0])).status, "expired_unredeemed")
        before = await self.balance()
        first = await self.legacy_refund(purchase["order"].id, cards[0])
        self.assertTrue(first["success"], first)
        repeated = await self.legacy_refund(purchase["order"].id, cards[0])
        self.assertTrue(repeated["idempotent"], repeated)
        self.assertEqual(await self.balance(), before + 100)
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_used_close_releases_only_after_verified_member_removal(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "closing@example.com")
        self.gateway.remove_result = {"success": False, "uncertain": True}
        await self.close_card(card, "expired")
        self.assertEqual(await self.inventory(), (1, 0))
        self.assertEqual((await self.reservation(card)).status, "redeemed")

    async def test_used_close_success_does_not_decrement_occupancy_twice(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        await self.redeem(card, "settled-close@example.com")
        await self.close_card(card, "expired")
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual((await self.reservation(card)).status, "expired_redeemed")
        await self.close_card(card, "expired")
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual(len(self.gateway.removals), 1)

    async def test_expiry_scheduler_closes_unused_card_and_releases_its_order_hold(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.warranty_deadline = get_now() - timedelta(seconds=1)
            reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
            reservation.expires_at = current.warranty_deadline
            await db.commit()
            self.assertEqual(await seat_inventory_service.expire_unredeemed(db), {"scanned": 0, "released": 0})
        self.assertEqual(await self.inventory(), (0, 1))
        await self.service.tick()
        await asyncio.gather(*self.service._tasks.values())
        await self.service.shutdown()
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual((await self.state(card))[0].warranty_state, "destroyed")
        self.assertEqual(self.gateway.invites, [])

    async def test_uncertain_invite_retains_order_hold_and_blocks_refund_or_legacy_expiry(self):
        await self.ordered_product()
        purchase, cards = await self.purchase()
        card = cards[0]
        self.gateway.invite_result = {"success": False, "uncertain": True}
        operation = await self.submit(await self.preview(card, "uncertain@example.com"))
        await self.service.process(operation["operation_id"])
        await self.assert_no_refund(purchase["order"].id, card)
        async with self.Session() as db:
            reservation = await db.scalar(select(SeatReservation).where(SeatReservation.redemption_code_id == card.id))
            reservation.expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
            released = await seat_inventory_service.release_reservation(db, reservation,
                status="expired_unredeemed", reason="offline-attempt")
            self.assertFalse(released)
            scan = await seat_inventory_service.expire_unredeemed(db)
            self.assertEqual(scan["released"], 0)
        await self.close_card(card, "expired")
        self.assertEqual(await self.inventory(), (0, 1))
        self.assertEqual(len(self.gateway.invites), 1)
        self.assertEqual((await self.reservation(card)).status, "reserved")

    async def test_reserved_workspace_identity_change_never_invites_or_reassigns(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        card = cards[0]
        async with self.Session() as db:
            (await db.get(Team, 1)).account_id = "different-workspace-identity"
            await db.commit()
        operation = await self.submit(await self.preview(card, "identity@example.com"))
        await self.service.process(operation["operation_id"])
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(await self.inventory(), (0, 1))
        self.assertEqual((await self.reservation(card)).status, "reserved")

    async def test_old_premium_card_remains_first_success_after_product_switch(self):
        await self.product(seat_type="premium")
        _, old_cards = await self.purchase()
        card = old_cards[0]
        async with self.Session() as db:
            item = await db.scalar(select(AgentOrderItem))
            frozen = item.product_snapshot_json
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode, product.warranty_start_mode = "order", "creation"
            product.activation_window_hours, product.delivery_delay_minutes = None, 0
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                manual_limit=1, remote_member_count=0, reserved_count=0))
            await db.commit()
        await self.redeem(card, "legacy@example.com")
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_start_mode, "first_success")
        self.assertEqual(current.warranty_deadline - current.warranty_started_at, timedelta(hours=72))
        self.assertEqual(await self.count(SeatReservation), 0)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentOrderItem.product_snapshot_json)), frozen)

    async def test_concurrent_orders_cannot_sell_the_same_last_seat(self):
        await self.ordered_product()
        async def buy(key):
            async with self.Session() as db:
                return await self.commerce.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                    quantity=1, idempotency_key=key)
        results = await asyncio.gather(buy("parallel-one"), buy("parallel-two"))
        self.assertEqual(sum(bool(result["success"]) for result in results), 1)
        self.assertEqual(await self.count(SeatReservation), 1)
        self.assertEqual(await self.balance(), 9900)

    async def test_legacy_shared_member_consumes_only_the_purchase_hold(self):
        await self.product(seat_type="premium")
        async with self.Session() as db:
            db.add(TeamSeatPool(team_id=1, seat_type="premium", enabled=True,
                manual_limit=2, remote_member_count=0, reserved_count=0))
            await db.commit()
        _, original_cards = await self.purchase()
        await self.redeem(original_cards[0], "shared@example.com")
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode, product.warranty_start_mode = "order", "creation"
            product.activation_window_hours, product.delivery_delay_minutes = None, 0
            await db.commit()
        _, new_cards = await self.purchase()
        self.assertEqual(await self.inventory(), (1, 1))
        await fixtures.warranty_fixtures.MultiAccountWarrantyTests.legacy_shared_grant(
            self, new_cards[0], "shared@example.com"
        )
        self.assertEqual(await self.inventory(), (1, 0))
        self.assertEqual(len(self.gateway.invites), 1)
        self.assertEqual((await self.reservation(new_cards[0])).status, "redeemed")
        await self.close_card(new_cards[0])
        self.assertEqual(await self.inventory(), (1, 0))
        self.assertEqual(self.gateway.removals, [])

    async def test_entire_unused_order_refund_releases_each_owned_reservation(self):
        await self.ordered_product(capacity=2)
        purchase, cards = await self.purchase(2)
        self.assertTrue((await self.refund(purchase["order"].id))["success"])
        self.assertEqual(await self.inventory(), (0, 0))
        self.assertEqual(await self.balance(), 10000)
        for card in cards:
            self.assertEqual((await self.reservation(card)).status, "voided")

    async def test_gateway_honors_premium_warranty_override_without_enabling_standard(self):
        await self.ordered_product()
        gateway = TeamGateway(self.Session)
        with patch("app.services.team.team_service.ensure_access_token", AsyncMock(return_value="offline-token")), \
                patch("app.services.team.team_service.chatgpt_service.send_invite", AsyncMock(return_value={
                    "success": True, "data": {"account_invites": [{"email_address": "gateway@example.com",
                        "status": "pending", "seat_type": "prolite"}]}})) as invite, \
                patch.object(gateway, "inspect", AsyncMock(return_value={
                    "success": True, "complete": True, "present": True, "status": "invited",
                    "account_id": "offline-team-account", "seat_type": "premium",
                })) as inspect:
            self.assertTrue((await gateway.invite(1, "gateway@example.com", "premium"))["success"])
            self.assertFalse((await gateway.invite(1, "gateway@example.com", "standard"))["success"])
            self.assertEqual(invite.await_count, 1)
            self.assertEqual(invite.call_args.kwargs["seat_type"], "prolite")
            inspect.assert_awaited_once()

    async def test_issued_order_card_cannot_be_edited_into_unfunded_multiple_bindings(self):
        await self.ordered_product()
        _, cards = await self.purchase()
        async with self.Session() as db:
            card = await db.get(RedemptionCode, cards[0].id)
            with self.assertRaises(ValueError):
                await self.service.edit(db, card, max_bindings=2)
        self.assertEqual((await self.state(cards[0]))[0].max_bindings, 1)
        self.assertEqual(await self.inventory(), (0, 1))
        legacy = await fixtures.warranty_fixtures.MultiAccountWarrantyTests.card(self, max_bindings=1)
        async with self.Session() as db:
            await self.service.edit(db, await db.get(RedemptionCode, legacy.id), max_bindings=2)
        self.assertEqual((await self.state(legacy))[0].max_bindings, 2)
