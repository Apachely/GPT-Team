import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app.middleware.console_navigation import ConsoleNavigationMiddleware
from app.config import settings


class ConsoleNavigationTests(unittest.TestCase):
    def test_retired_cdk_page_preserves_business_data_requests(self):
        app = FastAPI()
        app.add_middleware(ConsoleNavigationMiddleware)

        @app.get("/agent/cdks/{path}")
        async def cdk_page(path: str):
            return {"path": path}

        with TestClient(app) as client:
            with patch.object(settings, "agent_legacy_ui", False):
                result = client.get("/agent/cdks/page", headers={"Accept": "text/html"}, follow_redirects=False)
                self.assertEqual(result.status_code, 307)
                self.assertEqual(result.headers["location"], "/agent-v2/cdks")
                for headers in ({"Accept": "application/json"}, {"X-Workspace-Data": "1", "Accept": "text/html"}):
                    self.assertEqual(client.get("/agent/cdks/page", headers=headers).json(), {"path": "page"})
                self.assertEqual(client.get("/agent/cdks/redemptions").json(), {"path": "redemptions"})
            with patch.object(settings, "agent_legacy_ui", True):
                self.assertEqual(
                    client.get("/agent/cdks/page", headers={"Accept": "text/html"}, follow_redirects=False).status_code,
                    307,
                )

    def test_only_page_navigations_are_redirected(self):
        app = FastAPI()
        app.add_middleware(ConsoleNavigationMiddleware)

        @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"])
        async def passthrough(request: Request, path: str):
            return {"method": request.method, "path": path}

        with TestClient(app) as client:
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                response = client.request(method, "/admin/codes", follow_redirects=False)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["method"], method)
            for headers in (
                {"X-Workspace-Data": "1", "Accept": "text/html"},
                {"Accept": "application/json"},
            ):
                self.assertEqual(client.get("/admin/codes", headers=headers).json()["path"], "admin/codes")
            for path in (
                "/", "/admin/login", "/agent/login", "/auth/forgot-password", "/auth/reset-password",
                "/agent/register", "/agent/forgot-password", "/agent/reset-password",
                "/agent/application-status", "/agent/auth/status", "/admin/codes/export",
                "/admin/teams/1/info", "/admin/teams/1/export-json", "/admin/json-assets/logs/live",
                "/admin/json-assets/runtime-config", "/agent/orders/1/download",
                "/agent/seat-inventory", "/admin/operation-logs/api",
            ):
                self.assertEqual(client.get(path, follow_redirects=False).status_code, 200, path)
            head = client.head("/admin/", headers={"Accept": "text/html"}, follow_redirects=False)
            self.assertEqual(head.status_code, 307)
            self.assertEqual(head.headers["location"], "/admin-v2/")

    def test_attachment_navigation_reaches_route_authentication(self):
        app = FastAPI()
        app.add_middleware(ConsoleNavigationMiddleware)

        @app.get("/{path:path}")
        async def attachment(path: str, request: Request):
            if request.headers.get("x-test-authorized") != "1":
                raise HTTPException(status_code=401)
            return {"path": path}

        with TestClient(app) as client:
            for path in (
                "/agent/orders/1/download", "/admin/codes/export",
                "/admin/teams/1/export-json",
                "/admin/json-assets/accounts/1/asset-download",
                "/admin/json-assets/accounts/1/export/cpa",
            ):
                headers = {"Accept": "text/html", "Sec-Fetch-Dest": "document"}
                self.assertEqual(client.get(path, headers=headers).status_code, 401, path)
                headers["x-test-authorized"] = "1"
                self.assertEqual(client.get(path, headers=headers).status_code, 200, path)
            # A path that merely looks like an attachment is not retired either:
            # it still reaches its route, where authentication decides.
            self.assertEqual(
                client.get("/agent/orders/1/download/extra", headers=headers).status_code, 200
            )


if __name__ == "__main__":
    unittest.main()
