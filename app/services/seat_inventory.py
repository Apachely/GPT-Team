"""Seat inventory reservations for agent-issued Team cards."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (AgentCodeAllocation, RedemptionCode, RedemptionRecord, SeatReservation, Team, TeamSeatPool,
                        WarrantyBinding, WarrantyMemberGuard, WarrantyOperation)
from app.services.lifecycle_lock import lock_code_lifecycle, redemption_claim_is_active
from app.utils.time_utils import get_now
from app.utils.warranty_seats import warranty_seat_enabled_clause
from app.services.product_inventory import allowed_team_ids, workspace_policy_from_code


class SeatInventoryError(Exception):
    pass


class _ReservationTransitionSkipped(Exception):
    pass


class SeatInventoryService:
    async def reserve_for_allocation(
        self,
        session: AsyncSession,
        *,
        product_id: int,
        agent_id: int,
        order_item_id: int,
        allocation: AgentCodeAllocation,
        redemption_code: RedemptionCode,
        warranty_required: bool,
        seat_type: str = "standard",
        available_at: datetime,
        expires_at: datetime,
    ) -> SeatReservation:
        """Atomically reserve one compatible seat and bind it to one card."""
        now = get_now()
        seat_type = str(seat_type or "standard").strip().lower()
        if seat_type not in {"standard", "premium"}:
            raise SeatInventoryError("不支持的席位类型")
        from app.services.team import TeamService

        team_ids = allowed_team_ids(workspace_policy_from_code(redemption_code))
        scope = [Team.id.in_(team_ids)] if team_ids is not None else []
        team_id = None
        if seat_type == "premium":
            candidate_ids = list((await session.execute(
                select(Team.id)
                .join(TeamSeatPool, TeamSeatPool.team_id == Team.id)
                .where(
                    *scope,
                    Team.pool_type == "normal",
                    Team.status.in_(("active", "full")),
                    Team.identity_status != "invalid",
                    Team.redemption_enabled.is_(True),
                    TeamSeatPool.seat_type == "premium",
                    TeamSeatPool.enabled.is_(True),
                    warranty_seat_enabled_clause(seat_type, warranty_required),
                    (Team.expires_at.is_(None) | (Team.expires_at >= now)),
                )
                .order_by(Team.id.asc())
            )).scalars().all())
            team_service = TeamService()
            for candidate_id in candidate_ids:
                # Orders and public redemptions must share the same atomic
                # provider/local capacity gate instead of deducting holds twice.
                result = await team_service.reserve_premium_seat_if_available(
                    candidate_id, session, warranty_required=warranty_required,
                )
                if result["success"]:
                    team_id = int(candidate_id)
                    break
            if team_id is None:
                raise SeatInventoryError("高级席位库存不足，请稍后再试")
        else:
            occupancy = Team.current_members + Team.reserved_members
            last_reserved_at = (
                select(func.max(SeatReservation.reserved_at))
                .where(SeatReservation.team_id == Team.id)
                .correlate(Team)
                .scalar_subquery()
            )
            candidate_ids = list((await session.execute(
                select(Team.id)
                .where(
                    *scope,
                    Team.pool_type == "normal",
                    Team.status.in_(("active", "full")),
                    Team.identity_status != "invalid",
                    Team.redemption_enabled.is_(True),
                    warranty_seat_enabled_clause(seat_type, warranty_required),
                    (Team.expires_at.is_(None) | (Team.expires_at >= now)),
                )
                .order_by(
                    occupancy.asc(),
                    last_reserved_at.asc().nullsfirst(),
                    Team.id.asc(),
                )
            )).scalars().all())
            for candidate_id in candidate_ids:
                result = await session.execute(
                    update(Team)
                    .where(
                        Team.id == candidate_id,
                        Team.pool_type == "normal",
                        Team.status.in_(("active", "full")),
                        Team.redemption_enabled.is_(True),
                        warranty_seat_enabled_clause(seat_type, warranty_required),
                        TeamService._standard_seat_capacity_condition(),
                        (Team.expires_at.is_(None) | (Team.expires_at >= now)),
                    )
                    .values(
                        reserved_members=Team.reserved_members + 1,
                        status=case(
                            (Team.current_members + Team.reserved_members + 1 >= Team.max_members, "full"),
                            else_="active",
                        ),
                    )
                )
                if (result.rowcount or 0) > 0:
                    team_id = int(candidate_id)
                    break
            if team_id is None:
                label = "质保" if warranty_required else "非质保"
                raise SeatInventoryError(f"{label}席位库存不足，请稍后再试")

        reservation = SeatReservation(
            team_id=team_id,
            product_id=product_id,
            agent_id=agent_id,
            order_item_id=order_item_id,
            allocation_id=allocation.id,
            redemption_code_id=redemption_code.id,
            status="reserved",
            seat_type=seat_type,
            available_at=available_at,
            expires_at=expires_at,
        )
        session.add(reservation)
        await session.flush()
        return reservation

    async def reservation_for_code(
        self, session: AsyncSession, code: str, *, lock: bool = False,
    ) -> SeatReservation | None:
        stmt = (
            select(SeatReservation)
            .join(RedemptionCode, RedemptionCode.id == SeatReservation.redemption_code_id)
            .where(RedemptionCode.code == code)
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await session.execute(stmt)).scalar_one_or_none()

    async def consume_reservation(
        self, session: AsyncSession, reservation: SeatReservation,
    ) -> None:
        """Convert an order reservation into a real occupied seat after invite success."""
        reservation_id = int(reservation.id)
        try:
            async with session.begin_nested():
                fresh = (await session.execute(
                    select(SeatReservation)
                    .where(SeatReservation.id == reservation_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if fresh is None:
                    raise SeatInventoryError("卡密席位预留记录不存在")
                if fresh.status == "redeemed":
                    return
                if fresh.status != "reserved":
                    raise SeatInventoryError("该卡密的席位预留状态已失效")

                redeemed_at = get_now()
                claimed = await session.execute(
                    update(SeatReservation)
                    .where(
                        SeatReservation.id == reservation_id,
                        SeatReservation.status == "reserved",
                    )
                    .values(status="redeemed", redeemed_at=redeemed_at)
                    .execution_options(synchronize_session=False)
                )
                if (claimed.rowcount or 0) != 1:
                    raise SeatInventoryError("该卡密的席位预留状态已失效")

                allocation_result = await session.execute(
                    update(AgentCodeAllocation)
                    .where(
                        AgentCodeAllocation.id == fresh.allocation_id,
                        AgentCodeAllocation.status == "allocated",
                    )
                    .values(status="redeemed", redeemed_at=redeemed_at, voided_at=None)
                    .execution_options(synchronize_session=False)
                )
                if (allocation_result.rowcount or 0) != 1:
                    raise SeatInventoryError("该卡密的订单分配状态已失效")

                if fresh.seat_type == "premium":
                    inventory_result = await session.execute(
                        update(TeamSeatPool)
                        .where(
                            TeamSeatPool.team_id == fresh.team_id,
                            TeamSeatPool.reserved_count > 0,
                        )
                        .values(
                            reserved_count=TeamSeatPool.reserved_count - 1,
                            remote_member_count=TeamSeatPool.remote_member_count + 1,
                        )
                    )
                    error = "高级席位预留计数异常，请联系管理员"
                else:
                    inventory_result = await session.execute(
                        update(Team)
                        .where(Team.id == fresh.team_id, Team.reserved_members > 0)
                        .values(
                            reserved_members=Team.reserved_members - 1,
                            current_members=Team.current_members + 1,
                            status=case(
                                (Team.current_members + Team.reserved_members >= Team.max_members, "full"),
                                else_="active",
                            ),
                        )
                    )
                    error = "席位预留计数异常，请联系管理员"
                if (inventory_result.rowcount or 0) != 1:
                    raise SeatInventoryError(error)
                if fresh.seat_type == "premium":
                    # Keep the public/admin inventory aligned with a successful
                    # invite immediately; the next upstream sync will reconcile
                    # the optimistic pending-invite count.
                    from app.services.team import TeamService

                    team = await session.get(Team, fresh.team_id)
                    if team is not None:
                        TeamService._bump_premium_snapshot_after_invite(team)
        except SeatInventoryError:
            raise

        await session.refresh(reservation)

    async def release_reservation(
        self,
        session: AsyncSession,
        reservation: SeatReservation,
        *,
        status: str,
        reason: str,
        force: bool = False,
    ) -> bool:
        reservation_id = int(reservation.id)
        try:
            async with session.begin_nested():
                fresh = (await session.execute(
                    select(SeatReservation)
                    .where(SeatReservation.id == reservation_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if fresh is None or fresh.status != "reserved":
                    raise _ReservationTransitionSkipped()

                code = (await session.execute(
                    select(RedemptionCode)
                    .where(RedemptionCode.id == fresh.redemption_code_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )).scalar_one_or_none()
                if code is not None and redemption_claim_is_active(code) and not force:
                    # force 仅用于管理员强制退款：兑换预占已超时(claim_is_active 为 False)
                    # 时本就放行；仍在有效预占内的卡不允许被强制退款打断。
                    raise _ReservationTransitionSkipped()
                if code is not None and code.redemption_policy == "multi_account" and not force:
                    # This reservation may be the only hold protecting an
                    # uncertain upstream invite. Only completed warranty
                    # cleanup may release it, including after an expiry.
                    # 管理员强制退款时跳过该校验：调用方已确认无在途任务/有效绑定。
                    operation = await session.scalar(select(WarrantyOperation.id).where(
                        WarrantyOperation.card_id == code.id, WarrantyOperation.kind != "close",
                        WarrantyOperation.status.in_(("queued", "running", "review"))).limit(1))
                    binding = await session.scalar(select(WarrantyBinding.id).where(
                        WarrantyBinding.card_id == code.id, WarrantyBinding.state != "removed").limit(1))
                    guard = await session.scalar(select(WarrantyMemberGuard.key).where(
                        or_(WarrantyMemberGuard.owner.is_not(None), WarrantyMemberGuard.phase != "idle"),
                        or_(WarrantyMemberGuard.owner.in_(select(WarrantyOperation.id).where(WarrantyOperation.card_id == code.id)),
                            select(WarrantyBinding.id).where(
                                WarrantyBinding.card_id == code.id,
                                WarrantyBinding.account_id == WarrantyMemberGuard.account_id,
                                WarrantyBinding.email == WarrantyMemberGuard.email).exists())).limit(1))
                    if operation or binding or guard:
                        raise _ReservationTransitionSkipped()

                now = get_now()
                claimed = await session.execute(
                    update(SeatReservation)
                    .where(
                        SeatReservation.id == reservation_id,
                        SeatReservation.status == "reserved",
                    )
                    .values(
                        status=status,
                        released_at=now,
                        release_reason=reason,
                    )
                    .execution_options(synchronize_session=False)
                )
                if (claimed.rowcount or 0) != 1:
                    raise _ReservationTransitionSkipped()

                allocation_result = await session.execute(
                    update(AgentCodeAllocation)
                    .where(
                        AgentCodeAllocation.id == fresh.allocation_id,
                        AgentCodeAllocation.status == "allocated",
                    )
                    .values(
                        status=status,
                        voided_at=now if status == "voided" else None,
                    )
                    .execution_options(synchronize_session=False)
                )
                if (allocation_result.rowcount or 0) != 1:
                    raise _ReservationTransitionSkipped()

                if fresh.seat_type == "premium":
                    inventory_result = await session.execute(
                        update(TeamSeatPool)
                        .where(
                            TeamSeatPool.team_id == fresh.team_id,
                            TeamSeatPool.reserved_count > 0,
                        )
                        .values(reserved_count=TeamSeatPool.reserved_count - 1)
                    )
                else:
                    inventory_result = await session.execute(
                        update(Team)
                        .where(Team.id == fresh.team_id, Team.reserved_members > 0)
                        .values(
                            reserved_members=Team.reserved_members - 1,
                            status=case(
                                (Team.status.not_in(("active", "full")), Team.status),
                                (Team.current_members + Team.reserved_members - 1 >= Team.max_members, "full"),
                                else_="active",
                            ),
                        )
                    )
                if (inventory_result.rowcount or 0) != 1:
                    raise _ReservationTransitionSkipped()

                if code is not None and code.used_at is None:
                    code.status = "destroyed" if status == "voided" else "expired"
        except _ReservationTransitionSkipped:
            return False

        await session.refresh(reservation)
        return True

    async def expire_unredeemed(self, session: AsyncSession, *, limit: int = 500) -> dict[str, int]:
        now = get_now()
        rows = list((await session.execute(
            select(SeatReservation.id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == SeatReservation.redemption_code_id)
            .where(
                SeatReservation.status == "reserved",
                RedemptionCode.redemption_policy != "multi_account",
                SeatReservation.expires_at.is_not(None),
                SeatReservation.expires_at <= now,
            )
            .order_by(SeatReservation.expires_at.asc())
            .limit(limit)
        )).all())
        await session.rollback()
        released = 0
        for reservation_id, code in rows:
            async with lock_code_lifecycle(code):
                # The initial candidate list may be stale by the time this lock
                # is acquired. Start a fresh transaction and re-check the actual
                # reservation deadline before releasing inventory.
                await session.rollback()
                reservation = await session.get(
                    SeatReservation,
                    int(reservation_id),
                    populate_existing=True,
                )
                if (
                    reservation is None
                    or reservation.status != "reserved"
                    or reservation.expires_at is None
                    or reservation.expires_at > get_now()
                ):
                    await session.rollback()
                    continue
                if await self.release_reservation(
                    session,
                    reservation,
                    status="expired_unredeemed",
                    reason="absolute_expiry",
                ):
                    released += 1
                    await session.commit()
                else:
                    await session.rollback()
        return {"scanned": len(rows), "released": released}

    async def mark_redeemed_expired(self, session: AsyncSession, code: str) -> None:
        reservation = await self.reservation_for_code(session, code)
        allocation = None
        reservation_status = reservation.status if reservation is not None else None
        has_redemption_history = bool(await session.scalar(
            select(RedemptionRecord.id).where(
                RedemptionRecord.code == code,
            ).limit(1)
        ))
        if reservation is not None and (
            reservation.status == "redeemed"
            or (
                reservation.status == "expired_unredeemed"
                and has_redemption_history
            )
        ):
            reservation.status = "expired_redeemed"
            reservation.released_at = get_now()
            reservation.release_reason = "usage_expired"
            allocation = await session.get(AgentCodeAllocation, reservation.allocation_id)
        if allocation is None:
            allocation = (await session.execute(
                select(AgentCodeAllocation)
                .join(RedemptionCode, RedemptionCode.id == AgentCodeAllocation.redemption_code_id)
                .where(RedemptionCode.code == code)
            )).scalar_one_or_none()
        reservation_allows_expiry = reservation_status in {
            "redeemed",
            "expired_redeemed",
        } or (
            reservation_status == "expired_unredeemed"
            and has_redemption_history
        )
        allocation_allows_expiry = (
            reservation is None and allocation is not None and allocation.status == "redeemed"
        )
        if allocation is not None and (
            reservation_allows_expiry or allocation_allows_expiry
        ):
            allocation.status = "expired_redeemed"

    async def overview(self, session: AsyncSession, *, team_ids=None) -> dict[str, Any]:
        from app.services.team import TeamService
        return await TeamService().get_public_seat_overview(session, pool_type="normal", team_ids=team_ids)


    async def release_dead_team_reservations(
        self,
        session: AsyncSession,
        team_id: int,
        *,
        reason: str = "母号欠费/失效，释放遗留预留",
    ) -> int:
        """释放 dead team 上仍处于 reserved 的遗留占位。

        兼容 allocation 已 redeemed 的 JSON 交付遗留（只清占位 + reserved_count，
        不改 redemption_code / agent_code_allocation，它们反映订单/履约状态，
        留给运营补发或退款）。"""
        rows = (await session.execute(
            select(SeatReservation).where(
                SeatReservation.team_id == team_id,
                SeatReservation.status == "reserved",
            ).with_for_update()
        )).scalars().all()
        released = 0
        for reservation in rows:
            result = await session.execute(
                update(SeatReservation).where(
                    SeatReservation.id == reservation.id,
                    SeatReservation.status == "reserved",
                ).values(status="voided", released_at=get_now(), release_reason=reason))
            if (result.rowcount or 0) != 1:
                continue
            if reservation.seat_type == "premium":
                await session.execute(update(TeamSeatPool).where(
                    TeamSeatPool.team_id == team_id, TeamSeatPool.reserved_count > 0
                ).values(reserved_count=TeamSeatPool.reserved_count - 1))
            else:
                await session.execute(update(Team).where(
                    Team.id == team_id, Team.reserved_members > 0
                ).values(reserved_members=Team.reserved_members - 1))
            released += 1
        return released


seat_inventory_service = SeatInventoryService()
