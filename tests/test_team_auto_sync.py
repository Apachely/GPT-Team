import asyncio
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import team_auto_sync
from app.services.team import TeamService
from app.services.team_seat_snapshot import BEIJING


class AutoSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_file_lock_excludes_another_handle_and_releases(self):
        import tempfile
        from pathlib import Path
        from app.services import team_live_sync
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sync.lock'
            with path.open('a+b') as first, path.open('a+b') as second:
                self.assertTrue(team_live_sync._try_lock(first))
                try:
                    self.assertFalse(team_live_sync._try_lock(second))
                finally:
                    team_live_sync._unlock(first)
                self.assertTrue(team_live_sync._try_lock(second))
                team_live_sync._unlock(second)

    async def test_tabs_share_one_worker_and_disconnection_does_not_cancel_it(self):
        entered = asyncio.Event()
        finish = asyncio.Event()
        async def worker():
            entered.set()
            await finish.wait()
            return {'total': 17}
        team_auto_sync._task = None
        with patch.object(team_auto_sync, '_run_worker', new=AsyncMock(side_effect=worker)) as run:
            first = asyncio.create_task(team_auto_sync.synchronize())
            await entered.wait()
            second = asyncio.create_task(team_auto_sync.synchronize())
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):await first
            finish.set()
            self.assertEqual(await second, {'total': 17})
            run.assert_awaited_once()
        team_auto_sync._task = None

    async def test_recent_worker_result_is_reused_without_remote_requests(self):
        import tempfile
        from pathlib import Path
        from app.services import team_live_sync
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'test.db'
            result = {'started_at':datetime.now(BEIJING).isoformat(), 'checked_at':datetime.now(BEIJING).isoformat(), 'total':17, 'results':[]}
            (Path(directory)/'.team-seat-sync-result.json').write_text(json.dumps(result))
            with patch.object(team_live_sync, 'database_path', return_value=db_path), patch.object(team_live_sync, 'close_db', new=AsyncMock()), patch.object(team_live_sync, 'one_team', new=AsyncMock()) as remote:
                actual = await team_live_sync.run(SimpleNamespace(ensure=True, dry_run=False, team_id=None))
                self.assertEqual(actual, result)
                remote.assert_not_awaited()

    async def test_official_operational_availability_respects_locked_seats(self):
        team = SimpleNamespace(status='active', expires_at=None, current_members=1, max_members=2,
            remote_seat_capacity=json.dumps({'default':{'paid':2,'available':1,'operational_available':0},
                'prolite':{'paid':97,'available':1,'operational_available':0}}), remote_seat_type_counts='{}', reserved_members=0)
        pool = SimpleNamespace(manual_limit=97, remote_member_count=96, reserved_count=0, enabled=True)
        self.assertEqual(TeamService._standard_seat_availability(team)['remaining'], 0)
        self.assertEqual(TeamService._premium_seat_availability(team,pool)['remaining'], 0)
        self.assertEqual(TeamService._official_seat_pair(team, 'prolite')['remaining'], 1)


if __name__ == '__main__':unittest.main()
