import unittest
from datetime import datetime, timedelta

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionCode, RedemptionRecord, SeatReservation, Team, TeamSeatPool
from app.register import models as register_models  # Register referenced repair tables for isolated tests.
from app.services.team import TeamService
from app.services.settings import settings_service
from app.utils.time_utils import get_now


class PublicSeatOverviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def test_overview_lists_anonymous_groups_and_earliest_release(self):
        now = get_now()
        async with self.Session() as session:
            first = Team(
                id=1,
                email="owner-1@example.com",
                access_token_encrypted="x",
                account_id="acct-1",
                current_members=2,
                max_members=2,
                status="full",
                pool_type="normal",
                warranty_seat_enabled=False,
            )
            second = Team(
                id=2,
                email="owner-2@example.com",
                access_token_encrypted="x",
                account_id="acct-2",
                current_members=1,
                reserved_members=1,
                max_members=3,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=True,
            )
            code = RedemptionCode(
                id=98,
                code="RELEASE-ETA",
                status="used",
                pool_type="normal",
                used_at=now - timedelta(hours=1),
                valid_hours_after_redeem=3,
                valid_until_at=now + timedelta(hours=2),
                used_team_id=1,
                used_by_email="member@example.com",
            )
            record = RedemptionRecord(
                email="member@example.com",
                code=code.code,
                team_id=1,
                account_id="acct-1",
                redeemed_at=now - timedelta(hours=1),
                status="active",
            )
            reservation = SeatReservation(
                team_id=2,
                product_id=99,
                agent_id=99,
                order_item_id=99,
                allocation_id=99,
                redemption_code_id=99,
                # 席位生命周期已进入 redeemed 不能代表兑换码已被用户兑换；
                # 只有存在有效 RedemptionRecord 才能在首页标记为已兑换。
                status="redeemed",
                expires_at=now + timedelta(hours=1),
            )
            reserved_code = RedemptionCode(
                id=99,
                code="ABCD-EFGH-IJKL-MNOP",
                status="unused",
                pool_type="normal",
                valid_hours_after_redeem=2,
                available_at=now,
                absolute_expires_at=now + timedelta(hours=1),
                valid_until_at=now + timedelta(hours=1),
            )
            free_code = RedemptionCode(
                id=100,
                code="FREE-EFGH-IJKL-MNOP",
                status="unused",
                pool_type="normal",
                expires_at=now + timedelta(days=2),
            )
            redeemed_reservation = SeatReservation(
                team_id=1,
                product_id=98,
                agent_id=98,
                order_item_id=98,
                allocation_id=98,
                redemption_code_id=98,
                status="redeemed",
                reserved_at=now - timedelta(hours=1),
                expires_at=now + timedelta(hours=2),
            )
            session.add_all([
                first, second, code, reserved_code, record,
                free_code, reservation, redeemed_reservation,
            ])
            await session.commit()

            overview = await TeamService().get_public_seat_overview(session)

        self.assertEqual(overview["available_seats"], 1)
        self.assertEqual(overview["standard_next_release_at"], overview["next_release_at"])
        self.assertIsNone(overview["premium_next_release_at"])
        self.assertEqual(overview["unredeemed_seats"], 1)
        self.assertEqual(overview["sellable_seats"], 1)
        self.assertEqual(len(overview["groups"]), 2)
        self.assertEqual(overview["groups"][0]["label"], "车位组 1")
        self.assertEqual(overview["groups"][0]["status"], "full")
        self.assertEqual(overview["groups"][0]["seat_type"], "normal")
        self.assertIsNotNone(overview["groups"][0]["next_release_at"])
        self.assertEqual(overview["groups"][1]["status"], "available")
        self.assertEqual(overview["groups"][1]["seat_type"], "warranty")
        self.assertEqual(overview["groups"][1]["available"], 1)
        self.assertEqual(overview["groups"][1]["unredeemed"], 1)
        self.assertEqual(overview["groups"][1]["sellable"], 1)
        self.assertIsNotNone(overview["groups"][1]["next_release_at"])
        self.assertEqual(overview["groups"][1]["scheduled_releases"], 1)
        self.assertEqual(len(overview["groups"][1]["release_schedule"]), 1)
        self.assertNotIn("owner", str(overview))
        self.assertNotIn("account", str(overview))
        self.assertEqual(
            {item["status_label"] for item in overview["code_activity"]},
            {"占用未兑换", "已兑换"},
        )
        reserved_item = next(item for item in overview["code_activity"] if item["masked_code"] == "ABCD-****-****-MNOP")
        self.assertEqual(reserved_item["status"], "reserved")
        self.assertFalse(any(item["masked_code"] == "FREE-****-****-MNOP" for item in overview["code_activity"]))
        serialized = str(overview["code_activity"])
        self.assertIn("ABCD-****-****-MNOP", serialized)
        self.assertNotIn("ABCD-EFGH-IJKL-MNOP", serialized)

    async def test_code_activity_excludes_unoccupied_candidates(self):
        now = get_now()
        async with self.Session() as session:
            session.add(Team(
                id=201,
                email="feed-owner@example.test",
                access_token_encrypted="x",
                account_id="feed-acct",
                current_members=0,
                max_members=20,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            # Unbound codes do not occupy a seat and must stay out of the
            # public activity strip, regardless of their expiry time.
            session.add_all([
                RedemptionCode(
                    id=300 + index,
                    code=f"EXPIRED-{index:02d}-AAAA-BBBB",
                    status="unused",
                    pool_type="normal",
                    created_at=now + timedelta(seconds=index + 1),
                    expires_at=now - timedelta(minutes=index + 1),
                )
                for index in range(8)
            ])
            session.add_all([
                RedemptionCode(
                    id=200 + index,
                    code=f"ACTIVE-{index:02d}-CCCC-DDDD",
                    status="unused",
                    pool_type="normal",
                    expires_at=now + timedelta(days=1),
                )
                for index in range(6)
            ])
            await session.commit()

            service = TeamService()
            service.PUBLIC_CODE_ACTIVITY_LIMIT = 3
            overview = await service.get_public_seat_overview(session)

        self.assertEqual(overview["code_activity"], [])

    async def test_overview_excludes_expired_standard_team_even_if_status_is_stale(self):
        now = get_now()
        async with self.Session() as session:
            session.add_all([
                Team(
                    id=251,
                    email="expired-owner@example.test",
                    access_token_encrypted="x",
                    account_id="expired-acct",
                    current_members=0,
                    reserved_members=0,
                    max_members=100,
                    status="active",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                    expires_at=now - timedelta(seconds=1),
                ),
                Team(
                    id=252,
                    email="current-owner@example.test",
                    access_token_encrypted="x",
                    account_id="current-acct",
                    current_members=1,
                    reserved_members=0,
                    max_members=3,
                    status="active",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                    expires_at=now + timedelta(days=1),
                ),
            ])
            await session.commit()

            overview = await TeamService().get_public_seat_overview(session)

        self.assertEqual(overview["standard_available_seats"], 2)
        self.assertEqual(overview["available_seats"], 2)
        self.assertEqual(overview["sellable_seats"], 2)
        self.assertEqual(overview["groups"][0]["available"], 0)
        self.assertEqual(overview["groups"][0]["status"], "unavailable")
        self.assertEqual(overview["groups"][1]["available"], 2)
        self.assertEqual(overview["groups"][1]["status"], "available")

    async def test_overview_includes_premium_inventory_in_split_and_total_counts(self):
        now = get_now()
        async with self.Session() as session:
            session.add_all([
                Team(
                    id=301,
                    email="inventory-owner@example.test",
                    access_token_encrypted="x",
                    account_id="inventory-acct",
                    current_members=1,
                    max_members=2,
                    status="active",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                ),
                TeamSeatPool(
                    team_id=301,
                    seat_type="premium",
                    provider_seat_type="prolite",
                    manual_limit=5,
                    remote_member_count=2,
                    reserved_count=1,
                    enabled=True,
                ),
                Team(
                    id=302,
                    email="overreserved-premium@example.test",
                    access_token_encrypted="token-overreserved-premium",
                    account_id="acct-overreserved-premium",
                    current_members=2,
                    reserved_members=0,
                    max_members=2,
                    status="full",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                ),
                TeamSeatPool(
                    team_id=302,
                    seat_type="premium",
                    provider_seat_type="prolite",
                    manual_limit=1,
                    remote_member_count=1,
                    reserved_count=1,
                    enabled=True,
                ),
                RedemptionCode(
                    id=401,
                    code="PREM-OVERVIEW-0001",
                    status="unused",
                    pool_type="normal",
                    seat_type="premium",
                    available_at=now,
                    absolute_expires_at=now + timedelta(hours=2),
                    valid_until_at=now + timedelta(hours=2),
                    valid_hours_after_redeem=2,
                ),
                SeatReservation(
                    team_id=301,
                    product_id=401,
                    agent_id=401,
                    order_item_id=401,
                    allocation_id=401,
                    redemption_code_id=401,
                    status="reserved",
                    seat_type="premium",
                    available_at=now,
                    expires_at=now + timedelta(hours=2),
                ),
            ])
            await session.commit()

            overview = await TeamService().get_public_seat_overview(session)

        self.assertEqual(overview["standard_available_seats"], 1)
        self.assertEqual(overview["premium_available_seats"], 2)
        self.assertEqual(overview["premium_next_release_at"], overview["next_release_at"])
        self.assertIsNone(overview["standard_next_release_at"])
        self.assertEqual(overview["available_seats"], 3)
        self.assertEqual(
            overview["available_seats"],
            overview["standard_available_seats"] + overview["premium_available_seats"],
        )
        self.assertEqual(overview["summary"]["standard_total"]["available"], 1)
        self.assertEqual(overview["summary"]["premium_total"]["available"], 2)
        self.assertEqual(overview["summary"]["premium_total"]["unredeemed"], 1)
        self.assertEqual(overview["summary"]["premium_total"]["sellable"], 2)
        self.assertNotIn("overreserved", overview["summary"]["premium_total"])
        self.assertNotIn("overreserved_seats", overview)
        self.assertEqual(overview["summary"]["premium_total"]["scheduled_releases"], 1)
        premium_activity = next(item for item in overview["code_activity"] if item["masked_code"] == "PREM-****-****-0001")
        self.assertEqual(premium_activity["seat_type"], "premium")

    def test_public_template_contains_seat_overview_and_compact_footer(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        template_source = (root / "app/templates/user/redeem.html").read_text(encoding="utf-8")
        user_css = (root / "app/static/css/user.css").read_text(encoding="utf-8")
        records_source = (root / "app/templates/admin/records/index.html").read_text(encoding="utf-8")
        redeem_js = (root / "app/static/js/redeem.js").read_text(encoding="utf-8")
        sidebar_css = (root / "app/static/css/sidebar-fixed.css").read_text(encoding="utf-8")

        rendered = Environment(loader=FileSystemLoader(root / "app/templates"), autoescape=select_autoescape()).get_template("user/redeem.html").render(
            seat_template="focus", announcements=[], turnstile_enabled=False, turnstile_site_key="", seat_overview={
                "available_seats": 5, "standard_available_seats": 3, "premium_available_seats": 2,
                "json_inventory": {"status": "ready", "standard_available": 7, "premium_available": 4},
                "claim_activity": [{"kind": "json", "seat_type": "standard", "masked_code": "DEMO-****-A123",
                    "status": "downloaded", "occurred_at": "2026-09-09T10:36:00+08:00"}],
            },
        )

        self.assertIn("redeem-workspace-layout", template_source)
        self.assertIn("redeem-action-column", template_source)
        self.assertIn("可兑换席位概览", template_source)
        self.assertIn("当前剩余车位", template_source)
        self.assertIn("可新兑换席位", template_source)
        self.assertIn("public-seat-mini", template_source)
        self.assertIn("data-seat-standard-available>3</strong>", rendered)
        self.assertIn("data-seat-premium-available>2</strong>", rendered)
        self.assertIn("data-json-standard-available>7</strong>", rendered)
        self.assertIn("data-json-premium-available>4</strong>", rendered)
        self.assertGreater(rendered.index("public-seat-mini"), rendered.index('<aside class="seat-overview'))
        self.assertLess(rendered.index("public-seat-mini"), rendered.index('class="redeem-action-column'))
        focus_header = rendered[rendered.index('<div class="le-header">'):rendered.index('<div class="le-stage">')]
        self.assertIn("public-seat-mini", focus_header)
        self.assertNotIn("seat-type-inventory", template_source)
        self.assertNotIn("le-inventory-breakdown", template_source)
        self.assertNotIn("当前没有待释放车位", template_source)
        self.assertNotIn("le-code-feed-head", template_source)
        self.assertIn("最近领取", rendered)
        self.assertEqual(rendered.count(">DEMO-****-A123</code>"), 1)
        self.assertIn("已下载", rendered)
        self.assertIn("09-09 10:36</time>", rendered)
        self.assertNotIn("按可用工作区统计 · 每分钟核验", rendered)
        self.assertIn("标准卡最近释放", rendered)
        self.assertIn("高级卡最近释放", rendered)
        self.assertIn('data-seat-release-type="standard"', rendered)
        self.assertIn('data-seat-release-type="premium"', rendered)
        self.assertIn("车位组", template_source)
        self.assertIn("数字仅统计可给新用户直接兑换的席位", template_source)
        self.assertIn("grid-template-columns: minmax(0, 1fr) minmax(0, 1fr)", user_css)
        self.assertIn("min-height: 100vh", user_css)
        self.assertIn("position: sticky", user_css)
        self.assertIn("@media (max-width: 900px)", user_css)
        self.assertIn("max-width: 1240px", user_css)
        self.assertIn("padding: 36px 28px 28px", user_css)
        self.assertIn("padding: 0 16px 12px", user_css)
        self.assertIn("function pushPublicFeedback", redeem_js)
        self.assertIn("fetch('/seat-overview'", redeem_js)
        self.assertIn("new EventSource('/seat-overview/events')", redeem_js)
        self.assertIn("new EventSource(`/redeem/status/events?token=", redeem_js)
        self.assertIn("seatOverviewSource", redeem_js)
        self.assertIn("void refreshSeatOverview();", redeem_js)
        self.assertIn("data-seat-standard-available", redeem_js)
        self.assertIn("data-seat-premium-available", redeem_js)
        self.assertIn("data.standard_available_seats", redeem_js)
        self.assertIn("data.premium_available_seats", redeem_js)
        self.assertIn("可新兑换 / 共", redeem_js)
        self.assertNotIn("strip.animate?.", redeem_js)
        self.assertNotIn("transition: transform 1.2s", user_css)
        self.assertIn(".public-seat-mini", user_css)
        self.assertIn('body[data-seat-template="focus"] .public-seat-mini', user_css)
        self.assertNotIn("setInterval(refreshSeatOverview, 15000)", redeem_js)
        self.assertNotIn("setInterval(pollRedemptionStatus, 15000)", redeem_js)
        self.assertIn("markWorkspaceInactive", redeem_js)
        self.assertIn("operationFeedbackCenter", redeem_js)
        self.assertIn("renderPublicClaimFeed", redeem_js)
        self.assertIn("到期时间", records_source)
        self.assertIn("min-height: calc(100vh - 96px)", sidebar_css)


if __name__ == "__main__":
    unittest.main()
