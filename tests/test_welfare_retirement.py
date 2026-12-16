import sqlite3
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import Base, get_db
from app.db_migrations import run_auto_migration
from app.dependencies.auth import require_admin
from app.main import app
from app.models import RedemptionCode, RedemptionRecord, Setting, Team, TeamEmailMapping
from app.routes.admin import BatchRefreshRequest, TeamImportRequest
from app.services.auth_file_export import AuthFileExportService
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


RETIRED_SETTING_VALUES = {
    "welfare_common_code": "",
    "welfare_common_code_limit": "0",
    "welfare_common_code_used_count": "0",
    "welfare_common_code_generated_at": "",
    "welfare_common_code_team_id": "0",
}


class WelfareRetirementRouteAndSchemaTests(unittest.TestCase):
    def test_retired_welfare_routes_return_404(self):
        client = TestClient(app)
        requests = [
            ("GET", "/admin/welfare"),
            ("POST", "/admin/welfare/code/generate"),
            ("POST", "/admin/teams/batch-transfer-pool"),
        ]
        try:
            for method, path in requests:
                with self.subTest(path=path):
                    response = client.request(method, path, json={} if method == "POST" else None)
                    self.assertEqual(response.status_code, 404)
        finally:
            client.close()

    def test_import_openapi_does_not_expose_pool_type(self):
        schema = TeamImportRequest.model_json_schema()
        self.assertNotIn("pool_type", schema.get("properties", {}))

    def test_legacy_welfare_import_is_explicitly_rejected(self):
        with self.assertRaisesRegex(ValidationError, "福利 Team 池已退役"):
            TeamImportRequest.model_validate({
                "import_type": "single",
                "access_token": "token",
                "pool_type": "welfare",
            })

    def test_legacy_normal_import_is_accepted_without_schema_field(self):
        request = TeamImportRequest.model_validate({
            "import_type": "single",
            "access_token": "token",
            "pool_type": "normal",
        })
        self.assertFalse(hasattr(request, "pool_type"))

    def test_batch_refresh_rejects_retired_pool_parameter(self):
        with self.assertRaisesRegex(ValidationError, "pool_type 参数已退役"):
            BatchRefreshRequest.model_validate({"all_in_pool": True, "pool_type": "welfare"})

    def test_nested_json_pool_type_is_rejected_before_normalization(self):
        nested = {
            "teams": [{
                "metadata": {"source": "legacy", "pool_type": "welfare"},
                "token": {"access_token": "at-token"},
            }]
        }
        with self.assertRaisesRegex(ValidationError, "福利 Team 池已退役"):
            TeamImportRequest.model_validate({
                "import_type": "json",
                "content": json.dumps(nested),
            })

    def test_nested_invalid_pool_type_is_rejected(self):
        nested = {"token": {"access_token": "at-token", "pool_type": "other"}}
        with self.assertRaisesRegex(ValidationError, "非法 pool_type"):
            TeamImportRequest.model_validate({
                "import_type": "json",
                "content": json.dumps(nested),
            })

    @staticmethod
    def _override_db(session):
        async def override_get_db():
            yield session
        return override_get_db

    @staticmethod
    def _override_admin():
        return {"username": "test-admin", "is_admin": True}

    def _install_route_overrides(self, session):
        app.dependency_overrides[require_admin] = self._override_admin
        app.dependency_overrides[get_db] = self._override_db(session)

    def _clear_route_overrides(self):
        app.dependency_overrides.pop(require_admin, None)
        app.dependency_overrides.pop(get_db, None)

    def test_json_import_route_rejects_nested_welfare_payload(self):
        client = TestClient(app)
        self._install_route_overrides(SimpleNamespace())
        try:
            response = client.post(
                "/admin/teams/import",
                json={
                    "import_type": "json",
                    "content": json.dumps({
                        "teams": [{
                            "metadata": {"pool_type": "welfare"},
                            "token": {"access_token": "at-token"},
                        }]
                    }),
                },
            )
            self.assertEqual(response.status_code, 422)
            self.assertIn("福利 Team 池已退役", response.text)
        finally:
            self._clear_route_overrides()
            client.close()

    def test_normal_json_without_pool_type_remains_accepted_by_route(self):
        async def fake_import_team_json(json_text, db_session):
            yield {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0}

        client = TestClient(app)
        self._install_route_overrides(SimpleNamespace())
        try:
            with patch("app.routes.admin.team_service.import_team_json", new=fake_import_team_json) as importer:
                response = client.post(
                    "/admin/teams/import",
                    json={
                        "import_type": "json",
                        "content": json.dumps({
                            "metadata": {"source": "CLIProxyAPI"},
                            "token": {"access_token": "at-token"},
                        }),
                    },
                )
            self.assertEqual(response.status_code, 200)
            self.assertIn('"type": "finish"', response.text)
        finally:
            self._clear_route_overrides()
            client.close()

    def test_admin_team_info_rejects_welfare_and_normal_info_still_works(self):
        welfare_team = SimpleNamespace(pool_type="welfare", access_token_encrypted="encrypted-welfare")
        normal_team = SimpleNamespace(pool_type="normal", access_token_encrypted="encrypted-normal")
        client = TestClient(app)
        welfare_db = SimpleNamespace(get=AsyncMock(return_value=welfare_team))
        self._install_route_overrides(welfare_db)
        try:
            decrypting_service = AsyncMock(side_effect=AssertionError("must not decrypt retired welfare Team"))
            with patch("app.routes.admin.team_service.get_team_by_id", new=decrypting_service):
                response = client.get("/admin/teams/700/info")
            self.assertEqual(response.status_code, 404)
            decrypting_service.assert_not_awaited()

            normal_db = SimpleNamespace(get=AsyncMock(return_value=normal_team))
            app.dependency_overrides[get_db] = self._override_db(normal_db)
            normal_result = {
                "success": True,
                "team": {"id": 701, "access_token": "decrypted-normal-token"},
                "team_accounts": [],
                "error": None,
            }
            with patch("app.routes.admin.team_service.get_team_by_id", new=AsyncMock(return_value=normal_result)):
                response = client.get("/admin/teams/701/info")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["team"]["access_token"], "decrypted-normal-token")
        finally:
            self._clear_route_overrides()
            client.close()


