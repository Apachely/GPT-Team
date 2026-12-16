import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import HTTPException, Request
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
from app.models import Announcement, RedemptionCode, Setting, Team
from app.routes.admin import TurnstileSettingsRequest, update_turnstile_settings
from app.routes.redeem import RedeemRequest, VerifyCodeRequest, confirm_redeem, verify_code
from app.routes.user import redeem_page
from app.routes.warranty import WarrantyCheckRequest, check_warranty
from app.services.announcements import AnnouncementService
from app.services.settings import settings_service
from app.services.turnstile import (
    TURNSTILE_SITEVERIFY_URL,
    TurnstileService,
    TurnstileVerification,
)
from app.utils.time_utils import get_now


class AnnouncementMigrationTests(unittest.TestCase):
    def test_legacy_setting_migrates_once_and_marker_prevents_duplicates(self):
        settings_service.clear_cache()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "announcement.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()
            with closing(sqlite3.connect(path)) as conn:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    ("announcement_enabled", "true"),
                )
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    ("announcement_markdown", "# 旧公告"),
                )
                conn.commit()

            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                run_auto_migration()

            with closing(sqlite3.connect(path)) as conn:
                rows = conn.execute(
                    "SELECT title, markdown, enabled, sort_order FROM announcements"
                ).fetchall()
                marker = conn.execute(
                    "SELECT value FROM settings WHERE key = ?",
                    ("announcements_v1_migrated",),
                ).fetchone()
                setting_keys = {
                    row[0]
                    for row in conn.execute(
                        "SELECT key FROM settings WHERE key LIKE 'turnstile_%'"
                    )
                }
                indexes = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='announcements'"
                    )
                }

            self.assertEqual(rows, [("系统公告", "# 旧公告", 1, 0)])
            self.assertEqual(marker, ("true",))
            self.assertEqual(
                setting_keys,
                {"turnstile_enabled", "turnstile_site_key", "turnstile_secret_key"},
            )
            self.assertIn("idx_announcements_enabled_sort", indexes)
            self.assertIn("idx_announcements_window", indexes)


class AsyncDatabaseTestCase(unittest.IsolatedAsyncioTestCase):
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

    async def set_settings(self, values):
        async with self.Session() as session:
            self.assertTrue(await settings_service.update_settings(session, values))


class AnnouncementServiceTests(AsyncDatabaseTestCase):
    async def test_crud_active_window_sort_toggle_reorder_and_delete(self):
        service = AnnouncementService()
        now = get_now()
        async with self.Session() as session:
            first = await service.create(
                session,
                title="当前第二条",
                markdown="second",
                enabled=True,
                sort_order=20,
                starts_at=now - timedelta(hours=1),
                ends_at=now + timedelta(hours=1),
            )
            second = await service.create(
                session,
                title="当前第一条",
                markdown="first",
                enabled=True,
                sort_order=10,
            )
            await service.create(
                session,
                title="未来公告",
                markdown="future",
                enabled=True,
                sort_order=0,
                starts_at=now + timedelta(minutes=1),
            )
            await service.create(
                session,
                title="已过期",
                markdown="expired",
                enabled=True,
                sort_order=1,
                ends_at=now - timedelta(seconds=1),
            )
            await service.create(
                session,
                title="停用公告",
                markdown="disabled",
                enabled=False,
                sort_order=2,
            )

            active = await service.list_active(session, now=now)
            self.assertEqual([item.id for item in active], [second.id, first.id])

            updated = await service.update(
                session,
                first.id,
                title="已编辑",
                markdown="updated",
                enabled=True,
                sort_order=5,
                starts_at=None,
                ends_at=None,
            )
            self.assertEqual(updated.title, "已编辑")
            self.assertEqual(updated.markdown, "updated")

            toggled = await service.set_enabled(session, second.id, False)
            self.assertFalse(toggled.enabled)
            active = await service.list_active(session, now=now)
            self.assertEqual([item.id for item in active], [first.id])

            all_items = await service.list_all(session)
            reordered = await service.reorder(
                session,
                list(reversed([item.id for item in all_items])),
            )
            self.assertEqual(
                [item.id for item in reordered],
                list(reversed([item.id for item in all_items])),
            )

            self.assertTrue(await service.delete(session, first.id))
            self.assertFalse(await service.delete(session, first.id))

    async def test_invalid_window_is_rejected(self):
        service = AnnouncementService()
        now = get_now()
        async with self.Session() as session:
            with self.assertRaisesRegex(ValueError, "结束时间"):
                await service.create(
                    session,
                    title="错误窗口",
                    markdown="x",
                    enabled=True,
                    starts_at=now,
                    ends_at=now,
                )


