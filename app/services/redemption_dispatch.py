"""Shared database-backed capacity and FIFO order for both redemption queues."""
from sqlalchemy import Integer, String, and_, case, cast, func, literal, or_, select, union_all

from app.models import RedemptionQueueJob, Setting, WarrantyOperation
from app.utils.time_utils import get_now

CONCURRENCY_KEY = "redemption_concurrency"
MAX_CONCURRENCY = 10


def concurrency_limit():
    raw = select(cast(Setting.value, Integer)).where(
        Setting.key == CONCURRENCY_KEY).scalar_subquery()
    return case((raw.between(1, MAX_CONCURRENCY), raw), else_=1)


async def configured_concurrency(db):
    return int(await db.scalar(select(concurrency_limit())))


def ready_queue(now=None):
    now = now or get_now()
    return union_all(
        select(literal("ordinary").label("source"),
               cast(RedemptionQueueJob.id, String).label("job_id"),
               RedemptionQueueJob.created_at.label("ready_at")).where(
                   RedemptionQueueJob.status == "queued"),
        select(literal("warranty").label("source"), WarrantyOperation.id.label("job_id"),
               func.coalesce(WarrantyOperation.lease_until, WarrantyOperation.created_at).label("ready_at")).where(
                   WarrantyOperation.kind != "close",
                   WarrantyOperation.status.in_(("queued", "review")),
                   or_(WarrantyOperation.lease_until.is_(None), WarrantyOperation.lease_until <= now)),
    ).subquery()


def execution_available():
    # Evaluated inside each conditional UPDATE, not a stale pre-dispatch read.
    ordinary = select(func.count()).select_from(RedemptionQueueJob).where(
        RedemptionQueueJob.status == "processing").scalar_subquery()
    warranty = select(func.count()).select_from(WarrantyOperation).where(
        WarrantyOperation.status == "running", WarrantyOperation.kind != "close").scalar_subquery()
    return ordinary + warranty < concurrency_limit()


async def is_next(db, source, job_id):
    queue = ready_queue()
    row = (await db.execute(select(queue).order_by(
        queue.c.ready_at, queue.c.source, queue.c.job_id).limit(1))).first()
    return bool(row and row.source == source and row.job_id == str(job_id))


async def queue_details(db, source, job_id):
    queue = ready_queue()
    own = (await db.execute(select(queue).where(
        queue.c.source == source, queue.c.job_id == str(job_id)))).first()
    ordinary = await db.scalar(select(func.count()).select_from(RedemptionQueueJob).where(
        RedemptionQueueJob.status == "processing"))
    warranty = await db.scalar(select(func.count()).select_from(WarrantyOperation).where(
        WarrantyOperation.status == "running", WarrantyOperation.kind != "close"))
    running = int(ordinary or 0) + int(warranty or 0)
    waiting = 0
    if own:
        waiting = await db.scalar(select(func.count()).select_from(queue).where(or_(
            queue.c.ready_at < own.ready_at,
            and_(queue.c.ready_at == own.ready_at, queue.c.source < own.source),
            and_(queue.c.ready_at == own.ready_at, queue.c.source == own.source,
                 queue.c.job_id < own.job_id),
        )))
    ahead = int(waiting or 0) + running if own else 0
    return {"queue_waiting": bool(own), "ahead_count": ahead,
            "waiting_ahead_count": int(waiting or 0), "running_count": running,
            "position": ahead + 1 if own else 0, "max_running": await configured_concurrency(db)}
