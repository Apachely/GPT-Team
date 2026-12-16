"""Offline regression for HTTPS TLS termination without trusting public headers."""
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.middleware.sessions import SessionMiddleware

from app.config import Settings, settings
from app.middleware.csrf import CSRFMiddleware


def build_app():
    app = FastAPI()

    @app.post("/agent/auth/login")
    async def login():
        # No database, email, real credentials or external requests.
        return {"login_handler_reached": True}

    @app.get("/session")
    async def session(request: Request):
        request.session["user"] = {"principal_id": 1, "role": "agent"}
        return {"session": True}

    app.add_middleware(CSRFMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="isolated-origin-test-secret")
    return app


class PublicOriginTests(unittest.TestCase):
    def setUp(self):
        self.origin = "https://team.example.test"
        self.addCleanup(patch.stopall)
        patch.object(settings, "csrf_public_origin", self.origin).start()
        patch.object(settings, "trust_proxy_headers", False).start()
        # TestClient HTTP transport models nginx -> container after TLS ends.
        self.client = TestClient(build_app(), base_url="http://team.example.test")

    def post(self, headers, client=None):
        return (client or self.client).post("/agent/auth/login", headers=headers)

    def test_https_login_passes_after_tls_termination(self):
        response = self.post({"Origin": self.origin})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["login_handler_reached"])

    def test_referer_fallback_passes(self):
        response = self.post({"Referer": self.origin + "/agent/login"})
        self.assertEqual(response.status_code, 200)

    def test_foreign_http_and_malformed_sources_fail(self):
        for origin in ("https://attacker.example", "http://team.example.test", "null", "https://team.example.test:444"):
            with self.subTest(origin=origin):
                response = self.post({"Origin": origin})
                self.assertEqual(response.status_code, 403)
                self.assertIn("Origin/Referer", response.json()["detail"])

    def test_missing_source_fails(self):
        self.assertEqual(self.post({}).status_code, 403)

    def test_origin_takes_precedence_over_same_origin_referer(self):
        self.assertEqual(self.post({"Origin": "https://attacker.example", "Referer": self.origin}).status_code, 403)

    def test_forwarded_headers_cannot_change_expected_origin(self):
        # Even stale TRUST_PROXY_HEADERS=True must not override explicit origin.
        with patch.object(settings, "trust_proxy_headers", True):
            response = self.post({
                "Origin": "https://attacker.example", "X-Forwarded-Host": "attacker.example",
                "X-Forwarded-Proto": "https",
            })
            self.assertEqual(response.status_code, 403)
            valid = self.post({
                "Origin": self.origin, "X-Forwarded-Host": "attacker.example",
                "X-Forwarded-Proto": "http",
            })
            self.assertEqual(valid.status_code, 200)

    def test_direct_ip_keeps_normal_origin_and_ignores_forwarded_host(self):
        direct_origin = "http://192.0.2.10:8008"
        client = TestClient(build_app(), base_url=direct_origin)
        self.assertEqual(self.post({"Origin": direct_origin}, client).status_code, 200)
        with patch.object(settings, "trust_proxy_headers", True):
            response = self.post({
                "Origin": self.origin, "X-Forwarded-Host": "team.example.test",
                "X-Forwarded-Proto": "https",
            }, client)
            self.assertEqual(response.status_code, 403)

    def test_public_origin_only_applies_to_exact_host_and_port(self):
        for host in ("team.example.test.attacker.example", "team.example.test:8008", "other.example.test",
                     "team.example.test/path", "user@team.example.test", "team.example.test?ignored=yes"):
            with self.subTest(host=host):
                response = self.post({"Host": host, "Origin": self.origin})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.post({"Host": "TEAM.EXAMPLE.TEST:443", "Origin": self.origin}).status_code, 200)

    def test_explicit_nondefault_port_is_respected(self):
        with patch.object(settings, "csrf_public_origin", "https://team.example.test:8443"):
            self.assertEqual(self.post({"Host": "team.example.test:8443", "Origin": "https://team.example.test:8443"}).status_code, 200)
            self.assertEqual(self.post({"Host": "team.example.test", "Origin": "https://team.example.test:8443"}).status_code, 403)

    def test_authenticated_request_still_requires_session_token(self):
        token = self.client.get("/session").headers["x-csrf-token"]
        self.assertEqual(self.post({"Origin": self.origin}).status_code, 403)
        self.assertEqual(self.post({"Origin": self.origin, "X-CSRF-Token": "wrong"}).status_code, 403)
        self.assertEqual(self.post({"Origin": self.origin, "X-CSRF-Token": token}).status_code, 200)
        self.assertEqual(self.post({"Origin": "https://attacker.example", "X-CSRF-Token": token}).status_code, 403)

    def test_empty_configuration_preserves_existing_http_behavior(self):
        with patch.object(settings, "csrf_public_origin", ""):
            self.assertEqual(self.post({"Origin": "http://team.example.test"}).status_code, 200)
            self.assertEqual(self.post({"Origin": self.origin}).status_code, 403)


class PublicOriginConfigTests(unittest.TestCase):
    def test_valid_origins(self):
        for value, expected in (
            ("", ""), (" https://team.example.test/ ", "https://team.example.test"),
            ("http://127.0.0.1:8008", "http://127.0.0.1:8008"),
            ("https://[::1]:8443", "https://[::1]:8443"),
        ):
            with self.subTest(value=value):
                self.assertEqual(Settings(csrf_public_origin=value, _env_file=None).csrf_public_origin, expected)

    def test_non_origins_fail_at_startup(self):
        for value in (
            "team.example.test", "https://*.example.test", "ftp://team.example.test",
            "https://team.example.test/path", "https://team.example.test/?query=yes",
            "https://team.example.test/#fragment", "https://user:secret@team.example.test",
            "https://team.example.test:invalid", "https://team.example.test:65536",
            "https://team.example.test:0", "https://team.example.test,attacker.example",
            "https://team.example.test attacker.example",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    Settings(csrf_public_origin=value, _env_file=None)


if __name__ == "__main__":
    unittest.main()