class WelfareRetirementMigrationTests(unittest.TestCase):
    def setUp(self):
        settings_service.clear_cache()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "retirement.db"
        self.engine = create_engine(f"sqlite:///{self.db_path}", poolclass=NullPool)
        Base.metadata.create_all(self.engine)

        now = get_now()
        with Session(self.engine) as session:
            welfare_team = Team(
                id=700,
                email="legacy-owner@example.com",
                access_token_encrypted="legacy-token",
                account_id="legacy-account",
                team_name="Legacy Welfare Team",
                current_members=2,
                max_members=6,
                status="active",
                pool_type="welfare",
                seat_source="real",
                warranty_seat_enabled=True,
            )
            normal_team = Team(
                id=701,
                email="normal-owner@example.com",
                access_token_encrypted="normal-token",
                account_id="normal-account",
                team_name="Normal Team",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
                seat_source="real",
            )
            session.add_all([welfare_team, normal_team])
            session.flush()

            legacy_code = RedemptionCode(
                code="LEGACY-WELFARE-CODE",
                status="used",
                pool_type="welfare",
                reusable_by_seat=True,
                used_by_email="legacy-user@example.com",
                used_team_id=700,
                used_at=now - timedelta(days=2),
            )
            reusable_normal_code = RedemptionCode(
                code="LEGACY-REUSABLE-CODE",
                status="unused",
                pool_type="normal",
                reusable_by_seat=True,
                expires_at=now + timedelta(days=30),
            )
            normal_code = RedemptionCode(
                code="NORMAL-SAFE-CODE",
                status="unused",
                pool_type="normal",
                reusable_by_seat=False,
                expires_at=now + timedelta(days=30),
            )
            session.add_all([legacy_code, reusable_normal_code, normal_code])
            session.flush()
            session.add(RedemptionRecord(
                email="legacy-user@example.com",
                code="LEGACY-WELFARE-CODE",
                team_id=700,
                account_id="legacy-account",
            ))
            for key in RETIRED_SETTING_VALUES:
                session.add(Setting(key=key, value=f"stale-{key}"))
            session.commit()
        # Windows 下 SQLite 连接池会持有文件句柄；迁移测试后续只用 sqlite3，提前释放。
        self.engine.dispose()

    def tearDown(self):
        settings_service.clear_cache()
        self.temp_dir.cleanup()

    def _run_migration(self):
        settings_service._cache["welfare_common_code"] = "STALE-CACHED-CODE"
        with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{self.db_path}"):
            run_auto_migration()
        self.assertNotIn("welfare_common_code", settings_service._cache)

    def _snapshot(self):
        conn = sqlite3.connect(self.db_path)
        try:
            teams = conn.execute(
                "SELECT id, pool_type, seat_source, warranty_seat_enabled FROM teams ORDER BY id"
            ).fetchall()
            codes = conn.execute(
                "SELECT code, status, expires_at, pool_type, reusable_by_seat FROM redemption_codes ORDER BY code"
            ).fetchall()
            records = conn.execute(
                "SELECT email, code, team_id FROM redemption_records ORDER BY id"
            ).fetchall()
            stored_settings = dict(conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'welfare_common_code%'"
            ).fetchall())
            return teams, codes, records, stored_settings
        finally:
            conn.close()

    def test_migration_retires_settings_and_codes_but_preserves_history(self):
        self._run_migration()
        teams, codes, records, stored_settings = self._snapshot()

        self.assertEqual(stored_settings, RETIRED_SETTING_VALUES)
        self.assertEqual(teams[0], (700, "welfare", "real", 1))
        self.assertEqual(teams[1][1], "normal")
        self.assertEqual(records, [("legacy-user@example.com", "LEGACY-WELFARE-CODE", 700)])

        code_map = {row[0]: row[1:] for row in codes}
        self.assertEqual(code_map["LEGACY-WELFARE-CODE"][0], "expired")
        self.assertIsNotNone(code_map["LEGACY-WELFARE-CODE"][1])
        # normal + reusable_by_seat is a legitimate non-welfare source and
        # must survive welfare retirement migration unchanged.
        self.assertEqual(code_map["LEGACY-REUSABLE-CODE"][0], "unused")
        self.assertIsNotNone(code_map["LEGACY-REUSABLE-CODE"][1])
        self.assertEqual(code_map["NORMAL-SAFE-CODE"][0], "unused")

    def test_migration_is_idempotent(self):
        self._run_migration()
        first_snapshot = self._snapshot()
        self._run_migration()
        second_snapshot = self._snapshot()
        self.assertEqual(first_snapshot, second_snapshot)


