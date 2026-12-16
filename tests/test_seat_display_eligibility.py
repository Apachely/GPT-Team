"""Admin remaining seats must respect the same workspace policy as public stock."""
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import CardProduct, Team, TeamSeatPool
import app.register.models  # Register foreign-key targets before creating the isolated schema.
from app.routes import agent_admin
from app.services.settings import settings_service
from app.services.team import TeamService


NOW = datetime(2026, 9, 11, 20)


def snapshot():
    def seats(paid, occupied):
        return {"paid": paid, "occupied": occupied, "joined": occupied,
                "pending_invites": 0, "available": paid - occupied,
                "operational_available": paid - occupied}
    return json.dumps({"default": seats(2, 1), "prolite": seats(5, 1),
                       "_sync": {"status": "synced", "last_success_at": "2026-09-11T20:00:00+08:00"}})


def team(**overrides):
    return SimpleNamespace(**{"status": "active", "expires_at": NOW + timedelta(days=1),
                              "remote_seat_capacity": snapshot(), "current_members": 1,
                              "max_members": 2, **overrides})


def pool(**overrides):
    return SimpleNamespace(**{"enabled": True, "manual_limit": 5,
                              "remote_member_count": 1, "reserved_count": 0,
                              "limit_source": "manual", **overrides})


