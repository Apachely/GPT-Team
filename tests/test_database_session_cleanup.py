import asyncio
import unittest
from unittest.mock import patch

from anyio import CancelScope
from app.database import get_db


class SessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def check_close(self, *, cancelled=False, failed=False):
        class Session:
            closed = 0
            async def close(self):
                await asyncio.sleep(0)
                self.closed += 1
        session = Session()
        with patch("app.database.AsyncSessionLocal", return_value=session):
            dependency = get_db()
            self.assertIs(await anext(dependency), session)
            if failed:
                with self.assertRaisesRegex(ValueError, "request error"):
                    await dependency.athrow(ValueError("request error"))
            else:
                with CancelScope() as scope:
                    if cancelled:
                        scope.cancel()
                    await dependency.aclose()
            self.assertEqual(session.closed, 1)

    async def test_normal_request_closes_once(self):
        await self.check_close()

    async def test_asgi_cancel_scope_does_not_interrupt_connection_cleanup(self):
        await self.check_close(cancelled=True)

    async def test_request_failure_still_closes_without_swallowing_error(self):
        await self.check_close(failed=True)
