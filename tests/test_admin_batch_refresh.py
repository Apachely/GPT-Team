import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.responses import JSONResponse, StreamingResponse

from app.routes import admin, api


class _ScalarResult:
    def __init__(self, values):
        self._values = values

    def scalars(self):
        return self

    def all(self):
        return self._values


class _FakeSession:
    def __init__(self, ids):
        self.ids = ids
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _ScalarResult(self.ids)


class _FakeSessionContext:
    def __init__(self, ids):
        self.session = _FakeSession(ids)

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _fake_async_session_local(ids):
    return lambda: _FakeSessionContext(ids)


class AdminBatchRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def _consume(self, response):
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk))
        return [json.loads(line) for line in "".join(chunks).splitlines() if line.strip()]

    async def test_legacy_get_refresh_is_explicitly_rejected(self):
        response = await api.retired_get_refresh(42)
        self.assertIsInstance(response, JSONResponse)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers.get("allow"), "POST")
        self.assertIn("method_not_allowed", response.body.decode("utf-8"))

    async def test_batch_refresh_uses_non_force_sync_like_single_refresh(self):
        calls = []

        async def stub_sync(team_id, db_session, force_refresh=False, reconcile_members=True):
            calls.append((team_id, force_refresh, reconcile_members))
            return {"success": True, "message": f"同步成功 {team_id}", "error": None}

        with patch("app.routes.admin.AsyncSessionLocal", new=_fake_async_session_local([11, 22])), \
             patch.object(admin.team_service, "sync_team_info", new=stub_sync):
            response = await admin.batch_refresh_teams(
                admin.BatchRefreshRequest(ids=[11, 22]),
                current_user={"username": "admin", "is_admin": True},
            )
            self.assertIsInstance(response, StreamingResponse)
            payloads = await self._consume(response)

        self.assertEqual(payloads[-1]["type"], "finish")
        self.assertEqual({team_id for team_id, _, _ in calls}, {11, 22})
        self.assertTrue(all(force_refresh is False for _, force_refresh, _ in calls))
        self.assertTrue(all(reconcile_members is True for _, _, reconcile_members in calls))
        self.assertIn("no-store", response.headers.get("cache-control", ""))

    async def test_batch_refresh_propagates_force_and_returns_safe_summary(self):
        calls = []

        async def stub_sync(team_id, db_session, force_refresh=False, reconcile_members=True):
            calls.append(force_refresh)
            return {
                "success": True,
                "message": "同步成功",
                "error": None,
                "team": {"id": team_id, "email": "owner@example.com", "status": "active"},
                "stats": {"observed": {"members": 1}, "effective": {"members": 1}},
            }

        with patch("app.routes.admin.AsyncSessionLocal", new=_fake_async_session_local([11])), \
             patch.object(admin.team_service, "sync_team_info", new=stub_sync):
            response = await admin.batch_refresh_teams(
                admin.BatchRefreshRequest(ids=[11], force=True),
                current_user={"username": "admin", "is_admin": True},
            )
            payloads = await self._consume(response)

        self.assertEqual(calls, [True])
        self.assertEqual(payloads[-1]["results"][0]["team"]["email"], "owner@example.com")
        self.assertNotIn("token", json.dumps(payloads, ensure_ascii=False).lower())

    async def test_batch_refresh_filters_explicit_ids_to_normal_teams(self):
        calls = []

        async def stub_sync(team_id, db_session, force_refresh=False, reconcile_members=True):
            calls.append(team_id)
            return {"success": True, "message": "ok", "error": None}

        # 数据库筛选只返回 normal Team 11；福利 Team 99 不进入远端同步。
        with patch("app.routes.admin.AsyncSessionLocal", new=_fake_async_session_local([11])), \
             patch.object(admin.team_service, "sync_team_info", new=stub_sync):
            response = await admin.batch_refresh_teams(
                admin.BatchRefreshRequest(ids=[11, 99]),
                current_user={"username": "admin", "is_admin": True},
            )
            await self._consume(response)

        self.assertEqual(calls, [11])

    async def test_batch_refresh_rejects_when_only_retired_teams_selected(self):
        with patch("app.routes.admin.AsyncSessionLocal", new=_fake_async_session_local([])):
            response = await admin.batch_refresh_teams(
                admin.BatchRefreshRequest(ids=[99]),
                current_user={"username": "admin", "is_admin": True},
            )

        self.assertIsInstance(response, JSONResponse)
        self.assertEqual(response.status_code, 400)
        self.assertIn("普通 Team", response.body.decode("utf-8"))

    async def test_all_in_pool_refreshes_only_normal_query_results(self):
        calls = []

        async def stub_sync(team_id, db_session, force_refresh=False, reconcile_members=True):
            calls.append(team_id)
            return {"success": True, "message": "ok", "error": None}

        session_context = _FakeSessionContext([7, 8])
        with patch("app.routes.admin.AsyncSessionLocal", new=lambda: session_context), \
             patch.object(admin.team_service, "sync_team_info", new=stub_sync):
            response = await admin.batch_refresh_teams(
                admin.BatchRefreshRequest(all_in_pool=True),
                current_user={"username": "admin", "is_admin": True},
            )
            await self._consume(response)

        self.assertEqual(set(calls), {7, 8})
        query = str(session_context.session.statements[0])
        self.assertIn("teams.pool_type", query)
        self.assertIn("teams.status !=", query)


if __name__ == "__main__":
    unittest.main()
