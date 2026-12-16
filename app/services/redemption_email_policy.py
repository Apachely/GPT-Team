"""Ten-day email reuse cooldown shared by all public submission paths."""
from datetime import timedelta
from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.models import (
    RedemptionCode, RedemptionQueueJob, RedemptionRecord, TeamEmailMapping,
    WarrantyBinding, WarrantyOperation,
)
from app.utils.invite_email import normalize_invite_email
from app.utils.time_utils import get_now


EMAIL_REUSE_DAYS = 10
HISTORY_MESSAGE = "该邮箱已有历史使用记录，最近使用记录满10天且无有效绑定后可再次兑换。本次未扣次数。"
PENDING_MESSAGE = "该邮箱已有正在处理的兑换，请勿重复提交；请查看原任务或更换邮箱。本次未扣次数。"


def _matches(column, email):
    # Matches the expression indexes, including legacy mixed-case/space values.
    return func.lower(func.trim(column)) == email


async def redemption_email_conflict(db, email, *, check_pending=True):
    email = normalize_invite_email(email)
    cutoff = get_now() - timedelta(days=EMAIL_REUSE_DAYS)

    def recent(*columns):
        timestamp = func.coalesce(*columns) if len(columns) > 1 else columns[0]
        # Unknown-age imported history must not silently bypass the cooldown.
        return or_(timestamp.is_(None), timestamp > cutoff)

    history = (
        select(RedemptionRecord.id).where(_matches(RedemptionRecord.email, email),
            or_(RedemptionRecord.status == "active", recent(RedemptionRecord.redeemed_at))).exists(),
        select(RedemptionCode.id).where(
            _matches(RedemptionCode.used_by_email, email),
            or_(RedemptionCode.used_at.is_not(None),
                RedemptionCode.used_redemptions > 0,
                RedemptionCode.status.in_(("used", "warranty_active", "expired", "destroyed", "closing"))),
            recent(RedemptionCode.used_at, RedemptionCode.created_at),
        ).exists(),
        select(TeamEmailMapping.id).where(
            _matches(TeamEmailMapping.email, email),
            TeamEmailMapping.status.in_(("invited", "joined", "removed")),
            or_(TeamEmailMapping.status.in_(("invited", "joined")),
                recent(TeamEmailMapping.last_seen_at, TeamEmailMapping.created_at)),
        ).exists(),
        select(WarrantyBinding.id).where(
            _matches(WarrantyBinding.email, email),
            or_(WarrantyBinding.record_id.is_not(None),
                WarrantyBinding.state.in_(("invited", "joined", "releasing"))),
            or_(WarrantyBinding.state != "removed", recent(WarrantyBinding.created_at)),
        ).exists(),
        select(RedemptionQueueJob.id).where(
            _matches(RedemptionQueueJob.email, email),
            RedemptionQueueJob.delivery_mode == "invite",
            RedemptionQueueJob.status == "completed",
            recent(RedemptionQueueJob.finished_at, RedemptionQueueJob.created_at),
        ).exists(),
        select(WarrantyOperation.id).where(
            _matches(WarrantyOperation.email, email),
            WarrantyOperation.kind.in_(("add", "replace")),
            WarrantyOperation.status == "completed",
            recent(WarrantyOperation.finished_at, WarrantyOperation.created_at),
        ).exists(),
    )
    if await db.scalar(select(or_(*history))):
        return HISTORY_MESSAGE
    if check_pending:
        pending = (
            select(RedemptionQueueJob.id).where(
                _matches(RedemptionQueueJob.email, email),
                RedemptionQueueJob.delivery_mode == "invite",
                RedemptionQueueJob.status.in_(("queued", "processing", "needs_review")),
            ).exists(),
            select(WarrantyOperation.id).where(
                _matches(WarrantyOperation.email, email),
                WarrantyOperation.kind.in_(("add", "replace")),
                WarrantyOperation.status.in_(("queued", "running", "review", "waiting_user")),
            ).exists(),
        )
        if await db.scalar(select(or_(*pending))):
            return PENDING_MESSAGE
    return None


async def require_unused_redemption_email(db, email):
    message = await redemption_email_conflict(db, email)
    if message:
        raise HTTPException(409, message)


def ensure_history_indexes(cursor):
    """Add lookup indexes only; never rewrite or remove historical data."""
    for table, column in (
        ("redemption_records", "email"),
        ("redemption_codes", "used_by_email"),
        ("team_email_mappings", "email"),
        ("warranty_bindings", "email"),
        ("redemption_queue_jobs", "email"),
        ("warranty_operations", "email"),
    ):
        if cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            cursor.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_email_history "
                f"ON {table}(lower(trim({column})))"
            )
