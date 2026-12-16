"""Authenticated synthetic fixtures for authorized download regression flows."""
import base64
import json

from itsdangerous import TimestampSigner
from app.models import Account
from app.services.account_auth import account_session_payload


async def sign_in_fixture_admin(client, session_factory):
    async with session_factory() as db:
        account = Account(username="download-fixture-admin", email="download-admin@example.test",
                          password_hash="unused-fixture", role="super_admin", status="active",
                          session_version=1, must_change_password=False)
        db.add(account)
        await db.commit()
        payload = {"user": account_session_payload(account, "password")}
    signed = TimestampSigner("workbench-offline-tests").sign(base64.b64encode(json.dumps(payload).encode()))
    client.cookies.set("session", signed.decode())
