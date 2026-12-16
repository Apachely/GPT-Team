"""Alternate recovery paths must not bypass the download ownership boundary."""
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app.models import CredentialDeliveryRecord, RedemptionCode
from app.register.models import RefreshJob
from app.routes import auth
from app.routes import agent_auth
from app.services.account_auth import account_session_payload
from app.utils.time_utils import get_now
import test_security_repair as helpers


class RecoveryAuthorizationTests(IsolatedAsyncioTestCase):
    asyncSetUp = helpers.SecurityRepairTests.asyncSetUp
    asyncTearDown = helpers.SecurityRepairTests.asyncTearDown
    config = helpers.SecurityRepairTests.config
    session = helpers.SecurityRepairTests.session
    asset = helpers.SecurityRepairTests.asset
    token = helpers.SecurityRepairTests.token
    account = helpers.SecurityRepairTests.account
    own_delivery = helpers.SecurityRepairTests.own_delivery

    async def delivered(self):
        owner = await self.account()
        _, _, token, did, cid, code = await self.own_delivery(owner)
        async with self.Session() as db:
            row = await db.get(CredentialDeliveryRecord, did)
            row.status, row.delivered_at = "delivered", get_now()
            await db.commit()
        return owner, token, cid, code

    async def test_card_only_cannot_obtain_refresh_confirmation(self):
        _, _, _, code = await self.delivered()
        response = await self.client.post("/refresh/card/verify", json={"code": code})
        self.assertIn(response.status_code, (401, 403), response.text)
        self.assertNotIn("confirmation_token", response.json())

    async def test_refresh_confirm_rechecks_owner_after_preview(self):
        owner, _, _, code = await self.delivered()
        self.session({"user": account_session_payload(owner, "password")})
        preview = await self.client.post("/refresh/card/verify", json={"code": code})
        self.assertEqual(preview.status_code, 200, preview.text)
        other = await self.account()
        self.session({"user": account_session_payload(other, "password")})
        with patch("app.register.refresh.start_refresh_jobs", AsyncMock()) as start:
            response = await self.client.post("/refresh/card/confirm", json={
                "code": code, "accepted": True, "confirmation_token": preview.json()["confirmation_token"]})
            self.assertEqual(response.status_code, 403, response.text)
            start.assert_not_awaited()

    async def test_refresh_cannot_bypass_absolute_expiry(self):
        owner, _, cid, code = await self.delivered()
        self.session({"user": account_session_payload(owner, "password")})
        async with self.Session() as db:
            card = await db.get(RedemptionCode, cid)
            card.valid_until_at = get_now() + timedelta(days=1)
            card.absolute_expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
        response = await self.client.post("/refresh/card/verify", json={"code": code})
        self.assertEqual(response.status_code, 409, response.text)

    async def test_agent_forgot_does_not_send_to_nonaccount(self):
        self.app.include_router(agent_auth.router)
        agent_auth._rate_attempts.clear()
        with patch.object(agent_auth.email_verification_service, "send", AsyncMock()) as sender:
            response = await self.client.post("/agent/auth/forgot", json={"email": "absent@example.com"})
            self.assertEqual(response.status_code, 200, response.text)
            sender.assert_not_awaited()

    async def test_original_token_can_confirm_only_its_exact_refresh_delivery(self):
        _, token, _, code = await self.delivered()
        preview = await self.client.post("/refresh/card/verify", json={
            "code": code, "download_token": token})
        self.assertEqual(preview.status_code, 200, preview.text)
        _, other_token, _, _ = await self.delivered()
        body = {"code": code, "download_token": other_token, "accepted": True,
                "confirmation_token": preview.json()["confirmation_token"]}
        with patch("app.register.refresh.start_refresh_jobs", AsyncMock()) as start:
            denied = await self.client.post("/refresh/card/confirm", json=body)
            self.assertEqual(denied.status_code, 403, denied.text)
            start.assert_not_awaited()
            body["download_token"] = token
            allowed = await self.client.post("/refresh/card/confirm", json=body)
            self.assertEqual(allowed.status_code, 202, allowed.text)
            start.assert_awaited_once()
        async with self.Session() as db:
            from sqlalchemy import select
            job = await db.scalar(select(RefreshJob))
            self.assertEqual(job.asset_id, preview.json()["subject"]["asset_id"])

    async def test_active_admin_mail_still_works_and_disabled_admin_is_silent(self):
        active = await self.account(role="super_admin", email="active@example.com")
        inactive = await self.account(role="super_admin", email="inactive@example.com", status="disabled")
        with patch.object(auth.email_verification_service, "send", AsyncMock()) as sender:
            good = await self.client.post("/auth/send-code", json={"email": active.email})
            bad = await self.client.post("/auth/send-code", json={"email": inactive.email})
            self.assertEqual(good.status_code, 200, good.text)
            self.assertEqual(good.json(), bad.json())
            sender.assert_awaited_once()
            self.assertEqual(sender.await_args.kwargs["email"], active.email)
