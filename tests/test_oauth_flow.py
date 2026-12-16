import asyncio
import time
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock, Mock, patch

import jwt

from app.register.browser import BrowserEngine, BrowserError, CODEX_CLIENT_ID, CODEX_REDIRECT_URI, _PHONE_INPUT_MARKERS
from app.register.credentials import oauth_complete
from app.register.sms_provider import PhoneCallbackController


def oauth_response(email="case@example.test", **changes):
    claims = {"email": email, "aud": CODEX_CLIENT_ID, "iss": "https://auth.openai.com",
              "exp": int(time.time()) + 3600, "https://api.openai.com/auth": {"chatgpt_account_id": "oauth-account"}}
    return {"access_token": "oauth-access-fixture", "refresh_token": "refresh-fixture",
            "id_token": jwt.encode(claims, "offline-test-key", algorithm="HS256"), **changes}


class OAuthFlowTests(unittest.IsolatedAsyncioTestCase):
    def page(self, *, phone=False, response=None, status=200, bad_state=False):
        page = SimpleNamespace(url="https://chatgpt.com/", request=SimpleNamespace(), callback=None,
                               phone=phone, state="", error=False)
        page.request.post = AsyncMock(return_value=SimpleNamespace(ok=status == 200, status=status,
            json=AsyncMock(return_value=response if response is not None else oauth_response())))
        page.request.get = AsyncMock(return_value=SimpleNamespace(json=AsyncMock(return_value={
            "accessToken": "web-access-fixture", "user": {"email": "case@example.test"}})))
        page.context = SimpleNamespace(cookies=AsyncMock(return_value=[
            {"name":"__Secure-next-auth.session-token", "value":"web-session-fixture"}]))
        async def capture(pattern, handler):
            page.callback = handler
        async def arrive():
            page.url = CODEX_REDIRECT_URI + "?code=fixture-code&state=" + ("wrong-state" if bad_state else page.state)
            route = SimpleNamespace(request=SimpleNamespace(url=page.url), fulfill=AsyncMock())
            await page.callback(route)
        async def goto(url, **kwargs):
            page.state = parse_qs(urlparse(url).query)["state"][0]
            if page.phone:
                page.url = "https://auth.openai.com/add-phone"
            else:
                await arrive()
        page.arrive = arrive
        page.goto = AsyncMock(side_effect=goto)
        page.route, page.unroute = AsyncMock(side_effect=capture), AsyncMock()
        return page

    def engine(self, page, *, reject_phone=False):
        engine = BrowserEngine()
        engine._check_captcha = AsyncMock()
        async def visible(_page, selectors):
            if page.error and selectors[0] == '[role="alert"]':
                return SimpleNamespace(inner_text=AsyncMock(return_value="Invalid code"))
            return object() if page.phone and selectors == _PHONE_INPUT_MARKERS else None
        engine._visible_first = AsyncMock(side_effect=visible)
        async def phone(_page, controller):
            if controller is None:
                engine.sms_state = "pending"
                raise BrowserError("SMS_UNAVAILABLE")
            engine.sms_state = "submitted"
            engine.phone_number = "+15550100000"
            if reject_phone:
                page.error = True
            else:
                await page.arrive()
            return "submitted"
        engine._handle_phone_verify = AsyncMock(side_effect=phone)
        return engine

    async def test_oauth_dispatches_phone_then_exchanges_full_bundle(self):
        page = self.page(phone=True)
        engine = self.engine(page)
        controller = SimpleNamespace(report_success=Mock())
        with patch("app.register.browser.asyncio.sleep", new=AsyncMock()):
            result = await engine._extract_tokens(page, email="case@example.test", sms_controller=controller)
        self.assertTrue(oauth_complete(result))
        self.assertEqual(result["access_token"], "web-access-fixture")
        self.assertEqual(result["oauth_access_token"], "oauth-access-fixture")
        self.assertEqual(result["sms_verified"], "done")
        engine._handle_phone_verify.assert_awaited_once()
        controller.report_success.assert_called_once()
        page.request.post.assert_awaited_once()
        page.unroute.assert_awaited_once()

    async def test_oauth_without_phone_works_with_sms_disabled(self):
        page = self.page()
        engine = self.engine(page)
        result = await engine._extract_tokens(page, email="case@example.test")
        self.assertTrue(oauth_complete(result))
        engine._handle_phone_verify.assert_not_awaited()

    async def test_phone_required_without_sms_preserves_session_as_pending(self):
        page = self.page(phone=True)
        engine = self.engine(page)
        result = await engine._extract_tokens(page, email="case@example.test")
        self.assertFalse(oauth_complete(result))
        self.assertEqual(result["oauth_error_code"], "SMS_UNAVAILABLE")
        self.assertEqual(result["sms_verified"], "pending")
        self.assertEqual(result["access_token"], "web-access-fixture")
        page.request.post.assert_not_awaited()
        page.unroute.assert_awaited_once()

    async def test_rejected_phone_does_not_confirm_or_exchange_tokens(self):
        page = self.page(phone=True)
        engine = self.engine(page, reject_phone=True)
        controller = SimpleNamespace(report_success=Mock())
        with patch("app.register.browser.asyncio.sleep", new=AsyncMock()):
            result = await engine._extract_tokens(page, email="case@example.test", sms_controller=controller)
        self.assertFalse(oauth_complete(result))
        self.assertEqual(result["sms_verified"], "submitted")
        controller.report_success.assert_not_called()
        page.request.post.assert_not_awaited()

    async def test_missing_refresh_or_identity_is_not_complete(self):
        for name in ("refresh_token", "access_token", "id_token"):
            with self.subTest(field=name):
                page = self.page(response=oauth_response(**{name:""}))
                with self.assertRaises(BrowserError) as caught:
                    await self.engine(page)._obtain_refresh_token(page, email="case@example.test")
                self.assertEqual(caught.exception.code, "OAUTH_TOKEN_MISSING")

    async def test_http_error_is_rejected_before_reading_credentials(self):
        page = self.page(status=401)
        with self.assertRaises(BrowserError):
            await self.engine(page)._obtain_refresh_token(page, email="case@example.test")
        page.request.post.return_value.json.assert_not_awaited()

    async def test_other_account_result_is_rejected(self):
        page = self.page(response=oauth_response(email="other@example.test"))
        with self.assertRaises(BrowserError) as caught:
            await self.engine(page)._obtain_refresh_token(page, email="case@example.test")
        self.assertEqual(caught.exception.code, "ACCOUNT_MISMATCH")

    async def test_invalid_state_never_exchanges_code(self):
        page = self.page(bad_state=True)
        with self.assertRaises(BrowserError):
            await self.engine(page)._obtain_refresh_token(page, email="case@example.test")
        page.request.post.assert_not_awaited()
        page.unroute.assert_awaited_once()

    async def test_wrong_web_session_is_not_used_for_oauth(self):
        page = self.page()
        with self.assertRaises(BrowserError):
            await self.engine(page)._extract_tokens(page, email="other@example.test")
        page.goto.assert_not_awaited()

    async def test_supplement_uses_login_authorization_with_no_phone_precondition(self):
        engine = BrowserEngine()
        expected = {"oauth_status":"pending"}
        engine.login = AsyncMock(return_value=expected)
        self.assertEqual(await engine.add_phone("case@example.test", "", None, None), expected)
        self.assertTrue(engine.login.call_args.kwargs["authorize"])

    async def test_phone_submission_alone_is_not_done(self):
        engine = BrowserEngine()
        engine._wait_for_any = AsyncMock(return_value=object())
        for name in ("_human_type", "_click_first", "_check_captcha", "_fill_otp"):
            setattr(engine, name, AsyncMock())
        controller = SimpleNamespace(get_phone=Mock(return_value="+15550100000"), get_code=Mock(return_value="000000"), report_success=Mock())
        self.assertEqual(await engine._handle_phone_verify(object(), controller), "submitted")
        controller.report_success.assert_not_called()

    async def test_click_returns_true_after_success(self):
        locator = SimpleNamespace(wait_for=AsyncMock(), click=AsyncMock())
        page = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(first=locator)))
        self.assertTrue(await BrowserEngine()._click_first(page, ['button[type="submit"]']))

    async def test_phone_settlement_failure_is_not_reported_as_confirmed(self):
        controller = PhoneCallbackController("smsbower", {}, log_fn=Mock())
        controller.activation = SimpleNamespace(activation_id="fixture")
        controller.provider = SimpleNamespace(report_success=Mock(return_value=False), cancel=Mock())
        controller.report_success()
        self.assertFalse(controller.completed)
        controller.cleanup()
        controller.provider.cancel.assert_not_called()
