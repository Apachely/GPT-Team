"""Retired contact gates with real signed sessions and financial isolation."""
import unittest

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import event, select, func
from starlette.middleware.sessions import SessionMiddleware

import test_agent_portal as fixtures
from app.database import get_db
from app.models import Account, AgentApplication, AgentChannelProfile, AgentReferral, AgentWallet, CustomerAccount
from app.routes import agent_auth, agent_portal, commerce_v3, console
from app.services.account_auth import account_session_payload
from app.services.contact_profile import contact_readiness, normalize_contact


class ContactGateTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.AgentPortalRouteTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.AgentPortalRouteTests.asyncSetUp(self)
        await self.client.aclose()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="synthetic-contact-gate-test")

        async def db_override():
            async with self.Session() as db:
                yield db

        self.app.dependency_overrides[get_db] = db_override
        for router in (agent_portal.router, commerce_v3.router, console.router, agent_auth.router):
            self.app.include_router(router)

        @self.app.post("/test/login/{account_id}")
        async def login(account_id: int, request: Request):
            async with self.Session() as db:
                request.session["user"] = account_session_payload(await db.get(Account, account_id), "password")
            return {"success": True}

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")
        await self.client.post("/test/login/1")

    async def make_upstream(self, *, distributor=True):
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = 1
            (await db.get(Account, 2)).distribution_enabled = False
            (await db.get(Account, 1)).distribution_enabled = distributor
            await db.commit()

    async def save_contact(self, **changes):
        return await self.client.patch("/agent/profile/channel", json={
            "contact_type": "email", "contact_value": "support@example.test",
            "enabled": True, "contact_validity_confirmed": True, **changes,
        })

    async def test_application_and_historical_contacts_are_not_exposed(self):
        await self.make_upstream()
        async with self.Session() as db:
            db.add_all([
                AgentApplication(account_id=1, email="a@example.test", status="approved",
                                 contact_type="qq", contact_value="123456789"),
                AgentChannelProfile(agent_id=1, contact_type="email",
                                    contact_value="private@example.test", enabled=True),
            ])
            await db.commit()
        for account in (1, 2):
            await self.client.post(f"/test/login/{account}")
            data = (await self.client.get("/agent/profile/channel")).json()
            self.assertEqual(data["own"]["contact_value"], "")
            self.assertFalse(data["own"]["prefilled_from_application"])
            self.assertEqual(data["channel"]["contact_value"], "")
            self.assertEqual(data["channel"]["source_kind"], "platform")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentChannelProfile.contact_value)), "private@example.test")
            self.assertEqual(await db.scalar(select(func.count(AgentApplication.id))), 1)

    async def test_active_business_reads_no_longer_require_contact(self):
        await self.make_upstream()
        for path in ("/agent/orders", "/agent/network", "/agent/commerce/state",
                     "/agent/products", "/agent/ledger", "/agent/profile", "/console-api/session"):
            with self.subTest(path=path):
                result = await self.client.get(path, headers={"X-Workspace-Data": "1"})
                self.assertEqual(result.status_code, 200, result.text)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentWallet, 1)).balance, 1000)
            self.assertIsNone(await db.scalar(select(AgentChannelProfile)))

    async def test_member_and_distributor_capabilities_never_require_contact(self):
        for distributor in (False, True):
            await self.make_upstream(distributor=distributor)
            result = (await self.client.get("/agent/capabilities")).json()
            self.assertFalse(result["contact_profile_required"])
            self.assertFalse(result["contact_required"])
            self.assertTrue(result["contact_ready"])
            self.assertEqual(result["distribution_enabled"], distributor)
            self.assertEqual((await self.client.get("/agent/cdks")).status_code, 403)

    async def test_disabled_contact_writes_cannot_modify_funds_or_authorization(self):
        await self.make_upstream()
        for changes in ({}, {"enabled": False}, {"contact_validity_confirmed": False},
                        {"contact_type": "url", "contact_value": "javascript:alert(1)"},
                        {"agent_id": 2}):
            result = await self.save_contact(**changes)
            self.assertEqual(result.status_code, 403, result.text)
        async with self.Session() as db:
            self.assertTrue((await db.get(Account, 1)).distribution_enabled)
            self.assertEqual((await db.get(AgentWallet, 1)).balance, 1000)
            self.assertIsNone(await db.scalar(select(AgentChannelProfile)))

    async def test_parent_contact_and_current_relationship_cannot_gate_child(self):
        await self.make_upstream()
        await self.client.post("/test/login/2")
        for path in ("/agent/orders", "/agent/ledger", "/agent/profile"):
            response = await self.client.get(path, headers={"X-Workspace-Data": "1"})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse((await self.client.get("/agent/capabilities")).json()["contact_required"])
        denied = await self.client.get("/agent/network", headers={"X-Workspace-Data": "1"})
        self.assertEqual(denied.status_code, 403)

    async def test_historical_referral_and_customer_namespace_do_not_restore_gate(self):
        async with self.Session() as db:
            db.add(AgentReferral(agent_id=2, billing_parent_id=1, root_agent_id=1,
                                referral_code="historical-contact-test", status="active"))
            db.add(CustomerAccount(customer_id="synthetic-child", billing_agent_id=1, status="active"))
            await db.commit()
        self.assertFalse((await self.client.get("/agent/capabilities")).json()["contact_required"])

    async def test_contact_panel_is_gone_and_security_logout_remain_accessible(self):
        await self.make_upstream()
        page = await self.client.get("/agent/orders", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200)
        page = await self.client.get("/agent/profile", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("profileChannelPanel", page.text)
        for path in ("/agent/profile/password", "/agent/auth/password/change"):
            response = await self.client.post(path, json={})
            self.assertEqual(response.status_code, 422, response.text)
        result = await self.client.post("/agent/auth/logout")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((await self.client.get("/agent/capabilities")).status_code, 401)

    async def test_legacy_contact_types_and_single_indexed_read(self):
        await self.make_upstream(distributor=False)
        self.assertEqual(normalize_contact(" QQ ", "123456"), ("qq", "123456"))
        self.assertEqual(normalize_contact("微信", "local-contact"), ("wechat", "local-contact"))
        statements = []
        def count(*args):
            statements.append(args[2])
        event.listen(self.engine.sync_engine, "before_cursor_execute", count)
        try:
            async with self.Session() as db:
                self.assertFalse((await contact_readiness(db, 1))["contact_required"])
            self.assertEqual(len(statements), 1)
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", count)
