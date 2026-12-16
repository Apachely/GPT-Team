import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import test_agent_commerce as fixtures
from test_seat_display_eligibility import snapshot
from app.database import Base
from app.models import AgentWallet, CardProduct, RedemptionCode, Team, TeamSeatPool
from app.services.agent_commerce import AgentCommerceService
from app.services.product_inventory import (
    normalize_workspace_policy, allowed_team_ids, workspace_policy_from_code,
    manual_inventory_remaining, product_sellable_inventory,
)
from app.services.redeem_flow import RedeemFlowService
from app.services.redemption import RedemptionService
from app.services.team import TeamService


class WorkspacePolicyTests(unittest.TestCase):
    def test_default_deduplication_and_fail_closed(self):
        for raw in (None, "", {}, {"team_ids": []}):
            self.assertIsNone(allowed_team_ids(normalize_workspace_policy(raw)))
        self.assertEqual(normalize_workspace_policy({"team_ids": [2, "1", 2], "other": 3}),
                         {"team_ids": [1, 2], "other": 3})
        for raw in ('{', [], {"team_ids": [True]}, {"team_ids": [-1]}, {"team_ids": [1.2]}):
            with self.assertRaises(ValueError):
                normalize_workspace_policy(raw)
        self.assertEqual(allowed_team_ids(workspace_policy_from_code(SimpleNamespace(workspace_policy_json="{"))), [])


class ProductInventoryTests(unittest.IsolatedAsyncioTestCase):
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp.name) / 'stock.db'}",
                                         connect_args={"timeout": 30})
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.service = AgentCommerceService(hmac_secret=b"inventory-fixture")
        async with self.Session() as db:
            await self._seed_product_and_agents(db)
            product = await db.get(CardProduct, 1)
            product.sellable_inventory_mode = "manual"
            product.sellable_inventory_limit = 2
            product.workspace_policy_json = '{"team_ids":[2]}'
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temp.cleanup()

    async def purchase(self, key, quantity=1):
        async with self.Session() as db:
            return await self.service.purchase_and_generate_codes(db, agent_id=2, product_id=1,
                quantity=quantity, idempotency_key=key)

    async def test_manual_cap_idempotency_and_refund_restore(self):
        first = await self.purchase("first", 2)
        self.assertTrue(first["success"], first)
        retry = await self.purchase("first", 2)
        self.assertTrue(retry["idempotent"])
        denied = await self.purchase("excess")
        self.assertEqual(denied["error_code"], "SELLABLE_INVENTORY_UNAVAILABLE")
        async with self.Session() as db:
            self.assertEqual((await db.scalar(select(AgentWallet))).balance, 800)
            self.assertEqual(await manual_inventory_remaining(db, await db.get(CardProduct, 1)), 0)
        async with self.Session() as db:
            refund = await self.service.admin_refund_order(db, order_id=first["order"].id)
            self.assertTrue(refund["success"], refund)
        async with self.Session() as db:
            self.assertEqual(await manual_inventory_remaining(db, await db.get(CardProduct, 1)), 2)

    async def test_two_concurrent_buyers_cannot_exceed_manual_limit(self):
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).sellable_inventory_limit = 1
            db.add_all([self._account(3), AgentWallet(agent_id=3, balance=1000)])
            await db.commit()
        async def buy(agent):
            async with self.Session() as db:
                return await self.service.purchase_and_generate_codes(db, agent_id=agent, product_id=1,
                    quantity=1, idempotency_key=f"buyer-{agent}")
        results = await asyncio.gather(buy(2), buy(3))
        self.assertEqual(sum(result["success"] for result in results), 1, results)
        async with self.Session() as db:
            self.assertEqual(sum((await db.scalars(select(AgentWallet.balance))).all()), 1900)

    async def test_queue_reserves_sale_cap_without_issuing_cards(self):
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).sale_mode = "reservation"
            await db.commit()
        result = await self.purchase("queued", 2)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["codes"], [])
        self.assertEqual((await self.purchase("excess"))["error_code"], "SELLABLE_INVENTORY_UNAVAILABLE")

    async def test_issued_policy_is_snapshot_not_current_product(self):
        issued = await self.purchase("snapshot")
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).workspace_policy_json = '{"team_ids":[1]}'
            await db.commit()
            code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == issued["codes"][0]))
            self.assertEqual(json.loads(code.workspace_policy_json), {"team_ids": [2]})
            validated = await RedemptionService().validate_code(code.code, db)
            self.assertEqual(validated["redemption_code"]["allowed_team_ids"], [2])

    async def seed_teams(self):
        async with self.Session() as db:
            for team_id in (1, 2):
                db.add(Team(id=team_id, email=f"team{team_id}@example.test", account_id=f"team-{team_id}",
                    access_token_encrypted="fixture", status="active", pool_type="normal", current_members=1,
                    max_members=2, remote_seat_capacity=snapshot(), warranty_seat_enabled=False))
                db.add(TeamSeatPool(team_id=team_id, seat_type="premium", enabled=True, manual_limit=5,
                    remote_member_count=1, reserved_count=0, limit_source="manual"))
            await db.commit()

    async def test_standard_and_premium_auto_selection_and_direct_rejection(self):
        await self.seed_teams()
        flow = RedeemFlowService()
        async with self.Session() as db:
            for seat_type in ("standard", "premium"):
                selected = await flow.select_team_auto(db, seat_type=seat_type, allowed_team_ids=[2])
                self.assertEqual(selected["team_id"], 2, selected)
                denied = await flow.validate_team_for_dispatch(db, 1, seat_type=seat_type, allowed_team_ids=[2])
                self.assertFalse(denied["success"])
                empty = await flow.select_team_auto(db, seat_type=seat_type, allowed_team_ids=[])
                self.assertFalse(empty["success"])
            product = await db.get(CardProduct, 1)
            product.sellable_inventory_mode = "auto"
            self.assertEqual((await product_sellable_inventory(db, product))[0], 1)
            product.workspace_policy_json = None
            self.assertEqual((await product_sellable_inventory(db, product))[0], 2)

    async def test_order_reservation_uses_only_allowed_team(self):
        await self.seed_teams()
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode = "order"
            product.valid_hours_after_redeem = 24
            await db.commit()
        issued = await self.purchase("locked")
        self.assertTrue(issued["success"], issued)
        from app.models import SeatReservation
        async with self.Session() as db:
            reservation = await db.scalar(select(SeatReservation))
            self.assertEqual(reservation.team_id, 2)

    async def test_admin_invite_rejects_scope_before_claim(self):
        async with self.Session() as db:
            db.add(RedemptionCode(code="SCOPE-TEST", status="unused", pool_type="normal",
                workspace_policy_json='{"team_ids":[2]}'))
            await db.commit()
            with patch("app.services.redemption.redemption_service.validate_code",
                       AsyncMock(return_value={"success": True, "valid": True})):
                result = await TeamService()._prepare_admin_invite_code("SCOPE-TEST", db, team_id=1)
            self.assertFalse(result["success"])
            self.assertIsNone((await db.scalar(select(RedemptionCode))).redeeming_token)
