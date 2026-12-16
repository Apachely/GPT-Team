"""操作日志后端、脱敏、迁移和 ASGI 行为测试。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import Base
from app.db_migrations import run_auto_migration
from app.dependencies.auth import require_admin, require_session_admin
from app.main import app as main_app
from app.middleware.audit import AuditMiddleware
from app.models import OperationLog, Setting
from app.routes.operation_logs import _detail as operation_log_detail, _summary as operation_log_summary
from app.services.audit import (
    ADMIN_WRITE_ACTIONS,
    SENSITIVE_ACTIONS,
    AuditService,
    OperationLogRecord,
    audit_service,
    audit_system_task,
    begin_request_context,
    end_request_context,
    mark_auth_denied,
    resolve_action,
    resolve_route_template,
    set_api_key_actor,
    set_session_actor,
)
from app.services.settings import settings_service
from app.utils.redaction import fingerprint, mask, redact, serialize_details
from app.utils.time_utils import get_now


class OperationLogSchemaMigrationTests(unittest.TestCase):
    def test_model_has_all_fields_and_no_business_foreign_keys(self):
        expected = {
            "id", "created_at", "request_id", "parent_request_id", "source",
            "actor_type", "actor_id", "actor_name", "auth_method", "session_fingerprint",
            "ip", "peer_ip", "user_agent", "method", "path", "route_name", "action",
            "category", "target_type", "target_id", "target_label", "result", "http_status",
            "duration_ms", "error_code", "message", "details_json",
        }
        self.assertEqual(set(OperationLog.__table__.columns.keys()), expected)
        self.assertEqual(list(OperationLog.__table__.foreign_keys), [])

    def test_migration_is_idempotent_and_indexes_are_present(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "audit.db"
            engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
            Base.metadata.create_all(engine)
            engine.dispose()
            with patch.object(settings, "database_url", f"sqlite+aiosqlite:///{path}"):
                run_auto_migration()
                conn = sqlite3.connect(path)
                try:
                    first = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type IN ('table','index') "
                        "AND (name = 'operation_logs' OR name LIKE 'idx_operation_logs_%') "
                        "ORDER BY name"
                    ).fetchall()
                finally:
                    conn.close()
                run_auto_migration()
                conn = sqlite3.connect(path)
                try:
                    second = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type IN ('table','index') "
                        "AND (name = 'operation_logs' OR name LIKE 'idx_operation_logs_%') "
                        "ORDER BY name"
                    ).fetchall()
                    self.assertEqual(conn.execute(
                        "SELECT value FROM settings WHERE key='audit_retention_days'"
                    ).fetchone()[0], "30")
                finally:
                    conn.close()
            self.assertEqual(first, second)
            self.assertGreaterEqual(len(first), 10)

    def test_retention_setting_default_is_30(self):
        self.assertEqual(settings.audit_retention_days, 30)


class RedactionTests(unittest.TestCase):
    def test_recursive_redaction_never_keeps_sensitive_values(self):
        secret = "super-secret-password"
        data = {
            "password": secret,
            "nested": {"api_key": "sk-live-key", "OAuthToken": "oauth-value"},
            "headers": {"Authorization": "Bearer abc.def.ghi", "Cookie": "sid=secret"},
            "proxy": "https://proxy-user:proxy-password@example.test:8443/path?q=secret",
            "code": "ABCD-EFGH-IJKL",
            "base64": "U2Vuc2l0aXZlIFRva2VuIFZhbHVlIDEyMzQ1Njc4OTA=",
            "url": "https://example.test/path?token=secret&x=public",
        }
        encoded = json.dumps(redact(data), ensure_ascii=False)
        for value in (secret, "sk-live-key", "oauth-value", "abc.def.ghi", "sid=secret", "proxy-password", "ABCD-EFGH-IJKL"):
            self.assertNotIn(value, encoded)
        self.assertIn("redacted", encoded)

    def test_hmac_fingerprint_and_mask_are_stable_without_original(self):
        self.assertEqual(fingerprint("same"), fingerprint("same"))
        self.assertNotEqual(fingerprint("same"), fingerprint("other"))
        self.assertNotIn("secret", mask("secret"))
        self.assertLessEqual(len(serialize_details({"x": "a" * 100000}, max_length=256)), 256)
        json.loads(serialize_details({"x": "a" * 100000}, max_length=256))


class AuditServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = AuditService(queue_size=2)

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.engine.dispose()

    async def test_writer_flushes_and_write_failure_is_best_effort(self):
        with patch("app.services.audit.AsyncSessionLocal", self.Session):
            await self.service.start_writer()
            self.assertTrue(self.service.enqueue(OperationLogRecord(
                request_id="r1", action="test.action", category="test", result="success",
                details={"password": "never"},
            )))
            self.assertTrue(await self.service.flush())
            async with self.Session() as session:
                row = (await session.execute(select(OperationLog))).scalar_one()
                self.assertEqual(row.request_id, "r1")
                self.assertNotIn("never", row.details_json or "")

            with patch.object(self.service, "_write_one", AsyncMock(side_effect=RuntimeError("db down"))):
                self.assertTrue(self.service.enqueue(OperationLogRecord(
                    request_id="r2", action="test.failure", category="test", result="error"
                )))
                self.assertTrue(await self.service.flush())
            self.assertEqual(self.service.dropped_count, 0)

    async def test_bounded_queue_drops_without_blocking(self):
        self.service._accepting = True
        self.service._queue = asyncio.Queue(maxsize=1)
        self.service._writer_task = asyncio.current_task()
        self.assertTrue(self.service.enqueue(OperationLogRecord(
            request_id="r1", action="x", category="x", result="success"
        )))
        self.assertFalse(self.service.enqueue(OperationLogRecord(
            request_id="r2", action="x", category="x", result="success"
        )))
        self.assertEqual(self.service.dropped_count, 1)
        self.service._accepting = False
        self.service._queue.get_nowait()
        self.service._queue.task_done()
        self.service._writer_task = None

    async def test_query_pagination_detail_and_retention_cleanup(self):
        async with self.Session() as session:
            old = get_now() - timedelta(days=181)
            for i in range(5):
                session.add(OperationLog(
                    created_at=old if i == 0 else get_now(), request_id=f"r{i}", action="team.update",
                    category="team", result="success", actor_type="admin", target_id=str(i),
                ))
            await session.commit()
            data = await self.service.query_logs(session, page=2, per_page=2, action="team.update")
            self.assertEqual(data["total"], 5)
            self.assertEqual(len(data["items"]), 2)
            self.assertEqual(data["total_pages"], 3)
            self.assertIsNotNone(await self.service.get_log(session, data["items"][0].id))
            self.assertEqual(await self.service.cleanup_retention(session, retention_days=180, batch_size=1), 1)
            self.assertEqual((await session.execute(select(OperationLog))).scalars().all().__len__(), 4)

    async def test_business_view_hides_system_tasks_by_default(self):
        async with self.Session() as session:
            session.add_all([
                OperationLog(
                    request_id="admin-action",
                    action="team.import",
                    category="team",
                    result="success",
                    source="web",
                    actor_type="admin",
                ),
                OperationLog(
                    request_id="system-action",
                    action="system.team.periodic_sync",
                    category="system_task",
                    result="success",
                    source="system",
                    actor_type="system",
                ),
            ])
            await session.commit()

            business = await self.service.query_logs(session, include_system=False)
            complete = await self.service.query_logs(session, include_system=True)

            self.assertEqual([row.action for row in business["items"]], ["team.import"])
            self.assertEqual(complete["total"], 2)


class AuditMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = AuditService()
        await self.service.start_writer()
        self.patch_session = patch("app.middleware.audit.audit_service", self.service)
        self.patch_session.start()
        self.patch_session_db = patch("app.services.audit.AsyncSessionLocal", self.Session)
        self.patch_session_db.start()

    async def asyncTearDown(self):
        await self.service.shutdown()
        self.patch_session.stop()
        self.patch_session_db.stop()
        await self.engine.dispose()

    async def _call(self, app, method="POST", path="/admin/teams/7/update", headers=None, path_params=None):
        response_start = []
        response_body = []
        request_messages = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            return request_messages.pop(0) if request_messages else {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.append(message)
            else:
                response_body.append(message)

        scope = {
            "type": "http", "method": method, "path": path, "raw_path": path.encode(),
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            "client": ("127.0.0.1", 5000), "query_string": b"",
            "route": SimpleNamespace(path=resolve_route_template(method, path), name="test_route"),
            "path_params": path_params or {},
        }
        await AuditMiddleware(app)(scope, receive, send)
        await self.service.flush()
        return response_start[0], response_body

    async def test_request_id_status_200_422_500_and_streaming_completion(self):
        async def endpoint(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"one", "more_body": True})
            await send({"type": "http.response.body", "body": b"two", "more_body": False})

        start, body = await self._call(endpoint, headers={"x-request-id": "provided-1"})
        self.assertIn((b"x-request-id", b"provided-1"), start["headers"])
        self.assertFalse(body[-1].get("more_body"))
        async with self.Session() as session:
            row = (await session.execute(select(OperationLog))).scalar_one()
            self.assertEqual(row.http_status, 200)
            self.assertEqual(row.result, "success")
            self.assertEqual(row.details_json, '{"response_complete":true}')

        for status_code, result in ((422, "failure"), (500, "error")):
            async def status_app(scope, receive, send, code=status_code):
                await send({"type": "http.response.start", "status": code, "headers": []})
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            await self._call(status_app)
            async with self.Session() as session:
                rows = (await session.execute(select(OperationLog).order_by(OperationLog.id))).scalars().all()
                self.assertEqual(rows[-1].result, result)

    async def test_business_exception_does_not_escape_and_is_audited(self):
        async def broken(scope, receive, send):
            raise RuntimeError("business failure")
        start, _ = await self._call(broken)
        self.assertEqual(start["status"], 500)
        async with self.Session() as session:
            row = (await session.execute(select(OperationLog))).scalar_one()
            self.assertEqual(row.http_status, 500)
            self.assertEqual(row.error_code, "RuntimeError")

    async def test_denied_request_keeps_attempted_operation_and_reason(self):
        async def denied(scope, receive, send):
            mark_auth_denied()
            await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
            await send({
                "type": "http.response.body",
                "body": '{"detail":{"code":"team_status_scope_required","message":"缺少 team.status 权限"}}'.encode("utf-8"),
                "more_body": False,
            })

        await self._call(
            denied,
            method="GET",
            path="/admin/teams/15/info",
            path_params={"team_id": "15"},
        )
        async with self.Session() as session:
            row = (await session.execute(select(OperationLog))).scalar_one()
            details = json.loads(row.details_json)
            self.assertEqual(row.action, "auth.access.denied")
            self.assertEqual(row.http_status, 403)
            self.assertEqual(row.error_code, "team_status_scope_required")
            self.assertEqual(details["requested_target_label"], "Team #15")
            self.assertEqual(details["requested_action"], "team.info.read")
            self.assertEqual(details["denial_detail"], "缺少 team.status 权限")


class AuditMappingAndActorTests(unittest.TestCase):
    def test_all_admin_writes_have_stable_actions_and_sensitive_reads_are_covered(self):
        self.assertGreaterEqual(len(ADMIN_WRITE_ACTIONS), 38)
        for key, value in ADMIN_WRITE_ACTIONS.items():
            self.assertTrue(value[0])
            self.assertNotIn(" ", value[0])
            self.assertTrue(resolve_action(*key)[0])
        for key in (
            ("GET", "/admin/teams/{team_id}/info"),
            ("GET", "/admin/teams/{team_id}/export-json"),
            ("GET", "/admin/codes/export"),
            ("GET", "/api/teams/{team_id}/refresh"),
        ):
            self.assertIn(key, SENSITIVE_ACTIONS)
        self.assertEqual(resolve_action("GET", "/v1/teams")[0], "team.status.list")
        allocation_refund_path = resolve_route_template(
            "POST", "/admin/agent-orders/12/allocations/34/refund",
        )
        self.assertEqual(
            resolve_action("POST", allocation_refund_path)[0],
            "agent_order.allocation.refund",
        )
        self.assertEqual(resolve_action("GET", "/card-products/{product_id}")[0], "card_product.read")

    def test_denied_log_summary_explains_source_and_attempted_operation(self):
        log = OperationLog(
            action="auth.access.denied",
            category="authentication",
            result="denied",
            actor_type="anonymous",
            ip="203.0.113.8",
            http_status=401,
            path="/v1/teams",
            message="认证或授权被拒绝",
            details_json=json.dumps({
                "requested_action": "admin.write.get.v1.teams",
                "request_path": "/v1/teams",
                "denial_detail": "缺少 X-Admin-API-Key",
            }),
        )
        summary = operation_log_summary(log)
        self.assertIn("读取 Team 状态列表", summary["denial_summary"])
        self.assertIn("缺少 X-Admin-API-Key", summary["denial_summary"])
        self.assertEqual(summary["actor_display"], "匿名请求 · 203.0.113.8")

        legacy_product = OperationLog(
            action="auth.access.denied",
            category="authentication",
            result="denied",
            actor_type="agent",
            ip="203.0.113.9",
            http_status=403,
            path="/card-products/{product_id}",
            message="认证或授权被拒绝",
        )
        product_summary = operation_log_summary(legacy_product)
        self.assertIn("查看商品配置", product_summary["denial_summary"])

        agent_redirect = OperationLog(
            action="auth.access.denied",
            category="authentication",
            result="denied",
            actor_type="anonymous",
            ip="203.0.113.10",
            http_status=307,
            path="/agent",
            message="认证或授权被拒绝",
            details_json=json.dumps({
                "requested_action": "admin.write.get.agent",
                "request_path": "/agent",
            }),
        )
        redirect_summary = operation_log_summary(agent_redirect)
        self.assertEqual(redirect_summary["action_label"], "未登录访问会员后台")
        self.assertEqual(redirect_summary["result_label"], "已跳转")
        self.assertEqual(redirect_summary["target_display"], "会员后台")
        self.assertEqual(redirect_summary["message"], "未登录，已正常跳转至会员登录页")
        self.assertIn("访问会员后台", redirect_summary["denial_summary"])
        self.assertIn("已正常跳转至会员登录页", redirect_summary["denial_summary"])

        imported = OperationLog(
            action="team.import.api.execute",
            category="team",
            result="success",
            actor_type="system",
            source="system",
            details_json=json.dumps({
                "team_refs": [{
                    "team_id": 15,
                    "account_id": "acct-15",
                    "team_name": "Workspace 15",
                    "outcome": "overwritten",
                }],
            }),
        )
        import_summary = operation_log_summary(imported)
        self.assertIn("覆盖 Team #15", import_summary["operation_summary"])

    def test_session_and_api_key_actor(self):
        token = begin_request_context("actor-request")
        try:
            set_session_actor({"username": "admin", "is_admin": True})
            from app.services.audit import get_audit_context
            self.assertEqual(get_audit_context().actor.auth_method, "session")
            set_api_key_actor("raw-api-key")
            actor = get_audit_context().actor
            self.assertEqual(actor.auth_method, "api_key")
            self.assertNotEqual(actor.actor_id, "raw-api-key")
            self.assertNotIn("raw-api-key", actor.actor_id)
        finally:
            end_request_context(token)


class OperationLogBusinessUiTests(unittest.TestCase):
    def test_detail_redacts_credentials_from_legacy_stored_logs(self):
        log = OperationLog(
            action="code.update",
            category="code",
            result="success",
            target_type="redemption_code",
            target_label="ABCD-EFGH-IJKL",
            message="兑换码 ABCD-EFGH-IJKL 已更新",
            details_json=json.dumps({"email": "full@example.test", "code": "ABCD-EFGH-IJKL"}),
        )

        detail = operation_log_detail(log)

        self.assertEqual(detail["target_label"], "ABCD…IJKL")
        self.assertEqual(detail["action_label"], "编辑兑换码")
        self.assertNotIn("ABCD-EFGH-IJKL", json.dumps(detail, ensure_ascii=False))
        self.assertIn("redacted", detail["details"]["code"])

    def test_template_uses_business_filters_and_hides_internal_fields(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / "app/templates/admin/operation_logs/index.html").read_text(encoding="utf-8")
        self.assertIn("操作记录", template)
        self.assertIn("全部业务", template)
        self.assertIn("全部操作人", template)
        self.assertIn("显示系统自动任务", template)
        self.assertIn("任务", template)
        self.assertIn("操作人", template)
        self.assertNotIn('placeholder="请求路径"', template)
        self.assertNotIn('placeholder="Request ID"', template)
        self.assertNotIn('placeholder="HTTP 状态码"', template)


class OperationLogRouteAccessTests(unittest.TestCase):
    def test_operation_log_api_is_session_only_and_api_key_cannot_read(self):
        client = TestClient(main_app)
        try:
            response = client.get("/admin/operation-logs/api")
            self.assertEqual(response.status_code, 401)
            response = client.get("/admin/operation-logs/api", headers={"X-API-Key": "bad"})
            self.assertEqual(response.status_code, 401)
        finally:
            client.close()


class SystemTaskAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_system_task_helper_records_source_and_action(self):
        service = AuditService()
        with patch("app.services.audit.audit_service", service):
            await service.start_writer()
            with patch("app.services.audit.AsyncSessionLocal") as session_factory:
                # Use a real temporary async database for the writer call.
                engine = create_async_engine("sqlite+aiosqlite:///:memory:")
                sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                session_factory.side_effect = sessions
                async with audit_system_task("system.token.pre_refresh", "system_task") as details:
                    details["refreshed"] = 1
                await service.flush()
                async with sessions() as session:
                    row = (await session.execute(select(OperationLog))).scalar_one()
                    self.assertEqual(row.source, "system")
                    self.assertEqual(row.action, "system.token.pre_refresh")
                    self.assertEqual(json.loads(row.details_json)["refreshed"], 1)
                await engine.dispose()
            await service.shutdown()
