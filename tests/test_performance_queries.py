"""Focused query budgets, availability pagination and additive-index checks."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import event, select

import test_public_seat_overview as fixtures
from app.db_migrations import _ensure_multi_account_warranty_schema
from app.models import OperationLog, RedemptionCode, Team, TeamSeatPool, WarrantyBinding, WarrantyOperation
from app.routes import admin_task_history as history
from app.services import team_auto_sync, team_live_sync
from app.services.scheduler_observability import observed_job
from app.services.team import TeamService
from app.utils.time_utils import get_now


class QueryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PublicSeatOverviewTests.asyncSetUp
    asyncTearDown = fixtures.PublicSeatOverviewTests.asyncTearDown

    async def list_history(self, db, **options):
        args = dict(q="", type="", status="", from_date="", to_date="", page=1, page_size=25,
                    db=db, principal={"role": "super_admin", "principal_id": 1})
        args.update(options)
        return json.loads((await history.history(**args)).body)

    async def seed_warranties(self, count=100):
        async with self.Session() as db:
            for index in range(1, count + 1):
                db.add(RedemptionCode(id=index, code=f"SYNTHETIC-HISTORY-{index}", warranty_close_reason="fixture close"))
                db.add(WarrantyOperation(
                    id=f"{index:032x}", card_id=index, nonce=f"nonce-{index}", token_hash=f"{index:064x}",
                    token_encrypted="synthetic", card_version=1, status="completed", stage="completed",
                    kind=("add", "replace", "close")[(index - 1) % 3],
                    email=f"member-{index}@example.test", finished_at=get_now()))
                db.add(WarrantyBinding(card_id=index, slot_no=1, email=f"historic-{index}@example.test",
                                       state="removed", seat_type="premium"))
            await db.commit()

    async def test_task_pages_have_bounded_sql_and_keep_removed_binding_history(self):
        await self.seed_warranties()
        counts = []
        statements = []

        def count(*args):
            statements.append(args[2])

        event.listen(self.engine.sync_engine, "before_cursor_execute", count)
        try:
            for size in (25, 100):
                statements.clear()
                async with self.Session() as db:
                    data = await self.list_history(db, type="warranty", page_size=size)
                counts.append(len(statements))
                self.assertEqual(data["total"], 100)
                self.assertEqual(len(data["items"]), size)
                self.assertEqual(len({row["key"] for row in data["items"]}), size)
                closed = [row for row in data["items"] if row["operation_kind"] == "close"]
                self.assertTrue(closed)
                self.assertTrue(all(any("historic-" in value for value in row["emails"]) for row in closed))
                self.assertLessEqual(len(statements), 8)
            self.assertEqual(counts[0], counts[1])
            print(json.dumps({"metric": "task_history_sql_count", "rows": [25, 100], "sql_count": counts}))
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", count)

    async def test_cleanup_types_search_legacy_filter_and_event_labels(self):
        await self.seed_warranties(3)
        async with self.Session() as db:
            for index, action in enumerate((
                "system.member.unauthorized_auto_kick", "system.member.warranty_auto_kick", "auth.login"), 1):
                db.add(OperationLog(id=index, request_id=f"request-{index}", source="system",
                                    action=action, category="member", result="success",
                                    message="synthetic cleanup", target_label="cleanup@example.test",
                                    details_json=json.dumps({"kicked": 2, "password": "NEVER-RETURN"})))
            await db.commit()
            for subtype, expected in (("redemption", "add"), ("replacement", "replace"), ("cleanup", "close")):
                data = await self.list_history(db, type=subtype)
                self.assertEqual([row["operation_kind"] for row in data["items"]], [expected])
            self.assertEqual((await self.list_history(db, type="warranty"))["total"], 3)
            self.assertEqual((await self.list_history(db, q="historic-3@example.test"))["total"], 1)
            for subtype in ("security_cleanup", "expiry_cleanup"):
                data = await self.list_history(db, type=subtype)
                self.assertEqual(data["total"], 1)
                detail = await history.task_detail(db, "audit", data["items"][0]["id"])
                self.assertEqual(detail["actions"], [])
                self.assertEqual(detail["summary_details"]["kicked"], "2")
                self.assertNotIn("NEVER-RETURN", json.dumps(detail))
            with self.assertRaises(HTTPException):
                await history.task_detail(db, "audit", "3")
            with self.assertRaises(HTTPException):
                await history.task_detail(db, "audit", "9" * 100)
        for kind in ("seat_prepared", "invite_missing_reinviting", "automatic_retry_scheduled",
                     "refunded_without_redemption", "admin_usage_refund"):
            self.assertIn(kind, history.WARRANTY_EVENT_LABELS)

    async def test_summary_revision_changes_only_with_summary_state(self):
        stamp = get_now()
        initial = history.base("warranty", "1", "cleanup", "failed", stamp, message="first")
        same = history.base("warranty", "1", "cleanup", "failed", stamp, message="first")
        changed = history.base("warranty", "1", "cleanup", "failed", stamp, message="second")
        self.assertEqual(initial["summary_revision"], same["summary_revision"])
        self.assertNotEqual(initial["summary_revision"], changed["summary_revision"])

    async def test_available_filter_counter_and_pagination_use_same_policy(self):
        service = TeamService()
        async with self.Session() as db:
            for index in range(1, 12):
                options = dict(id=index, email=f"owner-{index}@example.test", account_id=f"workspace-{index}",
                               access_token_encrypted="synthetic", status="active", pool_type="normal",
                               current_members=1, max_members=4, expires_at=get_now() + timedelta(days=1))
                if index == 3:
                    options["redemption_enabled"] = False
                elif index == 4:
                    options["status"] = "error"
                elif index == 5:
                    options["expires_at"] = get_now() - timedelta(days=1)
                elif index == 6:
                    options.update(standard_seat_limit_source="manual", standard_seat_limit=0)
                elif index == 7:
                    options["remote_seat_capacity"] = json.dumps({"default": {
                        "paid": 4, "joined": 1, "pending_invites": 3, "occupied": 4,
                        "available": 0, "operational_available": 0}})
                elif index == 8:
                    options["identity_status"] = "invalid"
                elif index == 9:
                    options["status"] = "deleted"
                elif index == 10:
                    options["pool_type"] = "welfare"
                elif index == 11:
                    options.update(current_members=4, status="full")
                db.add(Team(**options))
            db.add(TeamSeatPool(team_id=11, seat_type="premium", provider_seat_type="prolite",
                                enabled=True, manual_limit=3, remote_member_count=1,
                                reserved_count=0, limit_source="manual"))
            await db.commit()
            self.assertEqual(set(await service.available_team_ids(db, pool_type="normal", seat_type="standard")), {1, 2})
            self.assertEqual(set(await service.available_team_ids(db, pool_type="normal", seat_type="premium")), {11})
            expected = {1, 2, 11}
            stats = await service.get_stats(db, pool_type="normal")
            self.assertEqual(stats["available"], len(expected))
            rows = []
            for page in range(1, 4):
                response = await service.get_all_teams(db, page=page, per_page=1, pool_type="normal", availability="any")
                self.assertTrue(response["success"], response)
                self.assertEqual(response["total"], len(expected))
                rows.extend(response["teams"])
            self.assertEqual({row["id"] for row in rows}, expected)
            self.assertEqual(len(rows), len(expected))
            searched = await service.get_all_teams(db, pool_type="normal", availability="any", search="owner-11")
            self.assertEqual([row["id"] for row in searched["teams"]], [11])


class ReadOnlyStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_file_is_read_without_starting_sync_and_handles_invalid_data(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "synthetic.db"
            path = Path(directory) / ".team-seat-sync-result.json"
            with patch.object(team_live_sync, "database_path", return_value=db), \
                    patch.object(team_auto_sync, "_run_worker", AsyncMock()) as worker:
                for payload in (None, "[]", "null", "not-json"):
                    if payload is not None:
                        path.write_text(payload)
                    self.assertFalse((await team_auto_sync.latest_status())["available"])
                path.write_text(json.dumps({"checked_at": "2026-09-20T10:00:00+08:00", "total": 2,
                                            "results": [{"status": "synced"}, {"status": "failed"}]}))
                value = await team_auto_sync.latest_status()
                self.assertEqual((value["total"], value["failed"], value["available"]), (2, 1, True))
                worker.assert_not_called()

    async def test_scheduler_wrapper_preserves_result_error_and_cancellation(self):
        callback = AsyncMock(return_value={"processed": 2})
        self.assertEqual(await observed_job("synthetic", callback, interval_seconds=1)(), {"processed": 2})
        callback.assert_awaited_once()
        with self.assertRaises(ValueError), self.assertLogs("app.performance.scheduler", level="WARNING") as logs:
            await observed_job("synthetic", AsyncMock(side_effect=ValueError("private-message")), interval_seconds=1)()
        self.assertIn("job_id=synthetic phase=failed", logs.output[0])
        self.assertNotIn("private-message", logs.output[0])
        with self.assertRaises(asyncio.CancelledError):
            await observed_job("synthetic", AsyncMock(side_effect=asyncio.CancelledError), interval_seconds=1)()


class IndexTests(unittest.TestCase):
    def test_additive_indexes_are_idempotent_and_used_without_losing_rows(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE redemption_codes (id INTEGER PRIMARY KEY, code TEXT);
                CREATE TABLE warranty_bindings (id INTEGER PRIMARY KEY, card_id INTEGER, state TEXT);
                CREATE TABLE warranty_operations (id TEXT PRIMARY KEY, card_id INTEGER, created_at TEXT);
                CREATE TABLE warranty_events (id INTEGER PRIMARY KEY, operation_id TEXT,
                    card_id INTEGER, kind TEXT, detail_json TEXT, created_at TEXT);
                INSERT INTO redemption_codes VALUES (1,'SYNTHETIC');
                INSERT INTO warranty_bindings VALUES (1,1,'removed');
                INSERT INTO warranty_operations VALUES ('operation',1,'2026-09-20');
                INSERT INTO warranty_events VALUES (1,'operation',1,'historical','{}','2026-09-20');
            """)
            for _ in range(2):
                _ensure_multi_account_warranty_schema(db.cursor(), [])
            self.assertEqual(db.execute("SELECT id,card_id,state FROM warranty_bindings").fetchall(), [(1, 1, "removed")])
            for query, index in (
                ("SELECT * FROM warranty_bindings WHERE card_id=1", "idx_warranty_binding_card_history"),
                ("SELECT * FROM warranty_operations WHERE card_id=1 ORDER BY created_at", "idx_warranty_operation_card_history"),
                ("SELECT * FROM warranty_events WHERE operation_id='operation' ORDER BY id DESC", "idx_warranty_event_operation_id"),
            ):
                plan = str(db.execute("EXPLAIN QUERY PLAN " + query).fetchall())
                self.assertIn(index, plan)


if __name__ == "__main__":
    unittest.main()
