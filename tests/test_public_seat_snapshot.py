"""Offline regression tests for public seats and snapshot freshness."""
import copy
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

import test_public_seat_overview as fixtures
from app.models import RedemptionCode, SeatReservation, Team, TeamEmailMapping, TeamSeatPool
from app.services.team import TeamService
from app.services.team_seat_snapshot import BEIJING
from app.utils.time_utils import get_now


class PublicSeatSnapshotTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PublicSeatOverviewTests.asyncSetUp
    asyncTearDown = fixtures.PublicSeatOverviewTests.asyncTearDown

    @staticmethod
    def detail(paid, joined, pending=0, available=None, operational=None):
        occupied = joined + pending
        if available is None:
            available = max(0, paid - occupied)
        if operational is None:
            operational = max(0, min(available, paid - occupied))
        return {
            "paid": paid, "available": available, "joined": joined,
            "pending_invites": pending, "occupied": occupied,
            "operational_available": operational,
        }

    def snapshot(self, *, standard=None, premium=None, status="synced", age=15):
        return {
            "default": standard if standard is not None else self.detail(2, 2),
            "prolite": premium if premium is not None else self.detail(97, 96),
            "_sync": {
                "status": status,
                "last_success_at": (datetime.now(BEIJING) - timedelta(seconds=age)).isoformat(),
            },
        }

    async def add_team(self, session, team_id=1, *, snapshot=None, pool="enabled",
                       manual_limit=1000, **overrides):
        values = {
            "id": team_id, "email": f"snapshot-owner-{team_id}@example.com",
            "access_token_encrypted": "unused-offline-test-credential",
            "account_id": f"snapshot-workspace-{team_id}",
            "pool_type": "normal", "status": "active", "max_members": 1000,
            "current_members": 0, "reserved_members": 0,
            "remote_maximum_seats": 1000,
            "expires_at": get_now() + timedelta(days=1),
            "remote_seat_capacity": json.dumps(snapshot) if snapshot is not None else None,
        }
        values.update(overrides)
        team = Team(**values)
        session.add(team)
        if pool is not None:
            session.add(TeamSeatPool(
                team_id=team_id, seat_type="premium", provider_seat_type="prolite",
                enabled=pool == "enabled", manual_limit=manual_limit,
                remote_member_count=0, reserved_count=0, limit_source="manual",
            ))
        await session.commit()
        return team

    def assert_sync(self, overview, status, *, failed=0, stale=0, unverified=0,
                    expected_last=None):
        sync = overview["sync"]
        self.assertEqual(sync["status"], status)
        self.assertIs(sync["verified"], status == "synced")
        for name, expected in (("failed_teams", failed), ("stale_teams", stale),
                               ("unverified_teams", unverified)):
            self.assertIs(type(sync[name]), int)
            self.assertEqual(sync[name], expected)
        self.assertIn("last_success_at", sync)
        if expected_last is not None:
            self.assertTrue(sync["last_success_at"].endswith("+08:00"))
            self.assertEqual(datetime.fromisoformat(sync["last_success_at"]),
                             datetime.fromisoformat(expected_last))

    async def test_official_paid_capacity_prevents_legacy_thousand_seat_inflation(self):
        snapshot = self.snapshot()
        async with self.Session() as session:
            team = await self.add_team(session, snapshot=snapshot, reserved_members=9)
            pool = await session.scalar(select(TeamSeatPool))
            pool.reserved_count = 7
            await session.commit()

            overview = await TeamService().get_public_seat_overview(session)
            await session.refresh(team)
            await session.refresh(pool)

            self.assertEqual((team.max_members, team.reserved_members), (1000, 9))
            self.assertEqual((pool.manual_limit, pool.reserved_count), (1000, 7))
        self.assertEqual(overview["standard_available_seats"], 0)
        self.assertEqual(overview["premium_available_seats"], 0)
        self.assertEqual(overview["available_seats"], 0)
        self.assertEqual(overview["summary"]["standard_total"]["capacity"], 2)
        self.assertEqual(overview["summary"]["standard_total"]["occupied"], 2)
        self.assertEqual(overview["summary"]["premium_total"]["capacity"], 97)
        self.assertEqual(overview["summary"]["premium_total"]["occupied"], 96)
        self.assert_sync(overview, "synced", expected_last=snapshot["_sync"]["last_success_at"])

    async def test_premium_policy_only_lowers_official_availability(self):
        snapshot = self.snapshot()
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot, manual_limit=90)
            pool = await session.scalar(select(TeamSeatPool))
            pool.remote_member_count = snapshot["prolite"]["occupied"]
            await session.commit()
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["premium_available_seats"], 0)
        self.assertEqual(overview["available_seats"], 0)
        self.assert_sync(overview, "synced", expected_last=snapshot["_sync"]["last_success_at"])

    async def test_disabled_and_missing_premium_pools_remain_unavailable_but_verified(self):
        async with self.Session() as session:
            await self.add_team(session, 1, snapshot=self.snapshot(), pool="disabled")
            await self.add_team(session, 2, snapshot=self.snapshot(), pool=None)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["premium_available_seats"], 0)
        self.assertEqual(overview["available_seats"], 0)
        self.assert_sync(overview, "synced")

    async def test_pending_invites_and_provider_remaining_bound_public_free_seats(self):
        snapshot = self.snapshot(
            standard=self.detail(10, 2, pending=3, available=8, operational=99),
            premium=self.detail(10, 2, pending=3, available=1, operational=99),
        )
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["standard_available_seats"], 5)
        self.assertEqual(overview["premium_available_seats"], 1)
        self.assertEqual(overview["available_seats"], 6)
        self.assertEqual(overview["summary"]["standard_total"]["occupied"], 5)
        self.assertEqual(overview["summary"]["premium_total"]["occupied"], 5)

    async def test_zero_official_paid_capacity_never_falls_back_to_old_limits(self):
        snapshot = self.snapshot(standard=self.detail(0, 0), premium=self.detail(0, 0))
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["available_seats"], 0)
        for key in ("standard_total", "premium_total"):
            self.assertEqual(overview["summary"][key]["capacity"], 0)
            self.assertEqual(overview["summary"][key]["available"], 0)
        self.assert_sync(overview, "synced", expected_last=snapshot["_sync"]["last_success_at"])

    async def test_unusable_teams_add_neither_free_seats_nor_future_releases(self):
        now = get_now()
        async with self.Session() as session:
            for team_id, status in enumerate(("delinquent", "error", "expired", "active"), 1):
                await self.add_team(session, team_id, status=status,
                    expires_at=now - timedelta(seconds=5) if status == "active" else now + timedelta(days=1),
                    snapshot=self.snapshot(standard=self.detail(10, 0), premium=self.detail(10, 0)))
                for offset, seat_type in enumerate(("standard", "premium")):
                    code_id = team_id * 10 + offset
                    session.add(RedemptionCode(
                        id=code_id, code=f"OFFLINE-RELEASE-{code_id}", status="unused",
                        pool_type="normal", seat_type=seat_type,
                        available_at=now, valid_until_at=now + timedelta(hours=1),
                    ))
                    session.add(SeatReservation(
                        team_id=team_id, redemption_code_id=code_id, product_id=code_id,
                        agent_id=code_id, order_item_id=code_id, allocation_id=code_id,
                        seat_type=seat_type, status="reserved", expires_at=now + timedelta(hours=1),
                    ))
            await session.commit()
            history_query = select(SeatReservation.id, SeatReservation.status, SeatReservation.expires_at).order_by(SeatReservation.id)
            before = (await session.execute(history_query)).all()
            overview = await TeamService().get_public_seat_overview(session)
            after = (await session.execute(history_query)).all()

        self.assertEqual(overview["available_seats"], 0)
        self.assertIsNone(overview["next_release_at"])
        for key in ("standard_total", "premium_total"):
            self.assertEqual(overview["summary"][key]["available"], 0)
            self.assertEqual(overview["summary"][key]["scheduled_releases"], 0)
        for group in overview["groups"]:
            self.assertEqual(group["available"], 0)
            self.assertEqual(group["scheduled_releases"], 0)
            self.assertIsNone(group["next_release_at"])
        self.assertEqual(before, after)
        self.assertEqual(len(after), 8)

    async def test_fresh_official_snapshot_is_verified(self):
        snapshot = self.snapshot(standard=self.detail(2, 1))
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["available_seats"], 2)
        self.assert_sync(overview, "synced", expected_last=snapshot["_sync"]["last_success_at"])

    async def test_stale_snapshot_keeps_last_counts_without_claiming_verification(self):
        snapshot = self.snapshot(age=240)
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["available_seats"], 1)
        self.assert_sync(overview, "stale", stale=1, expected_last=snapshot["_sync"]["last_success_at"])

    async def test_failed_snapshot_keeps_last_counts_and_failure_wins_over_age(self):
        snapshot = self.snapshot(status="failed", age=240)
        async with self.Session() as session:
            await self.add_team(session, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assertEqual(overview["available_seats"], 1)
        self.assert_sync(overview, "failed", failed=1, expected_last=snapshot["_sync"]["last_success_at"])

    async def test_incomplete_snapshot_keeps_official_bounds_but_is_unverified(self):
        incomplete = copy.deepcopy(self.snapshot())
        incomplete["default"].pop("pending_invites")
        incomplete["prolite"].pop("pending_invites")
        async with self.Session() as session:
            team = await self.add_team(session, snapshot=incomplete, max_members=6,
                                       current_members=2, manual_limit=5)
            pool = await session.scalar(select(TeamSeatPool))
            pool.remote_member_count = 2
            await session.commit()
            for source in (incomplete, None):
                with self.subTest(snapshot_present=source is not None):
                    team.remote_seat_capacity = json.dumps(source) if source is not None else None
                    await session.commit()
                    overview = await TeamService().get_public_seat_overview(session)
                    if source is None:
                        self.assertEqual(overview["standard_available_seats"], 4)
                        self.assertEqual(overview["premium_available_seats"], 3)
                        self.assertEqual(overview["available_seats"], 7)
                    else:
                        for field, kind in (("standard_available_seats", "default"),
                                            ("premium_available_seats", "prolite")):
                            detail = source[kind]
                            self.assertGreaterEqual(overview[field], 0)
                            self.assertLessEqual(overview[field], min(detail["available"],
                                max(0, detail["paid"] - detail["occupied"])))
                        self.assertEqual(overview["available_seats"],
                            overview["standard_available_seats"] + overview["premium_available_seats"])
                    self.assert_sync(overview, "unverified", unverified=1)

    async def test_sync_aggregates_team_counts_and_failure_takes_precedence(self):
        incomplete = self.snapshot()
        incomplete.pop("prolite")
        async with self.Session() as session:
            for team_id, snapshot in enumerate((self.snapshot(), self.snapshot(status="failed"),
                                                self.snapshot(age=240), incomplete), 1):
                await self.add_team(session, team_id, snapshot=snapshot)
            overview = await TeamService().get_public_seat_overview(session)
        self.assert_sync(overview, "failed", failed=1, stale=1, unverified=1)
        self.assertTrue(overview["sync"]["last_success_at"].endswith("+08:00"))

    async def test_official_occupied_count_ignores_mapping_floor_and_preserves_history(self):
        snapshot = self.snapshot(standard=self.detail(10, 2), premium=self.detail(0, 0))
        async with self.Session() as session:
            team = await self.add_team(session, snapshot=snapshot, max_members=10, current_members=20)
            session.add_all([
                TeamEmailMapping(team_id=team.id, email=f"historical-{i}@example.com",
                    seat_type="default", status="joined" if i % 2 else "invited",
                    source="redeem", missing_sync_count=i % 3)
                for i in range(20)
            ])
            await session.commit()
            mapping_query = select(TeamEmailMapping.__table__).order_by(TeamEmailMapping.id)
            before = (await session.execute(mapping_query)).all()

            service = TeamService()
            with patch.object(service, "_get_active_mapping_count", AsyncMock(return_value=20)):
                effective = await service._apply_member_count_floor(team, 2, session)
            await session.commit()
            after = (await session.execute(mapping_query)).all()

            self.assertEqual(effective, 2)
            self.assertEqual(team.current_members, 2)
            self.assertEqual(before, after)
            self.assertEqual(len(after), 20)

    @staticmethod
    def offline_sync_service(team, metadata):
        """Only replace upstream reads; exercise sync_team_info and its DB writes."""
        service = TeamService()
        service.ensure_access_token = AsyncMock(return_value="offline-fixture-token")
        service.jwt_parser = SimpleNamespace(extract_email=lambda _token: None)
        service.chatgpt_service = SimpleNamespace(
            get_account_info=AsyncMock(return_value={"success": True, "accounts": [{
                "account_id": team.account_id, "name": "Offline snapshot workspace",
                "plan_type": "team", "subscription_plan": "team",
                "has_active_subscription": True, "is_deactivated": False,
                "is_delinquent": False,
                "expires_at": (datetime.now(BEIJING) + timedelta(days=1)).isoformat(),
            }]}),
            get_members=AsyncMock(return_value={"success": True, "total": 1,
                "members": [{"id": "offline-owner", "email": team.email,
                             "seat_type": "default", "role": "account-owner"}]}),
            get_invites=AsyncMock(return_value={"success": True, "items": [], "total": 0}),
            get_account_settings=AsyncMock(return_value={"success": True, "data": {}}),
        )
        service._get_seat_metadata = AsyncMock(return_value=copy.deepcopy(metadata))
        service._get_usage_metadata = AsyncMock(return_value=None)
        service._reconcile_redemption_binding_for_email = AsyncMock(return_value=None)
        return service

    async def test_legacy_sync_preserves_complete_failed_snapshot_and_pending_occupancy(self):
        snapshot = self.snapshot(status="failed", age=240,
            standard=self.detail(10, 1, pending=1),
            premium=self.detail(97, 90, pending=6))
        last_success = datetime.fromisoformat(snapshot["_sync"]["last_success_at"]).replace(tzinfo=None)
        metadata = {
            "maximum_seats": 1000, "seats_entitled": 107,
            "seat_type_counts": {"default": 1, "prolite": 90},
            "seat_capacity": {"default": {"paid": 10, "available": 9},
                              "prolite": {"paid": 97, "available": 7}},
        }
        async with self.Session() as session:
            team = await self.add_team(session, snapshot=snapshot,
                remote_seat_synced_at=last_success, max_members=10, current_members=2,
                remote_seat_type_counts=json.dumps({"default": 1, "prolite": 90}))
            session.add_all([
                TeamEmailMapping(team_id=team.id, email=f"old-sync-member-{i}@example.com",
                    seat_type="default", status="joined", source="redeem", missing_sync_count=1)
                for i in range(20)
            ])
            await session.commit()
            raw_snapshot = team.remote_seat_capacity
            mapping_query = select(TeamEmailMapping.__table__).order_by(TeamEmailMapping.id)
            mappings_before = (await session.execute(mapping_query)).all()

            service = self.offline_sync_service(team, metadata)
            result = await service.sync_team_info(team.id, session)
            self.assertTrue(result["success"], result)
            await session.refresh(team)
            pool = await session.scalar(select(TeamSeatPool).where(TeamSeatPool.team_id == team.id))

            self.assertEqual(team.remote_seat_capacity, raw_snapshot)
            self.assertEqual(team.remote_seat_synced_at, last_success)
            self.assertEqual((team.current_members, team.max_members), (2, 10))
            self.assertEqual(pool.remote_member_count, 96)
            self.assertEqual((await session.execute(mapping_query)).all(), mappings_before)
            self.assertEqual(len(mappings_before), 20)
            overview = await service.get_public_seat_overview(session)

        self.assertEqual(overview["standard_available_seats"], 8)
        self.assertEqual(overview["premium_available_seats"], 1)
        self.assert_sync(overview, "failed", failed=1,
                         expected_last=snapshot["_sync"]["last_success_at"])

    async def test_legacy_sync_saves_zero_paid_standard_capacity_without_managed_snapshot(self):
        metadata = {
            "maximum_seats": 1000, "seats_entitled": 0,
            "seat_type_counts": {"default": 0, "prolite": 0},
            "seat_capacity": {"default": {"paid": 0, "available": 0},
                              "prolite": {"paid": 0, "available": 0}},
        }
        async with self.Session() as session:
            team = await self.add_team(session, snapshot=None, pool=None, max_members=1000)
            service = self.offline_sync_service(team, metadata)
            result = await service.sync_team_info(team.id, session)
            self.assertTrue(result["success"], result)
            await session.refresh(team)

            self.assertEqual(team.max_members, 0)
            self.assertEqual(json.loads(team.remote_seat_capacity)["default"]["paid"], 0)
            overview = await service.get_public_seat_overview(session)

        self.assertEqual(overview["standard_available_seats"], 0)
        self.assertEqual(overview["summary"]["standard_total"]["capacity"], 0)


if __name__ == "__main__":
    unittest.main()
