import json
import sqlite3
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.db_migrations import _ensure_team_warranty_seat_schema
from app.models import MemberIdentity, RedemptionCode, Team, TeamSeatPool
from app.register import models as register_models  # noqa: F401
from app.services.seat_inventory import SeatInventoryService, SeatInventoryError
from app.services.team import TeamService
from app.utils.time_utils import get_now
from app.utils.warranty_seats import team_warranty_enabled, set_team_warranty_fields, warranty_seat_enabled_clause


class WarrantySeatMigrationTests(unittest.TestCase):
    def test_nullable_migration_preserves_legacy_routing_and_is_idempotent(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("CREATE TABLE teams(id INTEGER PRIMARY KEY,warranty_seat_enabled BOOLEAN);"
                             "INSERT INTO teams VALUES(1,0),(2,1);")
            applied = []
            _ensure_team_warranty_seat_schema(db.cursor(), applied)
            self.assertEqual(db.execute("SELECT * FROM teams ORDER BY id").fetchall(),
                             [(1, 0, None, None), (2, 1, None, None)])
            self.assertEqual(len(applied), 2)
            db.execute("UPDATE teams SET warranty_standard_enabled=0,warranty_premium_enabled=1 WHERE id=2")
            _ensure_team_warranty_seat_schema(db.cursor(), applied)
            self.assertEqual(len(applied), 2)
            self.assertEqual(db.execute("SELECT * FROM teams WHERE id=2").fetchone(), (2, 1, 0, 1))


class WarrantySeatRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = TeamService()

    async def asyncTearDown(self):
        await self.engine.dispose()

    def team(self, team_id=1, **changes):
        values = dict(id=team_id, email=f"owner{team_id}@example.com", access_token_encrypted="x",
                      account_id=f"workspace-{team_id}", pool_type="normal", status="active",
                      current_members=1, reserved_members=0, max_members=4, warranty_seat_enabled=True,
                      warranty_standard_enabled=False, warranty_premium_enabled=True)
        values.update(changes)
        return Team(**values)

    async def seed(self, db, team=None):
        team = team or self.team()
        db.add_all([team, TeamSeatPool(team_id=team.id, seat_type="premium", enabled=True,
                    manual_limit=4, remote_member_count=1, reserved_count=0, limit_source="manual")])
        await db.commit()
        return team

    async def test_same_team_routes_standard_to_normal_and_premium_to_warranty(self):
        async with self.Session() as db:
            team = await self.seed(db)
            for seat, required, expected in [("standard", False, [1]), ("standard", True, []),
                                             ("premium", True, [1]), ("premium", False, [])]:
                result = await self.service.get_available_teams(db, warranty_required=required, seat_type=seat)
                self.assertTrue(result["success"])
                self.assertEqual([row["id"] for row in result["teams"]], expected)
            standard = await self.service.reserve_seat_if_available(1, db, warranty_required=False)
            self.assertTrue(standard["success"])
            premium = await self.service.reserve_premium_seat_if_available(1, db, warranty_required=False)
            self.assertFalse(premium["success"])
            premium = await self.service.reserve_premium_seat_if_available(1, db, warranty_required=True)
            self.assertTrue(premium["success"])

    async def test_premium_availability_accounts_for_local_reservations(self):
        async with self.Session() as db:
            details = {
                "default": {"paid": 4, "available": 4, "joined": 0, "pending_invites": 0,
                             "occupied": 0, "operational_available": 4},
                "prolite": {"paid": 2, "available": 2, "joined": 0, "pending_invites": 0,
                             "occupied": 0, "operational_available": 2},
            }
            team = self.team(remote_seat_capacity=json.dumps(details), current_members=0)
            pool = TeamSeatPool(team_id=team.id, seat_type="premium", enabled=True,
                                manual_limit=2, remote_member_count=0, reserved_count=2,
                                limit_source="official")
            db.add_all([team, pool])
            await db.commit()

            # Two locally held seats consume the two operational seats.  The
            # candidate list and the atomic reservation must agree.
            stored_pool = await db.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == team.id))
            self.assertEqual(self.service._premium_seat_availability(team, stored_pool)["remaining"], 0)
            result = await self.service.reserve_premium_seat_if_available(team.id, db)
            self.assertFalse(result["success"])
            self.assertEqual((await db.get(TeamSeatPool, pool.id)).reserved_count, 2)

            # Releasing one local hold exposes exactly one seat, which can be
            # reserved once and no more.
            stored_pool.reserved_count = 1
            await db.commit()
            result = await self.service.reserve_premium_seat_if_available(team.id, db)
            self.assertTrue(result["success"])
            self.assertEqual((await db.get(TeamSeatPool, pool.id)).reserved_count, 2)

    async def test_official_premium_inventory_ignores_stale_zero_manual_cache(self):
        async with self.Session() as db:
            details = {
                "default": {"paid": 4, "available": 4, "joined": 0,
                            "pending_invites": 0, "occupied": 0,
                            "operational_available": 4},
                "prolite": {"paid": 2, "available": 2, "joined": 0,
                            "pending_invites": 0, "occupied": 0,
                            "operational_available": 2},
            }
            team = self.team(
                remote_seat_capacity=json.dumps(details),
                current_members=0,
            )
            pool = TeamSeatPool(
                team_id=team.id,
                seat_type="premium",
                enabled=True,
                manual_limit=0,
                remote_member_count=0,
                reserved_count=0,
                limit_source="official",
            )
            db.add_all([team, pool])
            await db.commit()

            listed = await self.service.get_available_teams(db, seat_type="premium")
            self.assertEqual([item["id"] for item in listed["teams"]], [team.id])
            self.assertTrue(
                self.service._premium_seat_availability(team, pool)["available"]
            )
            reserved = await self.service.reserve_premium_seat_if_available(team.id, db)
            self.assertTrue(reserved["success"], reserved)
            self.assertEqual((await db.get(TeamSeatPool, pool.id)).reserved_count, 1)

    async def test_order_reservations_use_the_requested_seat_route(self):
        async with self.Session() as db:
            await self.seed(db)
            inventory = SeatInventoryService()
            for number, seat, required in [(1, "standard", False), (2, "premium", True)]:
                code = RedemptionCode(id=number, code=f"synthetic-{number}", status="unused", seat_type=seat)
                db.add(code)
                await db.flush()
                reservation = await inventory.reserve_for_allocation(db, product_id=1, agent_id=1,
                    order_item_id=number, allocation=SimpleNamespace(id=number), redemption_code=code,
                    warranty_required=required, seat_type=seat, available_at=get_now(),
                    expires_at=get_now() + timedelta(days=1))
                self.assertEqual(reservation.team_id, 1)
            with self.assertRaises(SeatInventoryError):
                await inventory.reserve_for_allocation(db, product_id=1, agent_id=1, order_item_id=3,
                    allocation=SimpleNamespace(id=3), redemption_code=code, warranty_required=False,
                    seat_type="premium", available_at=get_now(), expires_at=get_now() + timedelta(days=1))

    async def test_order_premium_reservation_uses_official_limit_not_stale_zero(self):
        async with self.Session() as db:
            await self.seed(db, self.team(remote_seat_capacity=json.dumps({
                "prolite": {"paid": 2, "available": 2, "occupied": 0, "operational_available": 2}})))
            pool = await db.scalar(select(TeamSeatPool))
            pool.manual_limit, pool.limit_source, pool.remote_member_count = 0, "official", 0
            code = RedemptionCode(id=91, code="SYNTHETIC-OFFICIAL-LIMIT", status="unused", seat_type="premium")
            db.add(code)
            await db.commit()
            reservation = await SeatInventoryService().reserve_for_allocation(
                db, product_id=1, agent_id=1, order_item_id=91,
                allocation=SimpleNamespace(id=91), redemption_code=code, warranty_required=True,
                seat_type="premium", available_at=get_now(), expires_at=get_now()+timedelta(days=1))
            self.assertEqual(reservation.team_id, 1)
            self.assertEqual(await db.scalar(select(TeamSeatPool.reserved_count)), 1)

    async def test_atomic_provider_limit_rejects_stale_cached_reservation_count(self):
        async with self.Session() as db:
            team = await self.seed(db, self.team(current_members=0, remote_seat_capacity=json.dumps({
                "prolite": {"paid": 10, "available": 2, "occupied": 0, "operational_available": 2},
            })))
            pool = await db.scalar(select(TeamSeatPool))
            pool.manual_limit, pool.remote_member_count = 10, 0
            await db.commit()
            # Simulate another reservation writer while this session retains
            # its older ORM object. A Python precheck alone would overbook.
            await db.execute(update(TeamSeatPool).values(reserved_count=2).execution_options(synchronize_session=False))
            await db.commit()
            self.assertEqual(pool.reserved_count, 0)
            result = await self.service.reserve_premium_seat_if_available(team.id, db, warranty_required=True)
            self.assertFalse(result["success"])
            self.assertEqual(await db.scalar(select(TeamSeatPool.reserved_count)), 2)

    async def test_order_reservation_consumes_last_official_seat_only_once(self):
        async with self.Session() as db:
            await self.seed(db, self.team(current_members=0, remote_seat_capacity=json.dumps({
                "prolite": {"paid": 10, "available": 2, "occupied": 0, "operational_available": 2},
            })))
            pool = await db.scalar(select(TeamSeatPool))
            pool.manual_limit, pool.remote_member_count, pool.reserved_count = 10, 0, 1
            code = RedemptionCode(id=90, code="SYNTHETIC-LAST-PREMIUM", status="unused", seat_type="premium")
            db.add(code)
            await db.commit()
            inventory = SeatInventoryService()
            args = dict(product_id=1, agent_id=1, order_item_id=90,
                allocation=SimpleNamespace(id=90), redemption_code=code, warranty_required=True,
                seat_type="premium", available_at=get_now(), expires_at=get_now() + timedelta(days=1))
            await inventory.reserve_for_allocation(db, **args)
            self.assertEqual(await db.scalar(select(TeamSeatPool.reserved_count)), 2)
            with self.assertRaises(SeatInventoryError):
                await inventory.reserve_for_allocation(db, **args)

    async def test_public_summary_splits_one_team_by_seat_type(self):
        async with self.Session() as db:
            await self.seed(db)
            overview = await self.service.get_public_seat_overview(db)
            self.assertEqual(overview["summary"]["normal"]["sellable"], 3)
            self.assertEqual(overview["summary"]["warranty"]["sellable"], 0)
            self.assertEqual(overview["summary"]["premium"]["sellable"], 0)
            self.assertEqual(overview["summary"]["premium_warranty"]["sellable"], 3)

    async def test_normal_member_read_retains_official_id_when_email_is_hidden(self):
        members = [
            {"id": "user-visible", "email": "member@example.com", "name": "Member", "seat_type": "prolite", "role": "standard-user"},
            {"id": "user-hidden", "email": None, "name": "Hidden", "seat_type": "prolite", "role": "standard-user"},
        ]
        async with self.Session() as db:
            await self.seed(db)
            with patch.object(self.service, "ensure_access_token", new=AsyncMock(return_value="synthetic")), \
                 patch.object(self.service.chatgpt_service, "get_members", new=AsyncMock(return_value={"success": True, "members": members, "total": 2})), \
                 patch.object(self.service.chatgpt_service, "get_invites", new=AsyncMock(return_value={"success": True, "items": [], "total": 0})):
                result = await self.service.get_team_members(1, db)
                self.assertTrue(result["success"])
            rows = list((await db.scalars(select(MemberIdentity))).all())
            self.assertEqual([(row.user_id, row.email, row.evidence_type) for row in rows],
                             [("user-visible", "member@example.com", "official_email"),
                              ("user-hidden", None, "official_member_id")])

    async def test_legacy_defaults_and_partial_updates_preserve_other_seat(self):
        async with self.Session() as db:
            for number, enabled in [(1, True), (2, False)]:
                team = self.team(number, warranty_seat_enabled=enabled,
                                 warranty_standard_enabled=None, warranty_premium_enabled=None)
                db.add(team)
            await db.commit()
            for seat in ("standard", "premium"):
                ids = list((await db.scalars(select(Team.id).where(warranty_seat_enabled_clause(seat)))).all())
                self.assertEqual(ids, [1])
            team = await db.get(Team, 2)
            set_team_warranty_fields(team, premium=True)
            self.assertFalse(team_warranty_enabled(team, "standard"))
            self.assertTrue(team_warranty_enabled(team, "premium"))
            result = await self.service.set_warranty_seat_enabled(1, False, db, seat_type="standard")
            self.assertFalse(result["warranty_standard_enabled"])
            self.assertTrue(result["warranty_premium_enabled"])
            result = await self.service.set_warranty_seat_enabled(1, False, db)
            self.assertFalse(result["warranty_standard_enabled"])
            self.assertFalse(result["warranty_premium_enabled"])
