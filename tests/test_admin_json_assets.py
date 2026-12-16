from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.models import Account, CredentialAsset, ProvisioningJob, ProvisioningMailbox
from app.routes import admin
from app.services.account_auth import ROLE_SUPER_ADMIN, account_session_payload
from app.services.json_delivery import json_delivery_service
from app.utils.time_utils import get_now


class AdminJsonAssetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        database_path = Path(self.tmp.name) / "admin-json-assets.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        asyncio.run(self._seed())

        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="admin-json-assets-test-secret")

        async def override_db():
            async with self.Session() as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        app.include_router(admin.router)

        @app.post("/test/login")
        async def login(request: Request):
            async with self.Session() as db:
                account = await db.get(Account, 1)
                request.session["user"] = account_session_payload(account, "password")
                return {"success": True}

        self.client = TestClient(app)
        self.client.post("/test/login")

    async def _seed(self):
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        now = get_now()
        async with self.Session() as db:
            db.add(Account(
                id=1,
                agent_uuid="00000000-0000-0000-0000-000000000201",
                username="json-admin",
                email="json-admin@example.test",
                password_hash="not-used",
                role=ROLE_SUPER_ADMIN,
                status="active",
                display_name="JSON Admin",
                session_version=1,
            ))
            active_mailbox = ProvisioningMailbox(
                email_normalized="active@example.test",
                verification_url_encrypted="invalid-test-ciphertext",
                source_fingerprint="active-source",
                batch_id="BATCH-ACTIVE",
                status="queued",
            )
            completed_mailbox = ProvisioningMailbox(
                email_normalized="completed@example.test",
                verification_url_encrypted="invalid-test-ciphertext",
                source_fingerprint="completed-source",
                batch_id="BATCH-COMPLETED",
                status="consumed",
            )
            db.add_all([active_mailbox, completed_mailbox])
            await db.flush()
            db.add_all([
                ProvisioningJob(
                    public_job_id="job-active",
                    mailbox_id=active_mailbox.id,
                    status="queued",
                    stage="queued",
                    created_at=now,
                    updated_at=now,
                ),
                ProvisioningJob(
                    public_job_id="job-completed",
                    mailbox_id=completed_mailbox.id,
                    status="completed",
                    stage="completed",
                    created_at=now,
                    started_at=now,
                    finished_at=now,
                    updated_at=now,
                ),
            ])
            await db.flush()
            for job in (await db.execute(select(ProvisioningJob))).scalars():
                json_delivery_service.record_job_event(db, job, "测试任务记录")
            await db.commit()

    def tearDown(self):
        self.client.close()
        asyncio.run(self.engine.dispose())
        self.tmp.cleanup()

    def test_account_center_projects_tasks_and_uses_one_lazy_log_drawer(self):
        response = self.client.get("/admin/json-assets?section=jobs", headers={"X-Workspace-Data": "1"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({job["public_job_id"] for job in response.json()["json_jobs"]}, {"job-active", "job-completed"})
        self.assertIn("no-store", response.headers["cache-control"])
        source = (Path(__file__).parents[1] / "frontend/src/views/Accounts.vue").read_text(encoding="utf-8")
        self.assertEqual(source.count("<TaskHistoryDrawer "), 1)
        self.assertIn('taskOpen', source)

    def test_legacy_logs_page_redirects_to_tasks(self):
        response = self.client.get("/admin/json-assets?section=logs&job=2", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin/json-assets?section=jobs&job=2")

    def test_poll_revision_matches_initial_view_and_changes_only_with_table_data(self):
        class RevisionParser(HTMLParser):
            revision = None

            def handle_starttag(self, tag, attrs):
                value = dict(attrs).get("data-json-revision")
                if value:
                    self.revision = value

        def revision(url):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, response.text)
            parser = RevisionParser()
            parser.feed(response.text)
            self.assertEqual(len(parser.revision or ""), 64)
            return parser.revision

        original = revision("/admin/json-assets?section=jobs")
        self.assertEqual(original, revision("/admin/json-assets/jobs/table"))
        self.assertEqual(original, revision("/admin/json-assets/jobs/table"))
        self.client.post("/admin/json-assets/import", json={
            "content": "unused@example.test----https://mail.example.test/new",
        })
        self.assertEqual(original, revision("/admin/json-assets/jobs/table"))
        self.assertNotEqual(original, revision("/admin/json-assets/jobs/table?q=missing"))
        self.assertEqual(self.client.post("/admin/json-assets/jobs/1/pause").status_code, 200)
        updated = revision("/admin/json-assets/jobs/table")
        self.assertNotEqual(original, updated)
        self.assertEqual(updated, revision("/admin/json-assets?section=jobs"))

    def test_history_and_live_logs_use_correct_jobs(self):
        history = self.client.get("/admin/json-assets?section=history", headers={"Accept": "text/html"})
        self.assertEqual(history.status_code, 200, history.text)
        self.assertIn("job-completed", history.text)
        self.assertNotIn("job-active", history.text)

        logs = self.client.get("/admin/json-assets/logs/live")
        self.assertEqual(logs.status_code, 200, logs.text)
        lines = logs.json()["lines"]
        self.assertTrue(any("active@example.test" in line for line in lines))
        self.assertTrue(any("completed@example.test" in line for line in lines))
        self.assertFalse(any("***@example.test" in line for line in lines))
        detail = self.client.get("/admin/json-assets/logs/live?job_id=1").json()
        self.assertEqual(detail["job"]["email"], "active@example.test")

    def test_admin_views_show_complete_email_addresses(self):
        async def seed():
            async with self.Session() as db:
                db.add(CredentialAsset(
                    asset_uuid="full-email-asset",
                    email_normalized="long-inventory-account@example.test",
                    payload_encrypted="private-inventory-payload",
                    payload_fingerprint="full-email-payload",
                    status="ready",
                ))
                await db.commit()
        asyncio.run(seed())
        for path, email in (
            ("/admin/json-assets?section=jobs", "active@example.test"),
            ("/admin/json-assets/jobs/table", "active@example.test"),
            ("/admin/json-assets?section=history", "completed@example.test"),
            ("/admin/json-assets?section=assets", "long-inventory-account@example.test"),
            ("/admin/json-assets?section=mailbox_pool", "active@example.test"),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(f">{email}<", response.text)
                self.assertNotIn("***@example.test", response.text)
                self.assertNotIn("private-inventory-payload", response.text)

    def test_all_views_render_and_empty_tables_keep_headers(self):
        for section in ("jobs", "assets", "logs", "history", "mailbox_pool"):
            with self.subTest(section=section):
                response = self.client.get("/admin/json-assets", params={"section": section, "q": "no-such-email"})
                self.assertEqual(response.status_code, 200, response.text)
                if section in {"jobs", "assets", "history"}:
                    self.assertIn("<thead>", response.text)
                    self.assertIn("共 0 条", response.text)
                if section == "mailbox_pool":
                    self.assertIn("<thead>", response.text)
                    self.assertIn("没有符合条件的邮箱", response.text)
                    self.assertIn("共 0 条", response.text)
                    self.assertNotIn("jsonTaskDrawer", response.text)
        partial = self.client.get("/admin/json-assets/jobs/table?q=not-found")
        self.assertEqual(partial.status_code, 200)
        self.assertIn("json-job-table", partial.text)
        self.assertNotIn("<html", partial.text)

    def test_import_only_populates_pool_and_creating_jobs_claims_sources(self):
        response = self.client.post("/admin/json-assets/import", json={
            "content": "new@example.test----https://mail.example.test/code/1\ninvalid\nnew@example.test----https://mail.example.test/code/1",
            "batch_id": "NEW-BATCH",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["counts"], {"importable": 1, "duplicate": 1, "invalid": 1})
        email_rows = [row for row in response.json()["rows"] if "email" in row]
        self.assertEqual([row["email"] for row in email_rows], ["new@example.test", "new@example.test"])

        async def counts():
            async with self.Session() as db:
                mailbox = await db.scalar(select(ProvisioningMailbox).where(ProvisioningMailbox.batch_id == "NEW-BATCH"))
                total = await db.scalar(select(func.count(ProvisioningJob.id)).where(ProvisioningJob.mailbox_id == mailbox.id))
                return mailbox.status, total

        self.assertEqual(asyncio.run(counts()), ("pending", 0))
        from unittest.mock import AsyncMock, patch
        from app.services.production_config import ProductionConfig
        with patch("app.services.provisioning_batches.load_config",AsyncMock(return_value=(ProductionConfig(executor="browser"),None))), patch("app.register.engine.tick",AsyncMock()):
            unavailable = self.client.post("/admin/json-assets/jobs", json={"batch_id": "NEW-BATCH", "quantity": 2})
            self.assertEqual(unavailable.status_code, 422)
            self.assertEqual(asyncio.run(counts()), ("pending", 0))
            created = self.client.post("/admin/json-assets/jobs", json={"batch_id": "NEW-BATCH", "quantity": 1})
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(asyncio.run(counts()), ("queued", 1))
            duplicate = self.client.post("/admin/json-assets/jobs", json={"batch_id": "NEW-BATCH", "quantity": 1})
            self.assertEqual(duplicate.status_code, 422)
            self.assertEqual(asyncio.run(counts()), ("queued", 1))
        self.assertIn("从邮箱池创建注册任务", self.client.get("/admin/json-assets/logs/live?q=new@example.test").text)
        for quantity in (-1, 0, 101, "invalid"):
            with self.subTest(quantity=quantity):
                self.assertEqual(self.client.post("/admin/json-assets/jobs", json={"quantity": quantity}).status_code, 422)

    def test_task_actions_record_real_events_without_faking_registration(self):
        started = self.client.post("/admin/json-assets/jobs/1/start")
        self.assertEqual(started.status_code, 200, started.text)
        log = self.client.get("/admin/json-assets/logs/live?job_id=1").json()
        self.assertEqual(log["job"]["status"], "queued")
        self.assertEqual(log["job"]["attempt_count"], 0)
        self.assertIn("任务已入队", log["lines"][-1])
        self.assertEqual(self.client.post("/admin/json-assets/jobs/1/pause").status_code, 200)
        self.assertEqual(self.client.post("/admin/json-assets/jobs/1/retry").status_code, 200)
        log = self.client.get("/admin/json-assets/logs/live?job_id=1").json()
        self.assertEqual(log["job"]["status"], "queued")
        self.assertEqual(log["job"]["attempt_count"], 0)
        self.assertEqual(len(log["lines"]), 4)
        errors = self.client.get("/admin/json-assets/logs/live?job_id=1&level=ERROR").json()
        self.assertEqual(len(errors["lines"]), 0)
        self.assertNotIn("job-completed", "\n".join(log["lines"]))
        self.assertEqual(self.client.post("/admin/json-assets/jobs/2/retry").status_code, 409)
        self.assertEqual(self.client.get("/admin/json-assets/logs/live?job_id=99999").status_code, 404)

    def test_queries_filter_before_pagination_and_search_unmasked_values(self):
        async def seed():
            async with self.Session() as db:
                old = await db.get(ProvisioningJob, 1)
                old.created_at = old.updated_at = get_now() - timedelta(days=20)
                for index in range(105):
                    db.add(ProvisioningJob(
                        public_job_id=f"new-completed-{index:03}", mailbox_id=2,
                        status="completed", stage="completed",
                    ))
                db.add(CredentialAsset(
                    asset_uuid="asset-searchable", email_normalized="long-inventory-name@example.test",
                    payload_encrypted="test-encrypted", payload_fingerprint="test-unique",
                    status="revoked",
                ))
                await db.commit()
        asyncio.run(seed())
        active = self.client.get("/admin/json-assets?section=jobs&q=active@example.test", headers={"X-Workspace-Data": "1"})
        self.assertEqual(active.json()["json_total"], 1)
        self.assertEqual(active.json()["json_jobs"][0]["public_job_id"], "job-active")
        history = self.client.get("/admin/json-assets?section=history&q=job-completed")
        self.assertIn("job-completed", history.text)
        self.assertIn("共 1 条", history.text)
        page = self.client.get("/admin/json-assets?section=history&page=2")
        self.assertIn("共 106 条", page.text)
        self.assertIn("2 / 5", page.text)
        search = self.client.get("/admin/json-assets?section=jobs&q=active@example.test")
        self.assertIn("job-active", search.text)
        self.assertIn(">active@example.test<", search.text)
        inventory = self.client.get("/admin/json-assets?section=assets&q=long-inventory-name&status=revoked")
        self.assertIn("asset-searchable", inventory.text)
        self.assertIn(">long-inventory-name@example.test<", inventory.text)
        self.assertIn("已撤销", inventory.text)
        literal = self.client.get("/admin/json-assets?section=jobs&q=%25")
        self.assertIn("共 0 条", literal.text)
        self.assertEqual(self.client.get("/admin/json-assets?page=0").status_code, 422)

    def test_logs_limit_and_legacy_tasks_have_no_invented_events(self):
        async def seed():
            async with self.Session() as db:
                job = await db.get(ProvisioningJob, 1)
                for index in range(205):
                    json_delivery_service.record_job_event(db, job, f"event-{index:03}")
                legacy = ProvisioningJob(public_job_id="legacy-job", mailbox_id=1, status="paused", stage="queued")
                db.add(legacy)
                await db.commit()
                return legacy.id
        legacy_id = asyncio.run(seed())
        data = self.client.get("/admin/json-assets/logs/live?job_id=1").json()
        self.assertEqual(len(data["lines"]), 200)
        self.assertIn("event-005", data["lines"][0])
        self.assertIn("event-204", data["lines"][-1])
        legacy = self.client.get(f"/admin/json-assets/logs/live?job_id={legacy_id}").json()
        self.assertEqual(legacy["lines"], [])
        self.assertEqual(legacy["job"]["status"], "paused")

    def test_auth_is_required_for_tables_logs_and_actions(self):
        self.client.cookies.clear()
        for path in ("/admin/json-assets", "/admin/json-assets?section=assets", "/admin/json-assets?section=mailbox_pool", "/admin/json-assets/jobs/table", "/admin/json-assets/logs/live"):
            response = self.client.get(path, follow_redirects=False)
            self.assertIn(response.status_code, (401, 403, 303, 307))
            self.assertNotIn("job-active", response.text)
            self.assertNotIn("active@example.test", response.text)
        self.assertIn(self.client.post("/admin/json-assets/jobs", json={"quantity": 1}, follow_redirects=False).status_code, (401, 403, 303, 307))

    def test_reserved_and_delivered_assets_cannot_be_revoked(self):
        async def seed():
            async with self.Session() as db:
                for index, asset_status in enumerate(("ready", "reserved", "delivered"), 1):
                    db.add(CredentialAsset(
                        id=index, asset_uuid=f"asset-{asset_status}",
                        email_normalized=f"{asset_status}@example.test",
                        payload_encrypted="test", payload_fingerprint=f"fp-{asset_status}",
                        status=asset_status,
                    ))
                await db.commit()
        asyncio.run(seed())
        self.assertEqual(self.client.post("/admin/json-assets/assets/1/revoke").status_code, 200)
        self.assertEqual(self.client.post("/admin/json-assets/assets/2/revoke").status_code, 409)
        self.assertEqual(self.client.post("/admin/json-assets/assets/3/revoke").status_code, 409)
        inventory = self.client.get("/admin/json-assets?section=assets&status=revoked")
        self.assertIn("asset-ready", inventory.text)

    def test_mailbox_pool_has_source_columns_and_filtered_pagination(self):
        imported = self.client.post("/admin/json-assets/import", json={
            "content": "\n".join(f"source-{index:02}@example.test----https://basic:secret@mx.example.test/{index}" for index in range(35)),
            "batch_id": "POOL-PAGE",
        })
        self.assertEqual(imported.status_code, 200)
        page = self.client.get("/admin/json-assets?section=mailbox_pool&mailbox_status=pending&q=POOL-PAGE&page=2")
        self.assertEqual(page.status_code, 200)
        self.assertIn("共 35 条", page.text)
        self.assertIn("2 / 2", page.text)
        self.assertIn("mailbox_status=pending", page.text)
        self.assertIn("source-00@example.test", page.text)
        self.assertNotIn("source-34@example.test", page.text)
        self.assertIn("mx.example.test", page.text)
        self.assertNotIn("basic:secret", page.text)
        for heading in ("<th>邮箱</th>", "<th>接码来源</th>", "<th>导入批次</th>", "<th>状态</th>", "<th>导入时间</th>", "<th>操作</th>"):
            self.assertIn(heading, page.text)
        for removed in ("<th>工作区</th>", "<th>JSON 资产</th>", "<th>卡密绑定</th>", "<th>错误信息</th>"):
            self.assertNotIn(removed, page.text)
        self.assertNotIn('name="quantity"', page.text)
        literal = self.client.get("/admin/json-assets?section=mailbox_pool&q=%25")
        self.assertIn("共 0 条", literal.text)

    def test_mailbox_edit_and_delete_remain_available(self):
        self.client.post("/admin/json-assets/import", json={
            "content": "crud@example.test----https://mx.example.test/one", "batch_id": "POOL-CRUD",
        })
        async def mailbox_id():
            async with self.Session() as db:
                return await db.scalar(select(ProvisioningMailbox.id).where(ProvisioningMailbox.batch_id == "POOL-CRUD"))
        mailbox = asyncio.run(mailbox_id())
        update = self.client.post(f"/admin/json-assets/mailboxes/{mailbox}", json={
            "email": "changed@example.test", "verification_url": "https://mx.example.test/two", "status": "pending",
        })
        self.assertEqual(update.status_code, 200, update.text)
        found = self.client.get("/admin/json-assets?section=mailbox_pool&q=changed@example.test")
        self.assertIn("changed@example.test", found.text)
        self.assertIn(f"/mailboxes/{mailbox}/delete", found.text)
        self.assertEqual(self.client.post(f"/admin/json-assets/mailboxes/{mailbox}/delete").status_code, 200)
        empty = self.client.get("/admin/json-assets?section=mailbox_pool&q=changed@example.test")
        self.assertIn("共 0 条", empty.text)

if __name__ == "__main__":
    unittest.main()
