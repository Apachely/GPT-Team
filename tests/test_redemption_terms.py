"""Pre-lookup consent; entirely synthetic, with business services mocked."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

from app.database import get_db
from app.dependencies.maintenance import require_redemptions_open
from app.routes import redeem
from app.services import redemption_terms as terms, request_limits


class RedemptionTermsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="synthetic-terms-session")
        self.app.include_router(redeem.router)
        self.db = AsyncMock()
        self.db.scalar.return_value = None

        async def database():
            yield self.db

        self.app.dependency_overrides[get_db] = database
        self.app.dependency_overrides[require_redemptions_open] = lambda: None
        self.lookup = AsyncMock(return_value={"success": True, "valid": True, "teams": []})
        self.turnstile = AsyncMock()
        self.redownload = AsyncMock(return_value=None)
        self.patches = [
            patch.object(redeem, "_enforce_turnstile", self.turnstile),
            patch.object(redeem, "_enrich_redemption_audit", AsyncMock()),
            patch.object(redeem.redeem_flow_service, "verify_code_and_get_teams", self.lookup),
            patch("app.services.json_redownload.for_code", self.redownload),
        ]
        for item in self.patches:
            item.start()
        request_limits._windows.clear()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()
        request_limits._windows.clear()

    def payload(self, **changes):
        return {"code": "SYNTHETIC-CARD", "terms_version": terms.VERSION,
                "terms_accepted": True, **changes}

    async def test_terms_get_is_read_only_and_not_cached(self):
        response = await self.client.get("/redeem/terms")
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(response.json(), terms.preview())
        self.assertEqual(response.json()["confirm_label"], "我同意")
        self.assertEqual(response.json()["confirmation_mode"], "button")
        self.assertNotIn("typed_confirmation", response.json())
        self.assertNotIn("set-cookie", response.headers)
        self.db.scalar.assert_not_awaited()
        self.lookup.assert_not_awaited()

    def test_customer_wording_and_abuse_warning(self):
        text = "\n".join(terms.NOTICE)
        self.assertNotIn("本人确认", text)
        self.assertNotIn("购买时已明确承诺的保障及法律强制规定除外", text)
        self.assertTrue(terms.NOTICE[0].startswith("请您确认"))
        for warning in ("非购买、租借或代领", "OpenAI", "填错不予更改", "不予退款", "原有质保和售后约定不变"):
            self.assertIn(warning, text)
        self.assertIn("网络安全滥用", text)
        self.assertIn("一经发现，将销毁相关卡密并终止服务", text)

    async def test_without_explicit_agreement_no_card_lookup_or_disclosure(self):
        for accepted in (False, None, "", "true", "同意", 1, 0):
            with self.subTest(accepted=accepted):
                response = await self.client.post("/redeem/verify", json=self.payload(terms_accepted=accepted))
                self.assertEqual(response.status_code, 409 if accepted is False else 422, response.text)
                self.assertNotIn("warranty_session_token", response.json())
                self.assertNotIn("download_url", response.json())
        missing = await self.client.post("/redeem/verify", json={
            "code": "SYNTHETIC-CARD", "terms_version": terms.VERSION,
            "terms_acknowledgement": "我已知晓并同意此条款",
        })
        self.assertEqual(missing.status_code, 409)
        self.db.scalar.assert_not_awaited()
        self.lookup.assert_not_awaited()
        self.redownload.assert_not_awaited()
        self.turnstile.assert_not_awaited()
        self.assertIsNone(self.client.cookies.get("session"))

    async def test_wrong_or_missing_version_is_rejected(self):
        for version in (None, "", "obsolete", "redemption-terms-v1"):
            response = await self.client.post("/redeem/verify", json=self.payload(terms_version=version))
            self.assertEqual(response.status_code, 409)
        self.db.scalar.assert_not_awaited()

    async def test_button_agreement_preserves_invite_and_json_verification(self):
        for mode in ("invite", "json"):
            self.lookup.return_value = {"success": True, "valid": True, "teams": [], "delivery_mode": mode}
            response = await self.client.post("/redeem/verify", json=self.payload())
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["delivery_mode"], mode)
            self.assertTrue(response.json()["valid"])
        self.assertEqual(self.lookup.await_count, 2)
        self.assertIsNotNone(self.client.cookies.get("session"))

    async def test_multi_account_data_is_also_behind_consent(self):
        self.db.scalar.return_value = SimpleNamespace(redemption_policy="multi_account")
        with patch("app.services.multi_account_warranty.multi_account_warranty_service.snapshot",
                   AsyncMock(return_value={"redemption_policy": "multi_account"})) as snapshot, \
             patch("app.services.multi_account_warranty.multi_account_warranty_service.issue_session",
                   return_value="synthetic-warranty-session"):
            denied = await self.client.post("/redeem/verify", json={"code": "SYNTHETIC-CARD"})
            self.assertEqual(denied.status_code, 409)
            snapshot.assert_not_awaited()
            allowed = await self.client.post("/redeem/verify", json=self.payload())
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertEqual(allowed.json()["warranty_session_token"], "synthetic-warranty-session")
            snapshot.assert_awaited_once()

    async def test_direct_preview_and_submit_cannot_bypass_consent(self):
        for path in ("/redeem/confirmation", "/redeem/confirm"):
            response = await self.client.post(path, json={"code": "SYNTHETIC-CARD", "email": "test@example.com"})
            self.assertEqual(response.status_code, 409, response.text)
        self.db.scalar.assert_not_awaited()

    async def test_consent_is_bound_to_card_and_browser(self):
        await self.client.post("/redeem/verify", json=self.payload())
        with patch.object(redeem.redeem_flow_service.redemption_service, "validate_code",
                          AsyncMock(return_value={"valid": True})) as validation, \
             patch.object(redeem, "_confirmation_subject", AsyncMock(return_value={
                 "action": "redeem_json", "email": "synthetic@example.test",
             })), \
             patch("app.services.customer_confirmation.preview", return_value={"confirmation_token": "synthetic"}):
            allowed = await self.client.post("/redeem/confirmation", json={"code": "SYNTHETIC-CARD"})
            self.assertEqual(allowed.status_code, 200, allowed.text)
            wrong = await self.client.post("/redeem/confirmation", json={"code": "OTHER-CARD"})
            self.assertEqual(wrong.status_code, 409)
            self.client.cookies.clear()
            other_browser = await self.client.post("/redeem/confirmation", json={"code": "SYNTHETIC-CARD"})
            self.assertEqual(other_browser.status_code, 409)
            validation.assert_awaited_once()

    async def test_warranty_preview_cannot_use_old_session_to_bypass_consent(self):
        with patch("app.routes.multi_account_warranty.service._session_card",
                   AsyncMock(return_value=SimpleNamespace(code="SYNTHETIC-CARD"))), \
             patch("app.routes.multi_account_warranty.service.preview", AsyncMock(return_value={"success": True})) as preview:
            payload = {"warranty_session_token": "synthetic", "email": "test@example.com"}
            denied = await self.client.post("/redeem/warranty/confirmation", json=payload)
            self.assertEqual(denied.status_code, 409)
            preview.assert_not_awaited()
            await self.client.post("/redeem/verify", json=self.payload())
            allowed = await self.client.post("/redeem/warranty/confirmation", json=payload)
            self.assertEqual(allowed.status_code, 200, allowed.text)
            preview.assert_awaited_once()

    async def test_turnstile_and_rate_limit_still_apply(self):
        self.turnstile.side_effect = HTTPException(400, "synthetic denied")
        denied = await self.client.post("/redeem/verify", json=self.payload())
        self.assertEqual(denied.status_code, 400)
        self.db.scalar.assert_not_awaited()
        with patch("app.services.request_limits.retry_after", return_value=60):
            limited = await self.client.post("/redeem/verify", json=self.payload())
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.headers["retry-after"], "60")
        self.lookup.assert_not_awaited()

    async def test_slider_endpoint_is_removed(self):
        self.assertEqual((await self.client.post("/redeem/slider", json={"code": "TEST"})).status_code, 404)

    def test_session_contains_fingerprint_not_card_and_expires(self):
        request = Request({"type": "http", "session": {}})
        with patch.object(terms.time, "time", return_value=10000):
            terms.acknowledge(request, "SYNTHETIC-CARD", terms.VERSION, True)
            terms.require_verified(request, "SYNTHETIC-CARD")
        consent = request.session[terms.SESSION_KEY]
        self.assertNotIn("SYNTHETIC-CARD", str(consent))
        self.assertEqual(consent["notice_hash"], terms.notice_hash())
        self.assertEqual(consent["method"], "button")
        for now in (9999, 10000 + terms.MAX_AGE + 1):
            with patch.object(terms.time, "time", return_value=now), self.assertRaises(HTTPException):
                terms.require_verified(request, "SYNTHETIC-CARD")

    def test_tampered_stale_or_malformed_consent_is_rejected(self):
        request = Request({"type": "http", "session": {}})
        terms.acknowledge(request, "SYNTHETIC-CARD", terms.VERSION, True)
        original = dict(request.session[terms.SESSION_KEY])
        for key, value in (("version", "old"), ("notice_hash", "old"), ("at", None), ("at", True)):
            request.session[terms.SESSION_KEY] = {**original, key: value}
            with self.assertRaises(HTTPException):
                terms.require_verified(request, "SYNTHETIC-CARD")
        request.session[terms.SESSION_KEY] = "invalid"
        with self.assertRaises(HTTPException):
            terms.require_verified(request, "SYNTHETIC-CARD")
