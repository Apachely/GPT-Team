"""Disposable subprocess fixture; never imports the application scheduler."""
import asyncio
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.database import Base
from app.models import Account, AgentLevel, AgentWallet, CardProduct, CommerceQuote, Setting
from app.services.agent_commerce import AgentCommerceService
from app.services.commerce_v3 import commerce_v3


async def main():
    engine = create_async_engine("sqlite+aiosqlite:///" + Path(sys.argv[1]).as_posix())
    Session = async_sessionmaker(engine, expire_on_commit=False)
    action = sys.argv[2]
    if action == "setup":
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with Session() as db:
            db.add_all([Account(id=i, username=f"fixture-{i}", email=f"{i}@example.test",
                password_hash="fixture-only", role="agent", status="active",
                billing_parent_id=2 if i == 3 else None) for i in (2, 3)])
            await db.flush()
            db.add_all([AgentWallet(agent_id=2, balance=0), AgentWallet(agent_id=3, balance=2000),
                AgentLevel(rank=0, name="fixture", discount_bps=10000),
                CardProduct(id=1, sku="CRASH-1", name="fixture", standard_price=1000, status="active"),
                Setting(key="commerce_v3_enabled", value="true"),
                Setting(key="agent_customer_referral_reward_bps", value="500")])
            await db.flush()
            await commerce_v3.quote(db, 3, 1, 1)
            await db.commit()
    else:
        original_event = commerce_v3.event

        async def event(db, account_id, key, kind, **payload):
            await original_event(db, account_id, key, kind, **payload)
            if action == "before_commit" and kind == "order_fulfilled":
                os._exit(72)

        async with Session() as db:
            quote_id = await db.scalar(select(CommerceQuote.id))
            await db.rollback()
            with patch.object(commerce_v3, "event", side_effect=event):
                for index in range(10 if action == "resume" else 1):
                    result = await AgentCommerceService().purchase_and_generate_codes(db,
                        agent_id=3, product_id=1, quantity=1, quote_id=quote_id,
                        idempotency_key=f"{action}-{index}")
                    assert result["success"], result
            if action == "after_commit":
                os._exit(73)
    await engine.dispose()


asyncio.run(main())
