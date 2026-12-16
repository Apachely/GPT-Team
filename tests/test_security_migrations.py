from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
import app.register.models  # noqa: F401 - register all cross-module foreign-key targets
from app.models import (
    Account,
    AgentLevel,
    AgentPricePolicy,
    AgentPricePolicyItem,
    CardProduct,
    ProductLevelPrice,
    Team,
    TeamSeatPool,
)
from app.dependencies.auth import (
    get_principal,
    require_admin,
    require_session_admin,
    require_super_admin_session,
)
from app.middleware.csrf import CSRFMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.services.account_auth import AccountBootstrapSettings, AccountService
from app.services.agent_number import is_agent_no


class LegacyAccountMigrationTests(unittest.TestCase):
    def test_premium_seat_pools_default_enabled_and_backfilled_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "premium-seat-pools.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            from sqlalchemy.orm import Session
            with Session(engine) as session:
                team = Team(
                    email="premium@example.test",
                    access_token_encrypted="encrypted-token",
                    account_id="acct-premium",
                    pool_type="normal",
                )
                session.add(team)
                session.flush()
                session.add(TeamSeatPool(team_id=team.id, enabled=False, manual_limit=0))
                session.commit()
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                enabled = connection.execute(
                    "SELECT enabled FROM team_seat_pools WHERE team_id = 1"
                ).fetchone()[0]
                marker = connection.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    ("premium_seat_pool_default_enabled_v1_migrated",),
                ).fetchone()[0]

            self.assertEqual(enabled, 1)
            self.assertEqual(marker, "true")

    def test_agent_levels_and_fixed_pricing_preserve_legacy_prices_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-agent-levels.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            from sqlalchemy.orm import Session
            with Session(engine) as session:
                levels = [
                    AgentLevel(rank=0, name="顶级代理", discount_bps=8500, recharge_threshold=500000, consumption_threshold=500000, enabled=True),
                    AgentLevel(rank=1, name="中级代理", discount_bps=9000, recharge_threshold=100000, consumption_threshold=100000, enabled=True),
                    AgentLevel(rank=2, name="初级代理", discount_bps=9500, recharge_threshold=20000, consumption_threshold=20000, enabled=True),
                    AgentLevel(rank=3, name="新手代理", discount_bps=10000, recharge_threshold=0, consumption_threshold=0, enabled=True),
                ]
                session.add_all(levels)
                session.flush()
                session.add_all([
                    Account(agent_uuid="legacy-auto", username="legacy-auto", email="auto@example.test", password_hash="hash", role="agent", status="active", current_level_rank=0, total_recharge_amount=100000, total_consumption_amount=0),
                    Account(agent_uuid="legacy-manual", username="legacy-manual", email="manual@example.test", password_hash="hash", role="agent", status="active", manual_level=1, current_level_rank=1, total_recharge_amount=0, total_consumption_amount=0),
                ])
                product = CardProduct(sku="LEGACY-TEAM", name="旧商品", standard_price=1000, max_markup_bps=1750, status="active")
                session.add(product)
                session.flush()
                session.add(ProductLevelPrice(product_id=product.id, level_id=levels[1].id, level_rank=1, price=800))
                policy = AgentPricePolicy(agent_id=1, mode="percent", value=1000, percent=1000, max_markup_bps=1000, enabled=True)
                session.add(policy)
                session.flush()
                session.add(AgentPricePolicyItem(policy_id=policy.id, product_id=product.id, mode="percent", value=1000, percent=1000, enabled=True))
                session.commit()
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                levels = connection.execute(
                    "SELECT rank, name, discount_bps, recharge_threshold FROM agent_levels ORDER BY rank"
                ).fetchall()
                accounts = dict(connection.execute(
                    "SELECT username, current_level_rank FROM accounts WHERE role = 'agent'"
                ).fetchall())
                manual = connection.execute(
                    "SELECT manual_level FROM accounts WHERE username = 'legacy-manual'"
                ).fetchone()[0]
                settings_rows = dict(connection.execute(
                    "SELECT key, value FROM settings WHERE key IN ('agent_referral_max_depth', 'agent_max_markup_bps', 'agent_level_progression_v2_migrated', 'agent_fixed_pricing_v3_migrated')"
                ).fetchall())
                level_price_count = connection.execute("SELECT COUNT(*) FROM product_level_prices").fetchone()[0]
                percent_item_count = connection.execute("SELECT COUNT(*) FROM agent_price_policy_items WHERE mode = 'percent'").fetchone()[0]
                product_price = connection.execute(
                    "SELECT price FROM product_level_prices WHERE product_id = 1 AND level_id = 2"
                ).fetchone()[0]
                policy_values = connection.execute(
                    "SELECT mode, value, percent, fixed, max_markup_bps FROM agent_price_policies WHERE id = 1"
                ).fetchone()
                product_markup = connection.execute(
                    "SELECT max_markup_bps FROM card_products WHERE id = 1"
                ).fetchone()[0]

            self.assertEqual([row[0] for row in levels], [0, 1, 2, 3])
            self.assertEqual(levels[0][1:], ("新手代理", 10000, 0))
            self.assertEqual([row[2] for row in levels], [10000, 9500, 9000, 8500])
            # Recharge history is preserved but no longer qualifies for rank.
            self.assertEqual(accounts["legacy-auto"], 0)
            self.assertEqual(accounts["legacy-manual"], 2)
            self.assertEqual(manual, 2)
            self.assertEqual(settings_rows["agent_referral_max_depth"], "3")
            self.assertEqual(settings_rows["agent_max_markup_bps"], "0")
            self.assertEqual(settings_rows["agent_level_progression_v2_migrated"], "true")
            self.assertEqual(settings_rows["agent_fixed_pricing_v3_migrated"], "true")
            self.assertEqual(level_price_count, 1)
            self.assertEqual(percent_item_count, 1)
            self.assertEqual(product_price, 800)
            self.assertEqual(policy_values, ("percent", 1000, 1000, None, 1000))
            self.assertEqual(product_markup, 1750)

    def test_missing_must_change_password_column_is_added_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-accounts.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with closing(sqlite3.connect(path)) as connection:
                connection.execute(
                    """
                    INSERT INTO accounts (
                        agent_uuid, username, email, password_hash, role, status,
                        must_change_password, session_version, current_level_rank,
                        total_recharge_amount, total_consumption_amount,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "legacy-admin-uuid", "legacy-admin", "legacy@example.test",
                        "hash-only", "super_admin", "active", 1, 0, 0, 0, 0,
                        "2026-08-24 12:00:00", "2026-08-24 12:00:00",
                    ),
                )
                connection.execute(
                    "ALTER TABLE accounts DROP COLUMN must_change_password"
                )
                connection.commit()

            with patch.object(
                settings, "database_url", f"sqlite+aiosqlite:///{path}"
            ):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                columns = {
                    row[1]: row
                    for row in connection.execute("PRAGMA table_info(accounts)")
                }
                existing_value = connection.execute(
                    "SELECT must_change_password FROM accounts WHERE username = ?",
                    ("legacy-admin",),
                ).fetchone()[0]
                agent_no = connection.execute(
                    "SELECT agent_no FROM accounts WHERE username = ?",
                    ("legacy-admin",),
                ).fetchone()[0]

            column = columns["must_change_password"]
            self.assertEqual(column[3], 1)  # NOT NULL
            self.assertIn(str(column[4]).strip("()'\""), {"0", "false", "FALSE"})
            self.assertEqual(existing_value, 0)
            self.assertIsNone(agent_no)

    def test_legacy_agent_gets_stable_short_public_number(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-agent-number.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with closing(sqlite3.connect(path)) as connection:
                connection.execute(
                    """
                    INSERT INTO accounts (
                        agent_uuid, agent_no, username, email, password_hash, role,
                        status, must_change_password, session_version,
                        current_level_rank, total_recharge_amount,
                        total_consumption_amount, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "00000000-0000-0000-0000-000000000777",
                        "00000000-0000-0000-0000-000000000777",
                        "legacy-agent", "legacy-agent@example.test", "hash-only",
                        "agent", "active", 0, 0, 0, 0, 0,
                        "2026-08-24 12:00:00", "2026-08-24 12:00:00",
                    ),
                )
                connection.commit()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                with closing(sqlite3.connect(path)) as connection:
                    first = connection.execute(
                        "SELECT agent_no FROM accounts WHERE username = ?",
                        ("legacy-agent",),
                    ).fetchone()[0]
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                second = connection.execute(
                    "SELECT agent_no FROM accounts WHERE username = ?",
                    ("legacy-agent",),
                ).fetchone()[0]

            self.assertTrue(is_agent_no(first))
            self.assertEqual(second, first)
            self.assertNotEqual(first, "00000000-0000-0000-0000-000000000777")


    def test_missing_import_payload_column_is_added_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-import-tasks.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with closing(sqlite3.connect(path)) as connection:
                connection.execute(
                    "ALTER TABLE team_import_tasks DROP COLUMN request_payload_encrypted"
                )
                connection.commit()

            with patch.object(
                settings, "database_url", f"sqlite+aiosqlite:///{path}"
            ):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                columns = {
                    row[1]: row
                    for row in connection.execute("PRAGMA table_info(team_import_tasks)")
                }
            self.assertIn("request_payload_encrypted", columns)
            self.assertEqual(columns["request_payload_encrypted"][2].upper(), "TEXT")
            self.assertEqual(columns["request_payload_encrypted"][3], 0)

    def test_agent_application_contact_columns_are_added_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy-agent-applications.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with closing(sqlite3.connect(path)) as connection:
                connection.execute("ALTER TABLE agent_applications DROP COLUMN contact_type")
                connection.execute("ALTER TABLE agent_applications DROP COLUMN contact_value")
                connection.commit()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as connection:
                columns = {
                    row[1]: row
                    for row in connection.execute("PRAGMA table_info(agent_applications)")
                }

            self.assertEqual(columns["contact_type"][2].upper(), "VARCHAR(16)")
            self.assertEqual(columns["contact_value"][2].upper(), "VARCHAR(128)")
            self.assertEqual(columns["contact_type"][3], 0)
            self.assertEqual(columns["contact_value"][3], 0)


class SuperAdminBootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialize_super_admin_requires_first_password_change(self):
        class FakeAccount:
            def __init__(self, **values):
                self.__dict__.update(values)

        class FakeDB:
            def __init__(self):
                self.added = None

            def add(self, value):
                self.added = value

            async def commit(self):
                return None

            async def rollback(self):
                return None

        service = AccountService(AccountBootstrapSettings(
            super_admin_email="admin@example.com",
            super_admin_initial_password="not-logged-secret",
        ))
        service.active_super_admins = AsyncMock(return_value=[])
        db = FakeDB()
        with (
            patch("app.services.account_auth.get_model", return_value=FakeAccount),
            patch.object(
                __import__("app.services.account_auth", fromlist=["auth_service"]).auth_service,
                "get_admin_password_hash",
                AsyncMock(return_value=""),
            ),
            patch.object(
                __import__("app.services.account_auth", fromlist=["auth_service"]).auth_service,
                "hash_password",
                return_value="safe-hash",
            ),
        ):
            initialized = await service.initialize_super_admin(db)

        self.assertTrue(initialized)
        self.assertIsNotNone(db.added)
        self.assertIs(db.added.must_change_password, True)
        self.assertEqual(db.added.password_hash, "safe-hash")


class InitialPasswordAccessTests(unittest.TestCase):
    def test_flagged_super_admin_cannot_bypass_into_admin_route(self):
        app = FastAPI()
        flagged = {
            "id": 1,
            "role": "super_admin",
            "display_name": "管理员",
            "must_change_password": True,
        }
        app.dependency_overrides[get_principal] = lambda: flagged

        @app.get("/admin-protected")
        async def admin_protected(
            principal: dict = Depends(require_super_admin_session),
        ):
            return {"id": principal["id"]}

        @app.post("/change-password")
        async def password_change(principal: dict = Depends(get_principal)):
            return {"allowed": True, "id": principal["id"]}

        client = TestClient(app)
        denied = client.get("/admin-protected")
        allowed = client.post("/change-password")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"], "请先修改初始密码")
        self.assertEqual(allowed.status_code, 200)

    def test_legacy_principal_without_flag_is_not_rejected(self):
        principal = {"id": 2, "role": "super_admin", "display_name": "管理员"}
        request = Request({
            "type": "http",
            "method": "GET",
            "path": "/admin",
            "headers": [],
            "session": {"user": principal},
        })
        result = __import__("asyncio").run(
            require_super_admin_session(request, principal)
        )
        self.assertEqual(result["id"], 2)

    def test_compat_admin_dependencies_also_reject_flagged_principal(self):
        principal = {
            "principal_id": 3,
            "role": "super_admin",
            "display_name": "管理员",
            "must_change_password": True,
        }
        request = Request({
            "type": "http",
            "method": "GET",
            "path": "/admin",
            "headers": [],
            "session": {"user": principal},
        })
        with patch(
            "app.dependencies.auth.get_principal",
            AsyncMock(return_value=principal),
        ):
            with self.assertRaises(HTTPException) as admin_error:
                __import__("asyncio").run(require_admin(request, SimpleNamespace()))
            with self.assertRaises(HTTPException) as log_error:
                __import__("asyncio").run(
                    require_session_admin(request, SimpleNamespace())
                )
        self.assertEqual(admin_error.exception.status_code, 403)
        self.assertEqual(log_error.exception.status_code, 403)


