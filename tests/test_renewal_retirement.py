import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
from app.main import app
from app.models import RedemptionCode, RedemptionRecord, Setting, Team
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LEGACY_RENEWAL_ROUTES = [
    ("POST", "/warranty/renewal-request", {"email": "user@example.com", "code": "OLD-CODE"}),
    ("GET", "/admin/renewal-requests", None),
    ("GET", "/admin/renewal-requests/pending-count", None),
    ("GET", "/admin/renewal-requests/api", None),
    ("POST", "/admin/renewal-requests/1/extend", {"extension_days": 7}),
    ("POST", "/admin/renewal-requests/1/ignore", {"admin_note": "retired"}),
]
RENEWAL_REMINDER_SETTING = "warranty_renewal_reminder_days"


class RenewalRetirementRouteTests(unittest.TestCase):
    def test_six_legacy_renewal_routes_return_404(self):
        client = TestClient(app)
        try:
            for method, path, payload in LEGACY_RENEWAL_ROUTES:
                with self.subTest(method=method, path=path):
                    response = client.request(method, path, json=payload)
                    self.assertEqual(response.status_code, 404)
        finally:
            client.close()

    def test_openapi_has_no_renewal_routes(self):
        paths = app.openapi().get("paths", {})
        retired_paths = [path for path in paths if "renewal" in path.lower()]
        self.assertEqual(retired_paths, [])

    def test_user_html_and_assets_have_no_renewal_entry(self):
        files = [
            PROJECT_ROOT / "app/templates/user/redeem.html",
            PROJECT_ROOT / "app/static/js/redeem.js",
            PROJECT_ROOT / "app/static/css/user.css",
        ]
        combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
        self.assertNotIn("renewal", combined.lower())
        self.assertNotIn("续期", combined)

    def test_admin_html_has_no_pending_renewal_entry(self):
        template_root = PROJECT_ROOT / "app/templates"
        combined = "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted(template_root.rglob("*.html"))
        )
        # Product copy may still explain that a rebinding does not extend
        # warranty time; only the retired renewal-request entry must be absent.
        for marker in (
            "/renewal-request",
            "renewal-requests",
            "续期申请",
            "待处理续期",
            "warranty_renewal_reminder_days",
        ):
            self.assertNotIn(marker.lower(), combined.lower())
        self.assertNotIn("待处理任务", combined)


