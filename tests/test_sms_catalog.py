import asyncio
import json
import logging
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

from app.models import Setting
from app.routes.admin_sms_catalog import router
from app.services import sms_catalog as service
from app.services.encryption import encryption_service
from tests.test_admin_json_assets import AdminJsonAssetsTests


class SmsCatalogTests(unittest.TestCase):
    def setUp(self):
        self.fixture = AdminJsonAssetsTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        self.client.app.include_router(router)

    def tearDown(self):
        self.fixture.tearDown()

    def save(self, provider="herosms", **values):
        current = self.client.get("/console-api/sms/config").json()["providers"][provider]
        return self.client.post(f"/console-api/sms/{provider}/config", json={
            "revision": current["revision"], **values,
        })

    def test_encryption_isolation_blank_key_and_stale_revision(self):
        current = self.client.get("/console-api/sms/config").json()
        result = self.save(api_key="private-test-key", service="ab", country="2", max_price=1.5)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn("private-test-key", result.text)
        self.assertTrue(self.save(api_key="", max_price=2).json()["has_key"])
        stale = self.client.post("/console-api/sms/herosms/config", json={
            "revision": current["providers"]["herosms"]["revision"], "api_key": "replacement",
        })
        self.assertEqual(stale.status_code, 422)

        async def inspect():
            async with self.fixture.Session() as db:
                return dict((await db.execute(select(Setting.key, Setting.value))).all())
        saved = asyncio.run(inspect())
        self.assertNotIn("production_runtime_config", saved)
        self.assertNotIn(service.config_key("smsbower"), saved)
        raw = saved[service.config_key("herosms")]
        self.assertNotIn("private-test-key", raw)
        self.assertEqual(json.loads(encryption_service.decrypt_token(raw))["api_key"], "private-test-key")
        self.assertFalse(self.save(clear_api_key=True).json()["has_key"])

    def test_validation_does_not_echo_keys_or_allow_paid_actions(self):
        result = self.save(api_key="secret-invalid-key", max_price=-1)
        self.assertEqual(result.status_code, 422)
        self.assertNotIn("secret-invalid-key", result.text)
        self.assertEqual(self.save(api_key="a key").status_code, 422)
        self.assertEqual(self.save(api_key="new-key", clear_api_key=True).status_code, 422)
        self.assertEqual(self.save(reuse=True).status_code, 422)
        with self.assertRaises(service.CatalogError):
            asyncio.run(service.vendor_request("herosms", "key", "getNumber"))
        self.assertEqual(self.client.post("/console-api/sms/herosms/getNumber").status_code, 404)
        self.assertEqual(self.client.post("/console-api/sms/herosms/prices", json={
            "service": "ab", "action": "getNumber",
        }).status_code, 422)

    def test_auth_required_and_agent_forbidden(self):
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/console-api/sms/config").status_code, 401)
        self.assertEqual(self.client.post("/console-api/sms/herosms/catalogue").status_code, 401)
        self.client.post("/test/login")

        async def agent():
            from app.models import Account
            async with self.fixture.Session() as db:
                account = await db.get(Account, 1)
                account.role = "agent"
                await db.commit()
        asyncio.run(agent())
        self.client.post("/test/login")
        self.assertEqual(self.client.get("/console-api/sms/config").status_code, 403)

    def test_partial_catalogue_and_filtered_quotes(self):
        self.save(api_key="catalog-key")

        async def mock(provider, key, action, **params):
            self.assertEqual(key, "catalog-key")
            if action == "getBalance":
                return "12.345"
            if action == "getCountries":
                raise service.CatalogError("国家列表暂时不可用")
            if action == "getServicesList":
                return {"status": "success", "services": [{"code": "ab", "name": "Sample"}]}
            return {"2": {"ab": {"cost": "0.08", "count": 5}, "other": {"cost": 1, "count": 2}},
                    "3": {"ab": {"cost": "0.09", "count": 0}}}
        with patch.object(service, "vendor_request", new=mock):
            result = self.client.post("/console-api/sms/herosms/catalogue").json()
            self.assertEqual(result["balance"]["value"], "12.345")
            self.assertEqual(result["services"]["value"], [{"id": "ab", "name": "Sample"}])
            self.assertIn("error", result["countries"])
            result = self.client.post("/console-api/sms/herosms/prices", json={"service": "ab", "country": "2"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["rows"], [{"country": "2", "service": "ab", "price": "0.08",
                                                    "stock": 5, "provider_id": "", "tier": "unknown"}])
        with patch.object(service, "vendor_request", new=AsyncMock(side_effect=service.CatalogError("平台拒绝访问"))):
            self.assertEqual(self.client.post("/console-api/sms/herosms/prices", json={"service": "ab"}).status_code, 422)
        self.assertEqual(self.client.get("/console-api/sms/config").status_code, 200)

    def test_normalization_rejects_false_prices_and_handles_empty_inventory(self):
        self.assertEqual(service.prices({"2": {}}), [])
        self.assertEqual(service.prices([{"ab": {"cost": 0.08, "count": 0}}])[0]["country"], "0")
        self.assertEqual(service.countries([{"id": 2, "chn": "哈萨克斯坦"}, {"id": 3, "visible": 0}]),
                         [{"id": "2", "name": "哈萨克斯坦"}])
        for bad in ("NaN", "Infinity", "-1", "unavailable"):
            with self.assertRaises(service.CatalogError):
                service.amount(bad)
        for bad in ("NaN", -1, 2.5):
            with self.assertRaises(service.CatalogError):
                service.prices({"2": {"ab": {"cost": 1, "count": bad}}})

    def test_vendor_transport_is_allowlisted_and_does_not_log_keys(self):
        real_client = httpx.AsyncClient
        requests = []
        def handle(request):
            requests.append(request)
            return httpx.Response(200, text="ACCESS_BALANCE:10.25")
        def client(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(handle))
        messages = []
        class Capture(logging.Handler):
            def emit(self, record):
                messages.append(record.getMessage())
        logger = logging.getLogger("httpx")
        previous = logger.level
        handler = Capture()
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            with patch.object(service.httpx, "AsyncClient", new=client):
                result = asyncio.run(service.vendor_request("herosms", "never-log-this", "getBalance"))
            self.assertEqual(result, "10.25")
            self.assertEqual(requests[0].url.host, "hero-sms.com")
            self.assertEqual(requests[0].url.params["action"], "getBalance")
            self.assertNotIn("never-log-this", "\n".join(messages))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous)

    def test_vendor_errors_are_sanitized(self):
        real_client = httpx.AsyncClient
        for status, content in [(401, "private-key"), (302, "private-key"), (200, "BAD_KEY"), (200, "<html>private-key</html>")]:
            def client(**kwargs):
                return real_client(**kwargs, transport=httpx.MockTransport(lambda req: httpx.Response(status, text=content)))
            with patch.object(service.httpx, "AsyncClient", new=client):
                with self.assertRaises(service.CatalogError) as caught:
                    asyncio.run(service.vendor_request("smsbower", "private-key", "getBalance"))
            self.assertNotIn("private-key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
