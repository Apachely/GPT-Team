"""Retired agent issuance cannot reserve funds, including concurrent retries."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base, get_db
from app.dependencies.auth import require_agent
from app.models import Account, AgentCdk, AgentWallet
from app.routes import agent_portal


class AgentCdkBatchRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{Path(self.tmp.name) / 'batch.db'}",
            connect_args={"timeout": 20},
        )
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add_all(
                [
                    Account(
                        id=1,
                        username="batch-issuer",
                        email="batch-issuer@example.test",
                        password_hash="unused",
                        role="agent",
                        status="active",
                        distribution_enabled=True,
                        cdk_enabled=True,
                    ),
                    Account(
                        id=2,
                        username="ordinary-agent",
                        email="ordinary-agent@example.test",
                        password_hash="unused",
                        role="agent",
                        status="active",
                        distribution_enabled=False,
                        cdk_enabled=True,
                    ),
                ]
            )
            db.add(AgentWallet(agent_id=1, balance=1000))
            await db.commit()

        async def session():
            async with self.Session() as db:
                yield db

        async def issuer(request: Request):
            try:
                agent_id = int(request.headers.get("X-Test-Agent", "1"))
            except ValueError as exc:
                raise HTTPException(status_code=403, detail="代理身份无效") from exc
            return {"principal_id": agent_id, "role": "agent"}

        app = FastAPI()
        app.include_router(agent_portal.router)
        app.dependency_overrides.update({get_db: session, require_agent: issuer})
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def wallet_state(self):
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            count = int(await db.scalar(select(func.count(AgentCdk.id))) or 0)
            return wallet.balance, wallet.frozen_amount, wallet.cdk_reserved_amount, count

    async def issue(self, *, amount="3.00", quantity=1, key="batch-issue-1", agent="1"):
        return await self.client.post(
            "/agent/cdks",
            headers={"Idempotency-Key": key, "X-Test-Agent": agent},
            json={"face_value_yuan": amount, "quantity": quantity},
        )

    async def test_single_and_batch_issuance_are_retired(self):
        for quantity in (1, 50):
            response = await self.issue(quantity=quantity, key=f"batch-size-{quantity}")
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self.wallet_state(), (1000, 0, 0, 0))

    async def test_quantity_out_of_range_is_rejected_without_funding(self):
        before = await self.wallet_state()
        for quantity in (0, 51):
            response = await self.issue(quantity=quantity, key=f"batch-range-{quantity:02d}")
            self.assertEqual(response.status_code, 403, response.text)
            self.assertEqual(await self.wallet_state(), before)

    async def test_insufficient_balance_rolls_back_the_entire_batch(self):
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            wallet.balance = 100
            await db.commit()
        response = await self.issue(amount="60.00", quantity=2, key="batch-no-funds-1")
        self.assertEqual(response.status_code, 403, response.text)
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            self.assertEqual((wallet.balance, wallet.frozen_amount, wallet.cdk_reserved_amount), (100, 0, 0))
            self.assertEqual(await db.scalar(select(AgentCdk.id)), None)

    async def test_same_batch_retry_never_freezes_funds(self):
        first = await self.issue(amount="2.00", quantity=3, key="batch-idem-0001")
        self.assertEqual(first.status_code, 403, first.text)
        before = await self.wallet_state()
        retry = await self.issue(amount="2.00", quantity=3, key="batch-idem-0001")
        self.assertEqual(retry.status_code, 403, retry.text)
        self.assertNotIn("cdks", retry.json())
        self.assertEqual(await self.wallet_state(), before)

    async def test_same_key_with_different_content_cannot_bypass_retirement(self):
        first = await self.issue(amount="2.00", quantity=3, key="batch-conflict-1")
        self.assertEqual(first.status_code, 403, first.text)
        for body in (
            {"face_value_yuan": "2.00", "quantity": 1},
            {"face_value_yuan": "2.00", "quantity": 4},
            {"face_value_yuan": "2.01", "quantity": 3},
        ):
            response = await self.client.post(
                "/agent/cdks",
                headers={"Idempotency-Key": "batch-conflict-1"},
                json=body,
            )
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self.wallet_state(), (1000, 0, 0, 0))

    async def test_idempotency_key_prefix_does_not_change_an_existing_batch(self):
        first = await self.issue(amount="1.00", quantity=3, key="batch-prefix-1")
        self.assertEqual(first.status_code, 403, first.text)
        sibling = await self.issue(amount="1.00", quantity=1, key="batch-prefix-10")
        self.assertEqual(sibling.status_code, 403, sibling.text)
        retry = await self.issue(amount="1.00", quantity=3, key="batch-prefix-1")
        self.assertEqual(retry.status_code, 403, retry.text)
        self.assertEqual(await self.wallet_state(), (1000, 0, 0, 0))

    async def test_concurrent_same_batch_never_reserves(self):
        responses = await asyncio.gather(
            self.issue(amount="1.00", quantity=3, key="batch-concurrent-1"),
            self.issue(amount="1.00", quantity=3, key="batch-concurrent-1"),
        )
        self.assertTrue(all(response.status_code == 403 for response in responses), [response.text for response in responses])
        self.assertEqual(await self.wallet_state(), (1000, 0, 0, 0))

    async def test_unauthorized_agent_cannot_generate_a_batch(self):
        before = await self.wallet_state()
        response = await self.issue(quantity=2, key="batch-unauthorized-1", agent="2")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self.wallet_state(), before)
