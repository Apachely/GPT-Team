"""In-process serialization for redemption lifecycle mutations.

Production currently runs one application worker. These keyed locks close the
SQLite gap where ``SELECT ... FOR UPDATE`` is silently ignored, so an admin
duration edit cannot race an automatic expiry for the same code.
"""
import asyncio
import threading
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from typing import AsyncIterator, Dict, Iterable, Tuple


_RegistryKey = Tuple[asyncio.AbstractEventLoop, str, str]
_locks: Dict[_RegistryKey, asyncio.Lock] = {}
_references: Dict[_RegistryKey, int] = {}
_guard = threading.Lock()
REDEMPTION_CLAIM_TIMEOUT = timedelta(minutes=10)


def redemption_claim_is_active(redemption_code, *, now=None) -> bool:
    claimed_at = getattr(redemption_code, "redeeming_at", None)
    token = getattr(redemption_code, "redeeming_token", None)
    if not token or claimed_at is None:
        return False
    if now is None:
        from app.utils.time_utils import get_now

        now = get_now()
    return claimed_at >= now - REDEMPTION_CLAIM_TIMEOUT


@asynccontextmanager
async def lock_code_lifecycle(code: str, *, namespace: str = "code") -> AsyncIterator[None]:
    key = str(code or "").strip()
    registry_key = (asyncio.get_running_loop(), namespace, key)
    with _guard:
        lock = _locks.get(registry_key)
        if lock is None:
            lock = asyncio.Lock()
            _locks[registry_key] = lock
        _references[registry_key] = _references.get(registry_key, 0) + 1

    acquired = False
    try:
        await lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with _guard:
            remaining = _references.get(registry_key, 1) - 1
            if remaining <= 0:
                _references.pop(registry_key, None)
                if _locks.get(registry_key) is lock and not lock.locked():
                    _locks.pop(registry_key, None)
            else:
                _references[registry_key] = remaining


@asynccontextmanager
async def lock_code_lifecycles(codes: Iterable[str]) -> AsyncIterator[None]:
    keys = sorted({str(code or "").strip() for code in codes if str(code or "").strip()})
    async with AsyncExitStack() as stack:
        for key in keys:
            await stack.enter_async_context(lock_code_lifecycle(key))
        yield