def build_csrf_app() -> FastAPI:
    app = FastAPI()

    @app.get("/session")
    async def make_session(request: Request):
        request.session["user"] = {
            "principal_id": 1,
            "role": "super_admin",
            "is_admin": True,
        }
        return {"session": True}

    @app.post("/write")
    async def write():
        return {"success": True}

    @app.post("/form")
    async def form(request: Request):
        data = await request.form()
        return {"value": data.get("value")}

    @app.post("/public")
    async def public():
        return {"success": True}

    @app.post("/api/v1/protected")
    async def api_key_protected(request: Request):
        if request.headers.get("X-Admin-API-Key") != "valid-scoped-key":
            raise HTTPException(status_code=401, detail="API Key 无效")
        return {"success": True}

    app.add_middleware(CSRFMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="csrf-test-session-secret")
    return app


class SecurityWiringTests(unittest.TestCase):
    def test_private_routes_never_allow_shared_or_browser_caching(self):
        from starlette.responses import Response
        app = FastAPI()
        @app.get('/{path:path}')
        async def page(path: str):
            return Response('fixture',headers={'Cache-Control':'public, max-age=3600'})
        app.add_middleware(SecurityHeadersMiddleware)
        client=TestClient(app)
        for path in ('/admin','/admin/codes','/admin/records','/admin-v2/','/agent/orders','/auth/login'):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).headers['cache-control'],'no-store, private')
        for path in ('/static/app.js','/administrator-guide','/'):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).headers['cache-control'],'public, max-age=3600')

    def test_main_places_session_outside_csrf(self):
        from app.main import app as main_app

        middleware_classes = [item.cls for item in main_app.user_middleware]
        self.assertIn(SessionMiddleware, middleware_classes)
        self.assertIn(CSRFMiddleware, middleware_classes)
        self.assertLess(
            middleware_classes.index(SessionMiddleware),
            middleware_classes.index(CSRFMiddleware),
        )

    def test_main_adds_browser_security_headers(self):
        from app.main import app as main_app

        middleware_classes = [item.cls for item in main_app.user_middleware]
        self.assertIn(SecurityHeadersMiddleware, middleware_classes)

        response = TestClient(main_app).get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertEqual(response.headers["referrer-policy"], "same-origin")
        self.assertEqual(
            response.headers["permissions-policy"],
            "camera=(), microphone=(), geolocation=()",
        )
        if settings.session_cookie_secure:
            self.assertEqual(
                response.headers["strict-transport-security"],
                "max-age=31536000; includeSubDomains",
            )

    def test_admin_and_agent_bases_load_csrf_transport(self):
        root = Path(__file__).resolve().parents[1] / "app" / "templates"
        self.assertIn(
            "/static/js/csrf.js",
            (root / "base.html").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "/static/js/csrf.js",
            (root / "agent" / "agent_base.html").read_text(encoding="utf-8"),
        )


