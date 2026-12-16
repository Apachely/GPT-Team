"""Real-session HTTP contracts for registered external CDKs."""
import unittest

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import customer_session_fingerprint
from app.models import Account, AgentChannelProfile, AgentWallet, CardProduct, CustomerAccount, ImportedCdk
from app.routes import agent_portal, user, agent_auth
from app.services.account_auth import account_session_payload
from app.services.settings import settings_service
from app.services.imported_cdk import imported_cdk_service
from app.utils.time_utils import get_now


class ImportedCdkRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        agent_portal._cdk_account_limiter.clear()
        agent_portal._cdk_ip_limiter.clear()
        agent_portal._customer_login_limiter.clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        async with self.Session() as db:
            db.add_all([
                Account(id=1, username="issuer", email="issuer@example.test", password_hash="test-only", role="agent", status="active", distribution_enabled=True),
                Account(id=2, username="member", email="member@example.test", password_hash="test-only", role="agent", status="active", distribution_enabled=False, billing_parent_id=1),
                Account(id=3, username="other", email="other@example.test", password_hash="test-only", role="agent", status="active", distribution_enabled=True),
                AgentWallet(agent_id=1, balance=10000), AgentWallet(agent_id=2, balance=0), AgentWallet(agent_id=3, balance=0),
                CustomerAccount(id=1, customer_id="test-customer", status="active", billing_agent_id=1),
                AgentChannelProfile(agent_id=1, enabled=True, contact_type="email", contact_value="issuer@example.test",
                    contact_confirmed_at=get_now(), contact_policy_version=1),
                AgentChannelProfile(agent_id=3, enabled=True, contact_type="email", contact_value="other@example.test",
                    contact_confirmed_at=get_now(), contact_policy_version=1),
                CardProduct(id=1, sku="TEST-EXTERNAL", name="测试商品", standard_price=100, pickup_price=90, status="active"),
            ])
            await db.commit()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="route-test-session-only")
        self.app.include_router(agent_portal.router)
        self.app.include_router(user.router)
        self.app.include_router(agent_auth.router)

        async def override_db():
            async with self.Session() as db:
                yield db
        self.app.dependency_overrides[get_db] = override_db

        @self.app.get("/test-session/{account_id}")
        async def session_login(account_id: int, request: Request):
            request.session.clear()
            if account_id == 0:
                async with self.Session() as db:
                    customer = await db.get(CustomerAccount, 1)
                    request.session["customer"] = {"customer_id": customer.customer_id,
                        "credential_version": customer_session_fingerprint(customer)}
            else:
                async with self.Session() as db:
                    request.session["user"] = account_session_payload(await db.get(Account, account_id), "password")
            return {"success": True}

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        settings_service.clear_cache()
        agent_portal._cdk_account_limiter.clear()
        agent_portal._cdk_ip_limiter.clear()
        agent_portal._customer_login_limiter.clear()

    async def test_customer_login_is_rate_limited_per_email_and_ip(self):
        for _ in range(10):
            response = await self.client.post(
                "/agent/customer/login",
                json={"email": "unknown-customer@example.test", "password": "wrong"},
            )
            self.assertEqual(response.status_code, 401)
        blocked = await self.client.post(
            "/agent/customer/login",
            json={"email": "unknown-customer@example.test", "password": "wrong"},
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)

    async def _import(self, **overrides):
        await self.client.get("/test-session/1")
        return await self.client.post("/agent/cdks/import", headers={"Idempotency-Key": "route-import-001"}, json={
            "codes": "External-Route-001\nExternal-Route-002", "redemption_kind": "wallet", "amount_yuan": 1.25,
            "sale_price_yuan": 10, **overrides,
        })

    async def _seed_historical_cards(self):
        async with self.Session() as db:
            result = await imported_cdk_service.import_codes(db, owner_agent_id=1,
                codes=["External-Route-001", "External-Route-002"], purpose="balance",
                balance_amount=125, sale_price_minor=1000, idempotency_key="historical-route-fixture")
            self.assertTrue(result["success"], result)

    async def test_import_management_is_retired_without_deleting_history(self):
        await self._seed_historical_cards()
        result = await self._import()
        self.assertEqual(result.status_code, 403, result.text)
        for account in (1, 2, 3):
            await self.client.get(f"/test-session/{account}")
            for url in ("/agent/cdks/imported", "/agent/cdks/page"):
                response = await self.client.get(url, headers={"X-Workspace-Data": "1"})
                self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual((await self.client.post("/agent/cdks/imported/1/disable")).status_code, 403)
        async with self.Session() as db:
            rows = (await db.scalars(select(ImportedCdk))).all()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row.status == "unused" for row in rows))
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 10000)

    async def test_channel_page_checks_owner_and_keeps_receipts_separate(self):
        async with self.Session() as db:
            for account_id in (1, 3):
                account = await db.get(Account, account_id)
                account.agent_no = f"AG-CHANNEL-{account_id}"
                profile = await db.scalar(select(AgentChannelProfile).where(AgentChannelProfile.agent_id == account_id))
                profile.contact_type, profile.contact_value = "QQ", "12345678"
            await db.commit()
        public = await self.client.get("/channel/AG-CHANNEL-1")
        self.assertEqual(public.status_code, 200, public.text)
        self.assertEqual(public.headers["cache-control"], "no-store")
        self.assertIn("return_to=%2Fchannel%2FAG-CHANNEL-1", public.text)
        self.assertNotIn("target_account_ids", public.text)
        await self._seed_historical_cards()
        await self.client.get("/test-session/2")
        bad = await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001", "channel_agent_no": "AG-CHANNEL-3"})
        self.assertNotEqual(bad.status_code, 200)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status).where(ImportedCdk.id == 1)), "unused")
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 10000)
        good = await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001", "channel_agent_no": "AG-CHANNEL-1"})
        self.assertEqual(good.status_code, 200, good.text)
        receipt = good.json()["id"]
        self.assertEqual((await self.client.get("/agent/cdks/redemptions?channel_agent_no=AG-CHANNEL-1")).json()["total"], 1)
        self.assertEqual((await self.client.get("/agent/cdks/redemptions?channel_agent_no=AG-CHANNEL-3")).json()["total"], 0)
        self.assertEqual((await self.client.get(f"/agent/cdks/redemptions/{receipt}?channel_agent_no=AG-CHANNEL-3")).status_code, 404)
        async with self.Session() as db:
            (await db.get(Account, 1)).distribution_enabled = False
            await db.commit()
        self.assertEqual((await self.client.get("/channel/AG-CHANNEL-1")).status_code, 404)
        self.assertEqual((await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001", "channel_agent_no": "AG-CHANNEL-1"})).status_code, 404)

    async def test_login_return_destination_is_local_channel_only(self):
        from app.services.distribution_channel import channel_return_path
        self.assertEqual(channel_return_path("/channel/AG-DEMO"), "/channel/AG-DEMO")
        for unsafe in ("//example.test", "https://example.test", "/channel/../admin", "/channel/AG-X?next=https://example.test", "/channel/AG-X\\other"):
            self.assertEqual(channel_return_path(unsafe), "")
        page = await self.client.get("/agent/login?return_to=%2Fchannel%2FAG-DEMO")
        self.assertEqual(page.status_code, 200)
        self.assertIn('"/channel/AG-DEMO"', page.text)

    async def test_redemption_uses_session_and_receipts_do_not_leak_cost(self):
        await self._seed_historical_cards()
        await self.client.get("/test-session/2")
        forged = await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001", "account_id": 3})
        self.assertEqual(forged.status_code, 422)
        redeemed = await self.client.post("/agent/cdks/redeem", json={"code": " External-Route-001 "})
        self.assertEqual(redeemed.status_code, 200, redeemed.text)
        self.assertEqual(redeemed.json()["amount_minor"], 125)
        self.assertNotIn("debit_amount", redeemed.json())
        retry = await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001"})
        self.assertTrue(retry.json()["idempotent"])
        receipts = (await self.client.get("/agent/cdks/redemptions")).json()["items"]
        self.assertEqual(len(receipts), 1)
        self.assertNotIn("debit_amount", receipts[0])
        self.assertNotIn("owner_agent_id", receipts[0])
        receipt_id = receipts[0]["id"]
        detail = await self.client.get(f"/agent/cdks/redemptions/{receipt_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["item"]["id"], receipt_id)
        await self.client.get("/test-session/3")
        self.assertEqual((await self.client.get(f"/agent/cdks/redemptions/{receipt_id}")).status_code, 404)
        self.assertEqual((await self.client.get("/agent/cdks/redemptions")).json()["items"], [])
        self.assertNotEqual((await self.client.post("/agent/cdks/redeem", json={"code": "External-Route-001"})).status_code, 200)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 9875)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 125)

    async def test_customer_session_redeems_without_changing_relationship(self):
        await self._seed_historical_cards()
        await self.client.get("/test-session/0")
        response = await self.client.post("/agent/cdks/redeem", data={"code": "External-Route-002"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get("/agent/cdks/redemptions")).json()["total"], 1)
        async with self.Session() as db:
            self.assertEqual((await db.get(CustomerAccount, 1)).billing_agent_id, 1)

    async def test_input_precision_and_missing_idempotency_do_not_import(self):
        for amount in ("NaN", "Infinity", "1.001", "-1"):
            response = await self._import(amount_yuan=amount)
            self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.post("/agent/cdks/import", json={"codes": "External-Route-001", "redemption_kind": "wallet", "amount_yuan": "1.00"})
        self.assertNotEqual(response.status_code, 200)
        async with self.Session() as db:
            self.assertIsNone(await db.scalar(select(ImportedCdk.id)))

    async def test_rate_limit_covers_invalid_codes(self):
        await self.client.get("/test-session/2")
        for _ in range(30):
            response = await self.client.post("/agent/cdks/redeem", json={"code": "unknown-code"})
            self.assertEqual(response.status_code, 422)
        response = await self.client.post("/agent/cdks/redeem", json={"code": "unknown-code"})
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response.headers)
