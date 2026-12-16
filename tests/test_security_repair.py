"""Synthetic end-to-end authorization and credential-recovery regressions."""
import base64
from datetime import timedelta
import json
import sqlite3
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from itsdangerous import TimestampSigner, URLSafeSerializer
from sqlalchemy import func, select
from starlette.requests import Request

import test_workbench as fixtures
from redemption_fixtures import verify_card
from app.config import settings
from app.models import Account, AgentCdk, AgentOrder, CredentialDeliveryRecord, CustomerAccount, EmailVerificationCode, RedemptionCode
from app.routes import auth, agent_portal, console, warranty
from app.services import json_redownload, request_limits
from app.services.account_auth import account_session_payload
from app.services.mail import VerificationError, email_verification_service
from app.services.turnstile import TurnstileVerification
from app.utils.time_utils import get_now


class SecurityRepairTests(IsolatedAsyncioTestCase):
    config = fixtures.WorkbenchTests.config
    asset = fixtures.WorkbenchTests.asset
    token = fixtures.WorkbenchTests.token
    asyncTearDown = fixtures.WorkbenchTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.WorkbenchTests.asyncSetUp(self)
        self.app.include_router(auth.router)
        self.app.include_router(warranty.router)
        self.app.include_router(agent_portal.router)
        self.app.include_router(console.router)
        self.app.dependency_overrides.pop(__import__(
            "app.dependencies.auth", fromlist=["require_super_admin_session"]
        ).require_super_admin_session, None)
        self.patches.append(patch.object(
            warranty.turnstile_service, "verify", AsyncMock(return_value=TurnstileVerification(True))))
        self.patches[-1].start()
        warranty._IP_RATE_LIMITS.clear()
        auth._login_failures.clear()
        request_limits._windows.clear()

    def session(self, payload):
        encoded = base64.b64encode(json.dumps(payload).encode())
        signed = TimestampSigner("workbench-offline-tests").sign(encoded).decode()
        self.client.cookies.clear()
        self.client.cookies.set("session", signed)
        return signed

    async def account(self, role="agent", email=None, status="active"):
        self.n += 1
        async with self.Session() as db:
            row = Account(username=f"security-{self.n}", email=email or f"user{self.n}@example.com",
                          password_hash="synthetic-unused-hash", role=role, status=status,
                          session_version=1)
            db.add(row)
            await db.commit()
            return row

    async def own_delivery(self, account):
        asset, payload, token, delivery_id, code_id = await self.asset(delivery=True)
        async with self.Session() as db:
            order = AgentOrder(agent_id=account.id, idempotency_key=f"order-{code_id}",
                               status="paid", total_amount=100, refunded_amount=0)
            db.add(order)
            await db.flush()
            (await db.get(CredentialDeliveryRecord, delivery_id)).order_id = order.id
            await db.commit()
            code = (await db.get(RedemptionCode, code_id)).code
        return asset, payload, token, delivery_id, code_id, code

    async def test_email_only_lookup_cannot_disclose_any_card_or_history(self):
        _, payload, _, _, cid = await self.asset(delivery=True, email="victim@example.com")
        async with self.Session() as db:
            code = (await db.get(RedemptionCode, cid)).code
        for identity in (None, await self.account()):
            if identity:
                self.session({"user": account_session_payload(identity, "password")})
            response = await self.client.post("/warranty/check", json={"email": payload["email"]})
            self.assertIn(response.status_code, (401, 403), response.text)
            self.assertNotIn(code, response.text)
            self.assertNotIn("records", response.json())

    async def test_generated_cdk_reveal_requires_live_owner_session(self):
        from app.services.encryption import encryption_service
        owner, other = await self.account(), await self.account()
        code = "CDK-SYNTHETIC-OWNER-ONLY"
        async with self.Session() as db:
            row = AgentCdk(code_hash=agent_portal._cdk_digest(code),
                code_encrypted=encryption_service.encrypt_token(code),
                generated_by_agent_id=owner.id, recipient_type="agent", recipient_account_id="*",
                face_value=100, debit_amount=100, idempotency_key="owner-reveal-synthetic")
            db.add(row)
            await db.commit()
            url = f"/agent/cdks/{row.id}/plaintext"
        response = await self.client.get(url, headers={"Accept": "application/json"})
        self.assertIn(response.status_code, (401, 403))
        self.assertNotIn(code, response.text)
        self.session({"user": account_session_payload(other, "password")})
        self.assertEqual((await self.client.get(url)).status_code, 403)
        self.session({"user": account_session_payload(owner, "password")})
        response = await self.client.get(url)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn(code, response.text)
        async with self.Session() as db:
            historical = await db.get(AgentCdk, row.id)
            self.assertEqual(encryption_service.decrypt_token(historical.code_encrypted), code)
        async with self.Session() as db:
            (await db.get(Account, owner.id)).session_version += 1
            await db.commit()
        response = await self.client.get(url, headers={"Accept": "application/json"})
        self.assertIn(response.status_code, (401, 403))
        self.assertNotIn(code, response.text)

    async def test_used_card_alone_cannot_issue_new_download_authority(self):
        owner = await self.account()
        *_, code = await self.own_delivery(owner)
        response = await verify_card(self.client, self.Session, code)
        self.assertIn(response.status_code, (401, 403), response.text)
        self.assertNotIn("download_url", response.json())

    async def test_unrelated_agent_cannot_reissue_another_orders_download(self):
        owner, other = await self.account(), await self.account()
        *_, code = await self.own_delivery(owner)
        self.session({"user": account_session_payload(other, "password")})
        response = await verify_card(self.client, self.Session, code)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn("download_url", response.json())

    async def test_owner_can_reissue_and_download_but_revoked_session_cannot(self):
        owner = await self.account()
        _, payload, _, _, _, code = await self.own_delivery(owner)
        self.session({"user": account_session_payload(owner, "password")})
        verified = await verify_card(self.client, self.Session, code)
        self.assertEqual(verified.status_code, 200, verified.text)
        url = verified.json()["download_url"]
        preview = await self.client.get(url, headers={"Accept": "application/json"})
        downloaded = await self.client.post(url, json={
            "accepted": True, "confirmation_token": preview.json()["confirmation_token"]})
        self.assertEqual(downloaded.status_code, 200, downloaded.text)
        self.assertEqual(downloaded.json()["accounts"][0]["credentials"]["email"], payload["email"])
        async with self.Session() as db:
            (await db.get(Account, owner.id)).session_version += 1
            await db.commit()
        self.assertEqual((await verify_card(self.client, self.Session, code)).status_code, 401)

    async def test_original_delivery_capability_is_scoped_and_must_be_unexpired(self):
        _, _, token, did, cid = await self.asset(delivery=True)
        _, _, other_token, _, _ = await self.asset(delivery=True, email="other@example.com")
        async with self.Session() as db:
            code = (await db.get(RedemptionCode, cid)).code
        good = await verify_card(self.client, self.Session, code, download_token=token)
        self.assertEqual(good.status_code, 200, good.text)
        wrong = await verify_card(self.client, self.Session, code, download_token=other_token)
        self.assertIn(wrong.status_code, (401, 403), wrong.text)
        async with self.Session() as db:
            (await db.get(CredentialDeliveryRecord, did)).delivery_token_expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
        expired = await verify_card(self.client, self.Session, code, download_token=token)
        self.assertIn(expired.status_code, (401, 403), expired.text)

    async def test_legacy_code_only_signed_links_are_invalidated(self):
        _, _, _, did, cid = await self.asset(delivery=True)
        async with self.Session() as db:
            row = await db.get(CredentialDeliveryRecord, did)
            token = "rd1." + URLSafeSerializer(settings.effective_session_secret_key,
                salt="json-delivery-redownload-v1").dumps({
                    "v": 1, "delivery": did, "code": cid, "asset": row.asset_id,
                    "binding": json_redownload._binding(row), "exp": 4102444800, "nonce": "synthetic"})
        response = await self.client.get("/redeem/delivery/" + token)
        self.assertEqual(response.status_code, 404, response.text)

    async def test_nonaccount_and_wrong_role_email_do_not_send_mail(self):
        agent = await self.account(email="agent-mail@example.com")
        with patch.object(email_verification_service, "send", AsyncMock()) as sender:
            responses = []
            for email in ("absent@example.com", agent.email):
                for path in ("/auth/send-code", "/auth/forgot"):
                    response = await self.client.post(path, json={"email": email, "purpose": "login"})
                    self.assertEqual(response.status_code, 200, response.text)
                    responses.append(response.json()["message"])
            sender.assert_not_awaited()
            self.assertEqual(len(set(responses)), 1)

    async def test_admin_mail_entry_has_budget_across_different_emails(self):
        with patch.object(email_verification_service, "send", AsyncMock()):
            responses = [await self.client.post("/auth/send-code",
                         json={"email": f"budget-{i}@example.com"}) for i in range(12)]
        self.assertIn(429, [response.status_code for response in responses])

    async def test_smtp_does_not_hold_writer_or_expose_pending_code(self):
        observed = []
        async def simulated_mail(*args, **kwargs):
            other = sqlite3.connect(self.path, timeout=0.05)
            try:
                other.execute("BEGIN IMMEDIATE")
                observed.append("writer acquired")
                inactive = other.execute("SELECT COUNT(*) FROM email_verification_codes WHERE used_at IS NOT NULL").fetchone()[0]
                observed.append(inactive)
            finally:
                other.rollback()
                other.close()
        with patch.object(email_verification_service.mail, "send_verification_code",
                          AsyncMock(side_effect=simulated_mail)):
            async with self.Session() as db:
                code = await email_verification_service.send(db, email="mail@example.com", purpose="login")
                await email_verification_service.verify(db, email="mail@example.com", purpose="login", code=code)
        self.assertEqual(observed, ["writer acquired", 1])

    async def test_failed_mail_never_leaves_usable_verification_code(self):
        with patch.object(email_verification_service.mail, "send_verification_code",
                          AsyncMock(side_effect=TimeoutError("synthetic smtp timeout"))):
            async with self.Session() as db:
                with self.assertRaises(VerificationError):
                    await email_verification_service.send(db, email="mail@example.com", purpose="reset")
                active = await db.scalar(select(func.count()).select_from(EmailVerificationCode)
                                         .where(EmailVerificationCode.used_at.is_(None)))
                self.assertEqual(active, 0)

    async def test_admin_login_errors_do_not_disclose_account_existence(self):
        admin = await self.account(role="super_admin")
        responses = []
        with patch("app.services.auth.auth_service._verify_password_detailed", return_value=None):
            for identifier in ("absent@example.com", admin.email):
                response = await self.client.post("/auth/login", json={"identifier": identifier, "password": "bad"})
                self.assertEqual(response.status_code, 401, response.text)
                responses.append(response.json())
        self.assertEqual(responses[0], responses[1])

    async def test_warranty_rate_bucket_ignores_untrusted_forwarding_headers(self):
        request = Request({"type": "http", "method": "POST", "path": "/warranty/check",
                           "headers": [(b"x-forwarded-for", b"198.51.100.55")],
                           "client": ("203.0.113.9", 1234)})
        self.assertEqual(warranty._client_ip(request), "203.0.113.9")

    async def test_signed_role_claim_does_not_elevate_agent(self):
        account = await self.account()
        principal = account_session_payload(account, "password")
        principal.update(role="super_admin", is_admin=True)
        self.session({"user": principal})
        response = await self.client.get("/console-api/session")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["principal"]["role"], "agent")
        denied = await self.client.post("/warranty/enable-device-auth", json={"team_id": 1})
        self.assertEqual(denied.status_code, 403)

    async def test_tampered_cookie_cannot_authenticate(self):
        self.client.cookies.set("session", "unsigned-attacker-data")
        self.assertEqual((await self.client.get("/console-api/session")).status_code, 401)
