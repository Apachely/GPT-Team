"""Offline checks for signed confirmation identity and normalized email grants."""

import asyncio
import base64
import json
import time
import unittest
import zlib
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import func, select

import test_multi_account_warranty as core_fixtures
from app.models import RedemptionRecord, WarrantyBinding, WarrantyOperation


class MultiAccountIdentityTests(unittest.IsolatedAsyncioTestCase):
    # Share fixture construction without inheriting and collecting its test methods.
    asyncSetUp = core_fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = core_fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = core_fixtures.MultiAccountWarrantyTests.new_service
    card = core_fixtures.MultiAccountWarrantyTests.card
    preview = core_fixtures.MultiAccountWarrantyTests.preview
    submit = core_fixtures.MultiAccountWarrantyTests.submit
    state = core_fixtures.MultiAccountWarrantyTests.state
    active_bindings = core_fixtures.MultiAccountWarrantyTests.active_bindings

    async def assert_no_effects(self, card):
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 0))
        async with self.Session() as db:
            for model in (WarrantyOperation, WarrantyBinding, RedemptionRecord):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 0)
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_altered_confirmation_email_is_rejected_without_reserving_or_inviting(self):
        card = await self.card()
        session_token, token = await self.preview(card, "intended@example.com")
        # Change the public payload while preserving the original timestamp/signature.
        payload, timestamp, signature = token.rsplit(".", 2)
        compressed = payload.startswith(".")
        encoded = payload.lstrip(".")
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        claim = json.loads(zlib.decompress(raw) if compressed else raw)
        claim["subject"]["email"] = "other@example.com"
        claim["subject"]["new_email"] = "other@example.com"
        replacement = json.dumps(claim, separators=(",", ":")).encode()
        if compressed:
            replacement = zlib.compress(replacement)
        replacement = base64.urlsafe_b64encode(replacement).decode().rstrip("=")
        changed_token = ("." if compressed else "") + replacement + "." + timestamp + "." + signature
        with self.assertRaises(HTTPException) as rejected:
            await self.submit((session_token, changed_token))
        self.assertEqual(rejected.exception.status_code, 409)
        await self.assert_no_effects(card)

    async def test_altered_card_session_signature_is_rejected_without_effects(self):
        card = await self.card()
        session_token, confirmation_token = await self.preview(card, "first@example.com")
        content, signature = session_token.rsplit(".", 1)
        signature = ("A" if signature[0] != "A" else "B") + signature[1:]
        with self.assertRaises(HTTPException) as rejected:
            await self.submit((content + "." + signature, confirmation_token))
        self.assertEqual(rejected.exception.status_code, 401)
        await self.assert_no_effects(card)

    async def test_session_and_confirmation_expire_independently_without_effects(self):
        card = await self.card()
        issued_at = int(time.time())
        with patch("itsdangerous.timed.time.time", return_value=issued_at):
            old_session, old_confirmation = await self.preview(card, "first@example.com")
        with patch("itsdangerous.timed.time.time", return_value=issued_at + 601):
            fresh_session = self.service.issue_session(card)
            with self.assertRaises(HTTPException) as expired_confirmation:
                await self.submit((fresh_session, old_confirmation))
            self.assertEqual(expired_confirmation.exception.status_code, 409)
        with patch("itsdangerous.timed.time.time", return_value=issued_at + 1801):
            _fresh_session, fresh_confirmation = await self.preview(card, "first@example.com")
            with self.assertRaises(HTTPException) as expired_session:
                await self.submit((old_session, fresh_confirmation))
            self.assertEqual(expired_session.exception.status_code, 401)
        await self.assert_no_effects(card)

    async def test_email_case_and_surrounding_spaces_reuse_the_existing_grant(self):
        card = await self.card(max_bindings=2)
        result = await self.submit(await self.preview(card, "  Member@EXAMPLE.com  "))
        await self.service.process(result["operation_id"])
        for candidate in ("member@example.com", " MEMBER@example.COM "):
            with self.subTest(email=candidate):
                async with self.Session() as db:
                    existing = await self.service.preview(db, self.service.issue_session(card), candidate)
                self.assertTrue(existing["already_bound"])
                self.assertEqual(existing["binding"]["email"], "member@example.com")
                self.assertNotIn("confirmation_token", existing)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(len(await self.active_bindings(card)), 1)
        self.assertEqual(self.gateway.invites, [(1, "member@example.com", "standard")])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionRecord)), 1)

    async def test_concurrent_email_variants_cannot_create_duplicate_grants(self):
        card = await self.card(max_bindings=2)
        first = await self.preview(card, " Member@example.com ")
        second = await self.preview(card, "member@EXAMPLE.com")
        results = await asyncio.gather(self.submit(first), self.submit(second), return_exceptions=True)
        accepted = [item for item in results if isinstance(item, dict)]
        rejected = [item for item in results if isinstance(item, HTTPException)]
        self.assertEqual(len(accepted), 1, results)
        self.assertEqual(len(rejected), 1, results)
        self.assertEqual(rejected[0].status_code, 409)
        await self.service.process(accepted[0]["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual([item.email for item in await self.active_bindings(card)], ["member@example.com"])
        self.assertEqual(self.gateway.invites, [(1, "member@example.com", "standard")])
