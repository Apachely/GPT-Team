"""Direct admin export must never consume or manufacture a customer's claim."""
import base64
import hashlib
import json
import unittest
from datetime import timedelta

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.middleware.csrf import CSRFMiddleware
from app.models import Account, CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent, CustomerActionReceipt, RedemptionCode
from app.register.models import RefreshJob
from app.routes.admin_asset_downloads import router
from app.services.admin_asset_downloads import AdminAssetDownloadEvent, prepare_download
from app.services.json_delivery import _token_hash, encrypt_payload, json_delivery_service
from app.utils.time_utils import get_now


class AdminAssetDownloadsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        now = get_now()
        self.payloads = {}
        for index in range(1, 5):
            claims = {"exp":2208988800, "email":f"asset-{index}@example.test",
                "https://api.openai.com/auth":{"chatgpt_account_id":f"workspace-{index}", "chatgpt_plan_type":"team"}}
            jwt = "e30." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".test-signature"
            self.payloads[index] = {"email":claims["email"], "access_token":jwt, "id_token":jwt,
                "refresh_token":f"SECRET-REFRESH-{index}", "account_id":f"workspace-{index}", "plan_type":"team_premium",
                "last_refresh":"2026-09-08T12:00:00Z", "schema_version":1, "custom":{"preserved":True}}
        async with self.Session() as db:
            db.add_all([Account(id=index, agent_uuid=f"admin-download-test-{index}", username=f"user-{index}",
                email=f"user-{index}@example.test", password_hash="unused", role="super_admin" if index == 1 else "agent", status="active", session_version=1)
                for index in (1, 2)])
            await db.flush()
            db.add_all([CredentialAsset(id=index, asset_uuid=f"asset-{index}", email_normalized=payload["email"],
                payload_encrypted=encrypt_payload(payload), payload_fingerprint=f"asset-fingerprint-{index}",
                seat_type="premium", status={1:"delivered",2:"ready",3:"quarantined",4:"expired"}[index],
                credential_expires_at=now+timedelta(days=1)) for index, payload in self.payloads.items()])
            db.add(RedemptionCode(id=1, code="CUSTOMER-CODE", status="used", used_by_email="buyer@example.test", delivery_mode_snapshot="json"))
            await db.flush()
            db.add(CredentialDeliveryRecord(id=1, asset_id=1, redemption_code_id=1, status="pending",
                delivery_token_hash=_token_hash("customer-original-token"), delivery_token_expires_at=now+timedelta(hours=1),
                issued_ip="192.0.2.8", issued_user_agent="original-customer-browser"))
            await db.flush()
            db.add(RefreshJob(id=1, task_uuid="customer-repair", asset_id=1, delivery_id=1, status="completed",
                download_token_hash="UNCHANGED-CUSTOMER-REPAIR-TOKEN", download_token_expires_at=now+timedelta(hours=1), events_json='[{"id":1,"message":"old history"}]'))
            db.add(CustomerActionReceipt(id=1, nonce="old-customer-confirmation", action="redeem_json", subject_json="{}",
                notice_version="old", notice_hash="unchanged", notice_text="Original notice", asset_id=1, delivery_id=1,
                ip_address="192.0.2.8", outcome="succeeded"))
            db.add(CredentialDownloadEvent(asset_id=1, delivery_id=1, receipt_id=1, outcome="sent", http_status=200,
                ip_address="192.0.2.9", bytes_returned=99))
            await db.commit()
        app = FastAPI()
        app.add_middleware(CSRFMiddleware)
        app.add_middleware(SessionMiddleware, secret_key="admin-download-test")
        app.include_router(router, prefix="/admin")

        async def database():
            async with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = database

        @app.post("/test/login/{principal_id}")
        async def login(principal_id:int, request:Request):
            request.session["user"]={"principal_id":principal_id,"session_version":1}
            return {"success":True}

        self.client = AsyncClient(transport=ASGITransport(app=app, client=("203.0.113.8", 1234)), base_url="http://testserver",
            headers={"Origin":"http://testserver", "User-Agent":"admin-test-browser", "X-Forwarded-For":"198.51.100.99"})
        await self.client.post("/test/login/1")
        self.client.headers["X-CSRF-Token"] = self.client.cookies.get("csrf_token", "")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def snapshot(self):
        async with self.engine.connect() as db:
            return {table.name:[tuple(row) for row in (await db.execute(select(table))).all()]
                for table in Base.metadata.sorted_tables if table.name != "admin_asset_download_events"}

    def assert_cpa(self, document, asset_id):
        self.assertEqual(set(document), {"accounts", "exported_at", "proxies"})
        self.assertEqual(document["proxies"], [])
        self.assertEqual(len(document["accounts"]), 1)
        account = document["accounts"][0]
        credentials = account["credentials"]
        self.assertEqual((account["type"], account["platform"], account["plan_type"], credentials["plan_type"]), ("oauth", "openai", "team", "team"))
        self.assertEqual(account["name"], self.payloads[asset_id]["email"])
        self.assertEqual(credentials["chatgpt_account_id"], f"workspace-{asset_id}")
        self.assertEqual(set(credentials), {"access_token", "refresh_token", "id_token", "chatgpt_account_id",
            "chatgpt_user_id", "client_id", "email", "expires_at", "model_mapping", "organization_id", "plan_type", "token_type"})
        self.assertEqual(credentials["expires_at"], 2208988800)
        self.assertIsInstance(credentials["expires_at"], int)
        self.assertNotIn("expires_at", account)
        for field in ("email", "access_token", "id_token", "refresh_token"):
            self.assertEqual(credentials[field], self.payloads[asset_id][field])

    async def test_admin_download_preserves_all_customer_records_and_original_entry(self):
        before = await self.snapshot()
        responses = []
        for _ in range(2):
            response = await self.client.post("/admin/json-assets/inventory/1/download", json={})
            responses.append(response)
            self.assertEqual(response.status_code, 200, response.text)
            self.assert_cpa(response.json(), 1)
            self.assertIn("attachment", response.headers["content-disposition"])
            self.assertIn("asset-1@example.test.codex.cpa.json", response.headers["content-disposition"])
            self.assertIn("no-store", response.headers["cache-control"])
        self.assertEqual(await self.snapshot(), before)
        records = (await self.client.get("/admin/json-assets/inventory/1/admin-downloads?page_size=1&page=2")).json()
        self.assertEqual((records["total"], records["successful_download_count"], records["pages"]), (2, 2, 2))
        self.assertEqual(len(records["rows"]), 1)
        row = records["rows"][0]
        self.assertEqual((row["source"], row["action"], row["principal_id"], row["ip"]), ("admin", "asset_download", 1, "203.0.113.8"))
        self.assertEqual(row["content_sha256"], hashlib.sha256(responses[0].content).hexdigest())
        self.assertEqual(row["bytes_returned"], len(responses[0].content))
        self.assertNotIn("SECRET-", json.dumps(records))
        async with self.Session() as db:
            _, payload = await json_delivery_service.consume_download(db, "customer-original-token")
            self.assertEqual(payload, self.payloads[1])

    async def test_in_stock_import_download_does_not_create_a_customer_delivery(self):
        before = await self.snapshot()
        response = await self.client.post("/admin/json-assets/inventory/2/download", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_cpa(response.json(), 2)
        self.assertEqual(await self.snapshot(), before)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDeliveryRecord)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CustomerActionReceipt)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(CredentialDownloadEvent)), 1)
            self.assertEqual((await db.get(CredentialAsset, 2)).status, "ready")

    async def test_switching_formats_keeps_tokens_workspace_and_customer_binding(self):
        before = await self.snapshot()
        for format in ("sub2api", "cpa", "sub2api"):
            response = await self.client.post(f"/admin/json-assets/inventory/1/download?format={format}", json={})
            self.assertEqual(response.status_code, 200, response.text)
            if format == "cpa":
                self.assert_cpa(response.json(), 1)
                continue
            document = response.json()
            self.assertEqual(set(document), {"exported_at", "proxies", "accounts"})
            self.assertEqual(document["proxies"], [])
            self.assertEqual(len(document["accounts"]), 1)
            account = document["accounts"][0]
            self.assertEqual((account["platform"], account["type"], account["name"]), ("openai", "oauth", self.payloads[1]["email"]))
            for field in ("access_token", "refresh_token", "id_token", "email"):
                self.assertEqual(account["credentials"][field], self.payloads[1][field])
            self.assertEqual(account["credentials"]["chatgpt_account_id"], "workspace-1")
            self.assertEqual(account["credentials"]["plan_type"], "team")
            self.assertEqual(account["credentials"]["expires_at"], 2208988800)
            self.assertNotIn("expires_at", account)
            self.assertIn("sub2api-", response.headers["content-disposition"])
            self.assertNotIn("schema_version", response.text)
            self.assertNotIn("custom", response.text)
        self.assertEqual(await self.snapshot(), before)
        records = (await self.client.get("/admin/json-assets/inventory/1/admin-downloads")).json()
        self.assertEqual((records["total"], records["successful_download_count"]), (3, 3))
        self.assertNotIn("SECRET-", json.dumps(records))

    async def test_incomplete_tokens_never_send_or_count_a_download(self):
        for missing in ("refresh_token", "id_token"):
            async with self.Session() as db:
                incomplete = {key:value for key, value in self.payloads[1].items() if key != missing}
                (await db.get(CredentialAsset, 1)).payload_encrypted = encrypt_payload(incomplete)
                await db.commit()
            before = await self.snapshot()
            for format in ("cpa", "sub2api"):
                response = await self.client.post(f"/admin/json-assets/inventory/1/download?format={format}", json={})
                self.assertEqual(response.status_code, 409, response.text)
                self.assertNotIn("content-disposition", response.headers)
                self.assertIn(missing, response.json()["detail"])
                self.assertNotIn("SECRET-", response.text)
            self.assertEqual(await self.snapshot(), before)
        records = (await self.client.get("/admin/json-assets/inventory/1/admin-downloads")).json()
        self.assertEqual((records["total"], records["successful_download_count"]), (4, 0))
        for row in records["rows"]:
            self.assertEqual((row["outcome"], row["bytes_returned"]), ("denied", 0))
            self.assertIsNone(row["content_sha256"])

    async def test_unsupported_format_cannot_bypass_the_two_export_formats(self):
        before = await self.snapshot()
        for format in ("raw", "unknown"):
            response = await self.client.post(f"/admin/json-assets/inventory/1/download?format={format}", json={})
            self.assertEqual(response.status_code, 422, response.text)
            self.assertNotIn("SECRET-", response.text)
        self.assertEqual(await self.snapshot(), before)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AdminAssetDownloadEvent)), 0)

    async def test_status_identity_and_current_repair_are_checked_and_denials_audited(self):
        for aid in (3, 4):
            response = await self.client.post(f"/admin/json-assets/inventory/{aid}/download", json={})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertNotIn("SECRET-", response.text)
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, 2)
            asset.payload_encrypted = encrypt_payload({**self.payloads[2], "email":"different@example.test"})
            await db.commit()
        self.assertEqual((await self.client.post("/admin/json-assets/inventory/2/download", json={})).status_code, 409)
        async with self.Session() as db:
            (await db.get(CredentialAsset, 2)).payload_encrypted = encrypt_payload(self.payloads[2])
            db.add(RefreshJob(task_uuid="pending-admin-test", asset_id=2, status="pending"))
            await db.commit()
        self.assertEqual((await self.client.post("/admin/json-assets/inventory/2/download", json={})).status_code, 409)
        history = (await self.client.get("/admin/json-assets/inventory/2/admin-downloads")).json()
        self.assertEqual(history["successful_download_count"], 0)
        self.assertEqual({row["outcome"] for row in history["rows"]}, {"denied"})
        self.assertEqual((await self.client.post("/admin/json-assets/inventory/999/download", json={})).status_code, 404)

    async def test_session_role_and_csrf_required(self):
        response = await self.client.post("/admin/json-assets/inventory/1/download", json={}, headers={"X-CSRF-Token":"bad"})
        self.assertEqual(response.status_code, 403, response.text)
        await self.client.post("/test/login/2")
        self.assertEqual((await self.client.post("/admin/json-assets/inventory/1/download", json={})).status_code, 403)
        self.assertEqual((await self.client.get("/admin/json-assets/inventory/1/admin-downloads")).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual((await self.client.get("/admin/json-assets/inventory/1/admin-downloads")).status_code, 401)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AdminAssetDownloadEvent)), 0)

    async def test_interrupted_send_does_not_count_as_a_success(self):
        scope={"type":"http", "method":"POST", "path":"/admin/json-assets/inventory/2/download",
               "headers":[], "client":("203.0.113.8",1234), "http_version":"1.1"}
        async with self.Session() as db:
            response = await prepare_download(db, 2, 1, Request(scope))

        async def receive():
            return {"type":"http.request", "body":b""}

        async def send(message):
            if message["type"] == "http.response.body":
                raise ConnectionError("simulated disconnect")

        with self.assertRaises(ConnectionError):
            await response(scope, receive, send)
        async with self.Session() as db:
            event = await db.scalar(select(AdminAssetDownloadEvent))
            self.assertEqual((event.outcome, event.http_status, event.bytes_returned), ("failed", 499, 0))
            self.assertIsNone(event.content_sha256)


if __name__ == "__main__":
    unittest.main()