class UserAnnouncementContextTests(AsyncDatabaseTestCase):
    @staticmethod
    def request():
        return Request({
            "type": "http",
            "method": "GET",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("203.0.113.7", 12345),
        })

    async def test_user_context_contains_only_active_sorted_announcements(self):
        now = get_now()
        async with self.Session() as session:
            session.add_all([
                Announcement(
                    title="第二条",
                    markdown="second",
                    enabled=True,
                    sort_order=20,
                    created_at=now,
                    updated_at=now,
                ),
                Announcement(
                    title="第一条",
                    markdown="first",
                    enabled=True,
                    sort_order=10,
                    starts_at=now - timedelta(minutes=1),
                    ends_at=now + timedelta(minutes=1),
                    created_at=now,
                    updated_at=now,
                ),
                Announcement(
                    title="未来",
                    markdown="future",
                    enabled=True,
                    sort_order=0,
                    starts_at=now + timedelta(days=1),
                    created_at=now,
                    updated_at=now,
                ),
                Setting(
                    key="redeem_card_purchase_url",
                    value="https://redeem.example.test/buy",
                ),
                Setting(
                    key="agent_card_purchase_url",
                    value="https://agent.example.test/buy",
                ),
            ])
            await session.commit()

            def capture_template(request, template_name, context, **kwargs):
                return {"template": template_name, "context": context, "headers": kwargs.get("headers", {})}

            with (
                patch(
                    "app.services.team.TeamService.get_public_seat_overview",
                    new=AsyncMock(return_value={
                        "status": "available",
                        "available_seats": 4,
                        "next_release_at": None,
                        "groups": [],
                    }),
                ),
                patch("app.main.templates.TemplateResponse", side_effect=capture_template),
            ):
                rendered = await redeem_page(self.request(), session)

        self.assertEqual(rendered["template"], "user/redeem.html")
        self.assertIn("no-store", rendered["headers"]["Cache-Control"])
        self.assertEqual(rendered["headers"]["Vary"], "Cookie")
        context = rendered["context"]
        self.assertEqual([item["title"] for item in context["announcements"]], ["第一条", "第二条"])
        self.assertFalse(context["turnstile_enabled"])
        self.assertEqual(context["turnstile_site_key"], "")
        self.assertEqual(context["card_purchase_url"], "https://redeem.example.test/buy")


class PurchaseChannelSettingsTests(AsyncDatabaseTestCase):
    async def test_legacy_url_is_default_until_channels_are_saved(self):
        async with self.Session() as session:
            self.assertTrue(await settings_service.update_setting(
                session, "card_purchase_url", "https://legacy.example.test/buy",
            ))
            self.assertEqual(await settings_service.get_card_purchase_urls(session), {
                "redeem": "https://legacy.example.test/buy",
                "agent": "https://legacy.example.test/buy",
            })

            self.assertTrue(await settings_service.update_settings(session, {
                "redeem_card_purchase_url": "",
                "agent_card_purchase_url": "https://agent.example.test/buy",
            }))
            self.assertEqual(await settings_service.get_card_purchase_urls(session), {
                "redeem": "",
                "agent": "https://agent.example.test/buy",
            })

    def test_purchase_url_normalizer_rejects_credentials_and_scripts(self):
        self.assertEqual(
            settings_service.normalize_purchase_url("https://cards.example.test/buy"),
            "https://cards.example.test/buy",
        )
        self.assertEqual(settings_service.normalize_purchase_url("javascript:alert(1)"), "")
        self.assertEqual(
            settings_service.normalize_purchase_url("https://user:secret@cards.example.test/buy"),
            "",
        )


class FakeTurnstileResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.request = httpx.Request("POST", TURNSTILE_SITEVERIFY_URL)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "siteverify failed",
                request=self.request,
                response=httpx.Response(self.status_code, request=self.request),
            )

    def json(self):
        return self.payload


class FakeTurnstileClient:
    instances = []
    response = FakeTurnstileResponse({"success": True})
    exception = None

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.posts = []
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if type(self).exception:
            raise type(self).exception
        return type(self).response


class TurnstileServiceTests(AsyncDatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        FakeTurnstileClient.instances.clear()
        FakeTurnstileClient.response = FakeTurnstileResponse({"success": True})
        FakeTurnstileClient.exception = None

    async def test_disabled_bypasses_http_and_frontend_config(self):
        service = TurnstileService()
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await service.verify(session, None, remote_ip="203.0.113.7")
                public = await service.get_public_config(session)
        self.assertTrue(result.success)
        self.assertEqual(FakeTurnstileClient.instances, [])
        self.assertEqual(public, {"enabled": False, "site_key": ""})

    async def test_enabled_valid_posts_secret_token_and_remoteip(self):
        await self.set_settings({
            "turnstile_enabled": "true",
            "turnstile_site_key": "site-key",
            "turnstile_secret_key": "secret-key",
        })
        service = TurnstileService()
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await service.verify(session, "valid-token", remote_ip="203.0.113.7")
        self.assertTrue(result.success)
        client = FakeTurnstileClient.instances[0]
        self.assertEqual(client.kwargs["timeout"], 5.0)
        self.assertEqual(client.posts[0][0], TURNSTILE_SITEVERIFY_URL)
        self.assertEqual(client.posts[0][1]["data"], {
            "secret": "secret-key",
            "response": "valid-token",
            "remoteip": "203.0.113.7",
        })

    async def test_invalid_or_replayed_token_is_rejected(self):
        await self.set_settings({
            "turnstile_enabled": "true",
            "turnstile_site_key": "site-key",
            "turnstile_secret_key": "secret-key",
        })
        FakeTurnstileClient.response = FakeTurnstileResponse({
            "success": False,
            "error-codes": ["timeout-or-duplicate"],
        })
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await TurnstileService().verify(session, "used-token")
        self.assertFalse(result.success)
        self.assertIn("验证失败", result.error)

    async def test_timeout_is_fail_closed(self):
        await self.set_settings({
            "turnstile_enabled": "true",
            "turnstile_site_key": "site-key",
            "turnstile_secret_key": "secret-key",
        })
        request = httpx.Request("POST", TURNSTILE_SITEVERIFY_URL)
        FakeTurnstileClient.exception = httpx.ReadTimeout("timeout", request=request)
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await TurnstileService().verify(session, "token")
        self.assertFalse(result.success)
        self.assertTrue(result.unavailable)

    async def test_enabled_without_secret_is_fail_closed_without_http(self):
        await self.set_settings({
            "turnstile_enabled": "true",
            "turnstile_site_key": "site-key",
            "turnstile_secret_key": "",
        })
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await TurnstileService().verify(session, "token")
        self.assertFalse(result.success)
        self.assertTrue(result.misconfigured)
        self.assertEqual(FakeTurnstileClient.instances, [])

    async def test_missing_token_is_rejected_without_http(self):
        await self.set_settings({
            "turnstile_enabled": "true",
            "turnstile_site_key": "site-key",
            "turnstile_secret_key": "secret-key",
        })
        async with self.Session() as session:
            with patch("app.services.turnstile.httpx.AsyncClient", new=FakeTurnstileClient):
                result = await TurnstileService().verify(session, None)
        self.assertFalse(result.success)
        self.assertIn("请完成", result.error)
        self.assertEqual(FakeTurnstileClient.instances, [])


class TurnstileAdminSettingsTests(AsyncDatabaseTestCase):
    async def test_secret_is_stored_but_never_returned_and_blank_preserves_it(self):
        async with self.Session() as session:
            response = await update_turnstile_settings(
                TurnstileSettingsRequest(
                    enabled=True,
                    site_key="site-key",
                    secret_key="super-secret",
                ),
                session,
                {"username": "admin"},
            )
            payload = json.loads(response.body)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(payload["secret_configured"])
            self.assertNotIn("super-secret", response.body.decode("utf-8"))
            self.assertTrue(payload["secret_fingerprint"].startswith("sha256:"))

            response = await update_turnstile_settings(
                TurnstileSettingsRequest(
                    enabled=True,
                    site_key="site-key-2",
                    secret_key="",
                ),
                session,
                {"username": "admin"},
            )
            self.assertEqual(response.status_code, 200)
            stored = (
                await session.execute(
                    select(Setting).where(Setting.key == "turnstile_secret_key")
                )
            ).scalar_one()
            self.assertEqual(stored.value, "super-secret")

    async def test_enable_without_secret_is_rejected(self):
        async with self.Session() as session:
            response = await update_turnstile_settings(
                TurnstileSettingsRequest(enabled=True, site_key="site-key"),
                session,
                {"username": "admin"},
            )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("secret_key", response.body.decode("utf-8"))


class TurnstileProtectedRouteTests(AsyncDatabaseTestCase):
    @staticmethod
    def request(ip="198.51.100.23"):
        return Request({
            "type": "http",
            "method": "POST",
            "path": "/protected",
            "raw_path": b"/protected",
            "query_string": b"",
            "headers": [(b"x-forwarded-for", ip.encode("ascii"))],
            "scheme": "https",
            "server": ("testserver", 443),
            "client": ("127.0.0.1", 12345),
            "session": {},
        })

    async def test_redeem_verify_enforces_token_before_business_service(self):
        from app.services import redemption_terms
        denied = AsyncMock(return_value=TurnstileVerification(False, "人机验证失败"))
        business = AsyncMock()
        async with self.Session() as session:
            with (
                patch("app.routes.redeem.turnstile_service.verify", new=denied),
                patch(
                    "app.routes.redeem.redeem_flow_service.verify_code_and_get_teams",
                    new=business,
                ),
            ):
                with self.assertRaises(HTTPException) as raised:
                    await verify_code(
                        VerifyCodeRequest(code="CODE", turnstile_token="invalid",
                            terms_version=redemption_terms.VERSION, terms_accepted=True),
                        self.request(),
                        session,
                    )
        self.assertEqual(raised.exception.status_code, 400)
        business.assert_not_awaited()
        self.assertEqual(denied.await_args.kwargs["remote_ip"], "127.0.0.1")

    async def test_redeem_confirm_valid_token_reaches_business_service(self):
        allowed = AsyncMock(return_value=TurnstileVerification(True))
        business = AsyncMock(return_value={
            "success": True,
            "message": "ok",
            "team_info": {"team_name": "Team"},
        })
        response = await self._confirm_through_queue(allowed, business)
        self.assertEqual(response["status"], "completed")
        self.assertTrue(response["result"]["success"])
        allowed.assert_awaited_once()
        business.assert_awaited_once()

    async def test_redeem_confirm_consumed_agent_code_is_client_error(self):
        allowed = AsyncMock(return_value=TurnstileVerification(True))
        business = AsyncMock(return_value={
            "success": False,
            "error": "代理订单卡已消费或已结束，不能重复兑换",
        })
        response = await self._confirm_through_queue(allowed, business)
        self.assertEqual(response["status"], "failed")
        self.assertEqual(
            response["message"],
            "兑换未完成：代理订单卡已消费或已结束，不能重复兑换",
        )
        allowed.assert_awaited_once()
        business.assert_awaited_once()

    async def _confirm_through_queue(self, allowed, business):
        from app.routes.redeem import _confirmation_subject
        from app.services import customer_confirmation, redemption_queue
        async with self.Session() as session:
            session.add(RedemptionCode(code="CODE", status="unused", delivery_mode_snapshot="invite"))
            session.add(Team(email="queue-fixture@example.test", account_id="queue-fixture",
                access_token_encrypted="synthetic", current_members=0, max_members=5,
                status="active", pool_type="normal", warranty_seat_enabled=False))
            await session.commit()
            payload = RedeemRequest(email="user@example.com", code="CODE", turnstile_token="valid-token", accepted=True)
            subject = await _confirmation_subject(payload, session)
            payload.confirmation_token = customer_confirmation.preview(subject)["confirmation_token"]
        with (
            patch.object(redemption_queue, "AsyncSessionLocal", self.Session),
            patch.object(redemption_queue.encryption_service, "encrypt_token", side_effect=lambda value: value),
            patch.object(redemption_queue.encryption_service, "decrypt_token", side_effect=lambda value: value),
            patch("app.routes.redeem.turnstile_service.verify", new=allowed),
            patch("app.routes.redeem.redeem_flow_service.redeem_and_join_team", new=business),
        ):
            try:
                from app.services import redemption_terms
                request = self.request()
                redemption_terms.acknowledge(request, payload.code, redemption_terms.VERSION, True)
                response = await confirm_redeem(payload, request)
                self.assertEqual(response.status_code, 202)
                queued = json.loads(response.body)
                await asyncio.gather(*list(redemption_queue.RUNNING.values()))
                return await redemption_queue.get_status(queued["task_token"])
            finally:
                await redemption_queue.shutdown()

    async def test_warranty_check_keeps_rate_limit_and_enforces_token(self):
        denied = AsyncMock(return_value=TurnstileVerification(False, "人机验证失败"))
        business = AsyncMock()
        async with self.Session() as session:
            with (
                patch("app.routes.warranty._enforce_ip_rate_limit") as rate_limit,
                patch("app.routes.warranty.turnstile_service.verify", new=denied),
                patch(
                    "app.routes.warranty.warranty_service.check_warranty_status",
                    new=business,
                ),
            ):
                with self.assertRaises(HTTPException) as raised:
                    await check_warranty(
                        WarrantyCheckRequest(code="CODE", turnstile_token="invalid"),
                        self.request(),
                        session,
                    )
        self.assertEqual(raised.exception.status_code, 400)
        rate_limit.assert_called_once()
        denied.assert_awaited_once()
        business.assert_not_awaited()


class FrontendTemplateContractTests(unittest.TestCase):
    def test_redeem_template_conditionally_loads_official_widget_and_carousel_contract(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / "app/templates/user/redeem.html").read_text(encoding="utf-8")
        script = (root / "app/static/js/redeem.js").read_text(encoding="utf-8")
        css = (root / "app/static/css/user.css").read_text(encoding="utf-8")

        self.assertIn("{% if turnstile_enabled and turnstile_site_key %}", template)
        self.assertIn("https://challenges.cloudflare.com/turnstile/v0/api.js", template)
        self.assertIn('id="redeemTurnstile"', template)
        self.assertIn('id="warrantyTurnstile"', template)
        self.assertEqual(template.count('data-size="flexible"'), 2)
        self.assertIn('.turnstile-field .cf-turnstile { width: 100%; }', css)
        self.assertIn('{% include "agent/_announcements.html" %}', template)
        self.assertLess(template.index('agent/_announcements.html'), template.index('class="page-wrap"'))
        self.assertIn('id="announcementBar"', template)
        self.assertLess(template.index('id="announcementBar"'), template.index('class="page-wrap"'))
        self.assertIn('/static/js/agent-announcements.js', template)
        notices = (root / "app/templates/agent/_announcements.html").read_text(encoding="utf-8")
        notice_script = (root / "app/static/js/agent-announcements.js").read_text(encoding="utf-8")
        for control in ("data-notice-prev", "data-notice-next", "data-notice-open", "data-notice-count"):
            self.assertIn(control, notices)
        self.assertIn('const item = items[state.index]', notice_script)
        self.assertIn('state.track.textContent =', notice_script)
        self.assertIn('item.title', notice_script)
        self.assertIn("link.rel = 'noopener noreferrer'", notice_script)
        self.assertIn('seat-group-track', template)
        self.assertIn('id="seatLightRays"', template)
        self.assertIn('code-hint-row', template)
        self.assertIn('card-purchase-link', template)

        self.assertIn("redeem_dismissed_announcements_v1", script)
        self.assertIn("plainContent", script)
        self.assertIn("announcement-bar-segment", script)
        self.assertNotIn("announcement_seen_modal", script)
        self.assertNotIn("announcementModalBody", script)
        self.assertIn("String(item.updated_at", script)
        self.assertIn("prefers-reduced-motion: reduce", script)
        self.assertIn("visibilitychange", script)
        self.assertIn("--announcement-duration", script)
        self.assertIn("announcement-marquee", css)
        self.assertIn("animation: announcement-marquee", css)
        self.assertIn("is-static", script)
        self.assertIn("{ label: '兑换邮箱', value: redeemedEmail }", script)
        self.assertIn("{ label: '席位类型', value: seatTypeLabel }", script)
        self.assertIn('<div class="record-meta-label">兑换邮箱</div>', script)
        self.assertIn('<div class="record-meta-label">席位类型</div>', script)
        self.assertIn("background: #2563eb", css)
        self.assertNotIn("announcement-highlight", css)
        self.assertNotIn("announcement-modal", css)
        self.assertIn("announcement-top", css)
        self.assertIn("seat-group-loop", css)
        self.assertIn("split-panel-orbit", css)
        self.assertIn("toast-message-stack", css)
        self.assertIn("renderMarkdownSafe", script)
        self.assertIn("turnstile_token", script)
        self.assertIn(".announcement-bar", css)
        self.assertIn("theme-dark", css)
        self.assertIn("style-classic .announcement-bar", css)

        env = Environment(
            loader=FileSystemLoader(root / "app/templates"),
            autoescape=select_autoescape(["html"]),
        )
        rendered_disabled = env.get_template("user/redeem.html").render(
            announcements=[],
            turnstile_enabled=False,
            turnstile_site_key="",
            ui_theme="ocean",
            ui_style="cartoon",
            remaining_spots=1,
        )
        self.assertNotIn("challenges.cloudflare.com/turnstile", rendered_disabled)
        self.assertNotIn("cf-turnstile", rendered_disabled)
        self.assertNotIn("data-agent-announcements", rendered_disabled)
        self.assertNotIn('id="announcementBar"', rendered_disabled)
        rendered_notices = env.get_template("user/redeem.html").render(
            announcements=[{"id": 1, "title": "First", "markdown": "First body", "display_mode": "scroll"},
                           {"id": 2, "title": "Second", "markdown": "Second body"}],
            turnstile_enabled=False, turnstile_site_key="", remaining_spots=1,
        )
        self.assertEqual(rendered_notices.count('id="announcementBar"'), 1)
        self.assertIn('id="announcementBarTrack"', rendered_notices)
        self.assertIn('id="announcementDismissBtn"', rendered_notices)
        self.assertNotIn("data-agent-announcements", rendered_notices)
        self.assertNotIn("/static/js/agent-announcements.js", rendered_notices)
        for mode in ("modal", "both"):
            with self.subTest(display_mode=mode):
                rendered_popup = env.get_template("user/redeem.html").render(
                    announcements=[{"id": 1, "title": "Popup", "markdown": "Popup body", "display_mode": mode},
                                   {"id": 2, "title": "Banner", "markdown": "Banner body", "display_mode": "scroll"}],
                    turnstile_enabled=False, turnstile_site_key="", remaining_spots=1,
                )
                self.assertEqual(rendered_popup.count('class="agent-notice-preview"'), 1)
                self.assertEqual(rendered_popup.count('class="agent-notice-dialog"'), 1)
                self.assertIn("data-static-notices", rendered_popup)
                self.assertIn("data-dialog-only", rendered_popup)
                self.assertIn('class="agent-notice-bar" hidden', rendered_popup)
                self.assertEqual(rendered_popup.count('id="announcementBar"'), 1)
                bar_data = rendered_popup.split("window.REDEEM_ANNOUNCEMENTS = ", 1)[1].split(";", 1)[0]
                self.assertEqual([row["id"] for row in json.loads(bar_data)], [1, 2] if mode == "both" else [2])
        for mode in ("modal", "both"):
            with self.subTest(single_display_mode=mode):
                rendered = env.get_template("user/redeem.html").render(
                    announcements=[{"id": 1, "title": "Only", "markdown": "Only body", "display_mode": mode}],
                    turnstile_enabled=False, turnstile_site_key="", remaining_spots=1,
                )
                self.assertEqual('id="announcementBar"' in rendered, mode == "both")
                self.assertIn("data-dialog-only", rendered)
                self.assertIn("/static/js/agent-announcements.js?v=", rendered)
        member_notices = env.get_template("agent/_announcements.html").render(
            agent_announcements=[{"id": 1, "title": "Member", "markdown": "Member body", "display_mode": "both"}],
            agent_no="synthetic-member",
        )
        self.assertNotIn("data-dialog-only", member_notices)
        self.assertIn('<div class="agent-notice-bar">', member_notices)
        rendered_enabled = env.get_template("user/redeem.html").render(
            announcements=[],
            turnstile_enabled=True,
            turnstile_site_key="site-key",
            ui_theme="ocean",
            ui_style="cartoon",
            remaining_spots=1,
        )
        self.assertIn("challenges.cloudflare.com/turnstile", rendered_enabled)
        self.assertEqual(rendered_enabled.count("cf-turnstile"), 3)
        self.assertIn('id="repairTurnstile"', rendered_enabled)

    def test_admin_templates_have_independent_announcement_tab_and_masked_secret(self):
        root = Path(__file__).resolve().parents[1]
        settings_template = (
            root / "app/templates/admin/settings/index.html"
        ).read_text(encoding="utf-8")
        announcement_template = (
            root / "app/templates/admin/announcement/index.html"
        ).read_text(encoding="utf-8")

        self.assertIn("安全防护", settings_template)
        self.assertIn("Turnstile", settings_template)
        self.assertIn("Secret Key 不回显", settings_template)
        self.assertNotIn('value="{{ turnstile_secret', settings_template)
        self.assertNotIn("settings-announcement", settings_template)
        base_template = (root / "app/templates/base.html").read_text(encoding="utf-8")
        nav_template = (root / "app/templates/admin/_workspace_nav.html").read_text(encoding="utf-8")
        self.assertIn("/admin/announcement", settings_template + nav_template)
        self.assertIn("公告管理", announcement_template)
        self.assertIn("/admin/announcements/reorder", announcement_template)
        self.assertIn("保存中...", announcement_template)
        self.assertIn("showToast", announcement_template)


if __name__ == "__main__":
    unittest.main()
