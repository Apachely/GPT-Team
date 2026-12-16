"""Focused scheduling and privacy-safe latency instrumentation checks."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.database import _sql_started, _sql_finished
from app.middleware.audit import AuditMiddleware


class RuntimeRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_sql_timing_does_not_log_literals_or_parameters(self):
        context = SimpleNamespace()
        with patch("app.database.time.perf_counter", return_value=10):
            _sql_started(None, None, None, None, context, False)
        with patch("app.database.time.perf_counter", return_value=10.4):
            with self.assertLogs("app.performance", level="WARNING") as logs:
                _sql_finished(None, None, "SELECT 'SYNTHETIC-SECRET'", ("secret-param",), context, False)
        self.assertIn("duration_ms=400", logs.output[0])
        self.assertNotIn("SYNTHETIC-SECRET", logs.output[0])
        self.assertNotIn("secret-param", logs.output[0])

    async def test_slow_read_logs_template_and_provides_timing_header(self):
        messages = []
        async def app(scope, receive, send):
            scope["route"] = SimpleNamespace(path="/example/{identifier}")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        async def receive():
            return {"type": "http.request", "body": b""}
        async def send(message):
            messages.append(message)
        counter = iter([0, 1.2, 1.3, 1.4, 1.5])
        scope = {"type": "http", "method": "GET", "path": "/example/private-card",
                 "headers": [], "query_string": b"email=secret@example.com",
                 "client": ("127.0.0.1", 1), "session": {}}
        with patch("app.middleware.audit.time.perf_counter", side_effect=lambda: next(counter, 1.5)):
            with self.assertLogs("app.performance", level="WARNING") as logs:
                await AuditMiddleware(app)(scope, receive, send)
        self.assertIn(b"server-timing", dict(messages[0]["headers"]))
        self.assertIn("/example/{identifier}", logs.output[0])
        self.assertNotIn("private-card", logs.output[0])
        self.assertNotIn("secret@example.com", logs.output[0])

    def test_security_job_is_registered_independently_from_expiry_switch(self):
        import app.main as main
        scheduler = MagicMock()
        scheduler.running = True
        with patch.object(main, "scheduler", scheduler):
            main.configure_provisioning_engine_job()
            security = [call for call in scheduler.add_job.call_args_list
                        if call.kwargs.get("id") == "member_security_cleanup"]
            self.assertEqual(len(security), 1)
            self.assertIs(security[0].args[0].__wrapped__, main.scheduled_member_security_cleanup)
            self.assertEqual(security[0].kwargs["max_instances"], 1)
            main.configure_warranty_auto_kick_job(False, 1)
            scheduler.remove_job.assert_called_once_with("warranty_auto_kick")
