"""Public stock is allocatable inventory; activity contains only actual claims."""
import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.models import (
    AssetReservation, CredentialAsset, CredentialDeliveryRecord,
    CredentialDownloadEvent, ProvisioningJob, ProvisioningMailbox,
    RedemptionCode, RedemptionRecord, Team,
)
from app.register.models import RefreshJob
from app.services import json_redownload, public_claims
from app.services.json_delivery import JsonDeliveryService, _token_hash, encrypt_payload
from app.utils.time_utils import get_now, to_app_timezone_iso


class PublicClaimsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = get_now()
        self.number = 0
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            await connection.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add(Team(id=1, email="owner@example.test", access_token_encrypted="fixture",
                        account_id="workspace", status="active", pool_type="normal"))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def code(self, db, **changes):
        self.number += 1
        values = {"code": f"TEST-SECRET-PART-{self.number:04d}", "status": "used",
                  "pool_type": "normal", "delivery_mode_snapshot": "json", "seat_type": "standard"}
        values.update(changes)
        row = RedemptionCode(**values)
        db.add(row)
        await db.flush()
        return row

    async def asset(self, db, **changes):
        self.number += 1
        email = f"account-{self.number}@example.test"
        values = {"asset_uuid": f"asset-{self.number}", "email_normalized": email,
                  "payload_encrypted": encrypt_payload({"email": email, "access_token": "fixture-only"}),
                  "payload_fingerprint": f"fingerprint-{self.number}",
                  "seat_type": "standard", "status": "ready"}
        values.update(changes)
        row = CredentialAsset(**values)
        db.add(row)
        await db.flush()
        return row

    async def delivery(self, db, *, code=None, asset=None, **changes):
        code = code if code is not None else await self.code(db)
        asset = asset if asset is not None else await self.asset(db, status="delivered")
        values = {"redemption_code_id": code.id, "asset_id": asset.id,
                  "delivery_token_hash": _token_hash(f"fixture-token-{code.id}"),
                  "delivery_token_expires_at": self.now + timedelta(days=1),
                  "status": "delivered", "delivered_at": self.now - timedelta(days=3)}
        values.update(changes)
        row = CredentialDeliveryRecord(**values)
        db.add(row)
        await db.flush()
        return code, asset, row

    async def download_event(self, db, delivery, **changes):
        values = {"delivery_id": delivery.id, "asset_id": delivery.asset_id,
                  "source": "redemption", "outcome": "sent", "http_status": 200,
                  "completed_at": self.now, "ip_address": "198.51.100.8",
                  "user_agent": "private-agent-string", "content_sha256": "private-content-hash"}
        values.update(changes)
        event = CredentialDownloadEvent(**values)
        db.add(event)
        await db.flush()
        return event

    async def seat_record(self, db, *, code=None, **changes):
        code = code if code is not None else await self.code(db, delivery_mode_snapshot="invite")
        values = {"code": code.code, "email": "member@example.test", "team_id": 1,
                  "account_id": "workspace", "redeemed_at": self.now, "status": "active"}
        values.update(changes)
        row = RedemptionRecord(**values)
        db.add(row)
        await db.flush()
        return code, row

    async def production(self, db, **changes):
        self.number += 1
        mailbox = ProvisioningMailbox(email_normalized=f"mail-{self.number}@example.test",
            verification_url_encrypted="fixture", source_fingerprint=f"mail-{self.number}", batch_id="fixture")
        db.add(mailbox)
        await db.flush()
        values = {"public_job_id": f"job-{self.number}", "mailbox_id": mailbox.id, "status": "completed"}
        values.update(changes)
        row = ProvisioningJob(**values)
        db.add(row)
        await db.flush()
        return row

    async def facts(self, db):
        models = (CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent, AssetReservation,
                  RedemptionCode, RedemptionRecord, ProvisioningMailbox, ProvisioningJob, RefreshJob)
        return {model.__tablename__: [tuple(row) for row in (await db.execute(
            select(model.__table__).order_by(model.id))).all()] for model in models}

    async def test_empty_inventory_is_known_zero_and_empty_activity(self):
        async with self.Session() as db:
            self.assertEqual(await public_claims.get_json_inventory(db), {
                "status": "ready", "available": 0, "standard_available": 0, "premium_available": 0})
            self.assertEqual(await public_claims.get_claim_activity(db), [])

    async def test_inventory_uses_fulfillment_boundaries_and_released_history(self):
        async with self.Session() as db:
            await self.asset(db)
            await self.asset(db, seat_type="premium", credential_expires_at=self.now + timedelta(hours=1))
            for state in ("reserved", "delivered", "revoked", "expired", "quarantined"):
                await self.asset(db, status=state)
            await self.asset(db, seat_type=None)
            await self.asset(db, seat_type="other")
            await self.asset(db, credential_expires_at=self.now)
            await self.asset(db, delivered_at=self.now)
            code = await self.code(db)
            await self.asset(db, reserved_code_id=code.id)
            # Stale asset status cannot hide an actual reservation/consumption.
            for state in ("reserved", "consumed", "released"):
                asset = await self.asset(db)
                code = await self.code(db)
                db.add(AssetReservation(asset_id=asset.id, redemption_code_id=code.id, status=state))
            await db.commit()
            before = await self.facts(db)
            self.assertEqual(await public_claims.get_json_inventory(db), {
                "status": "ready", "available": 3, "standard_available": 2, "premium_available": 1})
            self.assertEqual(await self.facts(db), before)

    async def test_task_holds_exclude_only_explicit_unfinished_asset_work(self):
        async with self.Session() as db:
            for state in ("queued", "processing", "retryable_failed", "manual_required", "paused"):
                job = await self.production(db, status=state)
                await self.asset(db, source_job_id=job.id)
            asset = await self.asset(db)
            await self.production(db, status="processing", result_asset_id=asset.id)
            # Completed provenance and multiple old tasks do not occupy stock.
            source = await self.production(db)
            available = await self.asset(db, source_job_id=source.id)
            await self.production(db, result_asset_id=available.id)
            await self.production(db, result_asset_id=available.id)
            await self.production(db, status="processing")  # unrelated job
            for state in ("pending", "running", "completed", "failed"):
                asset = await self.asset(db, seat_type="premium")
                db.add(RefreshJob(task_uuid=f"refresh-{state}", asset_id=asset.id, status=state))
            await db.commit()
            self.assertEqual(await public_claims.get_json_inventory(db), {
                "status": "ready", "available": 3, "standard_available": 1, "premium_available": 2})

    async def test_json_first_success_time_survives_repeat_reissue_and_historical_revocation(self):
        async with self.Session() as db:
            code, asset, delivery = await self.delivery(db)
            first = self.now - timedelta(hours=5)
            await self.download_event(db, delivery, completed_at=first)
            await self.download_event(db, delivery, completed_at=self.now)
            # A reissue only rotates the existing token. Even a later revoked
            # delivery still has this original real download in its history.
            delivery.delivery_token_hash = _token_hash("reissued-token")
            delivery.delivery_token_consumed_at = None
            delivery.status = "revoked"
            asset.status = "revoked"
            code.status = "expired"
            _, _, replacement = await self.delivery(db, replacement_of_id=delivery.id)
            await self.download_event(db, replacement, completed_at=self.now)
            await db.commit()
            activity = await public_claims.get_claim_activity(db)
            self.assertEqual(len(activity), 1)
            self.assertEqual(activity[0], {"kind": "json", "seat_type": "standard",
                "masked_code": "TEST-****-****-0001", "status": "downloaded",
                "status_label": "已下载", "occurred_at": to_app_timezone_iso(first)})

    async def test_json_requires_successful_customer_send_not_delivery_or_requested_time(self):
        async with self.Session() as db:
            for source, outcome in (("admin", "sent"), ("repair", "sent"), ("refresh", "sent"),
                                    ("redemption", "failed"), ("redemption", "denied"),
                                    ("redemption", "prepared")):
                _, _, delivery = await self.delivery(db, delivery_token_consumed_at=self.now)
                await self.download_event(db, delivery, source=source, outcome=outcome)
            _, _, missing_time = await self.delivery(db)
            await self.download_event(db, missing_time, completed_at=None)
            await self.delivery(db, delivery_token_consumed_at=self.now)  # legacy fact, no sent audit
            _, _, valid = await self.delivery(db, status="pending")
            await self.download_event(db, valid, outcome="failed", completed_at=self.now - timedelta(hours=2))
            await self.download_event(db, valid, requested_at=self.now - timedelta(minutes=10))
            await db.commit()
            activity = await public_claims.get_claim_activity(db)
            self.assertEqual(len(activity), 1)
            self.assertEqual(activity[0]["occurred_at"], to_app_timezone_iso(self.now))

    async def test_seat_history_requires_known_success_and_deduplicates_warranty_reclaims(self):
        async with self.Session() as db:
            code, first = await self.seat_record(db, status="expired", redeemed_at=self.now - timedelta(days=1))
            await self.seat_record(db, code=code, is_warranty_redemption=True)
            await self.seat_record(db, status="revoked")
            for state in ("pending", "queued", "failed", "cancelled"):
                await self.seat_record(db, status=state)
            _, missing_time = await self.seat_record(db)
            await db.flush()
            missing_time.redeemed_at = None
            await self.code(db, delivery_mode_snapshot="invite", status="used", used_at=self.now)
            await self.code(db, delivery_mode_snapshot="invite", status="unused", redeeming_at=self.now)
            json_code = await self.code(db)
            await self.seat_record(db, code=json_code)
            welfare = await self.code(db, delivery_mode_snapshot="invite", pool_type="welfare")
            await self.seat_record(db, code=welfare)
            await db.commit()
            activity = await public_claims.get_claim_activity(db)
            self.assertEqual(len(activity), 2)
            self.assertEqual({row["kind"] for row in activity}, {"seat"})
            self.assertEqual(activity[-1]["occurred_at"], to_app_timezone_iso(first.redeemed_at))

    async def test_mixed_latest_twenty_keep_actual_seat_type_and_only_public_fields(self):
        async with self.Session() as db:
            for index in range(26):
                moment = self.now - timedelta(minutes=index)
                if index % 2:
                    asset = await self.asset(db, status="delivered", seat_type="premium")
                    _, _, delivery = await self.delivery(db, asset=asset)
                    await self.download_event(db, delivery, completed_at=moment)
                else:
                    await self.seat_record(db, redeemed_at=moment, seat_type="standard")
            await db.commit()
            before = await self.facts(db)
            activity = await public_claims.get_claim_activity(db)
            self.assertEqual(len(activity), 20)
            self.assertEqual([row["occurred_at"] for row in activity],
                [to_app_timezone_iso(self.now - timedelta(minutes=index)) for index in range(20)])
            self.assertTrue(all(row["seat_type"] == ("premium" if row["kind"] == "json" else "standard")
                                for row in activity))
            self.assertTrue(all(set(row) == {"kind", "seat_type", "masked_code", "status", "status_label", "occurred_at"}
                                for row in activity))
            serialized = json.dumps(activity)
            for private in ("SECRET", "example.test", "198.51.100.8", "private-agent", "private-content", "token"):
                self.assertNotIn(private, serialized)
            self.assertTrue(all(row["occurred_at"].endswith("+08:00") for row in activity))
            self.assertEqual(await self.facts(db), before)

    async def test_no_inventory_does_not_block_redownloading_original_json(self):
        async with self.Session() as db:
            code, asset, delivery = await self.delivery(db, delivery_token_consumed_at=self.now - timedelta(hours=1))
            await self.download_event(db, delivery, completed_at=self.now - timedelta(hours=1))
            await db.commit()
            before_activity = await public_claims.get_claim_activity(db)
            first_times = delivery.delivered_at, delivery.delivery_token_consumed_at
            for _ in range(2):
                self.assertEqual((await public_claims.get_json_inventory(db))["available"], 0)
                proof = await json_redownload.for_code(db, code.code, download_token=f"fixture-token-{code.id}")
                token = proof["download_url"].rsplit("/", 1)[1]
                received, payload = await JsonDeliveryService().consume_download(db, token)
                self.assertEqual((received.id, received.asset_id), (delivery.id, asset.id))
                self.assertEqual(payload["email"], asset.email_normalized)
                await self.download_event(db, delivery)
                await db.commit()
            await db.refresh(delivery)
            self.assertEqual((delivery.delivered_at, delivery.delivery_token_consumed_at), first_times)
            self.assertEqual(await public_claims.get_claim_activity(db), before_activity)

    async def test_overview_failure_is_unknown_inventory_and_retains_legacy_fields(self):
        legacy = {"available_seats": 7, "code_activity": [{"status": "reserved"}], "sync": {"status": "synced"}}
        async with self.Session() as db:
            await self.seat_record(db)
            await db.commit()
            with patch("app.services.team.TeamService.get_public_seat_overview", AsyncMock(return_value=legacy)), \
                 patch.object(public_claims, "get_json_inventory", AsyncMock(side_effect=RuntimeError("fixture failure"))):
                overview = await public_claims.get_public_redemption_overview(db)
            self.assertEqual(overview["json_inventory"], {"status": "unavailable", "available": None,
                "standard_available": None, "premium_available": None})
            self.assertEqual(len(overview["claim_activity"]), 1)
            self.assertEqual({key: overview[key] for key in legacy}, legacy)
            self.assertEqual(set(legacy), {"available_seats", "code_activity", "sync"})
            with patch("app.services.team.TeamService.get_public_seat_overview", AsyncMock(return_value=legacy)), \
                 patch.object(public_claims, "get_claim_activity", AsyncMock(side_effect=RuntimeError("fixture failure"))):
                overview = await public_claims.get_public_redemption_overview(db)
            self.assertEqual(overview["json_inventory"]["status"], "ready")
            self.assertEqual(overview["claim_activity"], [])

    async def test_html_json_and_sse_share_the_identical_enriched_overview(self):
        from app.routes import user

        legacy = {"available_seats": 7, "code_activity": [], "sync": {"status": "synced"}}
        async with self.Session() as db:
            await self.asset(db, seat_type="premium")
            _, _, delivery = await self.delivery(db)
            await self.download_event(db, delivery)
            await db.commit()
        app = FastAPI()
        app.include_router(user.router)
        async def database():
            async with self.Session() as db:
                yield db
        app.dependency_overrides[get_db] = database
        templates = SimpleNamespace(TemplateResponse=lambda request, name, context, **kwargs: JSONResponse(context["seat_overview"], headers=kwargs.get("headers")))
        with patch("app.services.team.TeamService.get_public_seat_overview", AsyncMock(return_value=legacy)), \
             patch("app.database.AsyncSessionLocal", self.Session), \
             patch("app.services.settings.settings_service.get_setting", AsyncMock(return_value="fixture")), \
             patch("app.services.settings.settings_service.get_card_purchase_urls", AsyncMock(return_value={"redeem": ""})), \
             patch.object(user.announcement_service, "list_active", AsyncMock(return_value=[])), \
             patch.object(user.turnstile_service, "get_public_config", AsyncMock(return_value={"enabled": False, "site_key": ""})), \
             patch.dict("sys.modules", {"app.main": SimpleNamespace(templates=templates)}):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/seat-overview")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("no-store", response.headers["cache-control"])
                for path in ("/", "/redeem"):
                    page = await client.get(path)
                    self.assertEqual(page.status_code, 200, page.text)
                    self.assertEqual(page.json(), response.json())
                stream = await user.seat_overview_events(SimpleNamespace(is_disconnected=AsyncMock(return_value=False)))
                try:
                    chunk = await anext(stream.body_iterator)
                finally:
                    await stream.body_iterator.aclose()
                self.assertEqual(json.loads(chunk.split("data: ", 1)[1].strip()), response.json())
                self.assertEqual(response.json()["json_inventory"]["premium_available"], 1)
                self.assertEqual(response.json()["claim_activity"][0]["kind"], "json")


if __name__ == "__main__":
    unittest.main()
