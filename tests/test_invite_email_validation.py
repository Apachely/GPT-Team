"""No DNS, provider calls, production data or real invitations."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from app.database import get_db
from app.dependencies.maintenance import require_redemptions_open
from app.routes import redeem
from app.routes.multi_account_warranty import WarrantyPreviewRequest
from app.services import redemption_queue
from app.services.chatgpt import ChatGPTService
from app.services.multi_account_warranty import multi_account_warranty_service
from app.services.redeem_flow import redeem_flow_service
from app.utils.invite_email import INVALID_EMAIL_MESSAGE, normalize_invite_email

INVALID = [
    "", "not-an-email", "123456", "a@localhost", "a@@example.com", "@example.com",
    "a@", ".a@example.com", "a.@example.com", "a..b@example.com",
    "a b@example.com", "a@example..com", "a@-example.com", "a@example-.com",
    "a@example.com.", "a@127.0.0.1", "a@[127.0.0.1]", "a@example_com",
    "Name <a@example.com>", '"a b"@example.com', "a@example.com,b@example.com",
    "a@example.com;b@example.com", "a@example.com\n", "a@example.com\x00",
    "a\u200b@example.com", "a＠example.com", "a" * 65 + "@example.com",
]
VALID = ["person@gmail.com", "person@outlook.com", "person@icloud.com", "123456@qq.com",
         "first.last+tag@sub.example.com", "name_1-2@custom.technology", "person@example.xyz"]


class InviteEmailValidationTests(unittest.TestCase):
    def test_invalid_mailboxes_fail_shared_validator_and_both_http_models(self):
        for email in INVALID:
            with self.subTest(email=email):
                with self.assertRaisesRegex(ValueError, "邮箱格式"):
                    normalize_invite_email(email)
                with self.assertRaises(ValidationError):
                    redeem.RedeemRequest(code="SYNTHETIC", email=email)
                with self.assertRaises(ValidationError):
                    WarrantyPreviewRequest(warranty_session_token="synthetic", email=email)

    def test_valid_suffixes_aliases_and_outer_spaces_are_not_blocked(self):
        for email in VALID:
            with self.subTest(email=email):
                value = " " + email.upper() + " "
                self.assertEqual(normalize_invite_email(value), email)
                self.assertEqual(redeem.RedeemRequest(code="SYNTHETIC", email=value).email, email)

    def test_json_delivery_can_still_omit_email(self):
        self.assertIsNone(redeem.RedeemRequest(code="SYNTHETIC").email)

    def test_non_strings_are_not_coerced_to_addresses(self):
        for value in (None, 12345, ["a@example.com"], {"email": "a@example.com"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_invite_email(value)

    def test_validation_does_not_issue_dns_queries(self):
        with patch("dns.resolver.resolve", side_effect=AssertionError("No DNS in redemption")):
            self.assertEqual(normalize_invite_email("person@custom.technology"), "person@custom.technology")


class InviteEmailBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_rejects_before_confirmation_submission_or_reservation(self):
        app = FastAPI()
        app.include_router(redeem.router)
        db = AsyncMock()
        async def database():
            yield db
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[require_redemptions_open] = lambda: None
        with patch.object(redemption_queue, "submit", AsyncMock()) as submit, \
             patch.object(redemption_queue, "tick", AsyncMock()) as tick, \
             patch.object(redeem_flow_service.redemption_service, "validate_code", AsyncMock()) as validate, \
             patch.object(multi_account_warranty_service, "preview", AsyncMock()) as preview:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver") as client:
                for email in INVALID:
                    for path in ("/redeem/confirmation", "/redeem/confirm", "/redeem/warranty/confirmation"):
                        response = await client.post(path, json={
                            "code": "SYNTHETIC", "email": email,
                            "warranty_session_token": "synthetic", "accepted": True,
                        })
                        self.assertEqual(response.status_code, 422, (path, email, response.text))
                        self.assertIn("邮箱格式", response.text)
            submit.assert_not_awaited()
            tick.assert_not_awaited()
            validate.assert_not_awaited()
            preview.assert_not_awaited()
            self.assertEqual(db.mock_calls, [])

    async def test_internal_queue_cannot_bypass_http_validation(self):
        with patch.object(redemption_queue, "lookup", AsyncMock()) as lookup:
            for email in INVALID:
                payload = SimpleNamespace(code="SYNTHETIC", email=email, team_id=None)
                with self.assertRaises(HTTPException) as raised:
                    await redemption_queue.submit(payload, None)
                self.assertEqual(raised.exception.status_code, 422)
            lookup.assert_not_awaited()

    async def test_direct_redemption_rejects_before_database_or_provider(self):
        db = AsyncMock()
        for email in INVALID:
            result = await redeem_flow_service.redeem_and_join_team(email, "SYNTHETIC", None, db)
            self.assertFalse(result["success"])
            self.assertEqual(result["error_code"], "invalid_email")
        self.assertEqual(db.mock_calls, [])

    async def test_warranty_preview_rejects_before_session_card_queries(self):
        with patch.object(multi_account_warranty_service, "_session_card", AsyncMock()) as load:
            for email in INVALID:
                with self.assertRaises(HTTPException) as raised:
                    await multi_account_warranty_service.preview(None, "synthetic", email)
                self.assertEqual(raised.exception.status_code, 400)
            load.assert_not_awaited()

    async def test_final_invite_boundary_rejects_before_locks_or_network(self):
        service = ChatGPTService()
        with patch.object(service, "_make_request", AsyncMock()) as request, \
             patch("app.services.invite_serialization.serialize_invite") as lock:
            for email in INVALID:
                result = await service.send_invite("synthetic", "workspace", email, None)
                self.assertFalse(result["success"])
                self.assertEqual(result["error_code"], "invalid_email")
                self.assertEqual(result["error"], INVALID_EMAIL_MESSAGE)
            request.assert_not_awaited()
            lock.assert_not_called()

    async def test_old_signed_warranty_confirmation_revalidates_before_quota(self):
        from app.services.multi_account_warranty import _serializer
        with patch.object(multi_account_warranty_service, "_session_card", AsyncMock()) as load:
            for email in INVALID:
                token = _serializer("multi-warranty-confirm-v1").dumps({"subject": {"email": email}})
                with self.assertRaises(HTTPException) as raised:
                    await multi_account_warranty_service.submit(None, "synthetic", token, True)
                self.assertEqual(raised.exception.status_code, 400)
            load.assert_not_awaited()
