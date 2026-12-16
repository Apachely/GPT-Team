"""Persistent public resend limits; all upstream calls are offline doubles."""
import asyncio
import json
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select

import test_multi_account_warranty as fixtures
from app.models import RedemptionCode, WarrantyBinding, WarrantyEvent, WarrantyOperation
from app.services.multi_account_warranty import MANUAL_RESEND_EXHAUSTED
from app.utils.time_utils import get_now


class ManualInviteLimitTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.MultiAccountWarrantyTests.asyncSetUp
    asyncTearDown = fixtures.MultiAccountWarrantyTests.asyncTearDown
    new_service = fixtures.MultiAccountWarrantyTests.new_service
    card = fixtures.MultiAccountWarrantyTests.card
    preview = fixtures.MultiAccountWarrantyTests.preview
    submit = fixtures.MultiAccountWarrantyTests.submit
    redeem = fixtures.MultiAccountWarrantyTests.redeem

    async def prepared(self):
        card = await self.card()
        await self.redeem(card, "retry@example.com")
        async with self.Session() as db:
            binding = await db.scalar(select(WarrantyBinding).where(WarrantyBinding.card_id == card.id))
            return card, binding.id, self.service.issue_session(card)

    async def retry(self, token, binding_id, service=None):
        async with self.Session() as db:
            return await (service or self.service).retry_invite(db, token, binding_id)

    async def test_success_survives_new_session_and_service(self):
        card, binding_id, token = await self.prepared()
        with patch.object(self.gateway, "invite", AsyncMock(return_value={"success": True})) as send:
            result = await self.retry(token, binding_id)
            self.assertEqual(result["warranty"]["bindings"][0]["manual_resend_remaining"], 0)
            with self.assertRaises(HTTPException) as error:
                await self.retry(token, binding_id, self.new_service())
            self.assertEqual(error.exception.detail, MANUAL_RESEND_EXHAUSTED)
            send.assert_awaited_once()
            self.assertTrue(send.call_args.kwargs["resend"])
        async with self.Session() as db:
            self.assertEqual((await db.get(RedemptionCode, card.id)).used_redemptions, 1)
            binding = await db.get(WarrantyBinding, binding_id)
            self.assertEqual(binding.manual_resend_count, 1)
            self.assertIsNotNone(binding.manual_resend_at)
            kinds = list(await db.scalars(select(WarrantyEvent.kind).where(WarrantyEvent.card_id == card.id)))
            self.assertIn("invite_manual_attempt", kinds)
            self.assertIn("invite_resend", kinds)

    async def test_concurrent_clicks_send_once(self):
        _, binding_id, token = await self.prepared()
        with patch.object(self.gateway, "invite", AsyncMock(return_value={"success": True})) as send:
            results = await asyncio.gather(*(self.retry(token, binding_id) for _ in range(3)), return_exceptions=True)
            self.assertEqual(sum(isinstance(x, dict) for x in results), 1, results)
            self.assertEqual(sum(isinstance(x, HTTPException) and x.status_code == 409 for x in results), 2, results)
            send.assert_awaited_once()

    async def test_timeout_cannot_send_again(self):
        _, binding_id, token = await self.prepared()
        with patch.object(self.gateway, "invite", AsyncMock(side_effect=TimeoutError)) as send:
            with self.assertRaises(HTTPException) as error:
                await self.retry(token, binding_id)
            self.assertEqual(error.exception.status_code, 502)
            with self.assertRaises(HTTPException) as error:
                await self.retry(token, binding_id)
            self.assertEqual(error.exception.status_code, 409)
            send.assert_awaited_once()

    async def test_incomplete_inspection_does_not_consume(self):
        _, binding_id, token = await self.prepared()
        with patch.object(self.gateway, "inspect", AsyncMock(return_value={"success": True, "complete": False})):
            with self.assertRaises(HTTPException) as error:
                await self.retry(token, binding_id)
            self.assertEqual(error.exception.status_code, 503)
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyBinding, binding_id)).manual_resend_count, 0)

    async def test_already_joined_does_not_consume_or_send(self):
        _, binding_id, token = await self.prepared()
        self.gateway.members[(1, "retry@example.com")]["status"] = "joined"
        with patch.object(self.gateway, "invite", AsyncMock()) as send:
            self.assertTrue((await self.retry(token, binding_id))["already_present"])
            send.assert_not_awaited()
        async with self.Session() as db:
            self.assertEqual((await db.get(WarrantyBinding, binding_id)).manual_resend_count, 0)

    async def test_expired_and_wrong_card_cannot_send(self):
        card, binding_id, token = await self.prepared()
        other = await self.card()
        with self.assertRaises(HTTPException):
            await self.retry(self.service.issue_session(other), binding_id)
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.warranty_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        with self.assertRaises(HTTPException):
            await self.retry(token, binding_id)

    async def test_pending_replacement_cannot_resend_old_binding(self):
        card, binding_id, token = await self.prepared()
        operation = await self.submit(await self.preview(card, "replacement@example.com", binding_id))
        for status in ("queued", "running", "review", "waiting_user"):
            with self.subTest(status=status):
                async with self.Session() as db:
                    current = await db.get(WarrantyOperation, operation["operation_id"])
                    current.status = status
                    await db.commit()
                with patch.object(self.gateway, "invite", AsyncMock()) as send:
                    with self.assertRaises(HTTPException) as error:
                        await self.retry(token, binding_id)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertIn("未完成", error.exception.detail)
                    send.assert_not_awaited()
                async with self.Session() as db:
                    self.assertEqual((await db.get(WarrantyBinding, binding_id)).manual_resend_count, 0)

    async def test_migration_preserves_existing_resend_history(self):
        card, binding_id, _ = await self.prepared()
        async with self.Session() as db:
            db.add(WarrantyEvent(card_id=card.id, kind="invite_resend", detail_json=json.dumps({"binding_id": binding_id})))
            await db.commit()
        from app.db_migrations import _ensure_multi_account_warranty_schema

        def migrate(connection):
            cursor = connection.cursor()
            cursor.execute("ALTER TABLE warranty_bindings DROP COLUMN manual_resend_count")
            cursor.execute("ALTER TABLE warranty_bindings DROP COLUMN manual_resend_at")
            before = cursor.execute("SELECT id,email,state,record_id FROM warranty_bindings").fetchall()
            _ensure_multi_account_warranty_schema(cursor, [])
            _ensure_multi_account_warranty_schema(cursor, [])
            self.assertEqual(before, cursor.execute("SELECT id,email,state,record_id FROM warranty_bindings").fetchall())
            self.assertEqual(cursor.execute("SELECT manual_resend_count FROM warranty_bindings WHERE id=?", (binding_id,)).fetchone()[0], 1)

        with sqlite3.connect(Path(self.tmp.name) / "warranty.db") as connection:
            migrate(connection)
