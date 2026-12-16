"""The workspace dialog keeps PKCE context; callback exchange never imports data."""
import json
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from app.routes import admin


class WorkspaceOAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_generation_returns_matching_context_without_manual_fields(self):
        result = await admin.create_openai_oauth_authorize_url(admin.OAuthAuthorizeRequest(), {"username": "fixture"})
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["cache-control"])
        data = json.loads(result.body)["data"]
        query = parse_qs(urlparse(data["authorize_url"]).query)
        self.assertEqual(query["state"], [data["state"]])
        self.assertEqual(query["client_id"], [data["client_id"]])
        self.assertEqual(query["redirect_uri"], [data["redirect_uri"]])
        self.assertEqual(data["redirect_uri"], "http://localhost:1455/auth/callback")
        self.assertGreater(len(data["code_verifier"]), 40)
        self.assertEqual(query["code_challenge_method"], ["S256"])

    def payload(self, callback=None, **changes):
        values = dict(callback_text=callback or "http://localhost:1455/auth/callback?code=fixture&state=matching",
                      expected_state="matching", code_verifier="fixture-verifier", client_id="fixture-client")
        values.update(changes)
        return admin.OAuthCallbackParseRequest(**values)

    async def parse(self, payload):
        return await admin.parse_openai_oauth_callback(payload, db=object(), current_user={"username": "fixture"})

    async def test_callback_exchanges_credentials_without_import_or_database_writes(self):
        exchange = AsyncMock(return_value={"success": True, "access_token": "fixture-at",
                                          "refresh_token": "fixture-rt", "id_token": "fixture-id"})
        with patch.object(admin.chatgpt_service, "exchange_oauth_code", exchange), \
             patch.object(admin.team_service.jwt_parser, "extract_email", return_value="owner@example.test"), \
             patch.object(admin.team_service, "import_team_single", AsyncMock()) as importer:
            result = await self.parse(self.payload())
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertEqual(json.loads(result.body)["data"]["email"], "owner@example.test")
        self.assertEqual(exchange.await_args.kwargs["code"], "fixture")
        self.assertEqual(exchange.await_args.kwargs["code_verifier"], "fixture-verifier")
        self.assertEqual(exchange.await_args.kwargs["redirect_uri"], "http://localhost:1455/auth/callback")
        importer.assert_not_awaited()

    async def test_invalid_callbacks_fail_before_any_token_exchange(self):
        base = "http://localhost:1455/auth/callback?"
        cases = [
            self.payload(base + "code=fixture"),
            self.payload(base + "code=fixture&state=other"),
            self.payload(base + "code=fixture&state="),
            self.payload(base + "code=fixture&state=matching&state="),
            self.payload(base + "code=fixture&state=matching#state=matching"),
            self.payload(base + "code=fixture&code=other&state=matching"),
            self.payload(base + "code=fixture&state=matching&error=access_denied"),
            self.payload(base + "code=fixture&state=matching&access_token=untrusted"),
            self.payload(base + "code=fixture&state=matching&refresh_token=untrusted"),
            self.payload(base + "code=fixture&state=matching&client_id=other"),
            self.payload(expected_state=None),
            self.payload(code_verifier=None),
        ]
        with patch.object(admin.chatgpt_service, "exchange_oauth_code", AsyncMock()) as exchange:
            for payload in cases:
                with self.subTest(callback=payload.callback_text):
                    result = await self.parse(payload)
                    self.assertEqual(result.status_code, 400)
            exchange.assert_not_awaited()

    async def test_failed_or_empty_exchange_cannot_claim_authorization_success(self):
        for returned in [{"success": False, "error": "fixture rejection"}, {"success": True}]:
            with self.subTest(response=returned), patch.object(
                admin.chatgpt_service, "exchange_oauth_code", AsyncMock(return_value=returned)
            ):
                result = await self.parse(self.payload())
                self.assertEqual(result.status_code, 400)

    async def test_legacy_token_json_remains_supported_without_an_oauth_context(self):
        payload = admin.OAuthCallbackParseRequest(callback_text=json.dumps({
            "access_token": "fixture-at", "refresh_token": "fixture-rt",
        }))
        with patch.object(admin.chatgpt_service, "exchange_oauth_code", AsyncMock()) as exchange, \
             patch.object(admin.team_service.jwt_parser, "extract_email", return_value="owner@example.test"):
            result = await self.parse(payload)
        self.assertEqual(result.status_code, 200)
        exchange.assert_not_awaited()
