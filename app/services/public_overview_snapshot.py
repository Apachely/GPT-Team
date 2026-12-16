"""Short-lived display snapshots; fulfillment never consumes this cache."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import time

from anyio import CancelScope
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.public_claims import get_public_redemption_overview


@dataclass(frozen=True)
class OverviewSnapshot:
    value: dict
    encoded: str
    revision: str
    expires_at: float


class OverviewSnapshots:
    def __init__(self, ttl=3.0, timeout=10.0):
        self.ttl = ttl
        self.timeout = timeout
        self._loop = None
        self._entries = {}
        self._pending = {}

    async def get(self, key, loader):
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._entries = {}
            self._pending = {}
        cached = self._entries.get(key)
        if cached is not None and cached.expires_at > time.monotonic():
            return cached
        task = self._pending.get(key)
        if task is None:
            task = loop.create_task(self._load(key, loader))
            self._pending[key] = task
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        # A disconnected viewer must not cancel work shared by other viewers.
        return await asyncio.shield(task)

    async def _load(self, key, loader):
        try:
            value = await asyncio.wait_for(loader(), timeout=self.timeout)
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            snapshot = OverviewSnapshot(
                value, encoded, hashlib.sha256(encoded.encode()).hexdigest()[:24],
                time.monotonic() + self.ttl,
            )
            self._entries[key] = snapshot
            return snapshot
        finally:
            self._pending.pop(key, None)


public_overview_snapshots = OverviewSnapshots()


async def public_overview_snapshot(db: AsyncSession, *, pool_type="normal"):
    bind = db.bind

    async def load():
        # Do not retain the initiating HTTP request's session or transaction.
        session = AsyncSession(bind=bind, expire_on_commit=False, autoflush=False)
        try:
            return await get_public_redemption_overview(session, pool_type=pool_type)
        finally:
            with CancelScope(shield=True):
                await session.close()

    return await public_overview_snapshots.get((bind, pool_type), load)
