import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_admin
from app.routes import admin, auth, user, redeem, multi_account_warranty


class MaintenanceModeTests(unittest.IsolatedAsyncioTestCase):
    def test_active_vue_console_exposes_all_maintenance_controls(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "frontend/src/views/Settings.vue").read_text(encoding="utf-8")
        self.assertIn("key: 'maintenance'", source)
        for name in ("enabled", "title", "message", "eta", "contact"):
            self.assertIn("d.maintenance_" + name, source)

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "maintenance.db"
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///" + self.path.as_posix(),
            connect_args={"timeout": 10},
        )
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="maintenance-tests")
        self.app.include_router(user.router)
        self.app.include_router(auth.router)
        self.app.include_router(admin.router)
        self.app.include_router(redeem.router)
        self.app.include_router(multi_account_warranty.router)

        async def db_dependency():
            async with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = db_dependency
        self.app.dependency_overrides[require_admin] = lambda: {
            "principal_id": 1,
            "username": "fixture-admin",
            "role": "super_admin",
        }
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def test_maintenance_switch_projects_public_home_and_keeps_admin_auth(self):
        saved = await self.client.post(
            "/admin/settings/maintenance",
            json={
                "enabled": True,
                "title": "今晚维护",
                "message": "请稍后再试\n我们会尽快恢复服务。",
                "eta": "今晚 23:30",
                "contact": "请关注通知群",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(saved.json()["enabled"])

        home = await self.client.get("/")
        redeem = await self.client.get("/redeem")
        self.assertEqual(home.status_code, 200)
        self.assertEqual(redeem.status_code, 200)
        self.assertIn("今晚维护", home.text)
        self.assertIn("我们会尽快恢复服务。", home.text)
        self.assertIn("今晚 23:30", home.text)
        self.assertIn("background: var(--maintenance-red)", home.text)
        self.assertEqual(home.headers["cache-control"], "no-store, no-cache, must-revalidate, private")

        admin_state = await self.client.get("/admin/settings/maintenance")
        self.assertEqual(admin_state.status_code, 200)
        self.assertTrue(admin_state.json()["enabled"])
        settings_page = await self.client.get("/admin/settings")
        self.assertEqual(settings_page.status_code, 200, settings_page.text)
        self.assertIn('id="settings-maintenance"', settings_page.text)
        projection = await self.client.get("/admin/settings", headers={"X-Workspace-Data": "1"})
        self.assertTrue(projection.json()["maintenance_enabled"])
        self.assertEqual(projection.json()["maintenance_title"], "今晚维护")
        self.assertEqual(projection.json()["maintenance_eta"], "今晚 23:30")

        login_page = await self.client.get("/auth/forgot-password")
        self.assertEqual(login_page.status_code, 200)

    async def test_maintenance_text_is_escaped_and_disable_restores_redeem_page(self):
        saved = await self.client.post(
            "/admin/settings/maintenance",
            json={
                "enabled": True,
                "title": "<script>alert(1)</script>",
                "message": "<img src=x onerror=alert(1)>",
                "eta": "",
                "contact": "",
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        page = await self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<script>alert(1)</script>", page.text)
        self.assertNotIn("<img src=x", page.text)
        self.assertIn("&lt;script&gt;", page.text)
        self.assertIn("&lt;img src=x", page.text)

        disabled = await self.client.post(
            "/admin/settings/maintenance",
            json={
                "enabled": False,
                "title": "系统维护中",
                "message": "系统正在进行维护升级，请稍后再试。",
                "eta": "",
                "contact": "",
            },
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        with patch(
            "app.services.public_overview_snapshot.get_public_redemption_overview",
            new=AsyncMock(return_value={"available_seats": 0}),
        ), patch.object(
            user.announcement_service,
            "list_active",
            new=AsyncMock(return_value=[]),
        ), patch.object(
            user.turnstile_service,
            "get_public_config",
            new=AsyncMock(return_value={"enabled": False, "site_key": ""}),
        ):
            normal_page = await self.client.get("/")
        self.assertEqual(normal_page.status_code, 200)
        self.assertIn("兑换", normal_page.text)
        self.assertNotIn("MAINTENANCE", normal_page.text)

    async def test_invalid_extra_fields_cannot_change_maintenance_settings(self):
        response = await self.client.post(
            "/admin/settings/maintenance",
            json={
                "enabled": True,
                "title": "维护",
                "message": "维护中",
                "extra": "not-allowed",
            },
        )
        self.assertEqual(response.status_code, 422)
        state = await self.client.get("/admin/settings/maintenance")
        self.assertFalse(state.json()["enabled"])

    async def test_old_tab_cannot_submit_new_redemption_but_status_and_cancel_are_not_blocked(self):
        await self.client.post("/admin/settings/maintenance", json={"enabled": True,
                               "title": "维护", "message": "稍后恢复"})
        for path in ("/redeem/confirmation", "/redeem/confirm", "/warranty/confirmation",
                     "/warranty/confirm", "/warranty/bindings/1/retry-invite",
                     "/warranty/operations/fixture/continue"):
            response = await self.client.post(path, json={})
            self.assertEqual(response.status_code, 503, (path, response.text))
            self.assertEqual(response.headers["retry-after"], "60")
        for path in ("/warranty/status", "/warranty/operations/fixture/cancel"):
            self.assertEqual((await self.client.post(path, json={})).status_code, 422)


if __name__ == "__main__":
    unittest.main()
