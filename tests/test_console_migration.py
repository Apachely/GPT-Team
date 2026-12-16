"""Real database/API coverage for the Koi console, independent of production."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.database import get_db
from app.main import http_exception_handler, request_validation_exception_handler
from app.middleware.csrf import CSRFMiddleware
from app.middleware.console_navigation import ConsoleNavigationMiddleware, PAGE_DESTINATIONS
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.models import Account, AgentOrder, AgentOrderItem, CardProduct, CredentialAsset, ProvisioningJob, RedemptionCode, Setting, Team
from app.routes import admin, agent_auth, agent_portal, auth, console, operation_logs, user
from app.services.account_auth import account_session_payload
from app.services.auth import auth_service
from app.services.encryption import encryption_service
from app.services.settings import settings_service
from app.utils.console_templates import project_value
from app.utils.time_utils import get_now
from tests.test_workspace_refactor import WorkspaceRefactorTests

DATA_HEADERS = {"Accept": "text/html", "X-Workspace-Data": "1"}
PASSWORD = "ConsolePreview-2026!"


class ConsoleMigrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = WorkspaceRefactorTests()
        self.fixture.setUp()
        self.Session = self.fixture.Session
        asyncio.run(self.fixture.seed_commerce())
        asyncio.run(self.seed())
        self.app = FastAPI()
        self.app.add_middleware(ConsoleNavigationMiddleware)
        self.app.add_middleware(CSRFMiddleware)
        self.app.add_middleware(SessionMiddleware, secret_key="console-local-test-secret")
        self.app.add_middleware(SecurityHeadersMiddleware)
        self.app.add_exception_handler(HTTPException, http_exception_handler)
        self.app.add_exception_handler(RequestValidationError, request_validation_exception_handler)

        async def db():
            async with self.Session() as session:
                yield session
        self.app.dependency_overrides[get_db] = db
        for router in (console.router, admin.router, agent_portal.router, auth.router, agent_auth.router, operation_logs.router, user.router):
            self.app.include_router(router)
        self.app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[1] / "app" / "static"), name="static")

        @self.app.get("/admin/login")
        async def public_admin_login(request: Request):
            async with self.Session() as db:
                context = await agent_auth._public_context(request, db)
            context.update({"user": None, "ui_theme": "ocean", "ui_style": "cartoon"})
            return auth.templates.TemplateResponse(request, "auth/login.html", context)

        @self.app.get("/__test/login/{identifier}")
        async def login(identifier: int, request: Request):
            async with self.Session() as db:
                request.session["user"] = account_session_payload(await db.get(Account, identifier), "password")
            return {"success": True}

        self.client = TestClient(self.app)
        self.login_as(1)

    async def seed(self):
        async with self.Session() as db:
            hashed = auth_service.hash_password(PASSWORD)
            for account in (await db.scalars(select(Account))).all():
                account.password_hash = hashed
                account.must_change_password = False
            for order in (await db.scalars(select(AgentOrder))).all():
                order.created_at = get_now() - timedelta(minutes=1)
            db.add(Setting(key="delivery_mode", value="hybrid"))
            db.add(Setting(key="api_key", value="DO-NOT-LEAK-WEBHOOK-KEY"))
            team = Team(
                email="owner@example.test", account_id="console-fixture-team",
                access_token_encrypted=encryption_service.encrypt_token("DO-NOT-LEAK-TEAM-TOKEN"),
                team_name="演示工作区", current_members=1, max_members=10, status="active",
                expires_at=get_now() + timedelta(days=365), last_sync=get_now(),
            )
            db.add(team)
            product = CardProduct(
                name="JSON 账号", sku="CONSOLE-JSON", standard_price=1200,
                delivery_mode="json", status="active", seat_type="standard",
                valid_hours_after_redeem=720, first_redeem_days=30,
            )
            db.add(product)
            await db.flush()
            self.json_product_id = product.id
            for n in range(6):
                db.add(CredentialAsset(
                    asset_uuid=f"console-ready-{n}", email_normalized=f"ready-{n}@example.test",
                    payload_encrypted=encryption_service.encrypt_token('{"fixture":true}'),
                    payload_fingerprint=f"console-payload-{n}", status="ready", team_id=team.id, seat_type="standard",
                ))
            await db.commit()

    def tearDown(self):
        self.client.close()
        self.fixture.tearDown()

    def login_as(self, identifier):
        self.client.get(f"/__test/login/{identifier}")
        self.client.headers.update({"X-CSRF-Token": self.client.cookies.get("csrf_token")})

    def data(self, path):
        response = self.client.get(path, headers=DATA_HEADERS)
        self.assertEqual(response.status_code, 200, response.text[:500])
        self.assertIn("application/json", response.headers.get("content-type", ""))
        self.assertIn("no-store", response.headers.get("cache-control", ""))
        return response.json()

    @patch("app.services.epay_config.settings.csrf_public_origin", "https://shop.example.test")
    def test_payment_settings_readback_and_https_validation(self):
        payload = {
            "enabled": True, "gateway_url": "https://pay.example.test/", "pid": "1001",
            "merchant_secret": "synthetic-payment-key-only", "alipay_enabled": True, "wxpay_enabled": False,
        }
        response = self.client.post("/admin/settings/epay", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.data("/admin/settings")["epay_merchant_config"]
        self.assertEqual(saved["gateway_url"], payload["gateway_url"])
        self.assertEqual(saved["pid"], "1001")
        self.assertTrue(saved["enabled"])
        self.assertTrue(saved["key_configured"])
        self.assertTrue(saved["alipay_enabled"])
        self.assertFalse(saved["wxpay_enabled"])
        self.assertNotIn(payload["merchant_secret"], response.text)
        self.assertNotIn(payload["merchant_secret"], str(saved))

        rejected = self.client.post("/admin/settings/epay", json={**payload, "gateway_url": "http://pay.example.test/"})
        self.assertEqual(rejected.status_code, 422)
        self.assertIn("HTTPS", rejected.json()["detail"])
        self.assertEqual(self.data("/admin/settings")["epay_merchant_config"], saved)

        del payload["merchant_secret"]
        payload["wxpay_enabled"] = True
        self.assertEqual(self.client.post("/admin/settings/epay", json=payload).status_code, 200)
        reloaded = self.data("/admin/settings")["epay_merchant_config"]
        self.assertTrue(reloaded["key_configured"])
        self.assertTrue(reloaded["wxpay_enabled"])
        payload.update(gateway_url="http://pay.example.test/", allow_http_gateway=True)
        self.assertEqual(self.client.post("/admin/settings/epay", json=payload).status_code, 200)
        self.assertTrue(self.data("/admin/settings")["epay_merchant_config"]["allow_http_gateway"])

    def test_configured_platform_purchase_url_reaches_both_agent_views(self):
        async def configure():
            async with self.Session() as db:
                await settings_service.update_setting(db, "agent_card_purchase_url", "http://shop.example.test/cards")
        asyncio.run(configure())
        self.login_as(2)
        self.assertEqual(self.data("/agent/products")["purchase_url"], "http://shop.example.test/cards")
        channel = self.client.get("/agent/profile/channel")
        self.assertEqual(channel.status_code, 200)
        self.assertEqual(channel.json()["channel"]["purchase_url"], "http://shop.example.test/cards")

    def test_admin_projected_pages_and_no_secrets(self):
        for path in (
            "/admin/", "/admin/codes", "/admin/records", "/admin/settings",
            "/admin/json-assets?section=jobs", "/admin/json-assets?section=assets",
            "/admin/json-assets?section=history", "/admin/json-assets?section=mailbox_pool",
            "/admin/deliveries", "/admin/support",
        ):
            with self.subTest(path=path):
                result = self.data(path)
                text = str(result)
                for secret in ("DO-NOT-LEAK", "password_hash", "request\":", "payload_encrypted", "verification_url_encrypted"):
                    self.assertNotIn(secret, text)
        self.assertEqual(self.data("/admin/")["teams"][0]["email"], "owner@example.test")
        self.assertIn("active@example.test",
            [row["email"] for row in self.data("/admin/json-assets?section=jobs")["json_jobs"]])
        self.assertEqual(len(self.data("/admin/codes")["card_products"]), 2)

    def test_all_commerce_queries_return_structured_data(self):
        for path in (
            "/admin/card-products", "/admin/card-products/1", "/admin/agents", "/admin/agents/2",
            "/admin/agents/applications", "/admin/agent-levels", "/admin/agent-pricing",
            "/admin/product-level-prices", "/admin/agent-orders", "/admin/agent-orders/1",
            "/admin/wallet-ledger", "/admin/recharge-cards", "/admin/agent-invite-codes",
            "/admin/api-keys", "/admin/announcements", "/admin/smtp/config", "/admin/operation-logs/api",
        ):
            with self.subTest(path=path):
                response = self.client.get(path, headers={"Accept": "application/json"})
                self.assertEqual(response.status_code, 200, response.text[:500])
                self.assertIsInstance(response.json(), dict)

    def test_agent_projected_pages_are_scoped(self):
        self.login_as(2)
        for path in (
            "/agent/products", "/agent/orders", "/agent/orders/1", "/agent/ledger", "/agent/profile",
            "/agent/level", "/agent/support",
        ):
            with self.subTest(path=path):
                value = self.data(path)
                self.assertEqual(value["agent_summary"]["id"], 2)
                self.assertNotIn("password_hash", str(value))
                self.assertNotIn("OWNED-CODE-3", str(value))
        for path in ("/agent/network", "/agent/pricing", "/agent/invites"):
            self.assertEqual(self.client.get(path, headers=DATA_HEADERS).status_code, 403)

        async def enable_distribution():
            async with self.Session() as db:
                (await db.get(Account, 2)).distribution_enabled = True
                await db.commit()

        asyncio.run(enable_distribution())
        for path in ("/agent/network", "/agent/pricing", "/agent/invites"):
            value = self.data(path)
            self.assertEqual(value["agent_summary"]["id"], 2)
            self.assertNotIn("password_hash", str(value))
            self.assertNotIn("OWNED-CODE-3", str(value))
        level = self.data("/agent/level")
        self.assertIn("level_progress", level)
        self.assertIn("level_history", level)
        self.assertTrue(level["level_progress"]["current_name"])
        self.assertTrue(level["level_progress"]["levels"])
        self.assertIn("requirement", level["level_progress"]["levels"][0])
        self.assertEqual(self.client.get("/agent/orders/2", headers=DATA_HEADERS).status_code, 404)
        self.assertNotIn("OWNED-CODE-2", str(self.data("/agent/orders")))
        self.assertIn("OWNED-CODE-2", str(self.data("/agent/orders/1")))

    def test_agent_order_search_before_pagination(self):
        async def seed_orders():
            async with self.Session() as db:
                product = await db.get(CardProduct, 1)
                for n in range(25):
                    order = AgentOrder(agent_id=2, idempotency_key=f"pagination-{n}", total_amount=1000, status="paid")
                    db.add(order)
                    await db.flush()
                    db.add(AgentOrderItem(order_id=order.id, product_id=product.id, quantity=1, unit_price=1000, line_total=1000))
                await db.commit()
        asyncio.run(seed_orders())
        self.login_as(2)
        found = self.data("/agent/orders?q=AG-00000001")
        self.assertEqual(found["pagination"]["total"], 1)
        self.assertEqual([r["id"] for r in found["orders"]], [1])
        self.assertEqual(self.data("/agent/orders?q=AG-00000002")["pagination"]["total"], 0)
        self.assertEqual(self.data("/agent/orders?q=%25")["pagination"]["total"], 0)
        self.assertEqual(self.data("/agent/orders?q=测试商品")["pagination"]["total"], 26)

    def test_card_edit_contract_and_delivery_snapshot_projection(self):
        async def seed_card():
            async with self.Session() as db:
                code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == "OWNED-CODE-2"))
                code.valid_hours_after_redeem = 168
                code.has_warranty = True
                code.warranty_days = 2
                await db.commit()
        asyncio.run(seed_card())
        code = next(r for r in self.data("/admin/codes")["codes"] if r["code"] == "OWNED-CODE-2")
        self.assertEqual(code["delivery_mode"], "json")
        self.assertEqual(code["product_id"], 1)
        self.assertEqual(code["valid_hours_after_redeem"], 168)
        changed = self.client.post("/admin/codes/OWNED-CODE-2/update", json={
            "has_warranty": True, "warranty_hours": 48,
            "valid_hours_after_use": 168, "validity_start_mode": "redeem", "timing_buffer_minutes": 0,
        })
        self.assertEqual(changed.status_code, 200, changed.text)
        updated = next(r for r in self.data("/admin/codes")["codes"] if r["code"] == "OWNED-CODE-2")
        self.assertEqual(updated["valid_hours_after_redeem"], 168)
        self.assertEqual(updated["warranty_hours"], 48)
        self.assertEqual(updated["delivery_mode"], "json")

    def test_old_html_pages_redirect_but_projection_stays_available(self):
        for path, target in PAGE_DESTINATIONS.items():
            for suffix in ("", "/"):
                response = self.client.get(path + suffix, headers={"Accept": "text/html"}, follow_redirects=False)
                self.assertEqual(response.status_code, 307, path + suffix)
                self.assertEqual(response.headers["location"], target)
                self.assertEqual(response.headers["cache-control"], "no-store")
        response = self.client.get("/admin/json-assets", headers={"Accept": "text/html"}, follow_redirects=False)
        self.assertEqual(response.headers["location"], "/admin-v2/accounts?tab=jobs")
        response = self.client.get("/admin/json-assets", headers={"Accept": "text/html"})
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="app"', response.text)
        self.assertNotIn("json-job-table", response.text)
        self.assertIn("json_jobs", self.data("/admin/json-assets"))
        self.assertRaises(TypeError, project_value, Account(password_hash="hidden"))
        self.assertEqual(project_value({"ok": 1, "password_hash": "hidden", "access_token_encrypted": "hidden"}), {"ok": 1})

    def test_old_bookmark_filters_and_agent_detail(self):
        from urllib.parse import parse_qs, urlsplit
        for path, expected_path, expected_params in (
            ("/admin/json-assets?section=mailbox_pool&q=some%40mail.test&mailbox_status=pending&page=2",
             "/admin-v2/mailboxes", {"q": ["some@mail.test"], "status": ["pending"], "page": ["2"]}),
            ("/admin/json-assets?section=assets&tab=jobs&legacy=1",
             "/admin-v2/accounts", {"tab": ["assets"]}),
            ("/admin/codes?search=TEST&status_filter=unused&per_page=50",
             "/admin-v2/catalog", {"tab": ["codes"], "q": ["TEST"], "status_filter": ["unused"], "size": ["50"]}),
            ("/agent/orders/1", "/agent-v2/orders", {"order": ["1"]}),
            ("/admin/json-assets/import", "/admin-v2/mailboxes", {}),
        ):
            response = self.client.get(path, follow_redirects=False)
            self.assertEqual(response.status_code, 307, path)
            target = urlsplit(response.headers["location"])
            self.assertEqual(target.path, expected_path)
            self.assertEqual(parse_qs(target.query), expected_params)
        response = self.client.get("/admin/codes?legacy=1", headers={
            **DATA_HEADERS, "Sec-Fetch-Dest": "document",
        }, follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        self.login_as(2)
        self.assertEqual(self.client.get("/agent/orders/1/download?format=txt").status_code, 200)

    def test_json_auth_errors_are_not_html_redirects(self):
        self.client.cookies.clear()
        response = self.client.get("/admin/json-assets", headers=DATA_HEADERS, follow_redirects=False)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("location", response.headers)
        self.login_as(2)
        response = self.client.get("/admin/json-assets", headers=DATA_HEADERS, follow_redirects=False)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("location", response.headers)
        self.assertEqual(self.client.get("/console-api/session").json()["principal"]["role"], "agent")

    def test_csrf_failures_preserve_login(self):
        response = self.client.post("/admin/json-assets/jobs", json={"quantity": 1}, headers={"Origin": "http://testserver", "X-CSRF-Token": "invalid"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/console-api/session").status_code, 200)
        cross_origin = self.client.post("/admin/json-assets/jobs", json={"quantity": 1}, headers={"Origin": "https://another.example"})
        self.assertEqual(cross_origin.status_code, 403)

    def test_real_login_logout_and_initial_password_gate(self):
        self.client.cookies.clear()
        config = self.client.get("/console-api/login-config").json()
        self.assertFalse(config["turnstile_enabled"])
        login = self.client.post("/auth/login", json={"identifier": "json-admin", "password": PASSWORD})
        self.assertEqual(login.status_code, 200, login.text)
        self.assertTrue(login.json()["success"])
        self.client.headers["X-CSRF-Token"] = self.client.cookies.get("csrf_token")
        async def mark():
            async with self.Session() as db:
                (await db.get(Account, 1)).must_change_password = True
                await db.commit()
        asyncio.run(mark())
        self.assertTrue(self.client.get("/console-api/session").json()["principal"]["must_change_password"])
        self.assertEqual(self.client.get("/admin/codes", headers=DATA_HEADERS).status_code, 403)
        self.assertEqual(self.client.get("/admin/settings", headers=DATA_HEADERS).status_code, 200)
        changed = self.client.post("/auth/change-password", json={"old_password": PASSWORD, "new_password": "NewConsole-2026!", "confirm_password": "NewConsole-2026!"})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(self.client.get("/console-api/session").status_code, 401)

    def test_mailbox_jobs_and_runtime_flow(self):
        imported = self.client.post("/admin/json-assets/import", json={"batch_id": "CONSOLE", "content": "crud@example.test----https://mail.example.test/one"}).json()
        self.assertIn("counts", imported)
        rows = self.data("/admin/json-assets?section=mailbox_pool&q=CONSOLE")["json_mailboxes"]
        self.assertEqual(len(rows), 1)
        identifier = rows[0]["id"]
        response = self.client.post(f"/admin/json-assets/mailboxes/{identifier}", json={"email": "edited@example.test", "batch_id": "CONSOLE"})
        self.assertEqual(response.status_code, 200)
        from app.services.production_config import ProductionConfig
        with patch("app.services.provisioning_batches.load_config",
                   AsyncMock(return_value=(ProductionConfig(executor="browser"), None))), \
             patch("app.register.engine.tick", AsyncMock()):
            self.assertEqual(self.client.post("/admin/json-assets/jobs", json={"quantity": 1, "batch_id": "CONSOLE"}).status_code, 200)
        jobs = self.data("/admin/json-assets?q=edited@example.test")["json_jobs"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(self.client.post(f"/admin/json-assets/jobs/{jobs[0]['id']}/delete").status_code, 200)
        self.assertEqual(self.client.post(f"/admin/json-assets/mailboxes/{identifier}/delete").status_code, 200)
        current = self.client.get("/admin/json-assets/runtime-config").json()
        saved = self.client.post("/admin/json-assets/runtime-config", json={"revision": current["revision"], "concurrency": 4})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["config"]["concurrency"], 4)
        self.assertEqual(self.client.post("/admin/json-assets/runtime-config", json={"revision": current["revision"], "concurrency": 2}).status_code, 422)

    def test_purchase_idempotency_mode_snapshot_and_refund(self):
        self.login_as(2)
        body = {"product_id": self.json_product_id, "quantity": 2}
        first = self.client.post("/agent/orders", json=body, headers={"Idempotency-Key": "console-purchase-0001"})
        self.assertEqual(first.status_code, 200, first.text)
        order_id = first.json()["order_id"]
        again = self.client.post("/agent/orders", json=body, headers={"Idempotency-Key": "console-purchase-0001"})
        self.assertEqual(again.json()["order_id"], order_id)
        self.assertTrue(again.json()["idempotent"])
        detail = self.data(f"/agent/orders/{order_id}")
        self.assertEqual(len(detail["order"]["codes"]), 2)
        self.login_as(1)
        self.assertEqual(self.client.post("/admin/settings/delivery-mode", json={"mode": "invite"}).status_code, 200)
        async def snapshots():
            async with self.Session() as db:
                rows = list((await db.scalars(select(RedemptionCode).where(RedemptionCode.code.in_(detail["order"]["codes"])))).all())
                return [r.delivery_mode_snapshot for r in rows]
        self.assertEqual(asyncio.run(snapshots()), ["json", "json"])
        refunded = self.client.post(f"/admin/agent-orders/{order_id}/refund")
        self.assertEqual(refunded.status_code, 200, refunded.text)
        self.login_as(2)
        self.assertEqual(self.data(f"/agent/orders/{order_id}")["order"]["codes"], [])

    def test_settings_secret_preservation_and_side_effect_free_read(self):
        saved = self.client.post("/admin/settings/webhook", json={"webhook_url": "", "low_stock_threshold": 8})
        self.assertEqual(saved.status_code, 200)
        async def key():
            async with self.Session() as db:
                return await db.scalar(select(Setting.value).where(Setting.key == "api_key"))
        self.assertEqual(asyncio.run(key()), "DO-NOT-LEAK-WEBHOOK-KEY")
        with patch("app.routes.admin.build_settings_tool_context") as tools:
            self.data("/admin/settings?seat_template=compact")
            tools.assert_not_called()
        async def count():
            async with self.Session() as db:
                return await db.scalar(select(func.count()).select_from(Setting).where(Setting.key == "seat_display_template"))
        self.assertEqual(asyncio.run(count()), 0)

    def test_console_deep_links_and_built_assets(self):
        for url in ("/admin-v2", "/admin-v2/accounts", "/agent-v2/orders/123"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text[:200])
            self.assertIn('/static/console/assets/', response.text)
            self.assertIn('id="app"', response.text)
        index = self.client.get("/admin-v2/").text
        self.assertNotIn("api.koi", index)

    def test_original_public_pages_and_login_aliases(self):
        self.assertIn("@view-transition { navigation: none; }", self.client.get("/admin/login").text)
        self.client.cookies.clear()
        for role, marker in (("admin", 'id="identifier"'), ("agent", 'id="agIdentifier"')):
            with self.subTest(role=role):
                response = self.client.get(f"/{role}-v2/login", follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                self.assertTrue(response.headers["location"].startswith(f"/{role}/login?next="))
                page = self.client.get(response.headers["location"]).text
                self.assertIn(marker, page)
                self.assertIn("/static/js/console-entry.js", page)
                self.assertNotIn("/static/console/assets/", page)
                self.assertNotIn("/static/css/workspace.css", page)
        for url in ("/", "/auth/forgot-password", "/auth/reset-password", "/agent/forgot-password",
                    "/agent/reset-password", "/agent/application-status"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertNotIn("/static/console/assets/", response.text)
            self.assertNotIn("/static/css/workspace.css", response.text)
            self.assertNotIn("/static/js/workspace.js", response.text)
        public = self.client.get("/").text
        self.assertIn('class="redeem-page split-screen"', public)
        self.assertIn('id="seatGroupGrid"', public)
        self.assertNotIn("redeem-workspace.css", public)
        with patch("app.services.settings.settings_service.get_setting", wraps=settings_service.get_setting) as setting:
            async def configured(db, key, default=None, **kwargs):
                if key == "seat_display_template":
                    return "focus"
                return await setting._mock_wraps(db, key, default, **kwargs)
            setting.side_effect = configured
            focus = self.client.get("/").text
        self.assertIn('id="publicClaimFeedTrack"', focus)
        self.assertIn("liquid-ether.js", focus)
        with patch.object(agent_auth.settings, "agent_registration_enabled", True):
            response = self.client.get("/agent/register")
            self.assertEqual(response.status_code, 200)
            self.assertIn('id="agentRegisterInvite"', response.text)
            self.assertNotIn("/static/css/workspace.css", response.text)

    def test_login_next_is_same_role_without_redirect_loops(self):
        from urllib.parse import parse_qs, urlsplit
        for role in ("admin", "agent"):
            base = f"/{role}-v2/"
            for value in ("https://example.org", "//example.org", "https://[", base + "../login", base + "%2e%2e/login", base + "login/", base + "\\evil", "/agent-v2/" if role == "admin" else "/admin-v2/"):
                response = self.client.get(f"/{role}-v2/login", params={"next": value}, follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                target = parse_qs(urlsplit(response.headers["location"]).query)["next"][0]
                self.assertEqual(target, base, value)
            target = base + "orders?tab=orders&q=sample"
            response = self.client.get(f"/{role}-v2/login", params={"next": target}, follow_redirects=False)
            self.assertEqual(parse_qs(urlsplit(response.headers["location"]).query)["next"][0], target)


if __name__ == "__main__":
    unittest.main()
