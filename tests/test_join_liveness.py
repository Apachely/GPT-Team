"""No account invitation is allowed before a fresh, successful account probe."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import CredentialAsset, Team
from app.register import join
from app.register.models import RegisteredAccount, WorkspacePool
from app.services import account_liveness
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.production_config import ProductionConfig


class JoinLivenessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine('sqlite+aiosqlite:///' + (Path(self.tmp.name) / 'test.db').as_posix())
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as db:
            await db.exec_driver_sql('PRAGMA journal_mode=WAL')
            await db.run_sync(Base.metadata.create_all)
        self.patches = [patch(module + '.AsyncSessionLocal', self.Session) for module in
                        ('app.database', 'app.register.join', 'app.services.account_liveness')]
        for p in self.patches:
            p.start()
        async with self.Session() as db:
            team = Team(email='owner@example.test', account_id='workspace', status='active',
                        access_token_encrypted=encryption_service.encrypt_token('team-fixture'))
            db.add(team)
            await db.flush()
            pool = WorkspacePool(team_id=team.id, team_account_id=team.account_id, seat_type='standard')
            account = RegisteredAccount(email='member@example.test', oauth_status='completed',
                                        refresh_token='rt-fixture', oauth_access_token='at-fixture', id_token='id-fixture')
            db.add_all([pool, account])
            await db.commit()
            self.aid, self.pid = account.id, pool.id

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def run_join(self):
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, self.aid)
            pool = await db.get(WorkspacePool, self.pid)
            return await join.join_one(db, account, pool, ProductionConfig())

    async def test_non_alive_results_never_claim_seats_or_invite(self):
        for status in ('banned', 'invalid_credentials', 'unknown', 'unchecked'):
            with self.subTest(status=status), \
                 patch.object(account_liveness, 'check_account_liveness', AsyncMock(return_value={
                     'status': status, 'message': '本次核验未通过'})) as probe, \
                 patch('app.register.workspace_allocation.live_snapshot', AsyncMock()) as seats, \
                 patch.object(ChatGPTService, 'send_invite', AsyncMock()) as invite:
                with self.assertRaisesRegex(ValueError, '未发送邀请'):
                    await self.run_join()
                probe.assert_awaited_once()
                invite.assert_not_awaited()
                seats.assert_not_awaited()
            async with self.Session() as db:
                account = await db.get(RegisteredAccount, self.aid)
                self.assertEqual(account.join_status, 'none')
                self.assertIsNone(account.assigned_pool_id)
                self.assertEqual(account.refresh_token, 'rt-fixture')
                self.assertEqual(await db.scalar(select(func.count(CredentialAsset.id))), 0)

    async def test_stored_alive_does_not_bypass_new_probe(self):
        async with self.Session() as db:
            (await db.get(RegisteredAccount, self.aid)).liveness_status = 'alive'
            await db.commit()
        with patch.object(account_liveness, 'check_account_liveness', AsyncMock(return_value={
                'status': 'banned', 'message': '账号已停用'})) as probe:
            with self.assertRaisesRegex(ValueError, '账号已停用'):
                await self.run_join()
            probe.assert_awaited_once()

    async def test_account_probe_does_not_hold_public_redemption_team_lock(self):
        from app.services.redeem_flow import _team_lock_manager
        async with self.Session() as db:
            team_id = (await db.get(WorkspacePool, self.pid)).team_id
        async def probe(*args, **kwargs):
            async def public_redemption_can_enter():
                async with _team_lock_manager.acquire(team_id):
                    return True
            self.assertTrue(await asyncio.wait_for(public_redemption_can_enter(), timeout=1))
            return {'status': 'unknown', 'message': 'fixture temporary failure'}
        with patch.object(account_liveness, 'check_account_liveness', probe):
            with self.assertRaisesRegex(ValueError, '未发送邀请'):
                await self.run_join()

    async def test_live_probe_rotation_is_reloaded_before_invitation(self):
        calls = []
        async def probe(account_id, **kwargs):
            calls.append('probe')
            async with self.Session() as db:
                account = await db.get(RegisteredAccount, account_id)
                account.refresh_token = 'rotated-refresh'
                account.oauth_access_token = 'rotated-access'
                account.liveness_status = 'alive'
                await db.commit()
            return {'status': 'alive'}
        async def seats(*args, **kwargs):
            calls.append('seats')
            return {'access_token': 'team-fixture', 'capacity': {
                'default': {'paid': 2, 'occupied': 0, 'available': 2},
                'prolite': {'paid': 0, 'occupied': 0, 'available': 0}}}
        async def invite(*args, **kwargs):
            calls.append('invite')
            return {'success': False}
        with patch.object(account_liveness, 'check_account_liveness', probe), \
             patch('app.register.workspace_allocation.live_snapshot', seats), \
             patch.object(ChatGPTService, 'send_invite', invite), \
             patch.object(ChatGPTService, 'close', AsyncMock()):
            with self.assertRaisesRegex(ValueError, '上游邀请尚未确认'):
                await self.run_join()
        self.assertEqual(calls, ['probe', 'seats', 'invite', 'invite', 'invite'])
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, self.aid)
            self.assertEqual(account.refresh_token, 'rotated-refresh')
            self.assertEqual(account.oauth_access_token, 'rotated-access')

    async def test_list_exposes_saved_health_without_credentials(self):
        async with self.Session() as db:
            account = await db.get(RegisteredAccount, self.aid)
            account.liveness_status = 'banned'
            account.liveness_message = '上游明确停用账号'
            account.liveness_checked_at = join.get_now()
            await db.commit()
            row = (await join.list_accounts(db, account_ids=[self.aid]))[0]
        self.assertEqual(row['liveness_status'], 'banned')
        self.assertEqual(row['liveness_message'], '上游明确停用账号')
        self.assertTrue(row['liveness_checked_at'].endswith('+08:00'))
        self.assertNotIn('rt-fixture', str(row))
        self.assertNotIn('at-fixture', str(row))


if __name__ == '__main__':
    unittest.main()
