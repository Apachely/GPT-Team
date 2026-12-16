"""Isolated browser fixture: python tests/preview_admin_motion.py.

Uses a temporary database and loopback-only test login. Never deploy this server.
"""
import asyncio
import runpy
import sys
from pathlib import Path

import uvicorn
from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
fixture_type = runpy.run_path(str(ROOT / "tests/test_admin_json_assets.py"))["AdminJsonAssetsTests"]
fixture = fixture_type()
fixture.setUp()
app = fixture.client.app
from app.routes import auth
app.include_router(auth.router)
app.mount("/static", StaticFiles(directory=ROOT / "app/static"), name="static")


async def seed():
    from app.models import CredentialAsset, ProvisioningJob, ProvisioningMailbox
    from app.services.json_delivery import json_delivery_service
    from app.utils.time_utils import get_now

    async with fixture.Session() as db:
        await json_delivery_service.import_mailboxes(
            db, "\n".join(f"pool-{n}@example.test----https://mail.example.test/code/{n}" for n in range(8)),
            batch_id="BATCH-PREVIEW",
        )
        for index, (status, stage, error) in enumerate([
            ("processing", "workspace", None),
            ("manual_required", "register", "Fixture executor unavailable"),
            ("retryable_failed", "export", "Fixture upstream timeout"),
            ("paused", "verify", None),
        ]):
            mailbox = ProvisioningMailbox(
                email_normalized=f"preview-{index}@example.test", verification_url_encrypted="test-only",
                source_fingerprint=f"preview-{index}", batch_id="BATCH-DEMO", status="queued",
            )
            db.add(mailbox)
            await db.flush()
            job = ProvisioningJob(
                public_job_id=f"task-preview-{index}", mailbox_id=mailbox.id, status=status, stage=stage,
                error_code="PROVIDER_ADAPTER_REQUIRED" if index == 1 else ("EXPORT_TIMEOUT" if index == 2 else None),
                error_message=error, started_at=get_now(), attempt_count=1,
            )
            db.add(job)
            await db.flush()
            json_delivery_service.record_job_event(db, job, error or "Fixture event", level="ERROR" if error else "INFO")
        db.add(CredentialAsset(
            asset_uuid="asset-preview-001", email_normalized="inventory@example.test",
            payload_encrypted="test-only", payload_fingerprint="preview-asset-001",
            status="ready", source_job_id=2,
        ))
        await db.commit()


@app.get("/preview/login")
async def preview_login(request: Request):
    from app.models import Account
    from app.services.account_auth import account_session_payload
    async with fixture.Session() as db:
        request.session["user"] = account_session_payload(await db.get(Account, 1), "password")
    return RedirectResponse("/admin/json-assets?section=jobs", status_code=303)


if __name__ == "__main__":
    try:
        asyncio.run(seed())
        uvicorn.run(app, host="127.0.0.1", port=8013)
    finally:
        fixture.tearDown()
