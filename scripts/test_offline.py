"""Run regression tests with synthetic settings and no external HTTP access."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ.update({
    "DATABASE_URL": "sqlite+aiosqlite:////tmp/remediation-tests.db",
    "SECRET_KEY": "offline-regression-not-production-secret",
    "SESSION_SECRET_KEY": "offline-regression-not-production-session",
    "ENCRYPTION_KEY": "offline-regression-not-production-encryption",
    "ADMIN_PASSWORD": "Offline-Regression-Password-123!",
    "SUPER_ADMIN_INITIAL_PASSWORD": "Offline-Regression-Password-123!",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
})

def blocked(*args, **kwargs):
    raise RuntimeError("External HTTP disabled during regression tests")

async def blocked_async(*args, **kwargs):
    return blocked()

import requests
import curl_cffi.requests
import httpx
requests.sessions.Session.request = blocked
curl_cffi.requests.AsyncSession.request = blocked_async
async_send, sync_send = httpx.AsyncClient.send, httpx.Client.send

async def guarded_async(client, request, *args, **kwargs):
    if isinstance(client._transport, httpx.AsyncHTTPTransport):
        return blocked()
    return await async_send(client, request, *args, **kwargs)

def guarded_sync(client, request, *args, **kwargs):
    if isinstance(client._transport, httpx.HTTPTransport):
        return blocked()
    return sync_send(client, request, *args, **kwargs)

httpx.AsyncClient.send = guarded_async
httpx.Client.send = guarded_sync
import pytest
raise SystemExit(pytest.main(sys.argv[1:] or ["tests", "-q"]))
