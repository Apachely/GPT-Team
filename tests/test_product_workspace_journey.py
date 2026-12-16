"""Purchased workspace scopes through real HTTP redemption and replacement routes.

Only the upstream membership gateway is simulated. Cards, wallet transactions,
confirmations, operations, bindings and seat holds use disposable SQLite.
"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

import test_agent_multi_account_commerce as commerce_fixtures
import test_multi_account_warranty as warranty_fixtures
from redemption_fixtures import verify_card
from test_seat_display_eligibility import snapshot
from app.database import get_db
from app.models import AgentWallet, CardProduct, Team, TeamSeatPool, WarrantyOperation, WarrantySeatHold
from app.routes import redeem
from app.services import multi_account_warranty, request_limits


class ScopedMembershipGateway(warranty_fixtures.OfflineMembershipGateway):
    async def inspect(self, team_id, email):
        result = await super().inspect(team_id, email)
        result["account_id"] = "offline-team-account" if team_id == 1 else f"offline-team-{team_id}"
        return result


class ProductWorkspaceJourneyTests(unittest.IsolatedAsyncioTestCase):
    new_service = commerce_fixtures.AgentMultiAccountCommerceTests.new_service
    _account = staticmethod(commerce_fixtures.AgentMultiAccountCommerceTests._account)
    _seed_product_and_agents = commerce_fixtures.AgentMultiAccountCommerceTests._seed_product_and_agents
    product = commerce_fixtures.AgentMultiAccountCommerceTests.product
    purchase = commerce_fixtures.AgentMultiAccountCommerceTests.purchase
    state = commerce_fixtures.AgentMultiAccountCommerceTests.state
    active_bindings = commerce_fixtures.AgentMultiAccountCommerceTests.active_bindings

    async def asyncSetUp(self):
        await commerce_fixtures.AgentMultiAccountCommerceTests.asyncSetUp(self)
        await self.service.shutdown()
        self.gateway = ScopedMembershipGateway()
        self.service = self.new_service()
        async with self.Session() as db:
            db.add(Team(
                id=2, email="scope-owner@example.com", access_token_encrypted="offline-fixture",
                account_id="offline-team-2", team_name="Scoped fixture", status="active",
                pool_type="normal", warranty_seat_enabled=True, current_members=1,
                reserved_members=0, max_members=20, remote_seat_capacity=snapshot(),
            ))
            (await db.get(Team, 1)).remote_seat_capacity = snapshot()
            for team_id in (1, 2):
                db.add(TeamSeatPool(team_id=team_id, seat_type="premium", enabled=True,
                    manual_limit=5, remote_member_count=0, reserved_count=0, limit_source="manual"))
            await db.commit()
        request_limits._windows.clear()
        self.patches = [
            patch.object(multi_account_warranty, "multi_account_warranty_service", self.service),
            patch("app.routes.multi_account_warranty.service", self.service),
            patch.object(redeem, "_enforce_turnstile", AsyncMock()),
        ]
        for item in self.patches:
            item.start()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="offline-workspace-journey")
        self.app.include_router(redeem.router)

        async def database():
            async with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = database
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("198.51.100.49", 1234)),
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()
        request_limits._windows.clear()
        await commerce_fixtures.AgentMultiAccountCommerceTests.asyncTearDown(self)

    async def prepare(self, card, email, old_binding_id=None):
        verified = await verify_card(self.client, self.Session, card.code)
        self.assertEqual(verified.status_code, 200, verified.text)
        token = verified.json()["warranty_session_token"]
        response = await self.client.post("/redeem/warranty/confirmation", json={
            "warranty_session_token": token, "email": email, "old_binding_id": old_binding_id,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return {"warranty_session_token": token,
                "confirmation_token": response.json()["confirmation_token"], "accepted": True}

    async def confirm(self, body):
        response = await self.client.post("/redeem/warranty/confirm", json=body)
        self.assertIn(response.status_code, (200, 202), response.text)
        return response.json()

    async def complete(self, submitted, status="completed"):
        await self.service.process(submitted["operation_id"])
        response = await self.client.get("/redeem/warranty/operations/" + submitted["operation_token"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], status, response.text)
        return response.json()

    async def redeem_http(self, card, email, old_binding_id=None, status="completed"):
        submitted = await self.confirm(await self.prepare(card, email, old_binding_id))
        return await self.complete(submitted, status)

    async def assert_no_pending_holds(self):
        async with self.Session() as db:
            self.assertTrue(all(value == 0 for value in await db.scalars(select(Team.reserved_members))))
            self.assertTrue(all(value == 0 for value in await db.scalars(select(TeamSeatPool.reserved_count))))
            holds = await db.execute(select(WarrantySeatHold.state, WarrantyOperation.status).join(
                WarrantyOperation, WarrantyOperation.id == WarrantySeatHold.operation_id))
            for state, status in holds:
                self.assertIn(status, ("completed", "failed"))
                self.assertEqual(state, "consumed" if status == "completed" else "released")

    async def scoped_purchase(self, **changes):
        await self.product(workspace_policy_json='{"team_ids":[2]}', **changes)
        _, cards = await self.purchase()
        self.assertEqual(json.loads(cards[0].workspace_policy_json), {"team_ids": [2]})
        return cards[0]

    async def assert_snapshot_journey(self, seat_type):
        card = await self.scoped_purchase(seat_type=seat_type)
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).workspace_policy_json = '{"team_ids":[1]}'
            await db.commit()
        await self.redeem_http(card, "first@example.com")
        old = (await self.active_bindings(card))[0]
        before, _ = await self.state(card)
        self.assertEqual((old.team_id, old.seat_type), (2, seat_type))
        await self.redeem_http(card, "replacement@example.com", old.id)
        after, _ = await self.state(card)
        self.assertEqual((after.used_redemptions, after.reserved_redemptions), (2, 0))
        self.assertEqual(after.warranty_deadline, before.warranty_deadline)
        self.assertEqual([(row.team_id, row.email) for row in await self.active_bindings(card)],
                         [(2, "replacement@example.com")])
        self.assertEqual(self.gateway.removals, [(2, "first@example.com")])
        self.assertEqual(self.gateway.invites, [
            (2, "first@example.com", seat_type), (2, "replacement@example.com", seat_type),
        ])
        _, fresh = await self.purchase()
        self.assertEqual(json.loads(fresh[0].workspace_policy_json), {"team_ids": [1]})
        async with self.Session() as db:
            wallet_before = await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2))
        await self.redeem_http(fresh[0], "fresh@example.com")
        self.assertEqual(self.gateway.invites[-1], (1, "fresh@example.com", seat_type))
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), wallet_before)
        await self.assert_no_pending_holds()

    async def test_standard_purchase_redeem_replace_and_product_edit_preserve_scope(self):
        await self.assert_snapshot_journey("standard")

    async def test_premium_purchase_redeem_replace_and_product_edit_preserve_scope(self):
        await self.assert_snapshot_journey("premium")

    async def test_unavailable_scoped_team_never_falls_back_to_other_team(self):
        card = await self.scoped_purchase()
        async with self.Session() as db:
            (await db.get(Team, 2)).status = "banned"
            await db.commit()
        await self.redeem_http(card, "blocked@example.com", status="failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertIsNone(current.warranty_started_at)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])
        await self.assert_no_pending_holds()

    async def test_unavailable_scoped_team_preserves_old_binding_during_replacement(self):
        card = await self.scoped_purchase()
        await self.redeem_http(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        async with self.Session() as db:
            (await db.get(Team, 2)).status = "banned"
            await db.commit()
        await self.redeem_http(card, "new@example.com", old.id, status="failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual([(row.id, row.email) for row in await self.active_bindings(card)], [(old.id, old.email)])
        self.assertEqual(self.gateway.invites, [(2, old.email, "standard")])
        self.assertEqual(self.gateway.removals, [])
        await self.assert_no_pending_holds()

    async def test_rejected_old_removal_preserves_entitlement_and_replacement_count(self):
        card = await self.scoped_purchase()
        await self.redeem_http(card, "old@example.com")
        old = (await self.active_bindings(card))[0]
        self.gateway.remove_result = {"success": False, "uncertain": False, "status_code": 403,
                                      "error": "offline removal rejection"}
        await self.redeem_http(card, "new@example.com", old.id, status="failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual([(row.id, row.email) for row in await self.active_bindings(card)], [(old.id, old.email)])
        self.assertEqual(self.gateway.invites, [(2, old.email, "standard")])
        self.assertIn((2, old.email), self.gateway.members)
        await self.assert_no_pending_holds()

    async def test_rejected_initial_invite_does_not_start_clock_or_consume_use(self):
        card = await self.scoped_purchase()
        self.gateway.invite_result = {"success": False, "uncertain": False, "status_code": 400,
                                      "error": "offline invitation rejection"}
        await self.redeem_http(card, "rejected@example.com", status="failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertIsNone(current.warranty_started_at)
        self.assertEqual(self.gateway.invites, [(2, "rejected@example.com", "standard")])
        self.assertFalse(await self.active_bindings(card))
        await self.assert_no_pending_holds()

    async def test_concurrent_duplicate_http_confirmation_invites_and_counts_once(self):
        card = await self.scoped_purchase()
        body = await self.prepare(card, "duplicate@example.com")
        first, retry = await asyncio.gather(self.confirm(body), self.confirm(body))
        self.assertEqual(first["operation_id"], retry["operation_id"])
        await self.complete(first)
        await self.complete(retry)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(self.gateway.invites, [(2, "duplicate@example.com", "standard")])
        await self.assert_no_pending_holds()

    async def test_resumed_operation_cannot_use_a_target_outside_card_snapshot(self):
        card = await self.scoped_purchase()
        submitted = await self.confirm(await self.prepare(card, "resumed@example.com"))
        async with self.Session() as db:
            (await db.get(WarrantyOperation, submitted["operation_id"])).team_id = 1
            await db.commit()
        await self.complete(submitted, "failed")
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        self.assertEqual(self.gateway.invites, [])
        await self.assert_no_pending_holds()
