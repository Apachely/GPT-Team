"""Final provider-request gate shared by every invitation entry point."""
import asyncio
from contextlib import asynccontextmanager

_manager = None


@asynccontextmanager
async def serialize_invite(account_id):
    global _manager
    # Separate from the outer Team lock: ordinary redemptions already hold it.
    from app.services.redeem_flow import _KeyedLockManager
    if _manager is None:
        _manager = _KeyedLockManager({}, {}, asyncio.Lock())
    async with _manager.acquire(str(account_id).strip().lower()):
        yield
