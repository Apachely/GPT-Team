import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException
import httpx

from app import __version__
from app.dependencies.auth import get_principal
from app.routes import console, system_update
from app.services.release_info import bundled_notes, public_release_info

CURRENT = tuple(int(part) for part in __version__.split("."))
NEXT_PATCH = ".".join(map(str, (*CURRENT[:2], CURRENT[2] + 1)))
NEXT_MINOR = ".".join(map(str, (CURRENT[0], CURRENT[1] + 1, 0)))


class ReleaseInfoTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, role, state=None, method="GET", path="/console-api/release-info", changed=False):
        app = FastAPI()
        app.include_router(console.router)
        app.include_router(system_update.router)

        async def principal():
            if role is None:
                raise HTTPException(401, "Not signed in")
            return {"principal_id": 1, "role": role, "must_change_password": changed}

        app.dependency_overrides[get_principal] = principal
        mock = AsyncMock(side_effect=state) if isinstance(state, Exception) else AsyncMock(return_value=state or {})
        with patch.object(console, "control", mock), patch.object(system_update, "control", mock), \
                patch.object(system_update.settings, "release_update_socket", "/tmp/synthetic-update.sock"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.request(method, path, json={"release_id": 1, "digest": "a" * 64} if method == "POST" else None)
        return response, mock

    async def test_member_projection_is_read_only_allowlist(self):
        state = {"enabled": True, "available": {"version": NEXT_PATCH, "sha256": "secret-digest", "url": "private-url"},
                 "repository": "private", "job": {"message": "/root/private/token"}, "checked_at": "2026-09-23"}
        response, mock = await self.request("agent", state)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(set(data), {"current_version", "current_release", "status", "available_version", "can_update"})
        self.assertEqual(data["current_version"], __version__)
        self.assertEqual(data["available_version"], NEXT_PATCH)
        self.assertFalse(data["can_update"])
        self.assertNotIn("private", response.text)
        self.assertNotIn("secret-digest", response.text)
        mock.assert_awaited_once_with("GET", "/status", timeout=3)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_anonymous_customer_and_member_update_access(self):
        for role in (None, "customer", "agent"):
            for path, method in (("/admin/system-update/status", "GET"), ("/admin/system-update/check", "POST"), ("/admin/system-update/apply", "POST")):
                with self.subTest(role=role, path=path):
                    response, mock = await self.request(role, path=path, method=method)
                    self.assertEqual(response.status_code, 401 if role is None else 403)
                    mock.assert_not_awaited()
        for role in (None, "customer"):
            response, mock = await self.request(role)
            self.assertEqual(response.status_code, 401 if role is None else 403)
            mock.assert_not_awaited()

    async def test_admin_and_initial_password_gate(self):
        for changed in (False, True):
            response, _ = await self.request("super_admin", changed=changed)
            self.assertEqual(response.json()["can_update"], not changed)
            response, mock = await self.request("super_admin", method="POST", path="/admin/system-update/apply", changed=changed)
            self.assertEqual(response.status_code, 403 if changed else 200)
            self.assertEqual(mock.await_count, 0 if changed else 1)

    async def test_unavailable_service_still_serves_current_notes(self):
        for state in (HTTPException(503, "private path"), ["invalid"]):
            response, _ = await self.request("agent", state)
            self.assertEqual(response.json()["status"], "unavailable")
            self.assertTrue(response.json()["current_release"]["items"])
            self.assertNotIn("private path", response.text)

    def test_state_never_claims_latest_without_successful_check(self):
        for state, expected in [
            ({}, "disabled"), ({"enabled": True}, "unchecked"),
            ({"enabled": True, "checking": True}, "checking"),
            ({"enabled": True, "check_error": "failed", "checked_at": "now"}, "unavailable"),
            ({"enabled": True, "checked_at": "now"}, "up_to_date"),
        ]:
            with self.subTest(state=state):
                self.assertEqual(public_release_info(state)["status"], expected)

    def test_numeric_versions_reject_downgrades_and_invalid_values(self):
        for value, expected in [(NEXT_MINOR, True), ("v" + NEXT_PATCH, True), (__version__, False),
                                ("0.0.0", False), (NEXT_PATCH + "<script>", False),
                                (NEXT_PATCH + "-beta", False), (42, False)]:
            with self.subTest(version=value):
                data = public_release_info({"enabled": True, "available": {"version": value}})
                self.assertEqual(data["status"] == "available", expected)

    def test_bundled_release_notes_match_runtime(self):
        notes = json.loads((Path(__file__).resolve().parents[1] / "app/release_notes.json").read_text(encoding="utf-8"))
        self.assertEqual(notes["version"], __version__)
        self.assertTrue(bundled_notes()["items"])
        with patch("app.services.release_info.__version__", "0.0.0"):
            self.assertEqual(bundled_notes()["items"], [])
