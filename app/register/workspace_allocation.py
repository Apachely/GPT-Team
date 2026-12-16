"""Allocate only verified, already paid provider seats; legacy pools are history."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import quote, urlencode

from sqlalchemy import select

from app.models import Team, TeamSeatPool
from app.register.models import WorkspacePool
from app.services.chatgpt import ChatGPTService
from app.services.team_seat_snapshot import (
    SnapshotError, build_snapshot, integer, timestamp,
)
from app.utils.time_utils import get_now

_scan_after = {}


class SeatUnavailable(ValueError):
    """Retryable lack of a verified seat, never a failed account or an asset."""

    def __init__(self, message, *, reassign=False):
        super().__init__(message)
        self.reassign = reassign


class AllocationProvider(ChatGPTService):
    MAX_RETRIES = 1

    async def _create_session(self, db_session):
        session = await super()._create_session(db_session)
        session.verify = True
        session.timeout = 15
        return session


def eligible(team, *, allow_redemption_disabled=False):
    return bool(team and team.status in {"active", "full"}
                and team.pool_type == "normal" and team.account_id
                and (allow_redemption_disabled or getattr(team, "redemption_enabled", True) is not False)
                and getattr(team, "identity_status", "valid") != "invalid"
                and (team.expires_at is None or timestamp(team.expires_at) > timestamp(get_now())))


def free_seats(snapshot, seat_type):
    if seat_type not in {"standard", "premium"}:
        raise ValueError("请选择标准或高级席位")
    kind = "prolite" if seat_type == "premium" else "default"
    details = snapshot.get("capacity", {}).get(kind)
    if not isinstance(details, dict):
        raise SnapshotError("MISSING_SEAT_TYPE")
    # A permissive aggregate maximum or old local limit must never grant a seat.
    # Pending invitations and provider-held seats are already committed, so they
    # stay excluded from anything we may hand out.
    paid = integer(details.get("paid"))
    occupied = integer(details.get("occupied"))
    available = integer(details.get("available"))
    held = details.get("held")
    held = integer(held) if held is not None else 0
    return max(0, min(available, paid - occupied - held))


async def _paged(provider, path, headers, db, identity):
    rows, expected, offset = [], None, 0
    while True:
        result = await provider._make_request("GET", provider.BASE_URL + path + "?" +
            urlencode({"limit": 50, "offset": offset}), dict(headers), db_session=db, identifier=identity)
        if not result.get("success"):
            raise SnapshotError("MEMBERS_HTTP_" + str(result.get("status_code") or 0))
        data = result.get("data") or {}
        items = data.get("items")
        if not isinstance(items, list):
            raise SnapshotError("MEMBER_PAGE_INVALID")
        total = integer(data.get("total"))
        if expected is None:
            expected = total
        if total != expected:
            raise SnapshotError("MEMBERS_CHANGED_DURING_SYNC")
        rows.extend(items)
        if len(rows) == total:
            return rows
        if not items or len(rows) > total or len(rows) > 2000:
            raise SnapshotError("MEMBER_PAGE_INCOMPLETE")
        offset += len(items)


async def live_snapshot(db, team, *, allow_redemption_disabled=False):
    """Read every page and compare before/after counters, just as minute sync does."""
    from app.services.team import TeamService

    if not eligible(team, allow_redemption_disabled=allow_redemption_disabled):
        raise SeatUnavailable("工作区不可分配")
    provider = AllocationProvider()
    service = TeamService()
    # TeamService normally references the application's shared provider; this
    # bounded check owns its own connections and must not close other requests.
    service.chatgpt_service = provider
    try:
        expected_account_id = team.account_id
        token = await service.ensure_access_token(team, db)
        await db.commit()
        if not token:
            raise SnapshotError("CREDENTIAL_REFRESH_FAILED")
        identity = "join-seat-check-" + str(team.id)
        info = await provider.get_account_info(token, db, identifier=identity)
        if not info.get("success"):
            raise SnapshotError("ACCOUNT_HTTP_" + str(info.get("status_code") or 0))
        account = next((row for row in info.get("accounts", [])
                        if row.get("account_id") == team.account_id), None)
        if not account:
            raise SnapshotError("WORKSPACE_NOT_FOUND")
        if account.get("is_deactivated") or account.get("is_delinquent") or not account.get("has_active_subscription"):
            raise SeatUnavailable("官方确认工作区已失效、停用或欠费")
        headers = {"Authorization": "Bearer " + token, "chatgpt-account-id": team.account_id}
        path = "/accounts/" + quote(team.account_id, safe="")

        async def raw(suffix):
            result = await provider._make_request("GET", provider.BASE_URL + suffix,
                dict(headers), db_session=db, identifier=identity)
            if not result.get("success"):
                raise SnapshotError("SEATS_HTTP_" + str(result.get("status_code") or 0))
            return result.get("data") or {}

        counts = await raw(path + "/users/seat_type_counts")
        subscription = await raw("/subscriptions?" + urlencode({"account_id": team.account_id}))
        members = await _paged(provider, path + "/users", headers, db, identity)
        invites = await _paged(provider, path + "/invites", headers, db, identity)
        after = await raw(path + "/users/seat_type_counts")
        snapshot = build_snapshot(counts, subscription, account, members=members,
                                  invites=invites, counts_after=after)
        if timestamp(snapshot["expires_at"]) <= timestamp(get_now()):
            raise SeatUnavailable("官方确认工作区已到期")
        await db.refresh(team)
        if not eligible(team, allow_redemption_disabled=allow_redemption_disabled) or team.account_id != expected_account_id:
            raise SeatUnavailable("工作区状态或归属已变化，等待重新核验")
        # Do not overwrite a later timer snapshot or change any customer history.
        snapshot["access_token"] = token
        snapshot["members"] = members
        snapshot["invites"] = invites
        return snapshot
    finally:
        await provider.close()


async def compatibility_pool(db, team, seat_type, snapshot):
    """Keep old IDs/rows/counters intact; create a mapping only when necessary."""
    pool = await db.scalar(select(WorkspacePool).where(
        WorkspacePool.team_id == team.id, WorkspacePool.seat_type == seat_type
    ).order_by(WorkspacePool.id))
    if pool is None:
        kind = "prolite" if seat_type == "premium" else "default"
        details = snapshot["capacity"][kind]
        pool = WorkspacePool(seat_type=seat_type, team_id=team.id,
            team_name=team.team_name or team.email, team_account_id=team.account_id,
            total_seats=details["paid"], used_seats=details["occupied"], reserved_seats=0,
            status="active", note="自动关联已导入工作区；分配以实时官方席位为准")
        db.add(pool)
        await db.flush()
    return pool


async def pick_pool(db, seat_type, event=None):
    """Try imported workspaces; old pool switches/counters never define capacity."""
    if seat_type not in {"standard", "premium"}:
        raise ValueError("请选择标准或高级席位")
    from app.services.redeem_flow import _team_lock_manager
    teams = (await db.scalars(select(Team).where(
        Team.status.in_(("active", "full")),
        Team.pool_type == "normal",
        Team.redemption_enabled.is_(True),
        Team.identity_status != "invalid",
    ).order_by(Team.id))).all()
    # Prefer known free workspaces, while unknown snapshots are still checked live.
    def rank(team):
        try:
            capacity = json.loads(team.remote_seat_capacity or "{}")
            kind = "prolite" if seat_type == "premium" else "default"
            return -int((capacity.get(kind) or {}).get("operational_available") or 0), team.id
        except (ValueError, TypeError):
            return 0, team.id
    team_ids = [team.id for team in sorted(teams, key=rank)]
    previous = _scan_after.get(seat_type)
    if previous in team_ids:
        pivot = team_ids.index(previous) + 1
        team_ids = team_ids[pivot:] + team_ids[:pivot]
    for team_id in team_ids:
        # Advance before the network wait so cancellation/timeouts cannot make
        # the next minute start again with the same slow or unavailable Teams.
        _scan_after[seat_type] = team_id
        team = await db.get(Team, team_id)
        if not eligible(team):
            continue
        if seat_type == "premium":
            premium_pool = await db.scalar(select(TeamSeatPool).where(
                TeamSeatPool.team_id == team.id,
                TeamSeatPool.seat_type == "premium",
            ))
            if premium_pool is None or not bool(premium_pool.enabled):
                continue
            # Automatic mode is checked against the live official snapshot
            # below. A stale cached manual_limit=0 must not skip a workspace
            # that still has provider premium capacity.
            if (
                str(getattr(premium_pool, "limit_source", "official") or "official").lower()
                == "manual"
                and int(premium_pool.manual_limit or 0) <= (
                int(premium_pool.remote_member_count or 0)
                + int(premium_pool.reserved_count or 0)
                )
            ):
                continue
        try:
            async with _team_lock_manager.acquire(team.id):
                await db.refresh(team)
                snapshot = await asyncio.wait_for(live_snapshot(db, team), timeout=35)
                if free_seats(snapshot, seat_type) > 0:
                    pool = await compatibility_pool(db, team, seat_type, snapshot)
                    # Publish the compatibility ID before handing the Team lock to
                    # another task; never wait for that lock with a SQLite write held.
                    await db.commit()
                    return pool
        except (SnapshotError, SeatUnavailable, asyncio.TimeoutError) as exc:
            if event:
                event(f"工作区 #{team_id} 暂不可分配：{type(exc).__name__}: {exc}")
            await db.rollback()
    return None
