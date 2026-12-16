"""Synthetic, single-connection regressions; no live database or upstream API."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import get_db
from app.models import Account
from app.routes import admin_json_assets, admin_task_history, register_routes
from app.services import public_overview_snapshot as overview, task_stream


class UnlimitedPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_configuration_exceeds_former_fifteen_connection_limit(self):
        from app.database import _engine_kwargs
        self.assertEqual(_engine_kwargs["max_overflow"], -1)
        with tempfile.TemporaryDirectory() as directory:
            engine = create_async_engine(
                "sqlite+aiosqlite:///" + (Path(directory) / "unlimited.db").as_posix(),
                **_engine_kwargs,
            )
            connections = []
            try:
                for _ in range(24):
                    connection = await asyncio.wait_for(engine.connect(), timeout=3)
                    connections.append(connection)
                    self.assertEqual(await connection.scalar(text("SELECT 1")), 1)
                self.assertEqual(engine.pool.checkedout(), 24)
            finally:
                await asyncio.gather(*(connection.close() for connection in connections))
                self.assertEqual(engine.pool.checkedout(), 0)
                await engine.dispose()

    async def test_compose_has_no_cpu_or_memory_hard_limits(self):
        compose = json.loads((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text())
        service = compose["services"]["app"]
        for key in ("cpus", "cpu_quota", "cpu_count", "cpuset", "mem_limit", "memswap_limit"):
            self.assertNotIn(key, service)
        self.assertNotIn("limits", service.get("deploy", {}).get("resources", {}))


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_fifty_viewers_share_one_load_and_encoding(self):
        cache = overview.OverviewSnapshots()
        calls = 0

        async def load():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return {"available": 8}

        values = await asyncio.gather(*(cache.get("normal", load) for _ in range(50)))
        self.assertEqual(calls, 1)
        self.assertTrue(all(value is values[0] for value in values))
        self.assertIs(await cache.get("normal", load), values[0])
        self.assertEqual(json.loads(values[0].encoded), {"available": 8})

    async def test_expired_snapshot_and_pool_types_load_independently(self):
        cache = overview.OverviewSnapshots(ttl=0)
        calls = 0

        async def load():
            nonlocal calls
            calls += 1
            return {"available": calls}

        first = await cache.get("normal", load)
        second = await cache.get("normal", load)
        third = await cache.get("warranty", load)
        self.assertEqual(calls, 3)
        self.assertNotEqual(first.revision, second.revision)
        self.assertEqual(third.value["available"], 3)

    async def test_disconnected_viewer_does_not_cancel_shared_load(self):
        cache = overview.OverviewSnapshots()
        started, release = asyncio.Event(), asyncio.Event()

        async def load():
            started.set()
            await release.wait()
            return {"available": 1}

        first = asyncio.create_task(cache.get("normal", load))
        await started.wait()
        second = asyncio.create_task(cache.get("normal", load))
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertEqual((await second).value, {"available": 1})
        self.assertFalse(cache._pending)

    async def test_timeout_does_not_poison_next_snapshot(self):
        cache = overview.OverviewSnapshots(timeout=0.02)
        cancelled = asyncio.Event()

        async def blocked():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with self.assertRaises(asyncio.TimeoutError):
            await cache.get("normal", blocked)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(cache._pending)

        async def recovered():
            return {"available": 2}

        self.assertEqual((await cache.get("normal", recovered)).value["available"], 2)

    async def test_loader_error_does_not_reuse_stale_data(self):
        cache = overview.OverviewSnapshots(ttl=0)

        async def load():
            return {"available": 8}

        async def failed():
            raise ValueError("synthetic failure")

        await cache.get("normal", load)
        with self.assertRaises(ValueError):
            await cache.get("normal", failed)
        self.assertFalse(cache._pending)


class ConnectionLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///" + (Path(self.tmp.name) / "synthetic.db").as_posix(),
            pool_size=1, max_overflow=0, pool_timeout=0.1,
        )
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Account.__table__.create)
        async with self.Session() as db:
            db.add(Account(id=1, username="synthetic-admin", email="admin@example.test",
                           password_hash="not-a-real-password", role="super_admin"))
            db.add(Account(id=2, username="synthetic-customer", email="customer@example.test",
                           password_hash="not-a-real-password", role="customer"))
            await db.commit()
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="local-pool-regression-only")

        @app.get("/fixture/login/{identifier}")
        async def login(identifier: int, request: Request):
            request.session["user"] = {"principal_id": identifier, "session_version": 0}
            return {"success": True}

        async def dependency():
            async with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = dependency
        app.include_router(admin_task_history.router, prefix="/admin")
        app.include_router(admin_json_assets.router, prefix="/admin")
        app.include_router(register_routes.router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.patches = [
            patch("app.database.AsyncSessionLocal", self.Session),
            patch.object(admin_task_history, "AsyncSessionLocal", self.Session),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        await self.client.aclose()
        for item in reversed(self.patches):
            item.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def probe(self):
        async with self.Session() as db:
            return await db.scalar(text("SELECT 1"))

    async def test_old_connection_lifetime_exhausts_pool_until_rollback(self):
        async with self.Session() as authentication_session:
            await authentication_session.get(Account, 1)
            with self.assertRaises(PoolTimeout):
                await self.probe()
            await authentication_session.rollback()
            self.assertEqual(await self.probe(), 1)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    async def test_all_authenticated_streams_release_auth_connection(self):
        await self.client.get("/fixture/login/1")
        calls = []

        async def detail(db, *args, **kwargs):
            self.assertEqual(await db.scalar(text("SELECT 1")), 1)
            return {"active": False, "status": "completed"}

        async def notifications(db, *args, **kwargs):
            self.assertEqual(await db.scalar(text("SELECT 1")), 1)
            return {"items": []}

        async def operation(*args, **kwargs):
            self.assertEqual(await self.probe(), 1)
            return {"status": "completed"}

        async def logs(*args, db, **kwargs):
            self.assertEqual(await db.scalar(text("SELECT 1")), 1)
            return JSONResponse({"items": []})

        async def finite_stream(request, load, **kwargs):
            calls.append(request.url.path)
            return JSONResponse(await load())

        # Finite stand-in exercises the loader after authentication, without a
        # 120-second stream. Real stream terminal handling is tested separately.
        def stream(request, load, **kwargs):
            from fastapi.responses import StreamingResponse

            async def generate():
                response = await finite_stream(request, load, **kwargs)
                yield response.body
            return StreamingResponse(generate())

        with patch.object(task_stream, "snapshot_stream", stream), \
                patch.object(admin_task_history, "task_detail", detail), \
                patch("app.services.admin_notifications.page", notifications), \
                patch.object(register_routes.account_operations, "status", operation), \
                patch.object(admin_json_assets, "json_live_logs", logs):
            for path in (
                "/admin/json-assets/task-history/warranty/synthetic/events",
                "/admin/notifications/events",
                "/admin/json-assets/account-operations/synthetic/events",
                "/admin/json-assets/logs/events",
            ):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, (path, response.text))
                self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(len(calls), 4)

    async def test_stream_authentication_and_role_checks_remain_enforced(self):
        for identifier, expected in ((None, 401), (2, 403)):
            if identifier:
                await self.client.get(f"/fixture/login/{identifier}")
            for path in (
                "/admin/json-assets/task-history/warranty/synthetic/events",
                "/admin/notifications/events",
                "/admin/json-assets/account-operations/synthetic/events",
                "/admin/json-assets/logs/events",
            ):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, expected, (path, response.text))
        self.assertEqual(self.engine.pool.checkedout(), 0)

    async def test_overview_owns_and_closes_independent_session(self):
        cache = overview.OverviewSnapshots()
        async with self.Session() as request_session:
            async def load(session, *, pool_type):
                self.assertIsNot(session, request_session)
                return {"available": await session.scalar(text("SELECT 1"))}
            with patch.object(overview, "public_overview_snapshots", cache), \
                    patch.object(overview, "get_public_redemption_overview", load):
                snapshot = await overview.public_overview_snapshot(request_session)
                self.assertEqual(snapshot.value, {"available": 1})
                self.assertEqual(self.engine.pool.checkedout(), 0)

    async def test_stream_loader_returns_connection_when_request_scope_is_cancelled(self):
        import anyio
        with anyio.CancelScope() as scope:
            async with task_stream.snapshot_session(self.Session) as db:
                self.assertEqual(await db.scalar(text("SELECT 1")), 1)
                scope.cancel()
                await anyio.sleep(0)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(await self.probe(), 1)

    async def test_terminal_task_stream_stops_querying(self):
        class ConnectedRequest:
            headers = {}

            async def is_disconnected(self):
                return False

        calls = 0

        async def load():
            nonlocal calls
            calls += 1
            return {"active": False}

        response = task_stream.snapshot_stream(
            ConnectedRequest(), load, terminal=lambda value: not value["active"], interval=0)
        chunks = [chunk async for chunk in response.body_iterator]
        self.assertEqual(calls, 1)
        self.assertIn("event: done", "".join(chunks))


if __name__ == "__main__":
    unittest.main()
