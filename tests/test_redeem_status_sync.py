import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.routes import redeem


class RedemptionStatusSyncThrottleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        redeem._redemption_status_sync_locks.clear()
        redeem._redemption_status_last_attempt.clear()

    def tearDown(self):
        redeem._redemption_status_sync_locks.clear()
        redeem._redemption_status_last_attempt.clear()

    async def test_concurrent_and_repeated_status_checks_share_one_sync(self):
        async def delayed_sync(*args, **kwargs):
            await asyncio.sleep(0.01)

        sync = AsyncMock(side_effect=delayed_sync)
        with patch.object(redeem.redeem_flow_service.team_service, "sync_team_info", new=sync):
            await asyncio.gather(*(
                redeem._sync_redemption_team_status(17, object())
                for _ in range(12)
            ))
            await redeem._sync_redemption_team_status(17, object())

        self.assertEqual(sync.await_count, 1)

    async def test_failed_sync_is_also_throttled(self):
        sync = AsyncMock(side_effect=RuntimeError("upstream unavailable"))
        with patch.object(redeem.redeem_flow_service.team_service, "sync_team_info", new=sync):
            first = await redeem._sync_redemption_team_status(18, object())
            second = await redeem._sync_redemption_team_status(18, object())

        self.assertFalse(first)
        self.assertFalse(second)
        self.assertEqual(sync.await_count, 1)


if __name__ == "__main__":
    unittest.main()
