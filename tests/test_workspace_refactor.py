from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select

from app.models import (
    Account, AgentCodeAllocation, AgentLevel, AgentOrder, AgentOrderItem, AgentWallet,
    CardProduct, CredentialAsset, CredentialDeliveryRecord, ProvisioningJob,
    ProvisioningJobEvent, ProvisioningMailbox, RedemptionCode, Setting, WarrantyTicket,
)
from app.routes import agent_portal, user
from app.services.encryption import encryption_service
from app.services.production_config import CONFIG_KEY
from app.services.settings import settings_service
from app.utils.time_utils import get_now
from tests import test_admin_json_assets


class WorkspaceRefactorTests(unittest.TestCase):
    def setUp(self):
        settings_service.clear_cache()
        self.fixture = test_admin_json_assets.AdminJsonAssetsTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        self.Session = self.fixture.Session
        self.client.app.include_router(agent_portal.router)
        self.client.app.include_router(user.router)

    def tearDown(self):
        self.fixture.tearDown()
        settings_service.clear_cache()

    def test_runtime_config_encryption_revision_and_task_snapshot(self):
        initial = self.client.get("/admin/json-assets/runtime-config").json()
        secret = "https://user:private-pass@proxy.example.test:8080"
        data = {**initial["config"], "revision": initial["revision"], "proxy_mode": "static",
            "proxy_url": secret, "max_attempts": 5, "executor": "browser"}
        saved = self.client.post("/admin/json-assets/runtime-config", json=data)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotIn("private-pass", saved.text)
        self.assertIn("proxy_url", saved.json()["configured_secrets"])
        self.assertEqual(self.client.post("/admin/json-assets/runtime-config", json=data).status_code, 422)
        self.client.post("/admin/json-assets/import", json={"content": "config@example.test----https://mail.example.test/code", "batch_id": "CONFIG"})
        with patch("app.register.engine.tick", AsyncMock()):
            created = self.client.post("/admin/json-assets/jobs",
                json={"quantity": 1, "batch_id": "CONFIG", "max_attempts": saved.json()["config"]["max_attempts"]})
        self.assertEqual(created.status_code, 200, created.text)

        async def inspect():
            async with self.Session() as db:
                raw = await db.scalar(select(Setting.value).where(Setting.key == CONFIG_KEY))
                job = await db.scalar(select(ProvisioningJob).join(ProvisioningMailbox).where(ProvisioningMailbox.batch_id == "CONFIG"))
                return raw, job.runtime_config_encrypted, job.max_attempts
        raw, snapshot, attempts = asyncio.run(inspect())
        self.assertNotIn("private-pass", raw)
        self.assertEqual(attempts, 5)
        self.assertEqual(json.loads(encryption_service.decrypt_token(snapshot))["proxy_url"], secret)
        config = saved.json()
        changed = self.client.post("/admin/json-assets/runtime-config", json={**config["config"], "revision": config["revision"], "concurrency": 4})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(asyncio.run(inspect())[1], snapshot)
        self.assertIn("proxy_url", changed.json()["configured_secrets"])
        cleared = self.client.post("/admin/json-assets/runtime-config", json={**changed.json()["config"], "revision": changed.json()["revision"], "proxy_mode": "direct", "clear_proxy_url": True})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertNotIn("proxy_url", cleared.json()["configured_secrets"])

    def test_runtime_config_validation_and_auth(self):
        current = self.client.get("/admin/json-assets/runtime-config").json()
        data = {**current["config"], "revision": current["revision"], "concurrency": 99, "sms_api_key": "private-sms-key"}
        response = self.client.post("/admin/json-assets/runtime-config", json=data)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("private-sms-key", response.text)
        self.assertEqual(self.client.get("/admin/json-assets/runtime-config").json()["revision"], current["revision"])
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/admin/json-assets/runtime-config").status_code, 401)
        self.assertEqual(self.client.post("/admin/json-assets/jobs/bulk", json={"ids": [1], "action": "delete"}).status_code, 401)

    def test_existing_database_gets_nullable_config_snapshot_idempotently(self):
        from app.db_migrations import run_auto_migration

        database_path = Path(self.fixture.tmp.name) / "admin-json-assets.sqlite3"
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute("ALTER TABLE provisioning_jobs DROP COLUMN runtime_config_encrypted")
            connection.commit()
        with patch("app.db_migrations.get_db_path", return_value=database_path):
            run_auto_migration()
            run_auto_migration()
        with closing(sqlite3.connect(database_path)) as connection:
            columns = connection.execute("PRAGMA table_info(provisioning_jobs)").fetchall()
            self.assertEqual(sum(row[1] == "runtime_config_encrypted" for row in columns), 1)
            self.assertEqual(connection.execute("SELECT id, runtime_config_encrypted FROM provisioning_jobs ORDER BY id").fetchall(), [(1, None), (2, None)])

    def test_bulk_job_delete_is_atomic_and_preserves_inventory_sources(self):
        response = self.client.post("/admin/json-assets/jobs/bulk", json={"ids": [1, 2], "action": "delete"})
        self.assertEqual(response.status_code, 409)

        async def counts():
            async with self.Session() as db:
                return await db.scalar(select(func.count()).select_from(ProvisioningJob)), await db.scalar(select(func.count()).select_from(ProvisioningJobEvent))
        self.assertEqual(asyncio.run(counts()), (2, 2))
        deleted = self.client.post("/admin/json-assets/jobs/1/delete")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(asyncio.run(counts()), (1, 1))
        async def mailbox():
            async with self.Session() as db:
                return (await db.get(ProvisioningMailbox, 1)).status
        self.assertEqual(asyncio.run(mailbox()), "pending")
        self.assertEqual(self.client.post("/admin/json-assets/jobs/2/delete").status_code, 409)

    def test_mailbox_bulk_edit_and_delete(self):
        self.client.post("/admin/json-assets/import", json={"content": "bulk1@example.test----https://mx.example.test/1\nbulk2@example.test----https://mx.example.test/2", "batch_id": "BULK"})
        result = self.client.post("/admin/json-assets/mailboxes/bulk", json={"ids": [3, 4], "action": "quarantined"})
        self.assertEqual(result.status_code, 200, result.text)
        result = self.client.post("/admin/json-assets/mailboxes/3", json={"batch_id": "EDITED", "email": "edited@example.test", "status": "pending"})
        self.assertEqual(result.status_code, 200, result.text)
        html = self.client.get("/admin/json-assets?section=mailbox_pool&q=EDITED").text
        self.assertIn("edited@example.test", html)
        self.assertEqual(html.count('id="mailboxEditBody"'), 1)
        result = self.client.post("/admin/json-assets/mailboxes/bulk", json={"ids": [3, 4], "action": "delete"})
        self.assertEqual(result.status_code, 200, result.text)

    def test_navigation_and_supply_channels_are_reachable(self):
        html = self.client.get("/admin/json-assets").text
        nav = re.search(r'<nav class="sidebar-nav".*?</nav>', html, re.S).group()
        self.assertEqual(nav.count("<a "), 7)
        for label in ("工作区", "邮箱池", "账号中心", "商品与卡密", "交易管理", "会员运营", "系统设置"):
            self.assertIn(label, nav)
        for path in ("/admin/settings", "/admin/deliveries", "/admin/support"):
            result = self.client.get(path)
            self.assertEqual(result.status_code, 200, result.text[:400])
        settings_html = self.client.get("/admin/settings").text
        self.assertIn('id="settings-runtime"', settings_html)
        self.assertIn("SMS 接码", settings_html)
        self.assertNotIn('id="autoKickSubs"', settings_html)
        self.assertNotIn('id="seatTemplateForm"', settings_html)

    def test_public_redeem_restores_original_seat_overview(self):
        with patch("app.services.team.TeamService.get_public_seat_overview", new_callable=AsyncMock) as inventory:
            inventory.return_value = {
                "available_seats": 7, "standard_available_seats": 5,
                "premium_available_seats": 2, "groups": [], "code_activity": [],
            }
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200, response.text[:300])
        inventory.assert_awaited_once()
        self.assertIn('data-seat-standard-available>5<', response.text)
        self.assertIn('data-seat-premium-available>2<', response.text)
        self.assertIn('class="redeem-page split-screen"', response.text)
        for removed in ("redeem-workspace.css", "/static/css/workspace.css", "/static/console/"):
            self.assertNotIn(removed, response.text)
        for preserved in ('id="verifyForm"', 'id="code"', 'id="email"', 'id="warrantyForm"'):
            self.assertIn(preserved, response.text)

    async def seed_commerce(self):
        async with self.Session() as db:
            for identifier in (2, 3):
                db.add(Account(id=identifier, username=f"agent-{identifier}", email=f"agent-{identifier}@example.test", password_hash="unused", role="agent", status="active", session_version=1))
                db.add(AgentWallet(agent_id=identifier, balance=10000))
            db.add(AgentLevel(rank=0, name="普通代理", discount_bps=10000, recharge_threshold=0, consumption_threshold=0, enabled=True))
            product = CardProduct(sku="WORKSPACE", name="测试商品", standard_price=1000, status="active")
            db.add(product)
            await db.flush()
            for agent_id in (2, 3):
                order = AgentOrder(agent_id=agent_id, idempotency_key=f"order-{agent_id}", total_amount=1000, status="paid")
                db.add(order)
                await db.flush()
                item = AgentOrderItem(order_id=order.id, product_id=product.id, quantity=1, unit_price=1000, line_total=1000)
                code = RedemptionCode(code=f"OWNED-CODE-{agent_id}", product_id=product.id, status="unused", delivery_mode_snapshot="json")
                db.add_all([item, code])
                await db.flush()
                db.add(AgentCodeAllocation(agent_id=agent_id, order_item_id=item.id, redemption_code_id=code.id))
                asset = CredentialAsset(asset_uuid=f"asset-{agent_id}", email_normalized=f"asset-{agent_id}@example.test", payload_encrypted="unused", payload_fingerprint=f"asset-fp-{agent_id}", status="delivered")
                db.add(asset)
                await db.flush()
                db.add(CredentialDeliveryRecord(redemption_code_id=code.id, asset_id=asset.id, order_id=order.id, delivery_token_hash=f"hash-{agent_id}", delivery_token_expires_at=get_now(), status="delivered"))
            await db.commit()

    def test_agent_support_ownership_dedup_and_admin_reply(self):
        asyncio.run(self.seed_commerce())
        from app.dependencies.auth import require_agent
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 2, "role": "agent"}
        for payload in ({"order_id": 2, "reason": "外部订单"}, {"order_id": 1, "code": "OWNED-CODE-3", "reason": "其他代理卡密"}):
            self.assertEqual(self.client.post("/agent/support", json=payload).status_code, 404)
        payload = {"order_id": 1, "code": "OWNED-CODE-2", "reason": "文件无法使用"}
        created = self.client.post("/agent/support", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        ticket_id = created.json()["ticket_id"]
        self.assertEqual(self.client.post("/agent/support", json=payload).json()["ticket_id"], ticket_id)
        handled = self.client.post(f"/admin/support/{ticket_id}", json={"status": "waiting_user", "resolution": "请补充错误信息", "expected_status": "pending"})
        self.assertEqual(handled.status_code, 200, handled.text)
        listing = self.client.get("/agent/support")
        self.assertEqual(listing.status_code, 200, listing.text[:500])
        self.assertIn("请补充错误信息", listing.text)
        replied = self.client.post(f"/agent/support/{ticket_id}/reply", json={"reason": "下载后提示格式错误"})
        self.assertEqual(replied.status_code, 200, replied.text)
        self.client.app.dependency_overrides[require_agent] = lambda: {"principal_id": 3, "role": "agent"}
        self.assertNotIn("文件无法使用", self.client.get("/agent/support").text)
        self.assertEqual(self.client.post(f"/agent/support/{ticket_id}/reply", json={"reason": "越权"}).status_code, 404)
        deliveries = self.client.get("/admin/deliveries?mode=json&q=asset-2")
        self.assertEqual(deliveries.status_code, 200, deliveries.text[:400])
        self.assertIn("OWNED-CODE-2", deliveries.text)
        self.assertNotIn("OWNED-CODE-3", deliveries.text)

    def test_support_rejects_stale_same_status_update_and_terminal_edits(self):
        async def seed_ticket():
            async with self.Session() as db:
                ticket = WarrantyTicket(status="reviewing", reason="文件问题")
                db.add(ticket)
                await db.commit()
                return ticket.id, ticket.updated_at.isoformat()
        ticket_id, timestamp = asyncio.run(seed_ticket())
        payload = {"status": "reviewing", "resolution": "处理中", "expected_status": "reviewing", "expected_updated_at": timestamp}
        saved = self.client.post(f"/admin/support/{ticket_id}", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        stale = self.client.post(f"/admin/support/{ticket_id}", json={**payload, "resolution": "过期窗口的修改"})
        self.assertEqual(stale.status_code, 409)
        closed = self.client.post(f"/admin/support/{ticket_id}", json={"status": "closed", "resolution": "处理完成", "expected_status": "reviewing"})
        self.assertEqual(closed.status_code, 200, closed.text)
        repeated = self.client.post(f"/admin/support/{ticket_id}", json={"status": "reviewing", "resolution": "重复处理"})
        self.assertEqual(repeated.status_code, 409)


if __name__ == "__main__":
    unittest.main()
