"""Reconcile interrupted browser work before this single-worker deployment dispatches."""
import json
from sqlalchemy import select, update
from app.database import AsyncSessionLocal
from app.models import ProvisioningJob, ProvisioningJobEvent, ProvisioningBatch
from app.register.models import AccountOperation, RegisteredAccount
from app.utils.time_utils import get_now

RESTART_MESSAGE = "服务重启导致执行中断，原账号与已完成结果已保留；请核对后重试未完成步骤。"


async def recover_interrupted_tasks():
    # Run only during startup, before schedulers. Runtime lease expiry remains separate.
    now = get_now()
    counts = {"operations": 0, "jobs": 0, "accounts": 0}
    async with AsyncSessionLocal() as db:
        operations = (await db.scalars(select(AccountOperation).where(AccountOperation.status.in_(("running", "cancelling"))))).all()
        for job in operations:
            events = json.loads(job.events_json or "[]")
            events.append({"id": (events[-1].get("id") or len(events)) + 1 if events else 1,
                           "time": now.isoformat(timespec="seconds"), "level": "WARN", "message": RESTART_MESSAGE})
            job.events_json = json.dumps(events, ensure_ascii=False)
            job.status, job.error_message, job.finished_at = "failed", RESTART_MESSAGE, now
            job.run_token = job.lease_expires_at = None
            counts["operations"] += 1
        jobs = (await db.scalars(select(ProvisioningJob).where(ProvisioningJob.status == "processing"))).all()
        for job in jobs:
            job.status, job.error_code, job.error_message = "manual_required", "INTERRUPTED", RESTART_MESSAGE
            job.action, job.finished_at = "服务重启，待核对", now
            job.lease_owner = job.lease_expires_at = job.next_retry_at = None
            db.add(ProvisioningJobEvent(job_id=job.id, level="WARN", stage=job.stage, status=job.status, message=RESTART_MESSAGE))
            if job.execution_batch_id:
                await db.execute(update(ProvisioningBatch).where(ProvisioningBatch.id == job.execution_batch_id,
                    ProvisioningBatch.state == "active").values(state="paused", pause_reason=RESTART_MESSAGE))
            counts["jobs"] += 1
        result = await db.execute(update(RegisteredAccount).where(RegisteredAccount.oauth_status == "running")
            .values(oauth_status="pending", oauth_error=RESTART_MESSAGE, oauth_run_token=None,
                    oauth_lease_expires_at=None, oauth_checked_at=now))
        counts["accounts"] = result.rowcount
        # This runs before workers start; only genuinely interrupted joins are reset.
        await db.execute(update(RegisteredAccount).where(RegisteredAccount.join_status == "joining")
            .values(join_status="pending_confirmation"))
        await db.commit()
    return counts