class SeatEligibilityTests(unittest.TestCase):
    def setUp(self):
        clock = patch("app.services.team.get_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def test_eligible_full_or_active_workspace_keeps_provider_remaining(self):
        for status in ("active", "full"):
            for expiry in (None, NOW, NOW + timedelta(days=1)):
                with self.subTest(status=status, expiry=expiry):
                    row = team(status=status, expires_at=expiry)
                    self.assertEqual(TeamService._standard_seat_availability(row)["remaining"], 1)
                    self.assertEqual(TeamService._premium_seat_availability(row, pool())["remaining"], 4)

    def test_ineligible_workspace_retains_snapshot_but_has_no_available_seats(self):
        for status in ("expired", "error", "banned", "delinquent", "deactivated", "deleted"):
            row = team(status=status)
            original = row.remote_seat_capacity
            for availability in (TeamService._standard_seat_availability(row),
                                 TeamService._premium_seat_availability(row, pool())):
                self.assertFalse(availability["available"])
                self.assertEqual(availability["remaining"], 0)
                self.assertEqual(availability["label"], "暂不可用")
            self.assertEqual(TeamService._seat_inventory_values(row, "prolite", pool())["occupied"], 1)
            self.assertEqual(row.remote_seat_capacity, original)

    def test_credential_failure_is_not_reported_as_subscription_expiry(self):
        details = json.loads(snapshot())
        details["_sync"].update(status="failed", error_code="CREDENTIAL_REFRESH_FAILED")
        row = team(status="expired", remote_seat_capacity=json.dumps(details))
        value = TeamService._premium_seat_availability(row, pool())
        self.assertEqual(value["label"], "暂不可用")
        self.assertIn("凭据刷新失败", value["reason"])
        row.expires_at = NOW - timedelta(seconds=1)
        self.assertEqual(TeamService._standard_seat_availability(row)["label"], "已过期")

    def test_premium_disabled_manual_limit_and_upstream_full_have_distinct_reasons(self):
        row = team()
        for disabled in (None, pool(enabled=False)):
            self.assertEqual(TeamService._premium_seat_availability(row, disabled)["label"], "未启用")
        self.assertEqual(TeamService._premium_seat_availability(row, pool(manual_limit=1))["label"], "手动限额")
        details = json.loads(row.remote_seat_capacity)
        details["prolite"].update(available=0, operational_available=0)
        row.remote_seat_capacity = json.dumps(details)
        self.assertEqual(TeamService._premium_seat_availability(row, pool(manual_limit=1))["label"], "已满")

    def test_manual_standard_limit_and_admin_disable_are_persistent_policies(self):
        limited = team(standard_seat_limit=1, standard_seat_limit_source="manual")
        self.assertEqual(
            TeamService._standard_seat_availability(limited),
            {"available": False, "remaining": 0, "label": "手动限额", "reason": "标准席位手动限额已用尽，当前不可分配"},
        )

        disabled = team(
            redemption_enabled=False,
            redemption_disabled_reason="邀请冷却，管理员暂停兑换",
        )
        self.assertEqual(TeamService._standard_seat_availability(disabled)["label"], "兑换已关闭")
        self.assertEqual(TeamService._premium_seat_availability(disabled, pool())["label"], "兑换已关闭")


class SeatSummaryConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_status_with_official_standard_room_is_routable(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with session_factory() as db:
                row = Team(
                    id=1,
                    email="full-but-available@example.test",
                    account_id="full-but-available",
                    access_token_encrypted="fixture",
                    status="full",
                    pool_type="normal",
                    current_members=2,
                    reserved_members=0,
                    max_members=2,
                    remote_seat_capacity=snapshot(),
                    warranty_seat_enabled=False,
                )
                db.add(row)
                await db.commit()

                from app.services.redeem_flow import RedeemFlowService

                selected = await RedeemFlowService().select_team_auto(db)
                self.assertTrue(selected["success"])
                self.assertEqual(selected["team_id"], 1)

                reserved = await TeamService().reserve_seat_if_available(1, db)
                self.assertTrue(reserved["success"])
                self.assertEqual(reserved["team"].current_members, 2)
                self.assertEqual(reserved["team"].max_members, 2)
        finally:
            await engine.dispose()

    async def test_standard_provider_full_is_not_routable_even_when_status_is_active(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with session_factory() as db:
                details = json.loads(snapshot())
                details["default"].update(available=0, operational_available=0, occupied=2)
                row = Team(
                    id=1,
                    email="standard-full@example.test",
                    account_id="standard-full",
                    access_token_encrypted="fixture",
                    status="active",
                    pool_type="normal",
                    current_members=2,
                    reserved_members=0,
                    max_members=2,
                    remote_seat_capacity=json.dumps(details),
                    warranty_seat_enabled=False,
                )
                db.add(row)
                await db.commit()

                from app.services.redeem_flow import RedeemFlowService

                selected = await RedeemFlowService().select_team_auto(db)
                self.assertFalse(selected["success"])
                self.assertEqual(selected["error_code"], "NO_ELIGIBLE_TEAM")
                available = await TeamService().get_available_teams(db)
                self.assertEqual(available["teams"], [])
        finally:
            await engine.dispose()

    async def test_premium_allocation_rejects_official_full_and_reserved_remaining(self):
        from app.services.redeem_flow import RedeemFlowService
        from app.services.seat_inventory import SeatInventoryError, seat_inventory_service
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with session_factory() as db:
                details = json.loads(snapshot())
                details["prolite"].update(available=0, operational_available=0)
                row = Team(id=1, email="full@example.test", account_id="full", access_token_encrypted="fixture",
                           status="active", pool_type="normal", current_members=1, max_members=2,
                           remote_seat_capacity=json.dumps(details), warranty_seat_enabled=False)
                premium = TeamSeatPool(team_id=1, seat_type="premium", enabled=True, manual_limit=20,
                                       remote_member_count=1, reserved_count=0)
                db.add_all([row, premium])
                await db.commit()
                self.assertFalse((await RedeemFlowService().select_team_auto(db, seat_type="premium"))["success"])
                with self.assertRaises(SeatInventoryError):
                    await seat_inventory_service.reserve_for_allocation(
                        db, product_id=1, agent_id=1, order_item_id=1,
                        allocation=SimpleNamespace(id=1), redemption_code=SimpleNamespace(id=1),
                        warranty_required=False, seat_type="premium", available_at=NOW, expires_at=NOW)
                self.assertEqual(premium.reserved_count, 0)
                details["prolite"].update(available=2, operational_available=2)
                row.remote_seat_capacity = json.dumps(details)
                premium.reserved_count = 2
                await db.commit()
                self.assertFalse((await RedeemFlowService().select_team_auto(db, seat_type="premium"))["success"])
                premium.reserved_count = 1
                await db.commit()
                self.assertEqual((await RedeemFlowService().select_team_auto(db, seat_type="premium"))["team_id"], 1)
        finally:
            await engine.dispose()

    async def test_public_summary_matches_admin_remaining_with_expired_and_failed_rows(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        settings_service.clear_cache()
        try:
            async with engine.begin() as db:
                await db.run_sync(Base.metadata.create_all)
            async with session_factory() as db:
                rows = []
                for i, (status, expiry) in enumerate((
                    ("full", NOW + timedelta(days=1)),
                    ("expired", NOW + timedelta(days=1)),
                    ("error", NOW + timedelta(days=1)),
                    ("active", NOW - timedelta(seconds=1)),
                ), start=1):
                    row = Team(id=i, email=f"fixture-{i}@example.test", account_id=f"fixture-{i}",
                               access_token_encrypted="fixture", status=status, expires_at=expiry,
                               pool_type="normal", remote_seat_capacity=snapshot(), current_members=1,
                               max_members=2, reserved_members=0, warranty_seat_enabled=False)
                    premium = TeamSeatPool(seat_type="premium", enabled=True, manual_limit=5,
                                           remote_member_count=1, reserved_count=0, limit_source="official")
                    row.seat_pools.append(premium)
                    rows.append((row, premium))
                    db.add(row)
                await db.commit()
                with patch("app.services.team.get_now", return_value=NOW):
                    overview = await TeamService().get_public_seat_overview(db)
                    standard = sum(TeamService._standard_seat_availability(row)["remaining"] for row, _ in rows)
                    premium = sum(TeamService._premium_seat_availability(row, seat_pool)["remaining"] for row, seat_pool in rows)
                self.assertEqual(standard, 1)
                self.assertEqual(premium, 4)
                self.assertEqual(overview["standard_available_seats"], standard)
                self.assertEqual(overview["premium_available_seats"], premium)
        finally:
            settings_service.clear_cache()
            await engine.dispose()

    async def test_card_product_inventory_uses_each_shared_sellable_bucket(self):
        products = [CardProduct(id=i, sku=f"fixture-{i}", name=f"fixture-{i}",
                                seat_type=kind, has_warranty=warranty, standard_price=100,
                                status="active")
                    for i, (kind, warranty) in enumerate((
                        ("standard", False), ("standard", True), ("premium", False), ("premium", True)), start=1)]
        result = MagicMock()
        result.scalars.return_value.all.return_value = products
        count = MagicMock()
        count.scalar_one.return_value = 0
        sales = MagicMock()
        sales.all.return_value = []
        db = SimpleNamespace(execute=AsyncMock(side_effect=[result, sales, count, count]))
        summary = {key: {"available": 20, "sellable": value}
                   for key, value in zip(("normal", "warranty", "premium", "premium_warranty"), (1, 2, 3, 4))}
        request = SimpleNamespace(headers={"accept": "application/json"})
        with patch.object(agent_admin.seat_inventory_service, "overview", AsyncMock(return_value={"summary": summary})):
            response = await agent_admin.list_card_products(request, q=None, product_status=None, db=db, principal={})
        items = json.loads(response.body)["items"]
        self.assertEqual([item["available_seats"] for item in items], [1, 2, 3, 4])
        self.assertEqual([item["sellable_inventory"] for item in items], [1, 2, 3, 4])
        self.assertEqual([item["available_seats_label"] for item in items],
                         ["当前可兑换席位"] * 4)


if __name__ == "__main__":
    unittest.main()
