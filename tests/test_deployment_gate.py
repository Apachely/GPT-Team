import asyncio
import socket
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi import FastAPI
from app.services import deployment_gate as gate
from app.services.scheduler_observability import observed_job


class DeploymentGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.marker = Path(self.temp.name) / "maintenance"
        self.settings = patch.object(gate.settings, "release_update_socket", str(Path(self.temp.name) / "control.sock"))
        self.settings.start()

    def tearDown(self):
        self.settings.stop()
        self.temp.cleanup()

    async def test_candidate_has_no_business_effects_until_commit(self):
        self.marker.write_text("update-job")
        state = SimpleNamespace(business_ready=False, business_failed=False)
        start = AsyncMock()
        activation = asyncio.create_task(gate.activate_after_commit(start, state))
        try:
            await asyncio.sleep(0.03)
            start.assert_not_awaited()
            self.assertFalse(state.business_ready)
            self.marker.unlink()
            await asyncio.wait_for(activation, 2)
            start.assert_awaited_once()
            self.assertTrue(state.business_ready)
        finally:
            activation.cancel()
            await asyncio.gather(activation, return_exceptions=True)

    async def test_failed_candidate_shutdown_never_activates_workers(self):
        self.marker.write_text("failed-update")
        start = AsyncMock()
        task = asyncio.create_task(gate.activate_after_commit(start, SimpleNamespace()))
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        start.assert_not_awaited()

    async def test_activation_error_fails_closed(self):
        state = SimpleNamespace(business_ready=False, business_failed=False)
        await gate.activate_after_commit(AsyncMock(side_effect=RuntimeError("synthetic")), state)
        self.assertTrue(state.business_failed)
        self.assertFalse(state.business_ready)

    async def test_scheduler_wrappers_skip_when_maintenance_exists(self):
        for wrap in (gate.guarded_job, lambda fn: observed_job("fixture", fn, interval_seconds=1)):
            callback = AsyncMock(return_value="called")
            wrapped = wrap(callback)
            self.marker.write_text("update")
            await wrapped()
            callback.assert_not_awaited()
            self.marker.unlink()
            self.assertEqual(await wrapped(), "called")

    async def test_http_writes_reads_and_callbacks_blocked_but_readiness_available(self):
        app = FastAPI()
        app.add_middleware(gate.DeploymentGateMiddleware)
        seen = []
        @app.api_route("/{path:path}", methods=["GET", "POST"])
        async def route(path):
            seen.append(path)
            return {"ok": True}
        self.marker.write_text("update")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            for method, path in (("GET", "/agent/support"), ("POST", "/agent/purchase"), ("GET", "/pay/epay/notify")):
                response = await client.request(method, path)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()["code"], "update_maintenance")
            response = await client.get("/admin/system-update/status")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "update_maintenance")
            self.assertEqual((await client.get("/ready")).status_code, 200)
            self.assertEqual(seen, ["ready"])
            self.marker.unlink()
            app.state.business_ready = False
            response = await client.get("/agent/support")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "service_starting")
            app.state.business_ready = True
            self.assertEqual((await client.get("/agent/support")).status_code, 200)

    async def test_streams_do_not_query_data_after_maintenance_starts(self):
        from app.routes import user, redeem
        for route, args, target, payload in (
            (user.seat_overview_events, {}, "app.routes.user.public_overview_snapshot",
             SimpleNamespace(revision=1, encoded='{}')),
            (redeem.redemption_status_events, {"token": "synthetic"},
             "app.routes.redeem._redemption_status_payload",
             SimpleNamespace(active=True, model_dump=lambda: {"active": True})),
        ):
            with self.subTest(route=route.__name__):
                request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
                with patch("app.database.AsyncSessionLocal", return_value=AsyncMock()), \
                     patch(target, new_callable=AsyncMock, return_value=payload) as read:
                    response = await route(request=request, **args)
                    self.assertIn("data:", await anext(response.body_iterator))
                    self.marker.write_text("drain-update")
                    with self.assertRaises(StopAsyncIteration):
                        await asyncio.wait_for(anext(response.body_iterator), timeout=4)
                    read.assert_awaited_once()
                    response = await route(request=request, **args)
                    with self.assertRaises(StopAsyncIteration):
                        await anext(response.body_iterator)
                    read.assert_awaited_once()
                self.marker.unlink()

    async def test_real_http_streams_drain_without_force_killing_the_server(self):
        import uvicorn
        from app.routes import user, redeem
        app = FastAPI()
        app.add_middleware(gate.DeploymentGateMiddleware)
        app.include_router(user.router)
        app.include_router(redeem.router)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.setblocking(False)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="off"))
        with patch("app.database.AsyncSessionLocal", return_value=AsyncMock()), \
             patch.object(user, "public_overview_snapshot", AsyncMock(return_value=SimpleNamespace(revision=1, encoded='{}'))), \
             patch.object(redeem, "_redemption_status_payload", AsyncMock(return_value=SimpleNamespace(active=True, model_dump=lambda: {"active": True}))):
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async def started():
                    while not server.started:
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(started(), timeout=5)
                async with httpx.AsyncClient(base_url=address, timeout=5) as client:
                    async with client.stream("GET", "/seat-overview/events") as seats, \
                               client.stream("GET", "/redeem/status/events?token=synthetic") as redemption:
                        self.assertEqual(seats.status_code, 200)
                        self.assertEqual(redemption.status_code, 200)
                        seat_lines, redemption_lines = seats.aiter_lines(), redemption.aiter_lines()
                        self.assertEqual(await anext(seat_lines), "event: seat-overview")
                        self.assertEqual(await anext(redemption_lines), "event: redemption-status")
                        self.marker.write_text("drain-update")
                        server.should_exit = True
                        await asyncio.wait_for(asyncio.shield(serving), timeout=8)
                        self.assertFalse(server.force_exit)
            finally:
                server.should_exit = True
                if not serving.done():
                    serving.cancel()
                await asyncio.gather(serving, return_exceptions=True)
                listener.close()

    async def test_real_lifespan_defers_all_business_startup_until_host_commit(self):
        import app.main as main
        app = FastAPI()
        self.marker.write_text("candidate")
        with ExitStack() as mocks:
            for name in (
                "app.main.init_db", "app.main.close_db",
                "app.main.auth_service.initialize_admin_password",
                "app.main.account_service.initialize_super_admin",
                "app.main.audit_service.start_writer", "app.main.audit_service.shutdown",
                "app.main.scoped_api.shutdown_import_tasks",
                "app.services.redemption_queue.shutdown",
                "app.services.multi_account_warranty.multi_account_warranty_service.shutdown",
                "app.register.engine.shutdown", "app.register.refresh.shutdown",
                "app.services.account_operations.shutdown", "app.services.account_quota.shutdown",
            ):
                mocks.enter_context(patch(name, new_callable=AsyncMock))
            mocks.enter_context(patch("app.db_migrations.run_auto_migration"))
            mocks.enter_context(patch.object(main, "AsyncSessionLocal", return_value=AsyncMock()))
            mocks.enter_context(patch.object(main, "scheduler", MagicMock(running=False)))
            startup = mocks.enter_context(patch.object(main, "start_business_runtime", new_callable=AsyncMock))
            async with main.lifespan(app):
                startup.assert_not_awaited()
                self.assertFalse(app.state.business_ready)
                self.marker.unlink()
                for _ in range(20):
                    if app.state.business_ready:
                        break
                    await asyncio.sleep(0.03)
                startup.assert_awaited_once()
                self.assertTrue(app.state.business_ready)
            main.close_db.assert_awaited_once()
            main.close_db.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "synthetic lifespan failure"):
                async with main.lifespan(app):
                    raise RuntimeError("synthetic lifespan failure")
            main.close_db.assert_awaited_once()
