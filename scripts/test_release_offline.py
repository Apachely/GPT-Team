"""Run isolated release tests with synthetic settings and blocked outbound sockets."""
import ipaddress
import os
from pathlib import Path
import socket
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TEST_DIRECTORY = tempfile.TemporaryDirectory(prefix="team-release-offline-")
# Ignore bytecode copied from another checkout, including its stale source paths.
sys.pycache_prefix = str(Path(TEST_DIRECTORY.name) / "pycache")
os.chdir(ROOT)
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ.update({
    "DATABASE_URL": "sqlite+aiosqlite:///" + (Path(TEST_DIRECTORY.name) / "offline.db").as_posix(),
    "SECRET_KEY": "offline-release-fixture-not-production",
    "SESSION_SECRET_KEY": "offline-release-session-not-production",
    "ENCRYPTION_KEY": "offline-release-encryption-not-production",
    "ADMIN_PASSWORD": "Offline-Fixture-Password-123!",
    "SUPER_ADMIN_INITIAL_PASSWORD": "Offline-Fixture-Password-123!",
    "SESSION_COOKIE_SECURE": "false",
    "CSRF_PUBLIC_ORIGIN": "",
    "ENABLE_API_DOCS": "false",
    "PROXY": "",
    "PROXY_ENABLED": "false",
    "EPAY_ENABLED": "false",
    "EPAY_PID": "test-merchant",
    "EPAY_KEY": "offline-test-key",
    "EPAY_GATEWAY_URL": "https://pay.example.test",
    "EPAY_NOTIFY_URL": "http://127.0.0.1:8015/pay/epay/notify",
    "EPAY_RETURN_URL": "http://127.0.0.1:8015/pay/epay/return",
})
sys.dont_write_bytecode = True


def permitted(host):
    if isinstance(host, bytes):
        host = host.decode()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


connect, connect_ex, resolve = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo


def guarded_connect(sock, address):
    if isinstance(address, tuple) and not permitted(address[0]):
        raise RuntimeError("Offline release test blocked external connection")
    return connect(sock, address)


def guarded_connect_ex(sock, address):
    if isinstance(address, tuple) and not permitted(address[0]):
        raise RuntimeError("Offline release test blocked external connection")
    return connect_ex(sock, address)


def guarded_resolve(host, *args, **kwargs):
    if host is not None and not permitted(host):
        raise RuntimeError("Offline release test blocked external DNS")
    return resolve(host, *args, **kwargs)


def blocked(*args, **kwargs):
    raise RuntimeError("Offline release test blocked native HTTP")


async def blocked_async(*args, **kwargs):
    return blocked()


socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = guarded_connect, guarded_connect_ex, guarded_resolve
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine


@event.listens_for(Engine, "connect")
def fast_disposable_sqlite(connection, record):
    # Only this offline test process: avoid thousands of Windows fsyncs for
    # disposable fixture databases. Production durability is unchanged.
    if "sqlite" in type(connection).__module__:
        cursor = connection.cursor()
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.close()

with patch("curl_cffi.requests.Session.request", blocked), patch("curl_cffi.requests.AsyncSession.request", blocked_async):
    raise SystemExit(pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider",
                                 "-o", "faulthandler_timeout=120", *sys.argv[1:]]))
