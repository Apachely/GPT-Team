import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
from app.models import OperationLog, RedemptionCode, RedemptionRecord, SeatReservation, Setting, Team, TeamEmailMapping
from app.services.redemption import RedemptionService
from app.services.warranty import WarrantyService
from app.services.settings import settings_service
from app.utils.time_utils import get_now


class HourlyValidityMigrationTests(unittest.TestCase):
    def test_fresh_model_and_migration_have_hourly_columns(self):
        self.assertIn("valid_hours_after_redeem", RedemptionCode.__table__.columns)
        self.assertIn("valid_until_at", RedemptionCode.__table__.columns)
        self.assertIn("warranty_hours", RedemptionCode.__table__.columns)
        self.assertIn("redeeming_at", RedemptionCode.__table__.columns)
        self.assertIn("redeeming_token", RedemptionCode.__table__.columns)
        self.assertIn("status", RedemptionRecord.__table__.columns)
        self.assertIn("revoked_at", RedemptionRecord.__table__.columns)
        self.assertIn("revoke_reason", RedemptionRecord.__table__.columns)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hourly.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()
            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as conn:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(redemption_codes)")}
                record_columns = {row[1] for row in conn.execute("PRAGMA table_info(redemption_records)")}
            self.assertIn("valid_hours_after_redeem", columns)
            self.assertIn("valid_until_at", columns)
            self.assertIn("warranty_hours", columns)
            self.assertIn("redeeming_at", columns)
            self.assertIn("redeeming_token", columns)
            self.assertTrue({"status", "revoked_at", "revoke_reason"}.issubset(record_columns))


    def test_legacy_records_migrate_to_active_without_history_loss(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "legacy-records.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with closing(sqlite3.connect(path)) as conn:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute("DROP TABLE redemption_records")
                conn.execute("""
                    CREATE TABLE redemption_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email VARCHAR(255) NOT NULL,
                        code VARCHAR(32) NOT NULL,
                        team_id INTEGER NOT NULL,
                        account_id VARCHAR(100) NOT NULL,
                        redeemed_at DATETIME,
                        is_warranty_redemption BOOLEAN DEFAULT 0
                    )
                """)
                conn.execute(
                    "INSERT INTO redemption_records (email, code, team_id, account_id, redeemed_at) VALUES (?, ?, ?, ?, ?)",
                    ("legacy@example.com", "LEGACY-CODE", 99, "acct-99", "2026-08-20 10:00:00"),
                )
                conn.commit()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as conn:
                row = conn.execute(
                    "SELECT email, code, status, revoked_at, revoke_reason FROM redemption_records"
                ).fetchone()
            self.assertEqual(
                row,
                ("legacy@example.com", "LEGACY-CODE", "active", None, None),
            )


class HourlyValidityStaticUiTests(unittest.TestCase):
    def test_front_and_admin_share_countdown_thresholds_and_status_text(self):
        project_root = Path(__file__).resolve().parents[1]
        admin_html = (project_root / "app/templates/admin/codes/index.html").read_text(encoding="utf-8")
        user_js = (project_root / "app/static/js/redeem.js").read_text(encoding="utf-8")
        user_css = (project_root / "app/static/css/user.css").read_text(encoding="utf-8")
        records_html = (project_root / "app/templates/admin/records/index.html").read_text(encoding="utf-8")
        user_html = (project_root / "app/templates/user/redeem.html").read_text(encoding="utf-8")
        base_html = (project_root / "app/templates/base.html").read_text(encoding="utf-8")

        for source in (admin_html, user_js):
            self.assertIn("seconds < 3600", source)
            self.assertIn("seconds <= 86400", source)
            self.assertIn("正常", source)
            self.assertIn("即将到期", source)
            self.assertIn("不足1小时", source)
            self.assertIn("已到期", source)
        self.assertIn("font-weight: 600", admin_html)
        self.assertIn("font-weight: 700", admin_html)
        self.assertIn("font-weight: 600", user_css)
        self.assertIn("font-weight: 700", user_css)
        self.assertIn("卡密到期时间", user_js)
        self.assertNotIn("Team 服务到期", user_js)
        self.assertNotIn("卡密兑换截止", user_js)
        self.assertNotIn("Team 到期", user_js)
        self.assertNotIn("一个月质保", user_html)
        self.assertIn('value="hours"', base_html)
        self.assertIn('name="validityStartMode"', base_html)
        self.assertIn('value="generation"', base_html)
        self.assertIn("创建后计时", base_html)
        self.assertIn("计时缓冲", base_html)
        self.assertIn("首次兑换后计时", base_html)
        self.assertIn('value="hours"', admin_html)
        self.assertIn("warranty_hours", admin_html)
        self.assertIn("record.status == 'active'", records_html)
        self.assertIn("已撤回", records_html)
        self.assertIn("已过期", records_html)

    def test_team_login_expiry_is_not_presented_as_code_expiry(self):
        project_root = Path(__file__).resolve().parents[1]
        user_js = (project_root / "app/static/js/redeem.js").read_text(encoding="utf-8")

        team_expiry_branch = user_js.index("目标 Team 登录状态已失效")
        code_expiry_branch = user_js.index("兑换码已过期，请联系管理员更换新码")
        self.assertLess(team_expiry_branch, code_expiry_branch)
        self.assertIn("状态已更新为 expired", user_js)
        self.assertIn("includesAny('expired') && includesAny('redemption code'", user_js)
        self.assertNotIn("includesAny('兑换码已过期', '超过首次兑换截止时间', 'expired')", user_js)


class HourlyValidityBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        settings_service.clear_cache()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def _code(self, *, used_at=None, status="used", hours=2):
        async with self.Session() as session:
            team = Team(id=910, email="owner@example.com", access_token_encrypted="x", account_id="acct-910", team_name="Hourly", current_members=1, max_members=3, status="active", pool_type="normal")
            code = RedemptionCode(code="HOURLY-TEST", status=status, has_warranty=False, valid_hours_after_redeem=hours, used_at=used_at, used_by_email="member@example.com", used_team_id=910)
            record = RedemptionRecord(email="member@example.com", code=code.code, team_id=910, account_id="acct-910", redeemed_at=used_at or get_now())
            session.add_all([team, code, record])
            await session.commit()

    async def test_unexpired_hourly_code_is_valid_and_expiry_is_computed(self):
        used_at = get_now() - timedelta(minutes=30)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            code = (await session.execute(select(RedemptionCode))).scalar_one()
            service = RedemptionService()
            changed = service._sync_code_status_fields(code)
            self.assertTrue(changed)
            self.assertEqual(code.status, "used")
            self.assertAlmostEqual((code.valid_until_at - (used_at + timedelta(hours=2))).total_seconds(), 0, delta=2)

    async def test_admin_listing_marks_used_code_without_record_as_inconsistent(self):
        used_at = get_now() - timedelta(minutes=10)
        async with self.Session() as session:
            session.add(RedemptionCode(
                code="ORPHAN-USED-CODE",
                status="used",
                used_at=used_at,
                used_by_email="orphan@example.com",
                used_team_id=910,
                valid_hours_after_redeem=4,
            ))
            await session.commit()

            listing = await RedemptionService().get_all_codes(session)
            stats = await RedemptionService().get_stats(session)

        listed = next(item for item in listing["codes"] if item["code"] == "ORPHAN-USED-CODE")
        self.assertEqual(listed["display_status"], "usage_missing")
        self.assertEqual(listed["display_status_label"], "使用记录缺失")
        self.assertEqual(listed["usage_record_count"], 0)
        self.assertEqual(stats["usage_missing"], 1)

    async def test_repair_missing_usage_record_requires_matching_success_audit(self):
        used_at = get_now() - timedelta(minutes=2)
        async with self.Session() as session:
            session.add(Team(
                id=911,
                email="owner-911@example.com",
                access_token_encrypted="x",
                account_id="acct-911",
                current_members=1,
                max_members=3,
                status="active",
                pool_type="normal",
            ))
            session.add(RedemptionCode(
                code="ORPHAN-RECOVER",
                status="used",
                used_at=used_at,
                used_by_email="recovered@example.com",
                used_team_id=911,
                valid_hours_after_redeem=4,
            ))
            session.add(OperationLog(
                request_id="recovery-evidence-1",
                action="redemption.completed",
                category="redemption",
                result="success",
                target_label="recovered@example.com",
                created_at=used_at + timedelta(seconds=5),
                details_json='{"team_id":911}',
            ))
            await session.commit()

            repaired = await RedemptionService().repair_missing_usage_record("ORPHAN-RECOVER", session)
            again = await RedemptionService().repair_missing_usage_record("ORPHAN-RECOVER", session)
            records = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == "ORPHAN-RECOVER")
            )).scalars().all()

        self.assertTrue(repaired["success"], repaired)
        self.assertEqual(repaired["team_id"], 911)
        self.assertTrue(again["idempotent"])
        self.assertEqual(len(records), 1)

    async def test_restore_revoked_record_requires_active_reinvite_mapping(self):
        used_at = get_now() - timedelta(hours=1)
        async with self.Session() as session:
            session.add(Team(id=912, email="owner912@example.com", access_token_encrypted="x", account_id="acct-912", current_members=1, max_members=3, status="active", pool_type="normal"))
            session.add(RedemptionCode(code="RESTORE-REVOKED", status="destroyed", used_at=used_at, used_by_email="restore@example.com", valid_hours_after_redeem=24))
            session.add(RedemptionRecord(email="restore@example.com", code="RESTORE-REVOKED", team_id=912, account_id="acct-912", status="revoked", revoked_at=get_now(), revoke_reason="left_workspace"))
            session.add(TeamEmailMapping(team_id=912, email="restore@example.com", status="invited", source="admin_add"))
            await session.commit()
            restored = await RedemptionService().restore_revoked_usage_record("RESTORE-REVOKED", 912, session)
            record = (await session.execute(select(RedemptionRecord).where(RedemptionRecord.code == "RESTORE-REVOKED"))).scalar_one()
            code = (await session.execute(select(RedemptionCode).where(RedemptionCode.code == "RESTORE-REVOKED"))).scalar_one()

        self.assertTrue(restored["success"], restored)
        self.assertEqual(record.status, "active")
        self.assertEqual(code.status, "used")
        self.assertEqual(code.used_team_id, 912)
        self.assertAlmostEqual((code.valid_until_at - (used_at + timedelta(hours=24))).total_seconds(), 0, delta=2)

    async def test_admin_generated_code_can_start_timing_immediately(self):
        async with self.Session() as session:
            result = await RedemptionService().generate_code_single(
                session,
                code="GENERATION-TIMER",
                valid_hours_after_use=2,
                validity_start_mode="generation",
            )
            self.assertTrue(result["success"], result)

            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "GENERATION-TIMER")
            )).scalar_one()
            self.assertEqual(code.valid_hours_after_redeem, 2)
            self.assertEqual(code.available_at, code.created_at)
            self.assertEqual(code.valid_until_at, code.absolute_expires_at)
            self.assertAlmostEqual(
                (code.absolute_expires_at - code.created_at).total_seconds(),
                2 * 3600,
                delta=2,
            )

            listing = await RedemptionService().get_all_codes(session)
            listed = listing["codes"][0]
            self.assertEqual(listed["validity_start_mode"], "generation")
            self.assertIsNone(listed["created_by_agent_id"])
            self.assertEqual(listed["creator_type"], "admin")
            self.assertEqual(listed["creator_label"], "管理员")
            self.assertIsNotNone(listed["timer_starts_at"])
            self.assertIsNotNone(listed["usage_expires_at"])

            code.absolute_expires_at = get_now() - timedelta(seconds=1)
            code.valid_until_at = code.absolute_expires_at
            await session.commit()
            validation = await RedemptionService().validate_code(code.code, session)
            self.assertFalse(validation["valid"])
            self.assertEqual(validation["reason"], "兑换码已过期（生成后有效期已结束）")

    async def test_generation_timing_supports_admin_buffer(self):
        async with self.Session() as session:
            result = await RedemptionService().generate_code_single(
                session,
                code="BUFFERED-TIMER",
                valid_hours_after_use=4,
                validity_start_mode="generation",
                timing_buffer_minutes=30,
            )
            self.assertTrue(result["success"], result)
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "BUFFERED-TIMER")
            )).scalar_one()
            self.assertAlmostEqual(
                (code.available_at - code.created_at).total_seconds(),
                30 * 60,
                delta=2,
            )
            self.assertAlmostEqual(
                (code.absolute_expires_at - code.available_at).total_seconds(),
                4 * 3600,
                delta=2,
            )
            listing = await RedemptionService().get_all_codes(session)
            listed = next(item for item in listing["codes"] if item["code"] == code.code)
            self.assertEqual(listed["timing_buffer_minutes"], 30)

    async def test_admin_can_change_existing_code_timing_mode(self):
        async with self.Session() as session:
            generated = await RedemptionService().generate_code_single(
                session,
                code="EDITABLE-TIMER",
                valid_hours_after_use=6,
            )
            self.assertTrue(generated["success"], generated)
            updated = await RedemptionService().update_code(
                "EDITABLE-TIMER",
                session,
                validity_start_mode="generation",
                timing_buffer_minutes=45,
            )
            self.assertTrue(updated["success"], updated)
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "EDITABLE-TIMER")
            )).scalar_one()
            self.assertEqual(code.valid_hours_after_redeem, 6)
            self.assertAlmostEqual(
                (code.available_at - code.created_at).total_seconds(),
                45 * 60,
                delta=2,
            )

            restored = await RedemptionService().update_code(
                code.code,
                session,
                validity_start_mode="redeem",
                timing_buffer_minutes=0,
            )
            self.assertTrue(restored["success"], restored)
            await session.refresh(code)
            self.assertIsNone(code.available_at)
            self.assertIsNone(code.absolute_expires_at)
            self.assertIsNone(code.valid_until_at)

    async def test_admin_can_change_order_card_duration_and_sync_reservation(self):
        now = get_now()
        async with self.Session() as session:
            code = RedemptionCode(
                id=850,
                code="ORDER-DURATION-EDIT",
                status="unused",
                created_at=now - timedelta(minutes=10),
                available_at=now + timedelta(minutes=20),
                absolute_expires_at=now + timedelta(hours=4, minutes=20),
                valid_until_at=now + timedelta(hours=4, minutes=20),
                valid_hours_after_redeem=4,
                product_id=850,
                created_by_agent_id=850,
            )
            session.add(code)
            await session.flush()
            reservation = SeatReservation(
                team_id=850,
                product_id=850,
                agent_id=850,
                order_item_id=850,
                allocation_id=850,
                redemption_code_id=code.id,
                status="reserved",
                available_at=code.available_at,
                expires_at=code.absolute_expires_at,
            )
            session.add(reservation)
            await session.commit()

            updated = await RedemptionService().update_code(
                code.code,
                session,
                valid_hours_after_use=36,
            )
            self.assertTrue(updated["success"], updated)
            await session.refresh(code)
            await session.refresh(reservation)

            self.assertEqual(code.valid_hours_after_redeem, 36)
            self.assertEqual(code.absolute_expires_at, code.available_at + timedelta(hours=36))
            self.assertEqual(code.valid_until_at, code.absolute_expires_at)
            self.assertEqual(reservation.available_at, code.available_at)
            self.assertEqual(reservation.expires_at, code.absolute_expires_at)

            rejected = await RedemptionService().update_code(
                code.code,
                session,
                validity_start_mode="redeem",
            )
            self.assertFalse(rejected["success"])
            self.assertIn("只能调整卡密有效时长", rejected["error"])

    async def test_admin_generated_code_defaults_to_redeem_timing(self):
        async with self.Session() as session:
            result = await RedemptionService().generate_code_single(
                session,
                code="REDEEM-TIMER",
                valid_hours_after_use=4,
            )
            self.assertTrue(result["success"], result)
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "REDEEM-TIMER")
            )).scalar_one()
            self.assertIsNone(code.available_at)
            self.assertIsNone(code.absolute_expires_at)
            self.assertIsNone(code.valid_until_at)

    async def test_generation_timing_requires_a_duration(self):
        async with self.Session() as session:
            result = await RedemptionService().generate_code_batch(
                session,
                count=2,
                validity_start_mode="generation",
            )
            self.assertFalse(result["success"])
            self.assertIn("必须填写", result["error"])
            total = len((await session.execute(select(RedemptionCode))).scalars().all())
            self.assertEqual(total, 0)

    async def test_expired_hourly_code_is_rejected_without_remote_call(self):
        used_at = get_now() - timedelta(hours=3)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            result = await RedemptionService().validate_code("HOURLY-TEST", session)
            self.assertFalse(result["valid"])
            self.assertIn("过期", result["reason"])

    async def test_auto_kick_candidate_uses_hours_and_mock_removal(self):
        used_at = get_now() - timedelta(hours=3)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            service = WarrantyService()
            service.team_service.remove_invite_or_member = AsyncMock(return_value={"success": True, "message": "mock removed"})
            scan = await service.scan_expired_warranty_codes(session)
            self.assertEqual(scan["total"], 1)
            result = await service.kick_and_destroy_expired_warranty_code(session, "HOURLY-TEST")
            service.team_service.remove_invite_or_member.assert_awaited_once_with(
                910,
                "member@example.com",
                session,
                sync_redemption_records=False,
            )
            self.assertTrue(result["success"])
            self.assertEqual(result["category"], "expired")
            code = (await session.execute(select(RedemptionCode))).scalar_one()
            record = (await session.execute(select(RedemptionRecord))).scalar_one()
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "auto_hourly_expired")
            self.assertIsNotNone(record.revoked_at)

    async def test_manual_withdraw_keeps_history_and_destroys_code(self):
        used_at = get_now() - timedelta(minutes=10)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            record = (await session.execute(select(RedemptionRecord))).scalar_one()
            with patch(
                "app.services.team.team_service.remove_invite_or_member",
                new=AsyncMock(return_value={"success": True, "message": "mock removed"}),
            ):
                result = await RedemptionService().withdraw_record(record.id, session)

            self.assertTrue(result["success"])
            stored_record = (await session.execute(select(RedemptionRecord))).scalar_one()
            stored_code = (await session.execute(select(RedemptionCode))).scalar_one()
            self.assertEqual(stored_record.status, "revoked")
            self.assertEqual(stored_record.revoke_reason, "manual")
            self.assertIsNotNone(stored_record.revoked_at)
            self.assertEqual(stored_code.status, "destroyed")
            self.assertEqual(stored_code.used_at, used_at)

            records_dto = await RedemptionService().get_all_records(session)
            self.assertEqual(records_dto["records"][0]["status"], "revoked")
            self.assertIsNotNone(records_dto["records"][0]["revoked_at"])
            self.assertIsNotNone(records_dto["records"][0]["usage_expires_at"])

    async def test_not_expired_hourly_code_is_not_candidate(self):
        used_at = get_now() - timedelta(minutes=30)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertEqual(scan["total"], 0)

    async def test_normal_update_recomputes_hourly_absolute_expiry(self):
        used_at = get_now() - timedelta(minutes=10)
        await self._code(used_at=used_at)
        async with self.Session() as session:
            result = await RedemptionService().update_code("HOURLY-TEST", session, has_warranty=False, valid_hours_after_use=4)
            self.assertTrue(result["success"])
            code = (await session.execute(select(RedemptionCode))).scalar_one()
            self.assertEqual(code.valid_hours_after_redeem, 4)
            self.assertAlmostEqual((code.valid_until_at - (used_at + timedelta(hours=4))).total_seconds(), 0, delta=2)

    async def test_warranty_hours_override_legacy_days_and_preserve_extension(self):
        used_at = get_now() - timedelta(minutes=10)
        async with self.Session() as session:
            team = Team(
                id=920,
                email="owner-warranty@example.com",
                access_token_encrypted="x",
                account_id="acct-920",
                team_name="Hourly Warranty",
                current_members=1,
                max_members=3,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=True,
            )
            code = RedemptionCode(
                code="WARRANTY-HOURS",
                status="used",
                has_warranty=True,
                warranty_days=30,
                warranty_hours=2,
                extension_days=1,
                used_at=used_at,
                used_by_email="member@example.com",
                used_team_id=920,
            )
            record = RedemptionRecord(
                email="member@example.com",
                code=code.code,
                team_id=920,
                account_id="acct-920",
                redeemed_at=used_at,
            )
            session.add_all([team, code, record])
            await session.commit()

            expiry = await WarrantyService()._resolve_warranty_expiry_date(
                session,
                code,
                reference_record=record,
                force_recompute=True,
            )
            expected = used_at + timedelta(hours=26)
            self.assertAlmostEqual((expiry - expected).total_seconds(), 0, delta=2)

    async def test_bulk_edit_sets_exact_warranty_hours_and_compat_days(self):
        used_at = get_now() - timedelta(minutes=10)
        async with self.Session() as session:
            code = RedemptionCode(
                code="EDIT-WARRANTY-HOURS",
                status="used",
                has_warranty=True,
                warranty_days=30,
                used_at=used_at,
                used_by_email="member@example.com",
                used_team_id=930,
            )
            record = RedemptionRecord(
                email="member@example.com",
                code=code.code,
                team_id=930,
                account_id="acct-930",
                redeemed_at=used_at,
            )
            session.add_all([code, record])
            await session.commit()

            result = await RedemptionService().bulk_update_codes(
                [code.code],
                session,
                has_warranty=True,
                warranty_hours=2,
            )
            self.assertTrue(result["success"])
            await session.refresh(code)
            self.assertEqual(code.warranty_hours, 2)
            self.assertEqual(code.warranty_days, 1)
            self.assertAlmostEqual(
                (code.warranty_expires_at - (used_at + timedelta(hours=2))).total_seconds(),
                0,
                delta=2,
            )


if __name__ == "__main__":
    unittest.main()
