"""Only loopback HTTP and native cleanup; no database or real provider calls."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from curl_cffi import AsyncCurl
from curl_cffi.requests import AsyncSession
from app.services import http_session
from app.services.http_session import ResponsiveAsyncSession


class SessionCloseTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_native_cleanup_does_not_block_loop_and_runs_once(self):
        session = ResponsiveAsyncSession()
        acurl = session.acurl
        original = http_session._cleanup_multi
        entered, release = threading.Event(), threading.Event()
        threads = []

        def slow_cleanup(handle):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            return original(handle)

        with patch.object(http_session, "_cleanup_multi", slow_cleanup):
            first = asyncio.create_task(session.close())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                # The simulated resolver still owns cleanup while the event
                # loop can serve unrelated work and close waiters can cancel.
                self.assertFalse(first.done())
                self.assertNotEqual(threads, [threading.get_ident()])
                await asyncio.wait_for(asyncio.sleep(0.01), 0.2)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                second = asyncio.create_task(session.close())
                await asyncio.sleep(0)
                self.assertFalse(second.done())
            finally:
                release.set()
                await session.close()
            await second
        self.assertEqual(len(threads), 1)
        self.assertTrue(session._closed)
        self.assertIsNone(acurl._curlm)
        self.assertFalse(acurl._sockfds)
        self.assertTrue(acurl._timeout_checker.done())
        self.assertTrue(session.pool.empty())
        await session.close()

    async def test_active_transfers_keep_library_shutdown(self):
        session = ResponsiveAsyncSession()
        acurl = session.acurl
        marker = object()
        acurl._curl2future[marker] = asyncio.get_running_loop().create_future()
        with patch.object(AsyncSession, "close", AsyncMock()) as close:
            await session.close()
            close.assert_awaited_once()
            self.assertIsNone(session._idle_close_task)
        acurl._curl2future.clear()
        await session.close()

    async def test_external_multi_handle_remains_owned_by_caller(self):
        acurl = AsyncCurl()
        session = ResponsiveAsyncSession(async_curl=acurl)
        await session.close()
        self.assertIsNotNone(acurl._curlm)
        await acurl.close()

    async def test_loopback_get_and_timeout_release_every_handle(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/slow":
                    time.sleep(0.2)
                body = b'{"synthetic":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        session = ResponsiveAsyncSession(impersonate="chrome110", verify=True, trust_env=False)
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            for _ in range(3):
                response = await session.get(base, timeout=2)
                self.assertEqual(response.json(), {"synthetic": True})
            with self.assertRaises(Exception):
                await session.get(base + "/slow", timeout=0.03)
            self.assertFalse(session.acurl._curl2future)
            await session.close()
            self.assertIsNone(session.acurl._curlm)
            self.assertTrue(session.pool.empty())
            with self.assertRaises(Exception):
                await session.get(base)
        finally:
            await session.close()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
