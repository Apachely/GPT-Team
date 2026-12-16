"""Customer sessions must enforce the same recovery and CSRF boundaries."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi import FastAPI
import httpx
from starlette.middleware.sessions import SessionMiddleware
from app.middleware.csrf import CSRFMiddleware
from app.models import CustomerAccount
import test_security_repair as helpers


class CustomerSessionSecurityTests(IsolatedAsyncioTestCase):
    asyncSetUp = helpers.SecurityRepairTests.asyncSetUp
    asyncTearDown = helpers.SecurityRepairTests.asyncTearDown
    config = helpers.SecurityRepairTests.config
    session = helpers.SecurityRepairTests.session

    async def test_customer_password_change_invalidates_old_cookie_in_both_guards(self):
        async with self.Session() as db:
            customer = CustomerAccount(email="customer@example.com", password_hash="fixture-before")
            db.add(customer)
            await db.commit()
            customer_id = customer.id
        with patch("app.routes.agent_portal.auth_service.verify_password", return_value=True):
            response = await self.client.post("/agent/customer/login", json={
                "email": "customer@example.com", "password": "FixturePassword123!"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.client.get("/agent/customer/me")).status_code, 200)
        self.assertEqual((await self.client.get("/console-api/session")).status_code, 200)
        async with self.Session() as db:
            (await db.get(CustomerAccount, customer_id)).password_hash = "fixture-after"
            await db.commit()
        self.assertEqual((await self.client.get("/agent/customer/me")).status_code, 401)
        self.assertEqual((await self.client.get("/console-api/session")).status_code, 401)

    async def test_customer_csrf_write_requires_token_even_with_same_origin(self):
        app = FastAPI()
        app.add_middleware(CSRFMiddleware)
        app.add_middleware(SessionMiddleware, secret_key="workbench-offline-tests")
        calls = []
        @app.post("/write")
        async def write():
            calls.append(True)
            return {"success": True}
        signed = self.session({"customer": {"customer_id": "synthetic"}, "_csrf_token": "f" * 32})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local.example") as client:
            client.cookies.set("session", signed)
            bad = await client.post("/write", headers={"Origin": "https://local.example"})
            self.assertEqual(bad.status_code, 403)
            self.assertEqual(calls, [])
            good = await client.post("/write", headers={"Origin": "https://local.example", "X-CSRF-Token": "f" * 32})
            self.assertEqual(good.status_code, 200)
            self.assertEqual(calls, [True])
