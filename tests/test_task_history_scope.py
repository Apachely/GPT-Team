"""Task-drawer scope is applied before pagination, without deleting audit history."""
from pathlib import Path
import unittest

from sqlalchemy import event

import test_redemption_admin_history as fixtures
from app.models import OperationLog, ProvisioningBatch, WarrantyOperation
from app.register.models import AccountOperation
from app.routes import admin_task_history


class TaskHistoryScopeTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.RedemptionAdminHistoryTests.asyncTearDown
    snapshot = fixtures.RedemptionAdminHistoryTests.snapshot

    async def asyncSetUp(self):
        await fixtures.RedemptionAdminHistoryTests.asyncSetUp(self)
        async with self.Session() as db:
            for index, goal in enumerate(("authorize", "deliver", "future_background"), 2):
                db.add(ProvisioningBatch(id=index, public_id=f"scope-batch-{index}",
                    request_key=f"scope-batch-{index}", request_fingerprint=f"scope-batch-{index}",
                    quantity=0, goal=goal, created_at=self.created))
            for index, operation in enumerate(("liveness", "verify_asset", "add_phone", "future_background")):
                db.add(AccountOperation(operation_uuid=f"scope-{operation}", operation=operation,
                    payload_json='{"account_ids":[]}', status="completed", total=0, created_by=1,
                    idempotency_key=f"scope-operation-{index}", request_fingerprint=f"scope-operation-{index}",
                    created_at=self.created))
            for index, kind in enumerate(("add", "replace", "close"), 1):
                db.add(WarrantyOperation(id=str(index) * 32, card_id=index, nonce=f"scope-warranty-{index}",
                    token_hash=str(index) * 64, token_encrypted="synthetic", card_version=1,
                    kind=kind, status="completed", stage="completed", created_at=self.created,
                    email=f"scope-{kind}@example.test"))
            for index in range(80):
                db.add(OperationLog(request_id=f"scope-audit-{index}", source="system",
                    action="system.member.unauthorized_auto_kick", category="member",
                    result="success", message="synthetic background cleanup", created_at=self.created))
            await db.commit()

    async def get_list(self, **params):
        response = await self.client.get("/admin/json-assets/task-history",
                                         params={"scope": "workbench", **params})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_scope_filters_before_pagination_and_counts_without_mutation(self):
        before = await self.snapshot()
        rows = []
        for page in range(1, 5):
            data = await self.get_list(page=page, page_size=3)
            self.assertEqual(data["total"], 11)
            rows.extend(data["items"])
        self.assertEqual(len(rows), 11)
        self.assertEqual(len({row["key"] for row in rows}), 11)
        self.assertEqual({row["type"] for row in rows},
                         {"register", "authorize", "deliver", "redemption", "replacement", "liveness", "verify_asset"})
        self.assertFalse(any(row["kind"] in {"audit", "repair"} for row in rows))
        self.assertFalse(any(row.get("operation_kind") == "close" for row in rows))
        self.assertEqual(await self.snapshot(), before)

    async def test_three_categories_and_cleared_filter_preserve_scope(self):
        expected = {"registration": 4, "redemption": 5, "liveness": 2}
        for category, count in expected.items():
            data = await self.get_list(type=category)
            self.assertEqual(data["total"], count)
            self.assertTrue(all(row["type"] in admin_task_history.WORKBENCH_TYPES[category]
                                for row in data["items"]))
        self.assertEqual((await self.get_list(type=""))["total"], 11)
        for category in ("cleanup", "security_cleanup", "expiry_cleanup", "repair", "join", "add_phone"):
            self.assertEqual((await self.get_list(type=category))["total"], 0)
        self.assertEqual((await self.get_list(q="scope-close@example.test"))["total"], 0)
        self.assertEqual((await self.get_list(q="scope-replace@example.test"))["total"], 1)
        self.assertEqual((await self.get_list(status="needs_review"))["total"], 1)
        self.assertEqual((await self.get_list(type="redemption", **{"from": "2026-09-09"}))["total"], 0)

    async def test_background_history_and_detail_remain_retrievable(self):
        all_rows = await self.get_list(scope="all", page_size=100)
        self.assertEqual(all_rows["total"], 97)
        self.assertEqual(len([row for row in all_rows["items"] if row["kind"] == "audit"]), 80)
        for suffix in ("warranty/" + "3" * 32, "repair/original-repair", "audit/1"):
            response = await self.client.get("/admin/json-assets/task-history/" + suffix)
            self.assertEqual(response.status_code, 200, response.text)

    async def test_workbench_queries_do_not_read_cleanup_audit_or_repair_tables(self):
        for query in ("", "scope-replace@example.test"):
            statements = []
            def capture(_conn, _cursor, statement, *_args):
                statements.append(statement.lower())
            event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
            try:
                await self.get_list(q=query)
            finally:
                event.remove(self.engine.sync_engine, "before_cursor_execute", capture)
            sql = "\n".join(statements)
            self.assertNotIn("operation_logs", sql)
            self.assertNotIn("refresh_jobs", sql)
            self.assertLessEqual(len(statements), 12)

    async def test_scope_is_validated_and_still_requires_admin(self):
        response = await self.client.get("/admin/json-assets/task-history?scope=anything")
        self.assertEqual(response.status_code, 422)
        from app.dependencies.auth import require_super_admin_session
        self.app.dependency_overrides.pop(require_super_admin_session)
        response = await self.client.get("/admin/json-assets/task-history?scope=workbench")
        self.assertEqual(response.status_code, 401)

    def test_drawer_always_requests_scope_and_only_offers_three_categories(self):
        source = (Path(__file__).resolve().parents[1] /
                  "frontend/src/components/TaskHistoryDrawer.vue").read_text(encoding="utf-8")
        types = source.split("const types = ", 1)[1].split("const states =", 1)[0]
        self.assertIn("scope:'workbench'", source)
        self.assertIn("type:kind.value || ''", source)
        self.assertIn("status:status.value || ''", source)
        self.assertEqual(types.count("value:"), 3)
        for category in admin_task_history.WORKBENCH_TYPES:
            self.assertIn(f"value:'{category}'", types)
        self.assertIn("else clearSelection()", source)
