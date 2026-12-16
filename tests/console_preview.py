"""Loopback-only acceptance server. Uses disposable data, not the app database."""
import asyncio
import os
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Mount
import uvicorn
from app.config import settings
from app.models import Account
from app.routes import redeem
from app.services.account_auth import account_session_payload
from app.services.json_delivery import json_delivery_service
from tests.test_console_migration import ConsoleMigrationTests

fixture = ConsoleMigrationTests()
fixture.setUp()
app = fixture.app
app.include_router(redeem.router)
from app.routes import commerce_v3, register_routes
app.include_router(commerce_v3.router)
app.include_router(register_routes.router)


async def prepare_distribution_preview():
    async with fixture.Session() as db:
        account = await db.get(Account, 2)
        if account is not None:
            account.distribution_enabled = True
            account.cdk_enabled = True
            await db.commit()


asyncio.run(prepare_distribution_preview())

if os.environ.get("COMMERCE_V3_PREVIEW") == "1":
    from tests.test_commerce_v3_api import seed_v3
    asyncio.run(seed_v3(fixture.Session))
if os.environ.get("CONSOLE_PREVIEW_ASSETS"):
    from app.routes import console
    console.CONSOLE_DIR = Path(os.environ["CONSOLE_PREVIEW_ASSETS"]).resolve()
    assert (console.CONSOLE_DIR / "index.html").is_file()
    app.router.routes.insert(0, Mount("/static/console", StaticFiles(directory=console.CONSOLE_DIR)))
# Preview the original application form without changing production registration settings.
settings.agent_registration_enabled = True


async def seed_mailboxes():
    async with fixture.Session() as db:
        await json_delivery_service.import_mailboxes(
            db, "\n".join(
                f"pool-{n}@example.test----https://mail.example.test/code/{n}"
                for n in range(12)
            ), batch_id="BATCH-PREVIEW",
        )
        await db.commit()


asyncio.run(seed_mailboxes())


@app.get("/preview/admin")
async def admin_login(request: Request):
    async with fixture.Session() as db:
        request.session["user"] = account_session_payload(await db.get(Account, 1), "password")
    return RedirectResponse("/admin-v2/", status_code=303)


@app.get("/preview/agent")
async def agent_login(request: Request):
    async with fixture.Session() as db:
        request.session["user"] = account_session_payload(await db.get(Account, 2), "password")
    return RedirectResponse("/agent-v2/", status_code=303)


@app.get("/preview/admin-initial-password")
async def initial_password_login(request: Request):
    async with fixture.Session() as db:
        account = await db.get(Account, 1)
        account.must_change_password = True
        await db.commit()
        request.session["user"] = account_session_payload(account, "password")
    return RedirectResponse("/admin-v2/", status_code=303)


if __name__ == "__main__":
    try:
        with patch("app.services.team_auto_sync.synchronize", AsyncMock(return_value={"skipped": True})), \
             patch("app.register.engine.tick", AsyncMock()):
            uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("CONSOLE_PREVIEW_PORT", "8015")))
    finally:
        fixture.tearDown()