class RenewalRetirementMigrationTests(unittest.TestCase):
    def setUp(self):
        settings_service.clear_cache()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "renewal-retirement.db"
        engine = create_engine(f"sqlite:///{self.db_path}", poolclass=NullPool)
        Base.metadata.create_all(engine)
        engine.dispose()

        requested_at = "2026-08-20 10:00:00"
        handled_at = "2026-08-20 11:00:00"
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(
                """
                INSERT INTO redemption_codes
                    (code, status, has_warranty, warranty_days, extension_days, pool_type, reusable_by_seat)
                VALUES (?, 'used', 1, 30, 10, 'normal', 0)
                """,
                ("LEGACY-RENEWAL-CODE",),
            )
            conn.execute(
                """
                CREATE TABLE renewal_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email VARCHAR(255) NOT NULL,
                    code VARCHAR(32),
                    team_id INTEGER,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    requested_at DATETIME,
                    handled_at DATETIME,
                    extension_days INTEGER,
                    admin_note TEXT,
                    FOREIGN KEY(code) REFERENCES redemption_codes(code),
                    FOREIGN KEY(team_id) REFERENCES teams(id)
                )
                """
            )
            conn.executemany(
                """
                INSERT INTO renewal_requests
                    (id, email, code, status, requested_at, handled_at, extension_days, admin_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (1, "pending@example.com", "LEGACY-RENEWAL-CODE", "pending", requested_at, None, None, None),
                    (2, "extended@example.com", "LEGACY-RENEWAL-CODE", "extended", requested_at, handled_at, 10, "approved"),
                    (3, "ignored@example.com", "LEGACY-RENEWAL-CODE", "ignored", requested_at, handled_at, None, "declined"),
                    (4, "processed@example.com", "LEGACY-RENEWAL-CODE", "processed", requested_at, handled_at, 3, "legacy processed"),
                ],
            )
            conn.execute(
                "INSERT INTO settings (key, value, description) VALUES (?, '7', 'legacy renewal reminder')",
                (RENEWAL_REMINDER_SETTING,),
            )
            conn.commit()

    def tearDown(self):
        settings_service.clear_cache()
        self.temp_dir.cleanup()

    def _run_migration(self):
        settings_service._cache[RENEWAL_REMINDER_SETTING] = "7"
        with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{self.db_path}"):
            run_auto_migration()
        self.assertNotIn(RENEWAL_REMINDER_SETTING, settings_service._cache)

    def _snapshot(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute(
                """
                SELECT id, email, code, status, requested_at, handled_at, extension_days, admin_note
                FROM renewal_requests ORDER BY id
                """
            ).fetchall()
            foreign_keys = conn.execute("PRAGMA foreign_key_list(renewal_requests)").fetchall()
            indexes = conn.execute("PRAGMA index_list(renewal_requests)").fetchall()
            reminder = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (RENEWAL_REMINDER_SETTING,),
            ).fetchone()
        return rows, foreign_keys, indexes, reminder

    def test_pending_rows_become_retired_and_processed_history_is_preserved(self):
        self._run_migration()
        rows, _, _, _ = self._snapshot()
        by_id = {row[0]: row for row in rows}

        self.assertEqual(by_id[1][3], "retired")
        self.assertEqual(by_id[1][1], "pending@example.com")
        self.assertEqual(by_id[1][2], "LEGACY-RENEWAL-CODE")
        self.assertIsNotNone(by_id[1][5])
        self.assertIn("退役", by_id[1][7])

        self.assertEqual(by_id[2][3:], ("extended", "2026-08-20 10:00:00", "2026-08-20 11:00:00", 10, "approved"))
        self.assertEqual(by_id[3][3:], ("ignored", "2026-08-20 10:00:00", "2026-08-20 11:00:00", None, "declined"))
        self.assertEqual(by_id[4][3:], ("processed", "2026-08-20 10:00:00", "2026-08-20 11:00:00", 3, "legacy processed"))

    def test_legacy_audit_table_has_no_foreign_keys(self):
        self._run_migration()
        rows, foreign_keys, _, _ = self._snapshot()
        self.assertEqual(foreign_keys, [])

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("DELETE FROM redemption_codes WHERE code = 'LEGACY-RENEWAL-CODE'")
            conn.commit()
            retained = conn.execute("SELECT COUNT(*) FROM renewal_requests").fetchone()[0]
        self.assertEqual(retained, len(rows))

    def test_migration_removes_renewal_reminder_setting(self):
        self._run_migration()
        _, _, _, reminder = self._snapshot()
        self.assertIsNone(reminder)

    def test_retirement_migration_is_idempotent(self):
        self._run_migration()
        first = self._snapshot()
        self._run_migration()
        second = self._snapshot()
        self.assertEqual(first, second)


class RenewalRetirementFreshDatabaseTests(unittest.TestCase):
    def test_orm_metadata_and_startup_migration_do_not_create_renewal_table(self):
        self.assertNotIn("renewal_requests", Base.metadata.tables)
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "fresh.db"
            engine = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{db_path}"):
                run_auto_migration()

            with closing(sqlite3.connect(db_path)) as conn:
                tables = {
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
        self.assertNotIn("renewal_requests", tables)

    def test_default_settings_source_does_not_restore_reminder(self):
        source = (PROJECT_ROOT / "init_db.py").read_text(encoding="utf-8")
        self.assertNotIn(RENEWAL_REMINDER_SETTING, source)

    def test_extension_days_remains_a_supported_code_field(self):
        column = RedemptionCode.__table__.columns["extension_days"]
        self.assertIsNotNone(column)
        self.assertEqual(column.default.arg, 0)
        self.assertNotIn("renewal_requests", RedemptionCode.__mapper__.relationships)


class RenewalRetirementBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def test_auto_kick_has_no_dismissed_renewal_result(self):
        async with self.Session() as session:
            team = Team(
                id=990,
                email="owner@example.com",
                access_token_encrypted="token",
                account_id="acct-renewal-retired",
                team_name="Retirement Auto Kick",
                current_members=1,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            used_at = get_now() - timedelta(days=40)
            session.add_all([
                team,
                RedemptionCode(
                    code="RETIREMENT-AUTO-KICK",
                    status="used",
                    has_warranty=True,
                    warranty_days=30,
                    used_by_email="expired@example.com",
                    used_team_id=990,
                    used_at=used_at,
                    warranty_expires_at=used_at + timedelta(days=30),
                ),
                RedemptionRecord(
                    email="expired@example.com",
                    code="RETIREMENT-AUTO-KICK",
                    team_id=990,
                    account_id="acct-renewal-retired",
                    redeemed_at=used_at,
                    is_warranty_redemption=True,
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()

            async def stub_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                self.assertEqual((team_id, email), (990, "expired@example.com"))
                self.assertFalse(sync_redemption_records)
                return {"success": True, "message": "removed", "error": None}

            service.team_service.remove_invite_or_member = stub_remove
            result = await service.run_warranty_auto_kick(session)

            self.assertTrue(result["success"])
            self.assertEqual(result["expired"], 1)
            self.assertEqual(result["destroyed"], 1)
            self.assertNotIn("dismissed_renewal_requests", result)
            self.assertNotIn("dismissed_renewal_requests", result["results"][0])

    async def test_warranty_bulk_edit_preserves_manual_extension_days(self):
        async with self.Session() as session:
            used_at = get_now() - timedelta(days=10)
            team = Team(
                id=909,
                email="owner-909@example.com",
                access_token_encrypted="token-909",
                account_id="account-909",
                team_name="Extension Test Team",
                current_members=2,
                max_members=5,
                status="active",
                pool_type="normal",
            )
            session.add(team)
            await session.flush()
            session.add_all([
                RedemptionCode(
                    code="MANUAL-EXTENSION-REMAINS",
                    status="used",
                    has_warranty=True,
                    warranty_days=30,
                    extension_days=9,
                    used_by_email="extended@example.com",
                    used_team_id=team.id,
                    used_at=used_at,
                    warranty_expires_at=used_at + timedelta(days=39),
                ),
                RedemptionRecord(
                    email="extended@example.com",
                    code="MANUAL-EXTENSION-REMAINS",
                    team_id=team.id,
                    account_id=team.account_id,
                    redeemed_at=used_at,
                    status="active",
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            result = await RedemptionService().bulk_update_codes(
                ["MANUAL-EXTENSION-REMAINS"],
                session,
                warranty_days=60,
            )
            refreshed = (
                await session.execute(
                    select(RedemptionCode).where(RedemptionCode.code == "MANUAL-EXTENSION-REMAINS")
                )
            ).scalar_one()

            self.assertTrue(result["success"])
            self.assertEqual(refreshed.warranty_days, 60)
            self.assertEqual(refreshed.extension_days, 9)
            expected = used_at + timedelta(days=69)
            self.assertLess(abs((refreshed.warranty_expires_at - expected).total_seconds()), 5)


if __name__ == "__main__":
    unittest.main()
