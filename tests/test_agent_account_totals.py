"""Account totals and recharge debt settlement using synthetic business data."""
import unittest
from sqlalchemy import select
import test_agent_commerce as fixtures
from app.models import Account, AgentWallet, RechargeCard, WalletLedger


class AccountTotalTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentCommerceTests.asyncSetUp
    asyncTearDown = fixtures.AgentCommerceTests.asyncTearDown
    _account = staticmethod(fixtures.AgentCommerceTests._account)
    _seed_product_and_agents = fixtures.AgentCommerceTests._seed_product_and_agents

    async def seed(self, *, debt=0, balance=0):
        async with self.Session() as db:
            await self._seed_product_and_agents(db, buyer_balance=balance)
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.frozen_amount = debt
            for value in ('first', 'second'):
                db.add(RechargeCard(code_hash=self.service.code_hash(value), amount=100, status='unused'))
            await db.commit()

    async def test_recharge_preserves_other_committed_increment_from_stale_session(self):
        await self.seed()
        async with self.Session() as stale:
            cached = await stale.get(Account, 2)
            await stale.commit()
            async with self.Session() as other:
                first = await self.service.redeem_recharge_card(other, agent_id=2, plaintext_code='first')
            second = await self.service.redeem_recharge_card(stale, agent_id=2, plaintext_code='second')
            self.assertTrue(first['success'] and second['success'])
            await stale.refresh(cached)
            self.assertEqual(cached.total_recharge_amount, 200)
            wallet = await stale.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual((wallet.balance, wallet.cumulative_recharge), (200, 200))

    async def test_purchase_preserves_other_committed_increment_from_stale_session(self):
        await self.seed(balance=1000)
        async with self.Session() as stale:
            cached = await stale.get(Account, 2)
            await stale.commit()
            async with self.Session() as other:
                first = await self.service.purchase_and_generate_codes(other, agent_id=2, product_id=1,
                    quantity=1, idempotency_key='first', cooldown_seconds=0)
            second = await self.service.purchase_and_generate_codes(stale, agent_id=2, product_id=1,
                quantity=1, idempotency_key='second', cooldown_seconds=0)
            self.assertTrue(first['success'] and second['success'])
            await stale.refresh(cached)
            self.assertEqual(cached.total_consumption_amount, 200)
            wallet = await stale.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual((wallet.balance, wallet.cumulative_spend), (800, 200))

    async def test_recharge_settles_debt_with_separate_ledger_and_no_replay(self):
        await self.seed(debt=20)
        async with self.Session() as db:
            result = await self.service.redeem_recharge_card(db, agent_id=2, plaintext_code='first')
            replay = await self.service.redeem_recharge_card(db, agent_id=2, plaintext_code='first')
            self.assertTrue(result['success'])
            self.assertFalse(replay['success'])
            self.assertEqual((result['balance'], result['debt_repaid']), (80, 20))
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            account = await db.get(Account, 2)
            self.assertEqual((wallet.balance, wallet.frozen_amount, wallet.cumulative_recharge), (80, 0, 100))
            self.assertEqual(account.total_recharge_amount, 100)
            ledger = (await db.scalars(select(WalletLedger).order_by(WalletLedger.id))).all()
            self.assertEqual([(r.ledger_type, r.amount, r.balance_before, r.balance_after) for r in ledger],
                [('recharge', 100, 0, 100), ('commission_debt_repayment', -20, 100, 80)])

    async def test_partial_debt_repayment_does_not_take_opening_cash(self):
        await self.seed(debt=150, balance=60)
        async with self.Session() as db:
            result = await self.service.redeem_recharge_card(db, agent_id=2, plaintext_code='first')
            self.assertTrue(result['success'])
            self.assertEqual(result['balance'], 60)
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual((wallet.balance, wallet.frozen_amount), (60, 50))

    async def test_repayment_keeps_generic_wallet_recharge_idempotent(self):
        await self.seed(debt=20)
        async with self.Session() as db:
            result = await self.service.adjust_wallet(db, agent_id=2, amount=100,
                ledger_type='recharge', idempotency_key='manual-recharge')
            replay = await self.service.adjust_wallet(db, agent_id=2, amount=100,
                ledger_type='recharge', idempotency_key='manual-recharge')
            self.assertTrue(result['success'] and replay['success'])
            self.assertEqual((result['balance'], replay['balance']), (80, 80))
            ledger = (await db.scalars(select(WalletLedger))).all()
            self.assertEqual(len(ledger), 2)
