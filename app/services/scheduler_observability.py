"""Measure scheduler passes without changing cadence, results or exceptions."""
import asyncio
from functools import wraps
import logging
import time
from app.services.deployment_gate import paused

logger = logging.getLogger("app.performance.scheduler")


def observed_job(job_id, callback, *, interval_seconds):
    @wraps(callback)
    async def run(*args, **kwargs):
        if paused():
            return
        started = time.monotonic()
        phase = "completed"
        logger.debug("scheduler_job job_id=%s phase=started", job_id)
        try:
            return await callback(*args, **kwargs)
        except asyncio.CancelledError:
            phase = "cancelled"
            raise
        except Exception:
            phase = "failed"
            raise
        finally:
            elapsed = (time.monotonic() - started) * 1000
            log = logger.warning if elapsed >= interval_seconds * 1000 or phase == "failed" else logger.debug
            log("scheduler_job job_id=%s phase=%s duration_ms=%.1f interval_seconds=%s",
                job_id, phase, elapsed, interval_seconds)
    return run