class WelfareRetirementAsyncTests(unittest.IsolatedAsyncioTestCase):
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

    @staticmethod
    def _team(team_id, pool_type="normal", **kwargs):
        values = {
            "id": team_id,
            "email": f"owner-{team_id}@example.com",
            "access_token_encrypted": f"token-{team_id}",
            "account_id": f"acct-{team_id}",
            "team_name": f"Team {team_id}",
            "current_members": 0,
            "max_members": 6,
            "status": "active",
            "pool_type": pool_type,
        }
        values.update(kwargs)
        return Team(**values)

    async def test_welfare_setting_code_is_always_invalid(self):
        async with self.Session() as session:
            session.add(Setting(key="welfare_common_code", value="SETTING-WELFARE-CODE"))
            await session.commit()
            result = await RedemptionService().validate_code("SETTING-WELFARE-CODE", session)

        self.assertTrue(result["success"])
        self.assertFalse(result["valid"])
        self.assertIn("永久无效", result["reason"])

    async def test_normal_reusable_code_requires_explicit_multi_account_migration(self):
        async with self.Session() as session:
            session.add(self._team(805, "normal", max_members=2))
            session.add(RedemptionCode(
                code="NORMAL-REUSABLE-SAFE",
                status="unused",
                pool_type="normal",
                reusable_by_seat=True,
                expires_at=get_now() + timedelta(days=10),
            ))
            await session.commit()

            result = await RedemptionService().validate_code("NORMAL-REUSABLE-SAFE", session)
            stored = await session.get(RedemptionCode, 1)

        self.assertFalse(result["valid"])
        self.assertIn("迁移", result["reason"])
        self.assertIsNone(result["redemption_code"])
        self.assertEqual(stored.status, "unused")
        self.assertTrue(stored.reusable_by_seat)

    async def test_legacy_shadow_code_never_revives(self):
        async with self.Session() as session:
            code = RedemptionCode(
                code="SHADOW-NEVER-REVIVE",
                status="used",
                used_at=get_now() - timedelta(days=1),
                pool_type="welfare",
                reusable_by_seat=True,
            )
            session.add(code)
            await session.commit()

            service = RedemptionService()
            self.assertTrue(service._sync_code_status_fields(code))
            self.assertEqual(code.status, "expired")
            self.assertLess(code.expires_at, get_now())
            service._clear_code_usage_state(code)
            self.assertEqual(code.status, "expired")

            result = await service.validate_code(code.code, session)
            self.assertFalse(result["valid"])
            self.assertIn("永久无效", result["reason"])

    async def test_admin_code_list_and_stats_include_normal_reusable_codes(self):
        async with self.Session() as session:
            session.add_all([
                RedemptionCode(code="NORMAL-LISTED", status="unused", pool_type="normal", reusable_by_seat=False),
                RedemptionCode(code="WELFARE-HIDDEN", status="expired", pool_type="welfare", reusable_by_seat=True),
                RedemptionCode(code="NORMAL-REUSABLE-LISTED", status="expired", pool_type="normal", reusable_by_seat=True),
            ])
            await session.commit()

            service = RedemptionService()
            listed = await service.get_all_codes(session, pool_type=None)
            stats = await service.get_stats(session, pool_type="normal")

        self.assertEqual(
            {item["code"] for item in listed["codes"]},
            {"NORMAL-LISTED", "NORMAL-REUSABLE-LISTED"},
        )
        self.assertEqual(listed["total"], 2)
        self.assertEqual(stats["total"], 2)

    async def test_historical_records_query_remains_cross_pool(self):
        async with self.Session() as session:
            normal_team = self._team(800, "normal")
            welfare_team = self._team(801, "welfare")
            session.add_all([normal_team, welfare_team])
            await session.flush()
            session.add_all([
                RedemptionCode(code="NORMAL-HISTORY", status="used", pool_type="normal"),
                RedemptionCode(code="WELFARE-HISTORY", status="expired", pool_type="welfare", reusable_by_seat=True),
            ])
            await session.flush()
            session.add_all([
                RedemptionRecord(email="normal@example.com", code="NORMAL-HISTORY", team_id=800, account_id="acct-800"),
                RedemptionRecord(email="legacy@example.com", code="WELFARE-HISTORY", team_id=801, account_id="acct-801"),
            ])
            await session.commit()

            records = await RedemptionService().get_all_records(session)

        self.assertEqual(records["total"], 2)
        self.assertEqual({item["code"] for item in records["records"]}, {"NORMAL-HISTORY", "WELFARE-HISTORY"})

    async def test_normal_code_team_selection_excludes_welfare_team(self):
        async with self.Session() as session:
            session.add_all([
                self._team(810, "normal", warranty_seat_enabled=False),
                self._team(811, "welfare", warranty_seat_enabled=False),
            ])
            await session.commit()
            result = await TeamService().get_available_teams(
                session,
                pool_type="normal",
                warranty_required=False,
            )

        self.assertTrue(result["success"])
        self.assertEqual([team["id"] for team in result["teams"]], [810])

    async def test_retired_team_remote_mutations_and_token_export_are_blocked(self):
        async with self.Session() as session:
            welfare_team = self._team(815, "welfare")
            session.add(welfare_team)
            await session.commit()

            service = TeamService()
            service.ensure_access_token = AsyncMock(side_effect=AssertionError("不应刷新福利 Team Token"))
            update_result = await service.update_team(815, session, email="changed@example.com")
            members_result = await service.get_team_members(815, session)
            export_result = await AuthFileExportService().build_team_auth_file(815, session)
            stored_team = await session.get(Team, 815)

        self.assertFalse(update_result["success"])
        self.assertFalse(members_result["success"])
        self.assertFalse(export_result["success"])
        self.assertEqual(stored_team.email, "owner-815@example.com")

    async def test_retired_team_info_service_never_decrypts_credentials(self):
        async with self.Session() as session:
            session.add(self._team(816, "welfare", access_token_encrypted="welfare-encrypted"))
            await session.commit()

            service = TeamService()
            with patch("app.services.team.encryption_service.decrypt_token", side_effect=AssertionError("must not decrypt")):
                result = await service.get_team_by_id(816, session)

        self.assertFalse(result["success"])
        self.assertIsNone(result["team"])
        self.assertIn("退役", result["error"])

    async def test_generated_codes_are_fixed_normal_and_not_reusable(self):
        async with self.Session() as session:
            service = RedemptionService()
            single = await service.generate_code_single(session, code="NORMAL-GENERATED")
            batch = await service.generate_code_batch(session, count=2)
            rows = (await session.execute(select(RedemptionCode))).scalars().all()

        self.assertTrue(single["success"])
        self.assertTrue(batch["success"])
        self.assertTrue(all(row.pool_type == "normal" for row in rows))
        self.assertTrue(all(not row.reusable_by_seat for row in rows))

    async def test_token_prefetch_and_periodic_sync_only_process_normal_teams(self):
        async with self.Session() as session:
            old_time = get_now() - timedelta(days=20)
            session.add_all([
                self._team(820, "normal", refresh_token_encrypted="rt-normal", created_at=old_time, last_sync=old_time),
                self._team(821, "welfare", refresh_token_encrypted="rt-welfare", created_at=old_time, last_sync=old_time),
            ])
            await session.commit()

            service = TeamService()
            refresh_calls = []

            async def fake_ensure(team, db_session, force_refresh=False):
                refresh_calls.append(team.id)
                return "new-token"

            service.ensure_access_token = fake_ensure
            refresh_stats = await service.proactive_refresh_tokens(session)

            sync_calls = []

            async def fake_sync(team_id, db_session, force_refresh=False, reconcile_members=True):
                sync_calls.append((team_id, reconcile_members))
                return {"success": True, "message": "ok", "error": None}

            service.sync_team_info = fake_sync
            sync_stats = await service.sync_teams_due_for_periodic_refresh(session, refresh_interval_days=7)

        self.assertEqual(refresh_stats["total"], 1)
        self.assertEqual(refresh_calls, [820])
        self.assertEqual(sync_stats["total"], 1)
        self.assertEqual(sync_calls, [(820, True)])

    async def test_warranty_auto_kick_scan_only_returns_normal_team_codes(self):
        async with self.Session() as session:
            normal_team = self._team(830, "normal")
            welfare_team = self._team(831, "welfare")
            session.add_all([normal_team, welfare_team])
            await session.flush()
            used_at = get_now() - timedelta(days=60)
            normal_code = RedemptionCode(
                    code="NORMAL-KICK-CANDIDATE",
                    status="used",
                    pool_type="normal",
                    used_by_email="normal@example.com",
                    used_team_id=830,
                    used_at=used_at,
                    has_warranty=False,
                )
            session.add_all([
                normal_code,
                RedemptionRecord(
                    email="normal@example.com",
                    code=normal_code.code,
                    team_id=830,
                    account_id="account-830",
                    redeemed_at=used_at,
                    status="active",
                ),
                RedemptionCode(
                    code="WELFARE-KICK-IGNORED",
                    status="expired",
                    pool_type="welfare",
                    reusable_by_seat=True,
                    used_by_email="legacy@example.com",
                    used_team_id=831,
                    used_at=used_at,
                    has_warranty=False,
                ),
                Setting(key="auto_kick_usage_period_days", value="30"),
            ])
            await session.commit()

            result = await WarrantyService().scan_expired_warranty_codes(session)

        self.assertEqual([item["code"] for item in result["codes"]], ["NORMAL-KICK-CANDIDATE"])

    async def test_member_cleanup_scans_only_normal_teams(self):
        async with self.Session() as session:
            normal_team = self._team(840, "normal")
            welfare_team = self._team(841, "welfare")
            session.add_all([normal_team, welfare_team])
            await session.flush()
            since = get_now() - timedelta(days=60)
            created_at = get_now() - timedelta(days=40)
            session.add_all([
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(key="auto_kick_unauthorized_enabled_since", value=since.isoformat()),
                Setting(key="auto_kick_admin_invited_enabled", value="true"),
                Setting(key="auto_kick_admin_invited_enabled_since", value=since.isoformat()),
                Setting(key="auto_kick_admin_invited_period_days", value="30"),
                TeamEmailMapping(
                    team_id=840,
                    email="normal-unauthorized@example.com",
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=get_now(),
                ),
                TeamEmailMapping(
                    team_id=841,
                    email="welfare-unauthorized@example.com",
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=get_now(),
                ),
                TeamEmailMapping(
                    team_id=840,
                    email="normal-admin@example.com",
                    status="joined",
                    source="admin_add",
                    is_admin_invited=True,
                    created_at=created_at,
                ),
                TeamEmailMapping(
                    team_id=841,
                    email="welfare-admin@example.com",
                    status="joined",
                    source="admin_add",
                    is_admin_invited=True,
                    created_at=created_at,
                ),
            ])
            await session.commit()

            service = WarrantyService()
            unauthorized = await service.scan_unauthorized_team_members(session)
            admin_invited = await service.scan_admin_invited_expired_members(session)

        self.assertEqual([item["team_id"] for item in unauthorized["candidates"]], [840, 840])
        self.assertEqual([item["team_id"] for item in admin_invited["candidates"]], [840])


if __name__ == "__main__":
    unittest.main()