class ValidationRedactionTests(unittest.TestCase):
    def test_main_validation_errors_do_not_echo_request_inputs(self):
        from app.main import app as main_app

        @main_app.post("/test/validation-redaction")
        async def validation_redaction(payload: int):
            return {"payload": payload}

        secret = "validation-secret-token"
        response = TestClient(main_app).post(
            "/test/validation-redaction", json={"access_token": secret}
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn(secret, response.text)
        self.assertNotIn("access_token", response.text)
        self.assertNotIn("input", response.text)


class CSRFMiddlewareTests(unittest.TestCase):
    def test_session_write_requires_same_origin_token(self):
        client = TestClient(build_csrf_app())
        initial = client.get("/session")
        token = initial.headers["x-csrf-token"]
        self.assertEqual(client.cookies.get("csrf_token"), token)

        missing = client.post("/write", headers={"Origin": "http://testserver"})
        wrong = client.post(
            "/write",
            headers={"Origin": "http://testserver", "X-CSRF-Token": "wrong"},
        )
        cross_origin = client.post(
            "/write",
            headers={"Origin": "https://evil.example", "X-CSRF-Token": token},
        )
        accepted = client.post(
            "/write",
            headers={"Origin": "http://testserver", "X-CSRF-Token": token},
        )

        self.assertEqual(missing.status_code, 403)
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(cross_origin.status_code, 403)
        self.assertEqual(accepted.status_code, 200)

    def test_form_token_is_accepted_and_body_is_replayed(self):
        client = TestClient(build_csrf_app())
        token = client.get("/session").headers["x-csrf-token"]
        response = client.post(
            "/form",
            headers={"Origin": "http://testserver"},
            data={"csrf_token": token, "value": "preserved"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], "preserved")

    def test_public_posts_validate_origin_without_requiring_token(self):
        same_origin = TestClient(build_csrf_app()).post(
            "/public", headers={"Origin": "http://testserver"}
        )
        cross_origin = TestClient(build_csrf_app()).post(
            "/public", headers={"Referer": "https://evil.example/form"}
        )
        self.assertEqual(same_origin.status_code, 200)
        self.assertEqual(cross_origin.status_code, 403)

    def test_missing_origin_fails_closed_on_non_development_host(self):
        client = TestClient(build_csrf_app(), base_url="https://service.example")
        client.get("/session")
        response = client.post("/write")
        self.assertEqual(response.status_code, 403)
        self.assertIn("Origin/Referer", response.json()["detail"])

    def test_testclient_missing_origin_remains_compatible(self):
        client = TestClient(build_csrf_app())
        client.get("/session")
        self.assertEqual(client.post("/write").status_code, 200)

    def test_scoped_api_key_bypasses_csrf_but_not_api_authentication(self):
        client = TestClient(build_csrf_app(), base_url="https://service.example")
        invalid = client.post(
            "/api/v1/protected",
            headers={"X-Admin-API-Key": "invalid"},
        )
        valid = client.post(
            "/api/v1/protected",
            headers={"X-Admin-API-Key": "valid-scoped-key"},
        )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(valid.status_code, 200)

    def test_tokens_are_not_static_between_sessions(self):
        first = TestClient(build_csrf_app()).get("/session").headers["x-csrf-token"]
        second = TestClient(build_csrf_app()).get("/session").headers["x-csrf-token"]
        self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
