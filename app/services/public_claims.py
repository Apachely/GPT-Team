"""Read-only, anonymous JSON stock and successful customer claim history."""
from __future__ import annotations

import logging

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CredentialAsset,
    CredentialDeliveryRecord,
    CredentialDownloadEvent,
    ProvisioningJob,
    RedemptionCode,
    RedemptionRecord,
)
from app.register.models import RefreshJob
from app.services.json_delivery import available_asset_conditions
from app.utils.time_utils import to_app_timezone_iso

logger = logging.getLogger(__name__)
PUBLIC_CLAIM_LIMIT = 20


async def get_json_inventory(db: AsyncSession) -> dict:
    """Count the same allocatable assets as fulfillment, except active repairs.

    A source job ID is provenance, not itself a stock hold. Only explicitly
    unfinished jobs associated with this asset exclude it. EXISTS predicates
    keep several historical task rows from multiplying an asset's count.
    """
    unfinished_production = select(ProvisioningJob.id).where(
        or_(
            ProvisioningJob.id == CredentialAsset.source_job_id,
            ProvisioningJob.result_asset_id == CredentialAsset.id,
        ),
        ProvisioningJob.status.in_(
            ("queued", "processing", "retryable_failed", "manual_required", "paused")
        ),
    ).exists()
    active_repair = select(RefreshJob.id).where(
        RefreshJob.asset_id == CredentialAsset.id,
        RefreshJob.status.in_(("pending", "running")),
    ).exists()
    rows = await db.execute(
        select(CredentialAsset.seat_type, func.count(func.distinct(CredentialAsset.id)))
        .where(*available_asset_conditions(), ~unfinished_production, ~active_repair)
        .group_by(CredentialAsset.seat_type)
    )
    counts = dict(rows.all())
    standard = int(counts.get("standard", 0))
    premium = int(counts.get("premium", 0))
    return {
        "status": "ready",
        "available": standard + premium,
        "standard_available": standard,
        "premium_available": premium,
    }


async def get_claim_activity(db: AsyncSession, *, pool_type: str = "normal") -> list[dict]:
    """One first successful claim per original card; never infer a download.

    Delivery creation and token consumption precede response transmission.
    Only a completed ordinary customer download event supplies a JSON time.
    Reissues update the same delivery, whose code ID is unique; replacement
    deliveries, repair downloads and admin exports cannot become new claims.
    """
    first_json = (
        select(
            RedemptionCode.id.label("code_id"),
            RedemptionCode.code,
            CredentialAsset.seat_type,
            CredentialDownloadEvent.completed_at.label("occurred_at"),
            func.row_number().over(
                partition_by=RedemptionCode.id,
                order_by=(CredentialDownloadEvent.completed_at, CredentialDownloadEvent.id),
            ).label("claim_rank"),
        )
        .select_from(CredentialDownloadEvent)
        .join(CredentialDeliveryRecord, CredentialDeliveryRecord.id == CredentialDownloadEvent.delivery_id)
        .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
        # Use the event's historical asset, not a subsequently replaced file.
        .join(CredentialAsset, CredentialAsset.id == CredentialDownloadEvent.asset_id)
        .where(
            RedemptionCode.pool_type == pool_type,
            RedemptionCode.delivery_mode_snapshot == "json",
            CredentialDeliveryRecord.replacement_of_id.is_(None),
            CredentialDownloadEvent.source == "redemption",
            CredentialDownloadEvent.outcome == "sent",
            CredentialDownloadEvent.completed_at.is_not(None),
            CredentialAsset.seat_type.in_(("standard", "premium")),
        )
        .subquery()
    )
    first_seat = (
        select(
            RedemptionCode.id.label("code_id"),
            RedemptionCode.code,
            RedemptionRecord.seat_type,
            RedemptionRecord.redeemed_at.label("occurred_at"),
            func.row_number().over(
                partition_by=RedemptionCode.id,
                order_by=(RedemptionRecord.redeemed_at, RedemptionRecord.id),
            ).label("claim_rank"),
        )
        .select_from(RedemptionRecord)
        .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
        .where(
            RedemptionCode.pool_type == pool_type,
            RedemptionCode.delivery_mode_snapshot == "invite",
            # These are the lifecycle states of a successful invitation;
            # failed/queued attempts live in RedemptionQueueJob instead.
            RedemptionRecord.status.in_(("active", "expired", "revoked")),
            RedemptionRecord.redeemed_at.is_not(None),
            RedemptionRecord.seat_type.in_(("standard", "premium")),
        )
        .subquery()
    )

    from app.services.team import TeamService

    activity = []
    for kind, source in (("json", first_json), ("seat", first_seat)):
        rows = await db.execute(
            select(source.c.code_id, source.c.code, source.c.seat_type, source.c.occurred_at)
            .where(source.c.claim_rank == 1)
            .order_by(source.c.occurred_at.desc(), source.c.code_id.desc())
            .limit(PUBLIC_CLAIM_LIMIT)
        )
        for row in rows:
            activity.append({
                "kind": kind,
                "seat_type": row.seat_type,
                "masked_code": TeamService._mask_public_redemption_code(row.code),
                "status": "downloaded" if kind == "json" else "redeemed",
                "status_label": "已下载" if kind == "json" else "已兑换",
                "occurred_at": to_app_timezone_iso(row.occurred_at),
            })
    activity.sort(key=lambda item: item["occurred_at"], reverse=True)
    return activity[:PUBLIC_CLAIM_LIMIT]


async def get_public_redemption_overview(db: AsyncSession, *, pool_type: str = "normal") -> dict:
    """Add public claim data without changing the sellable-seat contract."""
    from app.services.team import TeamService

    overview = dict(await TeamService().get_public_seat_overview(db, pool_type=pool_type))
    try:
        async with db.begin_nested():
            overview["json_inventory"] = await get_json_inventory(db)
    except Exception:
        # Unknown inventory must never be represented as zero or a stale count.
        logger.warning("Public JSON inventory could not be queried")
        overview["json_inventory"] = {
            "status": "unavailable", "available": None,
            "standard_available": None, "premium_available": None,
        }
    try:
        async with db.begin_nested():
            overview["claim_activity"] = await get_claim_activity(db, pool_type=pool_type)
    except Exception:
        logger.warning("Public claim activity could not be queried")
        overview["claim_activity"] = []
    return overview
