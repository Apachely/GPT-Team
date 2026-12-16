"""Public image caching without changing the stored administrator setting."""
import base64
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.database import get_db
from app.routes import console
from app.utils.branding import DEFAULT_LOGO, site_logo_url
from app.utils.console_templates import ConsoleTemplates

BODY = b"\x89PNG\r\n\x1a\nsynthetic-logo-only"
LOGO = "data:image/png;base64," + base64.b64encode(BODY).decode()


class BrandingDeliveryTests(unittest.TestCase):
    def test_static_assets_are_compressed_without_wrapping_business_routes(self):
        from app.main import app as application
        app = FastAPI()
        static = next(route.app for route in application.routes if getattr(route, "path", None) == "/static")
        app.mount("/static", static)
        with TestClient(app) as client:
            response = client.get("/static/css/user.css", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["content-encoding"], "gzip")
            self.assertIn("Accept-Encoding", response.headers["vary"])
            identity = client.get("/static/css/user.css", headers={"Accept-Encoding": "identity"})
            self.assertNotIn("content-encoding", identity.headers)
            self.assertEqual(response.content, identity.content)

    def test_logo_normalization_is_bounded_and_rejects_non_image_urls(self):
        self.assertTrue(site_logo_url(LOGO).startswith("/site-assets/logo/"))
        self.assertEqual(site_logo_url(DEFAULT_LOGO), DEFAULT_LOGO)
        for value in (None, "https://outside.example.test/logo", "javascript:alert(1)",
                      "data:image/svg+xml;base64,PHN2Zz4=", "data:image/png;base64,====",
                      "/static/brand/../secret", "/static/brand/%2e%2e/a", "a" * 2_000_001):
            self.assertEqual(site_logo_url(value), DEFAULT_LOGO)
        self.assertNotEqual(site_logo_url(LOGO), site_logo_url(LOGO.replace("png", "webp")))

    def test_public_logo_cache_and_revision_validation(self):
        app = FastAPI()
        app.include_router(console.router)

        async def db():
            yield object()

        app.dependency_overrides[get_db] = db
        with TestClient(app) as client, patch.object(
                console.settings_service, "get_setting", AsyncMock(return_value=LOGO)):
            url = site_logo_url(LOGO)
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, BODY)
            self.assertEqual(response.headers["content-type"], "image/png")
            self.assertIn("immutable", response.headers["cache-control"])
            self.assertIn("private", response.headers["cache-control"])
            self.assertEqual(client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code, 304)
            self.assertEqual(client.get("/site-assets/logo/wrong-revision").status_code, 404)
        with TestClient(app) as client, patch.object(
                console.settings_service, "get_setting", AsyncMock(return_value=DEFAULT_LOGO)):
            self.assertEqual(client.get(url).status_code, 404)

    def test_page_and_projection_use_small_urls_but_editor_keeps_original_data(self):
        templates = ConsoleTemplates(directory=str(Path(__file__).resolve().parents[1] / "app/templates"))
        request = Request({"type": "http", "method": "GET", "path": "/agent/profile",
                           "headers": [(b"x-workspace-data", b"1")]})
        context = {"site_logo": LOGO, "profile": {}}
        response = templates.TemplateResponse(request, "agent/profile.html", context)
        self.assertIn(site_logo_url(LOGO).encode(), response.body)
        self.assertNotIn(LOGO.encode(), response.body)
        self.assertEqual(context["site_logo"], LOGO)
        editor = templates.TemplateResponse(request=request, name="admin/settings/index.html", context=context)
        self.assertIn(LOGO.encode(), editor.body)
        request.scope["headers"] = []
        public = templates.TemplateResponse(request, "agent/login.html", {
            "site_logo": LOGO, "request": request, "turnstile_enabled": False, "login_config": {},
        })
        self.assertIn(site_logo_url(LOGO).encode(), public.body)
        self.assertNotIn(LOGO.encode(), public.body)
