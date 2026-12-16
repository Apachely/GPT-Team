"""HTTP and legacy-entry-point boundaries for the multi-account warranty policy."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from starlette.middleware.sessions import SessionMiddleware

import test_multi_account_warranty as core_fixtures
from redemption_fixtures import verify_card
from app.database import get_db
from app.dependencies.auth import require_admin
from app.models import RedemptionCode, RedemptionRecord, WarrantyOperation
from app.routes import admin, redeem, warranty
from app.services import multi_account_warranty, request_limits
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.services.warranty import WarrantyService
import app.services.warranty as legacy_warranty_module
from app.utils.time_utils import get_now, to_app_timezone


class MultiAccountIntegrationTests(unittest.IsolatedAsyncioTestCase):
    # Reuse only the new, isolated fixture helpers; inherited test cases are not collected twice.
    new_service = core_fixtures.MultiAccountWarrantyTests.new_service
    card = core_fixtures.MultiAccountWarrantyTests.card
    preview = core_fixtures.MultiAccountWarrantyTests.preview
    submit = core_fixtures.MultiAccountWarrantyTests.submit
    redeem = core_fixtures.MultiAccountWarrantyTests.redeem
    state = core_fixtures.MultiAccountWarrantyTests.state
    active_bindings = core_fixtures.MultiAccountWarrantyTests.active_bindings

    async def asyncSetUp(self):
        await core_fixtures.MultiAccountWarrantyTests.asyncSetUp(self)
        settings_service.clear_cache()
        request_limits._windows.clear()
        warranty._IP_RATE_LIMITS.clear()
        legacy_warranty_module._query_rate_limit.clear()
        self.patches = [
            patch.object(multi_account_warranty, "multi_account_warranty_service", self.service),
            patch("app.routes.multi_account_warranty.service", self.service),
            patch.object(redeem, "_enforce_turnstile", AsyncMock()),
            patch.object(warranty.turnstile_service, "verify", AsyncMock(return_value=SimpleNamespace(
                success=True, unavailable=False, misconfigured=False, error=None))),
        ]
        for item in self.patches:
            item.start()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="offline-integration-session")
        self.app.include_router(admin.router)
        self.app.include_router(redeem.router)
        self.app.include_router(warranty.router)

        async def database_dependency():
            async with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = database_dependency
        self.app.dependency_overrides[require_admin] = lambda: {
            "principal_id": 1, "username": "offline-admin", "role": "super_admin",
        }
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("198.51.100.31", 1234)),
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()
        settings_service.clear_cache()
        request_limits._windows.clear()
        warranty._IP_RATE_LIMITS.clear()
        legacy_warranty_module._query_rate_limit.clear()
        await core_fixtures.MultiAccountWarrantyTests.asyncTearDown(self)

    @staticmethod
    def generation_payload(**changes):
        return {
            "type": "single", "code": "HTTP-WARRANTY", "redemption_policy": "multi_account",
            "max_redemptions": 5, "max_bindings": 2, "warranty_start_mode": "creation",
            "warranty_duration_hours": 36, "seat_type": "standard", **changes,
        }

    async def generated_card(self, payload):
        response = await self.client.post("/admin/codes/generate", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["success"], response.text)
        async with self.Session() as db:
            card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == response.json()["code"]))
        return card, response.json()

    async def test_admin_creation_generation_reports_the_actual_started_clock(self):
        card, generated = await self.generated_card(self.generation_payload())
        self.assertEqual(card.redemption_policy, "multi_account")
        self.assertEqual((card.max_redemptions, card.max_bindings), (5, 2))
        self.assertEqual(card.warranty_start_mode, "creation")
        self.assertIsNone(card.used_at)
        self.assertEqual(card.warranty_deadline - card.warranty_started_at, timedelta(hours=36))
        self.assertEqual(generated["validity_start_mode"], "generation")
        self.assertIsNotNone(generated["timer_starts_at"])
        self.assertIsNotNone(generated["valid_until_at"])
        detail = await self.client.get(f"/admin/codes/{card.code}/warranty")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["warranty"]["warranty_start_mode"], "creation")
        self.assertIn("no-store", detail.headers["cache-control"])

    async def test_admin_first_success_accepts_utc_deadline_without_starting_on_confirmation(self):
        deadline = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=3)
        card, _ = await self.generated_card(self.generation_payload(
            warranty_start_mode="first_success", activation_deadline=deadline.isoformat(),
        ))
        self.assertEqual(card.activation_deadline, to_app_timezone(deadline).replace(tzinfo=None))
        self.assertIsNone(card.warranty_started_at)
        self.assertIsNone(card.warranty_deadline)
        submitted = await self.submit(await self.preview(card, "first@example.com"))
        current, _ = await self.state(card)
        self.assertIsNone(current.warranty_started_at)
        self.assertEqual(current.reserved_redemptions, 1)
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertIsNotNone(current.warranty_started_at)
        self.assertEqual(current.warranty_deadline - current.warranty_started_at, timedelta(hours=36))

    async def test_admin_schema_requires_explicit_count_and_rejects_legacy_or_incompatible_modes(self):
        missing_count = self.generation_payload()
        missing_count.pop("max_redemptions")
        requests = (
            missing_count,
            self.generation_payload(reusable_by_seat=True),
            self.generation_payload(delivery_mode="json"),
            self.generation_payload(warranty_start_mode="first_success"),
            self.generation_payload(activation_deadline=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
        )
        for payload in requests:
            with self.subTest(payload=payload):
                response = await self.client.post("/admin/codes/generate", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionCode)), 0)
        unlimited, _ = await self.generated_card(self.generation_payload(max_redemptions=None))
        self.assertIsNone(unlimited.max_redemptions)

    async def test_single_and_batch_services_persist_the_same_complete_policy(self):
        service = RedemptionService()
        config = dict(max_redemptions=None, max_bindings=4, warranty_start_mode="creation",
                      warranty_duration_hours=42, activation_deadline=None)
        async with self.Session() as db:
            single = await service.generate_code_single(db, code="SERVICE-WARRANTY", multi_account_config=config)
            batch = await service.generate_code_batch(db, 2, multi_account_config=config)
            self.assertTrue(single["success"], single)
            self.assertTrue(batch["success"], batch)
            cards = list((await db.scalars(select(RedemptionCode))).all())
            self.assertEqual(len(cards), 3)
            self.assertEqual({card.code for card in cards}, {single["code"], *batch["codes"]})
            for card in cards:
                self.assertEqual((card.redemption_policy, card.max_bindings), ("multi_account", 4))
                self.assertIsNone(card.max_redemptions)
                self.assertFalse(card.reusable_by_seat)
                self.assertEqual(card.warranty_deadline - card.warranty_started_at, timedelta(hours=42))
                self.assertEqual(card.valid_until_at, card.warranty_deadline)

    async def test_real_verify_and_nested_warranty_routes_complete_a_confirmed_operation(self):
        card = await self.card()
        verified = await verify_card(self.client, self.Session, card.code)
        self.assertEqual(verified.status_code, 200, verified.text)
        payload = verified.json()
        self.assertTrue(payload["warranty"]["can_redeem"])
        self.assertEqual(payload["warranty"]["max_bindings"], 1)
        self.assertIn("no-store", verified.headers["cache-control"])
        token_payload = {"warranty_session_token": payload["warranty_session_token"]}
        state = await self.client.post("/redeem/warranty/status", json=token_payload)
        self.assertEqual(state.status_code, 200, state.text)
        preview = await self.client.post("/redeem/warranty/confirmation", json={
            **token_payload, "email": "first@example.com",
        })
        self.assertEqual(preview.status_code, 200, preview.text)
        confirmation = {**token_payload, "confirmation_token": preview.json()["confirmation_token"]}
        rejected = await self.client.post("/redeem/warranty/confirm", json=confirmation)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        submitted = await self.client.post("/redeem/warranty/confirm", json={**confirmation, "accepted": True})
        self.assertIn(submitted.status_code, (200, 202), submitted.text)
        await self.service.process(submitted.json()["operation_id"])
        polled = await self.client.get("/redeem/warranty/operations/" + submitted.json()["operation_token"])
        self.assertEqual(polled.status_code, 200, polled.text)
        self.assertEqual(polled.json()["status"], "completed")
        self.assertEqual(polled.json()["warranty"]["used_redemptions"], 1)
        self.assertEqual(len(self.gateway.invites), 1)

    async def test_legacy_redemption_service_and_confirmation_cannot_bypass_new_policy(self):
        card = await self.card()
        async with self.Session() as db:
            legacy = RedemptionService()
            validation = await legacy.validate_code(card.code, db)
            self.assertFalse(validation["valid"], validation)
            used = await legacy.use_code(card.code, "first@example.com", 1, "offline-team-account", db)
            self.assertFalse(used["success"], used)
        response = await self.client.post("/redeem/confirmation", json={
            "code": card.code, "email": "first@example.com",
        })
        self.assertEqual(response.status_code, 409, response.text)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(RedemptionRecord)), 0)
        self.assertEqual(self.gateway.invites, [])

    async def test_terms_required_for_new_warranty_submit_but_not_accepted_task_replay(self):
        card = await self.card()
        session_token, confirmation_token = await self.preview(card, "terms@example.com")
        payload = {"warranty_session_token": session_token, "confirmation_token": confirmation_token, "accepted": True}
        denied = await self.client.post("/redeem/warranty/confirm", json=payload)
        self.assertEqual(denied.status_code, 409, denied.text)
        current, _ = await self.state(card)
        self.assertEqual(current.reserved_redemptions, 0)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(WarrantyOperation)), 0)
        verified = await verify_card(self.client, self.Session, card.code)
        self.assertEqual(verified.status_code, 200, verified.text)
        accepted = await self.client.post("/redeem/warranty/confirm", json=payload)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.client.cookies.clear()
        replay = await self.client.post("/redeem/warranty/confirm", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(accepted.json()["operation_id"], replay.json()["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual(current.reserved_redemptions, 1)
        self.assertEqual(self.gateway.invites, [])

    async def test_legacy_repair_delete_and_update_preserve_destroyed_card_and_history(self):
        card = await self.card()
        await self.redeem(card, "first@example.com")
        async with self.Session() as db:
            closing = await self.service.close(db, await db.get(RedemptionCode, card.id))
        await self.service.process(closing["operation_id"])
        before, _ = await self.state(card)
        legacy = RedemptionService()
        async with self.Session() as db:
            results = [
                await legacy.repair_missing_usage_record(card.code, db),
                await legacy.restore_revoked_usage_record(card.code, 1, db),
                await legacy.delete_code(card.code, db),
                await legacy.update_code(card.code, db, has_warranty=False, warranty_hours=100),
            ]
            self.assertTrue(all(not result["success"] for result in results), results)
            current = await db.get(RedemptionCode, card.id)
            legacy._clear_code_usage_state(current)
            self.assertFalse(legacy._sync_code_status_fields(current))
            with self.assertRaises(ValueError):
                await legacy._rebuild_code_usage_state(db, current)
            await db.commit()
            self.assertEqual((current.status, current.warranty_state), ("destroyed", "destroyed"))
            self.assertEqual((current.used_redemptions, current.warranty_deadline),
                             (before.used_redemptions, before.warranty_deadline))
            records = list((await db.scalars(select(RedemptionRecord).where(RedemptionRecord.code == card.code))).all())
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].status, "revoked")

    async def test_legacy_expiry_skips_new_cards_and_dedicated_tick_closes_them(self):
        card = await self.card()
        await self.redeem(card, "first@example.com")
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.warranty_deadline = get_now() - timedelta(seconds=1)
            current.warranty_expires_at = current.absolute_expires_at = current.valid_until_at = current.warranty_deadline
            await db.commit()
            legacy = WarrantyService()
            scan = await legacy.scan_expired_warranty_codes(db)
            self.assertEqual(scan["codes"], [])
            skipped = await legacy.kick_and_destroy_expired_warranty_code(db, card.code)
            self.assertEqual(skipped["skip_reason"], "dedicated_lifecycle")
            with self.assertRaises(ValueError):
                await legacy._expire_code_usage_history(db, current, "legacy-expired")
            await db.refresh(current)
            self.assertEqual(current.warranty_state, "active")
        self.assertEqual(self.gateway.removals, [])
        await self.service.tick()
        await asyncio.gather(*list(self.service._tasks.values()))
        current, _ = await self.state(card)
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertEqual(self.gateway.removals, [(1, "first@example.com")])

    async def test_public_legacy_email_lookup_does_not_disclose_multi_account_card_code(self):
        card = await self.card()
        await self.redeem(card, "first@example.com")
        response = await self.client.post("/warranty/check", json={"email": "first@example.com"})
        self.assertIn(response.status_code, (401, 403), response.text)
        self.assertNotIn(card.code, response.text)
        self.assertNotIn("records", response.json())
        self.assertNotIn("original_code", response.json())

    async def test_admin_cannot_extend_an_expired_or_destroyed_card_back_to_life(self):
        card = await self.card()
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            current.warranty_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        extension = await self.client.post(f"/admin/codes/{card.code}/warranty/update", json={
            "warranty_deadline": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
        })
        self.assertEqual(extension.status_code, 409, extension.text)
        async with self.Session() as db:
            current = await db.get(RedemptionCode, card.id)
            self.assertLess(current.warranty_deadline, get_now())
            closing = await self.service.close(db, current)
        await self.service.process(closing["operation_id"])
        edited = await self.client.post(f"/admin/codes/{card.code}/warranty/update", json={"max_redemptions": 100})
        self.assertEqual(edited.status_code, 409, edited.text)
        current, snapshot = await self.state(card)
        self.assertEqual(current.warranty_state, "destroyed")
        self.assertFalse(snapshot["can_redeem"])

    async def test_admin_can_raise_limit_when_form_resubmits_second_precision_deadline(self):
        card = await self.card(max_redemptions=5)
        before, _ = await self.state(card)
        rounded_deadline = before.warranty_deadline.replace(microsecond=0).isoformat()

        response = await self.client.post(f"/admin/codes/{card.code}/warranty/update", json={
            "max_redemptions": 6,
            "max_bindings": 1,
            "warranty_deadline": rounded_deadline,
        })
        self.assertEqual(response.status_code, 200, response.text)

        current, _ = await self.state(card)
        self.assertEqual(current.max_redemptions, 6)
        self.assertEqual(current.warranty_deadline, before.warranty_deadline)

    async def test_queued_add_and_replacement_cancel_restore_quota_and_preserve_existing_grants(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                card = await self.card()
                old_binding_id = None
                if replacement:
                    await self.redeem(card, "old@example.com")
                    old_binding_id = (await self.active_bindings(card))[0].id
                before, _ = await self.state(card)
                original_bindings = [(row.id, row.email, row.state) for row in await self.active_bindings(card)]
                confirmation = await self.preview(card, "new@example.com", old_binding_id)
                submitted = await self.submit(confirmation)
                current, _ = await self.state(card)
                self.assertEqual(current.reserved_redemptions, 1)
                call_counts = (len(self.gateway.invites), len(self.gateway.removals))
                url = "/redeem/warranty/operations/" + submitted["operation_token"] + "/cancel"
                for _ in range(2):
                    cancelled = await self.client.post(url, json={"warranty_session_token": confirmation[0]})
                    self.assertEqual(cancelled.status_code, 200, cancelled.text)
                    self.assertEqual(cancelled.json()["operation_id"], submitted["operation_id"])
                    self.assertEqual(cancelled.json()["status"], "cancelled")
                    self.assertIn("no-store", cancelled.headers["cache-control"])
                current, snapshot = await self.state(card)
                self.assertEqual((current.used_redemptions, current.reserved_redemptions), (before.used_redemptions, 0))
                self.assertEqual(current.warranty_deadline, before.warranty_deadline)
                self.assertEqual([(row.id, row.email, row.state) for row in await self.active_bindings(card)], original_bindings)
                self.assertEqual((len(self.gateway.invites), len(self.gateway.removals)), call_counts)
                self.assertFalse(snapshot["busy"])
                await self.new_service().process(submitted["operation_id"])
                self.assertEqual((len(self.gateway.invites), len(self.gateway.removals)), call_counts)

    async def test_cancel_rejects_after_execution_preflight_and_does_not_interrupt_entitlement(self):
        card = await self.card()
        confirmation = await self.preview(card, "first@example.com")
        submitted = await self.submit(confirmation)
        await self.service._select_target(submitted["operation_id"])
        cancelled = await self.client.post(
            "/redeem/warranty/operations/" + submitted["operation_token"] + "/cancel",
            json={"warranty_session_token": confirmation[0]},
        )
        self.assertEqual(cancelled.status_code, 409, cancelled.text)
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (0, 1))
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertNotEqual(operation.status, "cancelled")
            self.assertFalse(operation.cancel_requested)
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 0))
        self.assertEqual(self.gateway.invites, [(1, "first@example.com", "standard")])
        self.assertEqual(self.gateway.removals, [])

    async def test_cancel_requires_session_for_the_same_card_as_the_operation(self):
        first, second = await self.card(), await self.card()
        confirmation = await self.preview(first, "first@example.com")
        submitted = await self.submit(confirmation)
        foreign_session = self.service.issue_session(second)
        cancelled = await self.client.post(
            "/redeem/warranty/operations/" + submitted["operation_token"] + "/cancel",
            json={"warranty_session_token": foreign_session},
        )
        self.assertEqual(cancelled.status_code, 404, cancelled.text)
        first_state, _ = await self.state(first)
        second_state, _ = await self.state(second)
        self.assertEqual(first_state.reserved_redemptions, 1)
        self.assertEqual(second_state.reserved_redemptions, 0)
        async with self.Session() as db:
            operation = await db.get(WarrantyOperation, submitted["operation_id"])
            self.assertEqual(operation.status, "queued")
        self.assertEqual(self.gateway.invites, [])
        self.assertEqual(self.gateway.removals, [])

    async def test_admin_cannot_reduce_limits_below_successful_and_reserved_entitlements(self):
        card = await self.card(max_redemptions=5, max_bindings=2)
        await self.redeem(card, "first@example.com")
        submitted = await self.submit(await self.preview(card, "second@example.com"))
        before, _ = await self.state(card)
        self.assertEqual((before.used_redemptions, before.reserved_redemptions), (1, 1))
        for changes in ({"max_redemptions": 1}, {"max_bindings": 1}):
            with self.subTest(changes=changes):
                response = await self.client.post(f"/admin/codes/{card.code}/warranty/update", json=changes)
                self.assertEqual(response.status_code, 409, response.text)
                current, snapshot = await self.state(card)
                self.assertEqual((current.max_redemptions, current.max_bindings), (5, 2))
                self.assertEqual((current.used_redemptions, current.reserved_redemptions), (1, 1))
                self.assertEqual(current.warranty_version, before.warranty_version)
                self.assertEqual(snapshot["binding_count"], 2)
        await self.service.process(submitted["operation_id"])
        current, _ = await self.state(card)
        self.assertEqual((current.used_redemptions, current.reserved_redemptions), (2, 0))
        self.assertEqual({row.email for row in await self.active_bindings(card)}, {"first@example.com", "second@example.com"})


if __name__ == "__main__":
    unittest.main()
