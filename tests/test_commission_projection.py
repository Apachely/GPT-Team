from datetime import datetime
import unittest

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.database import Base
from app.models import Account, AgentCommissionLedger, AgentOrder
from app.register import models as register_models  # Register cross-module FK targets for isolated tests.
from app.services.commission_projection import (
    commission_entries_for_order,
    commission_totals_by_order,
)


class CommissionProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add_all([
                Account(id=1, username="buyer", email="buyer@example.test",
                        password_hash="fixture", role="agent", status="active"),
                Account(id=2, username="parent", email="parent@example.test",
                        password_hash="fixture", role="agent", status="active"),
                Account(id=3, username="other", email="other@example.test",
                        password_hash="fixture", role="agent", status="active"),
                AgentOrder(id=10, agent_id=1, idempotency_key="projection-10",
                           status="paid", total_amount=1000, created_at=datetime(2026, 9, 28)),
            ])
            db.add_all([
                AgentCommissionLedger(
                    id=101, order_id=10, from_agent_id=1, to_agent_id=2,
                    amount=500, commission_type="commission",
                    idempotency_key="projection:10:commission",
                ),
                AgentCommissionLedger(
                    id=102, order_id=10, from_agent_id=1, to_agent_id=2,
                    amount=-200, commission_type="commission_reversal",
                    idempotency_key="projection:10:reversal",
                ),
                AgentCommissionLedger(
                    id=103, order_id=10, from_agent_id=1, to_agent_id=3,
                    amount=50, commission_type="referral_reward",
                    idempotency_key="projection:10:referral",
                ),
                AgentCommissionLedger(
                    id=104, order_id=10, from_agent_id=1, to_agent_id=3,
                    amount=-20, commission_type="commission_reversal",
                    idempotency_key="projection:10:referral:reversal",
                ),
            ])
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_batch_projection_separates_reversal_and_scopes_beneficiary(self):
        async with self.Session() as db:
            all_totals = await commission_totals_by_order(db, [10])
            own_totals = await commission_totals_by_order(db, [10], beneficiary_id=2)
            entries = await commission_entries_for_order(db, 10, beneficiary_id=2)

        self.assertEqual(all_totals[10], {
            "commission_gross_amount": 550,
            "commission_reversed_amount": 220,
            "commission_net_amount": 330,
            "markup_commission_gross_amount": 500,
            "markup_commission_reversed_amount": 200,
            "markup_commission_net_amount": 300,
            "referral_reward_gross_amount": 50,
            "referral_reward_reversed_amount": 20,
            "referral_reward_net_amount": 30,
        })
        self.assertEqual(own_totals[10], {
            "commission_gross_amount": 500,
            "commission_reversed_amount": 200,
            "commission_net_amount": 300,
            "markup_commission_gross_amount": 500,
            "markup_commission_reversed_amount": 200,
            "markup_commission_net_amount": 300,
            "referral_reward_gross_amount": 0,
            "referral_reward_reversed_amount": 0,
            "referral_reward_net_amount": 0,
        })
        self.assertEqual([entry["id"] for entry in entries], [101, 102])

    async def test_empty_order_ids_do_not_query(self):
        async with self.Session() as db:
            self.assertEqual(await commission_totals_by_order(db, []), {})

    async def test_portal_default_owner_projection_never_reveals_other_beneficiaries(self):
        from app.routes.agent_portal import _order_projection
        async with self.Session() as db:
            order = await db.scalar(select(AgentOrder).where(AgentOrder.id == 10)
                                    .options(selectinload(AgentOrder.items)))
            owner = await _order_projection(db, order, include_codes=True)
            inviter = await _order_projection(db, order, viewer_id=2)
            self.assertEqual(owner["commission_net_amount"], 0)
            self.assertEqual(inviter["commission_net_amount"], 300)


if __name__ == "__main__":
    unittest.main()
