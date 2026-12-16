"""Migration preserves original timer anchors and isolates source policy."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base
from app.db_migrations import _ensure_legacy_usage_period_schema, run_auto_migration
from app.models import RedemptionCode, RedemptionRecord, Setting, Team
import app.register.models  # Register cross-domain foreign-key targets before create_all.
from app.services.settings import settings_service
from app.services.warranty import WarrantyService


class LegacyTimingSchemaTests(unittest.TestCase):
    def test_additive_column_does_not_rewrite_existing_fields_or_assign_new_card_policy(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE redemption_codes(id INTEGER PRIMARY KEY,status TEXT,used_at TEXT)")
            db.execute("INSERT INTO redemption_codes VALUES(3,'destroyed','2026-09-01 10:00:00')")
            applied = []
            _ensure_legacy_usage_period_schema(db.cursor(), applied)
            _ensure_legacy_usage_period_schema(db.cursor(), applied)
            self.assertEqual(applied, ["redemption_codes.legacy_usage_period_days"])
            self.assertEqual(db.execute("SELECT * FROM redemption_codes").fetchone(),
                             (3, "destroyed", "2026-09-01 10:00:00", None))

    def test_startup_retirement_preserves_imported_welfare_original_status_and_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-startup.db"
            engine = create_engine("sqlite:///" + path.as_posix())
            Base.metadata.create_all(engine)
            with engine.begin() as db:
                db.execute(RedemptionCode.__table__.insert(), [
                    {"code": "LEGACY-WELFARE", "pool_type": "welfare", "status": "used",
                     "legacy_usage_period_days": 1, "expires_at": datetime(2030, 1, 1)},
                    {"code": "LEGACY-DESTROYED", "pool_type": "welfare", "status": "destroyed",
                     "legacy_usage_period_days": 1, "expires_at": None},
                    {"code": "CURRENT-WELFARE", "pool_type": "welfare", "status": "used",
                     "legacy_usage_period_days": None, "expires_at": datetime(2030, 1, 1)},
                ])
            engine.dispose()
            with patch.object(settings, "database_url", "sqlite+aiosqlite:///" + path.as_posix()):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                rows = {row[0]: row[1:] for row in db.execute(
                    "SELECT code,status,expires_at,legacy_usage_period_days FROM redemption_codes")}
            self.assertEqual(rows["LEGACY-WELFARE"], ("used", "2030-01-01 00:00:00.000000", 1))
            self.assertEqual(rows["LEGACY-DESTROYED"], ("destroyed", None, 1))
            self.assertEqual(rows["CURRENT-WELFARE"][0], "expired")


class LegacyTimingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        settings_service.clear_cache()
        self.service = WarrantyService()
        self.service.team_service.remove_invite_or_member = AsyncMock(return_value={"success": True})
        self.now = datetime(2026, 9, 9, 12)
        async with self.Session() as db:
            db.add_all([Setting(key="auto_kick_usage_period_days", value="30"),
                        Setting(key="warranty_expiration_mode", value="first_use"),
                        Team(id=1, email="owner@example.test", account_id="fixture-workspace",
                             access_token_encrypted="fixture-encrypted", pool_type="normal", status="active")])
            await db.commit()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def insert(self, code_text, *, used_at=None, active_times=(), **fields):
        async with self.Session() as db:
            row = RedemptionCode(**{"code": code_text, "status": "used" if used_at else "unused",
                "used_at": used_at, "used_team_id": 1 if used_at else None,
                "used_by_email": "member@example.test" if used_at else None,
                "has_warranty": False, "pool_type": "normal", "extension_days": 0, **fields})
            db.add(row)
            for at in active_times:
                db.add(RedemptionRecord(code=code_text, email="member@example.test", team_id=1,
                    account_id="fixture-workspace", redeemed_at=at, status="active"))
            await db.commit()
            return row.id

    async def expiry(self, row_id):
        async with self.Session() as db:
            row = await db.get(RedemptionCode, row_id)
            return await self.service._resolve_auto_kick_expiry_date(db, row)

    async def test_old_one_day_and_current_thirty_days_coexist_and_scan_only_old_due(self):
        start = self.now - timedelta(days=2)
        old = await self.insert("LEGACY-ONE", used_at=start, active_times=[start], legacy_usage_period_days=1)
        current = await self.insert("CURRENT-THIRTY", used_at=start, active_times=[start])
        self.assertEqual(await self.expiry(old), start + timedelta(days=1))
        self.assertEqual(await self.expiry(current), start + timedelta(days=30))
        with patch("app.services.warranty.get_now", return_value=self.now):
            async with self.Session() as db:
                scan = await self.service.scan_expired_warranty_codes(db)
        self.assertTrue(scan["success"])
        self.assertEqual([row["code"] for row in scan["codes"]], ["LEGACY-ONE"])

    async def test_unused_legacy_card_keeps_no_deadline_until_original_first_use(self):
        old = await self.insert("LEGACY-UNUSED", legacy_usage_period_days=1)
        self.assertIsNone(await self.expiry(old))
        async with self.Session() as db:
            row = await db.get(RedemptionCode, old)
            row.used_at = self.now
            row.status = "used"
            db.add(RedemptionRecord(code=row.code, email="member@example.test", team_id=1,
                account_id="fixture-workspace", redeemed_at=self.now, status="active"))
            await db.commit()
        self.assertEqual(await self.expiry(old), self.now + timedelta(days=1))

    async def test_extension_and_earliest_active_anchor_remain_live_editable(self):
        earliest = self.now - timedelta(days=2)
        latest = self.now - timedelta(hours=1)
        old = await self.insert("LEGACY-EXTENSION", used_at=latest, active_times=[earliest, latest],
                                legacy_usage_period_days=1, extension_days=2)
        self.assertEqual(await self.expiry(old), earliest + timedelta(days=3))
        async with self.Session() as db:
            row = await db.get(RedemptionCode, old)
            row.extension_days = 3
            await db.commit()
        self.assertEqual(await self.expiry(old), earliest + timedelta(days=4))

    async def test_explicit_hours_use_latest_active_and_ignore_ordinary_policy(self):
        earliest = self.now - timedelta(days=2)
        latest = self.now - timedelta(hours=1)
        old = await self.insert("LEGACY-HOURS", used_at=earliest, active_times=[earliest, latest],
            legacy_usage_period_days=1, valid_hours_after_redeem=6, extension_days=99)
        self.assertEqual(await self.expiry(old), latest + timedelta(hours=6))

    async def test_warranty_hours_days_and_fixed_deadlines_keep_precedence(self):
        start = self.now - timedelta(days=2)
        hourly = await self.insert("LEGACY-WARRANTY", used_at=start, active_times=[start],
            legacy_usage_period_days=1, has_warranty=True, warranty_hours=12, warranty_days=30, extension_days=2)
        days = await self.insert("LEGACY-WARRANTY-DAYS", used_at=start, active_times=[start],
            legacy_usage_period_days=1, has_warranty=True, warranty_days=5, extension_days=1)
        deadline = self.now + timedelta(hours=3)
        fixed = await self.insert("LEGACY-FIXED", used_at=start, active_times=[start],
            legacy_usage_period_days=1, absolute_expires_at=deadline, valid_hours_after_redeem=99,
            has_warranty=True, warranty_hours=12, extension_days=6)
        self.assertEqual(await self.expiry(hourly), start + timedelta(hours=60))
        self.assertEqual(await self.expiry(days), start + timedelta(days=6))
        self.assertEqual(await self.expiry(fixed), deadline)

    async def test_display_and_real_kick_share_legacy_one_day_without_using_redeem_deadline(self):
        start = self.now - timedelta(days=2)
        old = await self.insert("LEGACY-DISPLAY", used_at=start, active_times=[start], legacy_usage_period_days=1,
            expires_at=datetime(2030, 1, 1))
        async with self.Session() as db:
            row = await db.get(RedemptionCode, old)
            shown = await self.service._resolve_display_expiry_date(db, row)
        self.assertEqual(shown, start + timedelta(days=1))

    async def test_destroyed_code_is_never_resurrected_or_kicked_again(self):
        start = self.now - timedelta(days=2)
        await self.insert("LEGACY-DESTROYED", used_at=start, active_times=[start], legacy_usage_period_days=1,
                          status="destroyed")
        with patch("app.services.warranty.get_now", return_value=self.now):
            async with self.Session() as db:
                scan = await self.service.scan_expired_warranty_codes(db)
                result = await self.service.kick_and_destroy_expired_warranty_code(db, "LEGACY-DESTROYED")
        self.assertEqual(scan["codes"], [])
        self.assertEqual(result["category"], "skipped")
        self.service.team_service.remove_invite_or_member.assert_not_awaited()

    async def test_exact_expiry_is_not_early_and_remote_failure_keeps_binding_for_retry(self):
        start = self.now - timedelta(days=1)
        old = await self.insert("LEGACY-BOUNDARY", used_at=start, active_times=[start], legacy_usage_period_days=1)
        with patch("app.services.warranty.get_now", return_value=self.now):
            async with self.Session() as db:
                result = await self.service.kick_and_destroy_expired_warranty_code(db, "LEGACY-BOUNDARY")
        self.assertEqual(result["category"], "skipped")
        self.service.team_service.remove_invite_or_member.assert_not_awaited()
        self.service.team_service.remove_invite_or_member.return_value = {"success": False, "error": "fixture timeout"}
        with patch("app.services.warranty.get_now", return_value=self.now + timedelta(microseconds=1)):
            async with self.Session() as db:
                failed = await self.service.kick_and_destroy_expired_warranty_code(db, "LEGACY-BOUNDARY")
                row = await db.get(RedemptionCode, old)
                record = await db.scalar(select(RedemptionRecord).where(RedemptionRecord.code == row.code))
                self.assertEqual((row.status, record.status), ("used", "active"))
                self.assertEqual(row.used_at, start)
        self.assertEqual(failed["category"], "failed")
        self.assertEqual(await self.expiry(old), self.now)
        self.service.team_service.remove_invite_or_member.return_value = {"success": True}
        with patch("app.services.warranty.get_now", return_value=self.now + timedelta(seconds=1)):
            async with self.Session() as db:
                success = await self.service.kick_and_destroy_expired_warranty_code(db, "LEGACY-BOUNDARY")
                row = await db.get(RedemptionCode, old)
                record = await db.scalar(select(RedemptionRecord).where(RedemptionRecord.code == row.code))
            self.assertEqual((row.status, record.status), ("destroyed", "revoked"))
        self.assertEqual(success["category"], "expired")
