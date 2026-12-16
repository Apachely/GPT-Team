"""Cliproxy 退役、本地导出与版本登录页测试。"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app import __version__
from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
from app.main import app as main_app
from app.models import Setting, Team
from app.routes.admin import BulkActionRequest, batch_export_team_json, export_team_json
from app.services.auth_file_export import AuthFileExportService
from app.services.encryption import encryption_service

ROOT = Path(__file__).resolve().parents[1]


class RemovedIntegrationAndUiTests(unittest.TestCase):
    def test_push_routes_return_404_and_openapi_contains_no_cliproxy_surface(self):
        paths = main_app.openapi()["paths"]
        removed_paths = (
            "/admin/teams/{team_id}/push-cliproxyapi",
            "/admin/teams/batch-push-cliproxyapi",
            "/admin/settings/cliproxyapi",
        )
        for path in removed_paths:
            self.assertNotIn(path, paths)

        openapi_text = json.dumps(main_app.openapi(), ensure_ascii=False).lower()
        self.assertNotIn("cliproxyapi", openapi_text)
        self.assertNotIn("auth-files", openapi_text)

        client = TestClient(main_app)
        try:
            self.assertEqual(client.post("/admin/teams/1/push-cliproxyapi").status_code, 404)
            self.assertEqual(client.post("/admin/teams/batch-push-cliproxyapi", json={"ids": [1]}).status_code, 404)
            self.assertEqual(client.post("/admin/settings/cliproxyapi", json={}).status_code, 404)
        finally:
            client.close()

    def test_version_footer_and_login_dom_css_contract(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        self.assertEqual(main_app.version, __version__)

        base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
        login = (ROOT / "app/templates/auth/login.html").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/sidebar-fixed.css").read_text(encoding="utf-8")

        self.assertNotIn('href="https://gitee.com/heimao666"', base)
        self.assertNotIn('>黑猫</a>', base)
        self.assertIn('<p>v{{ app_version }}</p>', base)
        self.assertNotIn("github.com/loLollipop", base)
        self.assertNotIn("&copy;", base)

        for dom_id in ("loginForm", "password", "togglePassword", "errorMessage"):
            self.assertIn(f'id="{dom_id}"', login)
        self.assertIn('aria-live="assertive"', login)
        self.assertIn("site_name", login)
        self.assertNotIn("auth-brand-logo", login)
        self.assertNotIn("auth-brand-name", login)
        self.assertIn("{% if user %}", base)
        self.assertIn("https://challenges.cloudflare.com/turnstile/v0/api.js", login)
        self.assertNotIn("unpkg.com", login)
        self.assertNotIn("fonts.googleapis.com", login)
        self.assertNotIn('id="powShield"', login)
        self.assertNotIn("data-lucide", login)

        self.assertIn(".login-bg-scene", css)
        self.assertIn(".login-grid-overlay", css)
        self.assertIn(".login-bg-orb", css)
        self.assertIn("padding: 0 3.25rem 0 3.35rem", css)
        self.assertIn("backdrop-filter: blur(20px)", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn("@media (max-width: 640px)", css)


    def test_admin_navigation_transition_and_embedded_system_tools_contract(self):
        base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
        settings_page = (ROOT / "app/templates/admin/settings/index.html").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/sidebar-fixed.css").read_text(encoding="utf-8")

        # The admin is intentionally fixed to light mode.
        self.assertIn('name="theme-color" id="adminThemeColor" content="#f4f4f5"', base)
        self.assertIn("html, body { min-height: 100%; background: #f4f4f5; }", base)
        self.assertNotIn("html.dark, html.dark body", base)
        self.assertNotIn("themeToggleBtn", base)
        self.assertNotIn("toggleTheme()", base)
        self.assertIn("localStorage.removeItem('ui_theme')", base)

        # Keep the opaque outgoing document visible beneath the incoming one.
        self.assertIn("@view-transition", css)
        self.assertIn("navigation: auto", css)
        self.assertNotIn("view-transition-name: admin-", css)
        self.assertIn("::view-transition-new(root)", css)
        self.assertIn("animation: admin-document-enter 180ms ease-out both;", css)
        self.assertIn("navigation: none", base)
        self.assertIn("/static/js/vendor/lucide.min.js", base)
        self.assertNotIn("https://unpkg.com/lucide", base)
        self.assertIn("/static/js/admin-motion.js", base)
        self.assertIn("/static/css/admin-motion.css", base)
        self.assertIn("body.admin-theme .main-content {", css)
        self.assertNotIn("animation: ui-content-enter", css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn("data-fast-nav-root", base)
        self.assertIn("body.admin-theme .settings-panel.active {\n    display: block;\n    animation: none;", css)

        # Every System Tools item switches an embedded panel; there is no overview
        # or standalone-page navigation in this settings sub-navigation.
        self.assertNotIn('data-target="settings-system">工具概览', settings_page)
        for target in ("settings-agent-invites", "settings-api-keys", "settings-smtp"):
            self.assertIn(f"('{target}',", settings_page)
            self.assertIn(f'id="{target}"', settings_page)
            self.assertIn("data-settings-select", settings_page)
        for partial in ("_agent_invites_panel.html", "_api_keys_panel.html", "_smtp_panel.html"):
            self.assertIn(partial, settings_page)

    def test_agent_login_code_feedback_is_inline_and_loading_is_visible(self):
        login = (ROOT / "app/templates/agent/login.html").read_text(encoding="utf-8")
        smtp_script = (ROOT / "app/templates/admin/settings/_smtp_script.html").read_text(encoding="utf-8")

        self.assertNotIn("alert('验证码已发送", login)
        self.assertIn("showNotice(data.message", login)
        self.assertIn("btn.setAttribute('aria-busy', 'true')", login)
        for label in ("保存中…", "连接中…", "发送中…"):
            self.assertIn(label, smtp_script)

    def test_codes_table_shows_creator_and_hides_warranty_duration_by_default(self):
        codes_page = (ROOT / "app/templates/admin/codes/index.html").read_text(encoding="utf-8")

        self.assertIn(">创建人</th>", codes_page)
        self.assertIn(">质保</th>", codes_page)
        self.assertIn('data-label="创建人"', codes_page)
        self.assertIn('>席位类型</th>', codes_page)
        self.assertIn('data-label="席位类型"', codes_page)
        base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
        self.assertEqual(base.count('name="seatType"'), 2)
        self.assertIn("创建卡密不会占用库存", base)
        self.assertIn('data-default-hidden="true">质保时长</th>', codes_page)
        self.assertNotIn('>库存状态</th>', codes_page)
        self.assertNotIn('data-label="库存状态"', codes_page)
        self.assertIn("codes_list_columns_v3", codes_page)
        self.assertIn('placeholder="目标 Team ID"', codes_page)

    def test_team_table_keeps_member_totals_readable_without_seat_source_column(self):
        team_page = (ROOT / "app/templates/admin/index.html").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/sidebar-fixed.css").read_text(encoding="utf-8")

        self.assertIn('style="width: 12.5%;">成员数</th>', team_page)
        self.assertNotIn('>席位来源</th>', team_page)
        self.assertNotIn('data-label="席位来源"', team_page)
        self.assertIn('标准：', team_page)
        self.assertIn('高级：', team_page)
        self.assertIn('标准：{{ team.standard_seat_availability.label }}', team_page)
        self.assertIn('高级：{{ team.premium_seat_availability.label }}', team_page)
        self.assertIn('标准已满', team_page)
        self.assertNotIn('卡密预留', team_page)
        self.assertNotIn('（合计 ', team_page)
        self.assertNotIn('（已用/可用）', team_page)
        self.assertIn('额度详情：', team_page)
        self.assertIn('最大可开席位：', team_page)
        self.assertNotIn('官方剩余可分配：', team_page)
        self.assertNotIn('标准：未读取', team_page)
        self.assertNotIn('高级：未读取', team_page)
        self.assertIn('id="edit-team-premium-limit-source"', team_page)
        self.assertIn('value="official">自动读取官方上限', team_page)
        self.assertIn('value="manual">手动设置', team_page)
        self.assertIn('premium_seat_limit_source:', team_page)
        self.assertNotIn('<span class="member-count">标准：', team_page)
        self.assertIn("team_list_columns_v2", team_page)
        self.assertIn('.team-list-table-container .data-table td[data-label="成员数"]', css)
        self.assertIn('white-space: nowrap;', css)

    def test_team_import_settings_no_longer_exposes_default_seat_count(self):
        settings_page = (ROOT / "app/templates/admin/settings/index.html").read_text(encoding="utf-8")
        self.assertNotIn('id="defaultTeamMaxMembers"', settings_page)
        self.assertNotIn('默认总席位必须在', settings_page)
        self.assertNotIn('id="settings-team-import"', settings_page)
        self.assertNotIn('data-target="settings-team-import"', settings_page)
        self.assertNotIn("'settings-team-import': 'rules'", settings_page)

    def test_admin_member_invite_requires_code_and_existing_member_supports_seat_type(self):
        base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
        main_js = (ROOT / "app/static/js/main.js").read_text(encoding="utf-8")
        admin_route = (ROOT / "app/routes/admin.py").read_text(encoding="utf-8")
        css = (ROOT / "app/static/css/sidebar-fixed.css").read_text(encoding="utf-8")

        self.assertIn('id="memberInvitePairs"', base)
        self.assertIn("邮箱 ---- 兑换码", base)
        self.assertNotIn("邮箱 | 兑换码", base)
        self.assertIn("line.split(/\\s*----\\s*/)", main_js)
        self.assertNotIn('id="memberSeatType"', base)
        self.assertIn("redemption_codes: redemptionCodes", main_js)
        self.assertIn("switchMemberSeatType", main_js)
        self.assertIn("/seat-type`,", main_js)
        self.assertIn("redemption_codes: List[str]", admin_route)
        self.assertIn('seat_type: Literal["standard", "premium"]', admin_route)
        self.assertEqual(base.count('class="member-identity-column">身份 / 席位</th>'), 2)
        self.assertNotIn('class="member-role-column">角色</th>', base)
        self.assertIn('colspan="4"', main_js)
        self.assertIn('width: min(56rem, 100vw);', css)
        self.assertIn('min-width: 18rem;', css)
        self.assertIn('class="member-badge-group"', main_js)
        self.assertIn('grid-template-columns: minmax(12rem, 18rem) auto;', css)
        self.assertIn('grid-column: 1 / -1;', css)
        self.assertIn('margin-top: 1.65rem;', css)
        self.assertIn('grid-template-columns: minmax(7.5rem, 1fr) minmax(5.5rem, auto);', css)
        self.assertIn('width: 16.5rem;', css)
        self.assertIn('class="member-action-placeholder"', main_js)
        self.assertIn('class="member-action-primary"', main_js)
        self.assertIn('class="member-action-danger"', main_js)

    def test_team_import_accepts_refresh_token_only_and_overwrites_duplicates(self):
        base = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
        main_js = (ROOT / "app/static/js/main.js").read_text(encoding="utf-8")
        admin_route = (ROOT / "app/routes/admin.py").read_text(encoding="utf-8")
        team_service = (ROOT / "app/services/team.py").read_text(encoding="utf-8")

        self.assertIn('name="accessToken" class="form-control"\n                                    placeholder="eyJhbGciOiJSUzI1Ni...">', base)
        self.assertIn('name="refreshToken" class="form-control" placeholder="rt.1...."', base)
        self.assertIn('value="app_EMoamEEZ73f0CkXaXp7hrann"', base)
        self.assertIn('AT、RT、Session Token 至少填写一项', base)
        self.assertIn("if (!accessToken && !refreshToken && !sessionToken)", main_js)
        self.assertIn("refresh_token: refreshToken || null", main_js)
        self.assertIn("overwrite_existing=True", admin_route)
        self.assertIn('DEFAULT_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"', team_service)

    def test_product_create_feedback_contract_is_present(self):
        product_page = (ROOT / "app/templates/admin/card_products/index.html").read_text(encoding="utf-8")
        agent_js = (ROOT / "app/static/js/agent.js").read_text(encoding="utf-8")
        main_js = (ROOT / "app/static/js/main.js").read_text(encoding="utf-8")

        from html.parser import HTMLParser
        class Forms(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "form" and dict(attrs).get("id") == "productCreateBody":
                    self.attributes = dict(attrs)
        parser = Forms()
        parser.feed(product_page)
        self.assertIn("data-admin-form", parser.attributes)
        self.assertIn("novalidate", parser.attributes)
        self.assertIn('id="productCreateBody"', product_page)
        self.assertIn('function submitButtonFor(form)', agent_js)
        self.assertIn("请先填写完整的必填项", agent_js)
        self.assertIn("setLoading(submit, true, '提交中…')", agent_js)
        self.assertIn("setButtonLoading(button, true, loadingText)", main_js)
        self.assertNotIn("window.confirm(`将由服务器更新到", main_js)


    def test_auto_kick_copy_matches_history_preserving_behavior(self):
        settings_page = (ROOT / "app/templates/admin/settings/index.html").read_text(encoding="utf-8")
        self.assertIn("标记为过期并保留历史，不会物理删除", settings_page)
        self.assertNotIn("撤销记录并销毁兑换码", settings_page)


class LocalExportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _create_team(self, session: AsyncSession) -> Team:
        team = Team(
            email="owner@example.com",
            access_token_encrypted=encryption_service.encrypt_token("access-token"),
            id_token_encrypted=encryption_service.encrypt_token("id-token"),
            refresh_token_encrypted=encryption_service.encrypt_token("refresh-token"),
            client_id="client-id",
            account_id="account-id",
            pool_type="normal",
        )
        session.add(team)
        await session.commit()
        await session.refresh(team)
        return team

    async def test_local_json_and_zip_exports_remain_available(self):
        async with self.Session() as session:
            team = await self._create_team(session)
            service_result = await AuthFileExportService().build_team_auth_file(team.id, session)
            self.assertTrue(service_result["success"])
            self.assertEqual(service_result["payload"]["type"], "codex")
            self.assertEqual(service_result["payload"]["access_token"], "access-token")

            single = await export_team_json(team.id, db=session, current_user={"is_admin": True})
            self.assertEqual(single.status_code, 200)
            self.assertEqual(json.loads(single.body)["email"], "owner@example.com")

            archive = await batch_export_team_json(
                BulkActionRequest(ids=[team.id]),
                db=session,
                current_user={"is_admin": True},
            )
            self.assertEqual(archive.status_code, 200)
            self.assertEqual(archive.media_type, "application/zip")
            with zipfile.ZipFile(io.BytesIO(archive.body)) as zip_file:
                names = zip_file.namelist()
                self.assertEqual(len(names), 1)
                payload = json.loads(zip_file.read(names[0]).decode("utf-8"))
                self.assertEqual(payload["email"], "owner@example.com")
                self.assertEqual(payload["type"], "codex")










class LegacySettingMigrationTests(unittest.TestCase):
    def test_migration_upgrades_legacy_invites_once(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "legacy-invites.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("""
                    CREATE TABLE agent_invite_codes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        agent_id INTEGER,
                        invite_type VARCHAR(16) NOT NULL DEFAULT 'agent',
                        code_hash VARCHAR(128) NOT NULL UNIQUE,
                        code_prefix VARCHAR(16),
                        status VARCHAR(32) NOT NULL DEFAULT 'active',
                        max_uses INTEGER NOT NULL DEFAULT 1,
                        reserved_uses INTEGER NOT NULL DEFAULT 0,
                        consumed_uses INTEGER NOT NULL DEFAULT 0,
                        depth INTEGER NOT NULL DEFAULT 1,
                        root_agent_id INTEGER,
                        price_policy_id INTEGER,
                        expires_at DATETIME,
                        revoked_at DATETIME,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                """)
                now = "2026-08-26 12:00:00"
                connection.executemany(
                    """INSERT INTO agent_invite_codes
                    (invite_type, code_hash, code_prefix, status, max_uses,
                     consumed_uses, expires_at, revoked_at, created_at, updated_at)
                    VALUES ('admin', ?, ?, ?, 1, 1, ?, ?, ?, ?)""",
                    [
                        ("legacy-consumed", "AINV-OLD", "consumed", "2025-01-01", None, now, now),
                        ("legacy-disabled", "AINV-OFF", "disabled", "2025-01-01", now, now, now),
                    ],
                )
                connection.commit()
            finally:
                connection.close()

            engine = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{db_path}"):
                run_auto_migration()
                run_auto_migration()

            connection = sqlite3.connect(db_path)
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(agent_invite_codes)")}
                rows = connection.execute(
                    "SELECT code_hash, status, max_uses, expires_at, code_encrypted "
                    "FROM agent_invite_codes ORDER BY id"
                ).fetchall()
            finally:
                connection.close()

            self.assertIn("code_encrypted", columns)
            self.assertEqual(rows[0], ("legacy-consumed", "active", 2_147_483_647, None, None))
            self.assertEqual(rows[1], ("legacy-disabled", "disabled", 2_147_483_647, None, None))

    def test_migration_adds_recoverable_recharge_card_ciphertext_column(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "legacy-recharge-cards.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("""
                    CREATE TABLE recharge_cards (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code_hash VARCHAR(128) NOT NULL UNIQUE,
                        amount INTEGER NOT NULL,
                        status VARCHAR(32) NOT NULL DEFAULT 'unused'
                    )
                """)
                connection.execute(
                    "INSERT INTO recharge_cards (code_hash, amount, status) VALUES (?, ?, ?)",
                    ("legacy-hmac", 500, "unused"),
                )
                connection.commit()
            finally:
                connection.close()

            engine = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{db_path}"):
                run_auto_migration()
                run_auto_migration()

            connection = sqlite3.connect(db_path)
            try:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(recharge_cards)")}
                row = connection.execute(
                    "SELECT code_hash, code_encrypted FROM recharge_cards"
                ).fetchone()
            finally:
                connection.close()

            self.assertIn("code_encrypted", columns)
            self.assertEqual(row, ("legacy-hmac", None))

    def test_migration_removes_cliproxy_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "migration.db"
            engine = create_engine(f"sqlite:///{db_path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            with Session(engine) as session:
                session.add_all(
                    [
                        Setting(key="cliproxyapi_base_url", value="https://old.example"),
                        Setting(key="cliproxyapi_api_key", value="old-secret"),
                    ]
                )
                session.commit()
            engine.dispose()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{db_path}"):
                run_auto_migration()
                run_auto_migration()

            connection = sqlite3.connect(db_path)
            try:
                remaining = connection.execute(
                    "SELECT key FROM settings WHERE key LIKE 'cliproxyapi_%'"
                ).fetchall()
            finally:
                connection.close()
            self.assertEqual(remaining, [])
