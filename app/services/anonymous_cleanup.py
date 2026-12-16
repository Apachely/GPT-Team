"""Email-first cleanup using complete, current provider rosters."""
import asyncio
import logging

from sqlalchemy import func, or_, select

from app.database import AsyncSessionLocal
from app.member_identity_models import MemberIdentity
from app.models import RedemptionCode, RedemptionRecord, Team, TeamEmailMapping, WarrantyBinding, WarrantyOperation
from app.services.audit import audit_business_event
from app.services.encryption import encryption_service
from app.services.member_identity import MemberIdentityService, identity_email_state
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)
TEAM_CLEANUP_TIMEOUT_SECONDS = 180


class AnonymousMemberCleanup:
    def __init__(self, session_factory=None, identity=None, warranty=None, transport=None):
        self.Session = session_factory or AsyncSessionLocal
        self.identity = identity or MemberIdentityService(self.Session)
        self.warranty = warranty
        self.transport = transport
        self._cursor = 0

    async def email_authorized(self, db, team_id, account_id, email):
        """Only a current card or team-bound JSON asset authorizes an email."""
        from app.services.warranty import warranty_service
        warranty = self.warranty or warranty_service
        team = await db.get(Team, team_id)
        if await warranty._json_asset_authorizes_member(db, team, email):
            return True
        rows = (await db.execute(select(RedemptionRecord, RedemptionCode)
            .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
            .where(RedemptionRecord.team_id == team_id, RedemptionRecord.account_id == account_id,
                   func.lower(RedemptionRecord.email) == email.lower(),
                   RedemptionRecord.status == "active"))).all()
        for record, card in rows:
            if await warranty._authorization_record_is_current(db, record, card):
                return True
        return False

    async def invitation_committing(self, db, team_id, account_id, email):
        """A live invite transaction gets one short commit window, not permanent authorization."""
        from datetime import timedelta
        now = get_now()
        row = await db.scalar(select(WarrantyOperation.id)
            .join(RedemptionCode, RedemptionCode.id == WarrantyOperation.card_id)
            .where(WarrantyOperation.team_id == team_id, WarrantyOperation.account_id == account_id,
                   func.lower(WarrantyOperation.email) == email.lower(),
                   WarrantyOperation.kind.in_(("add", "replace")),
                   WarrantyOperation.status == "running", WarrantyOperation.lease_until > now,
                   WarrantyOperation.updated_at > now - timedelta(seconds=120),
                   WarrantyOperation.cancel_requested.is_(False),
                   RedemptionCode.status.notin_(("closing", "expired", "destroyed", "revoked", "voided")),
                   RedemptionCode.warranty_state.in_(("inactive", "active")),
                   or_(RedemptionCode.valid_until_at.is_(None), RedemptionCode.valid_until_at > now),
                   or_(RedemptionCode.warranty_deadline.is_(None), RedemptionCode.warranty_deadline > now)))
        return row is not None

    async def finalize_email(self, team_id, account_id, email):
        from app.services.multi_account_warranty import write_transaction, multi_account_warranty_service
        from app.services.warranty import warranty_service
        async with self.Session() as db:
            async with write_transaction(db):
                team = await db.get(Team, team_id)
                if not team or team.account_id != account_id or team.status == "deleted":
                    return {"success": False, "error_code": "workspace_identity_changed"}
                # A newly committed grant must not be revoked using an older observation.
                if await self.email_authorized(db, team_id, account_id, email):
                    return {"success": False, "error_code": "authorization_changed",
                            "error": "核验期间产生新授权，已保留新记录并交由入组任务核对"}
                if await self.invitation_committing(db, team_id, account_id, email):
                    return {"success": False, "error_code": "invitation_committing"}
                rows = (await db.execute(select(RedemptionRecord, RedemptionCode)
                    .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
                    .where(RedemptionRecord.team_id == team_id, RedemptionRecord.account_id == account_id,
                           func.lower(RedemptionRecord.email) == email.lower(),
                           RedemptionRecord.status == "active"))).all()
                for record, card in rows:
                    if not await (self.warranty or warranty_service)._authorization_record_is_current(db, record, card):
                        record.status, record.revoked_at = "revoked", get_now()
                        record.revoke_reason = "email_card_authorization_expired"
                bindings = list((await db.scalars(select(WarrantyBinding).where(
                    WarrantyBinding.team_id == team_id, WarrantyBinding.account_id == account_id,
                    func.lower(WarrantyBinding.email) == email.lower(),
                    WarrantyBinding.state != "removed"))).all())
                for binding in bindings:
                    await multi_account_warranty_service._release_binding(
                        db, binding, "email_card_authorization_missing", remote_removed=True)
                    binding.remove_phase, binding.next_check_at = "confirmed", None
                for mapping in (await db.scalars(select(TeamEmailMapping).where(
                    TeamEmailMapping.team_id == team_id, func.lower(TeamEmailMapping.email) == email.lower()))).all():
                    mapping.status = "removed"
                for identity in (await db.scalars(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id, MemberIdentity.account_id == account_id,
                    func.lower(MemberIdentity.email) == email.lower()))).all():
                    identity.evidence_type, identity.last_removed_at = "removed_unauthorized", get_now()
                audit_business_event("member.email_authorization_cleanup_confirmed", "team",
                    target_type="team", target_id=team_id, target_label=email,
                    message="邮箱无有效卡密授权，已核验离开并释放绑定",
                    details={"team_id": team_id, "account_id": account_id, "email": email,
                             "absence_verified": True, "revoked_records": len(rows),
                             "released_bindings": len(bindings)})
        return {"success": True}

    async def finalize(self, team_id, account_id, uid):
        from app.services.multi_account_warranty import write_transaction
        from app.services.warranty import warranty_service
        async with self.Session() as db:
            async with write_transaction(db):
                team = await db.get(Team, team_id)
                if not team or team.account_id != account_id or team.status == "deleted":
                    return {"success": False, "error_code": "workspace_identity_changed"}
                identity = await db.scalar(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id, MemberIdentity.account_id == account_id,
                    MemberIdentity.user_id == uid))
                cleanup = await (self.warranty or warranty_service)._destroy_anonymous_member_card_records(
                    db, team_id=team_id, account_id=account_id, member_user_id=uid)
                if identity:
                    identity.evidence_type = "removed_unauthorized"
                    identity.last_removed_at = get_now()
                audit_business_event(
                    "member.anonymous_cleanup_confirmed", "team",
                    target_type="team_member", target_id=uid,
                    message="无邮箱成员已核验离开；精确关联授权已撤销",
                    details={"team_id": team_id, "account_id": account_id,
                             "member_user_id": uid, "absence_verified": True, **cleanup})
        return {"success": True, "card_cleanup": cleanup}

    async def clean_team(self, team_id, only_uid=None, *, budget=None, include_unlicensed=False):
        from app.services.redeem_flow import _team_lock_manager
        # This is the same short-lived Team mutex used by invitations, not a
        # persistent email guard. Always re-read after acquiring it.
        async def locked():
            async with _team_lock_manager.acquire(team_id):
                return await self._clean_locked(team_id, only_uid, budget, include_unlicensed)
        try:
            return await asyncio.wait_for(locked(), TEAM_CLEANUP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return {"team_id": team_id, "success": False, "failed": 1,
                    "error_code": "anonymous_cleanup_deadline",
                    "error": "本轮工作区清理超时，互斥已释放；下轮重新核对实际名单"}
        except Exception:
            logger.exception("匿名清退失败: team=%s", team_id)
            return {"team_id": team_id, "success": False, "failed": 1,
                    "error_code": "anonymous_cleanup_exception",
                    "error": "匿名清理本轮异常，下一轮自动重试"}

    async def _clean_locked(self, team_id, only_uid, budget, include_unlicensed):
        from app.services.team import team_service
        snapshot = await self.identity.read_snapshot(team_id)
        result = {"team_id": team_id, "success": True, "kicked": 0,
                  "reconciled": 0, "failed": 0, "attempted": 0, "deferred": 0, "results": []}
        if not snapshot.get("success") or snapshot.get("complete") is not True:
            return {**result, "success": False, "failed": 1,
                    "error_code": snapshot.get("error_code", "incomplete_roster"),
                    "status_code": snapshot.get("status_code"), "error": snapshot.get("error")}
        account_id = snapshot["account_id"]
        async with self.Session() as db:
            team = await db.get(Team, team_id)
            if (not team or team.account_id != account_id or team.status == "deleted"
                    or team.pool_type != "normal"):
                return {**result, "success": False, "failed": 1,
                        "error_code": "workspace_identity_changed"}
            token = encryption_service.decrypt_token(team.access_token_encrypted)
            cached = list((await db.scalars(select(MemberIdentity.user_id).where(
                MemberIdentity.team_id == team_id, MemberIdentity.account_id == account_id,
                MemberIdentity.evidence_type == "anonymous_removal_requested",
                or_(MemberIdentity.last_removed_at.is_(None),
                    MemberIdentity.verified_at > MemberIdentity.last_removed_at),
            ))).all())
        await self.identity.remember_official(snapshot)
        present = {member["user_id"]: member for member in snapshot["members"]}
        targets = [member for member in snapshot["members"]
                   if not member.get("email") and (only_uid is None or member["user_id"] == only_uid)]
        if targets:
            # Re-read before any destructive request. A transient null or a
            # missing field must never become evidence that a customer is anonymous.
            verified = await self.identity.read_snapshot(team_id)
            if (not verified.get("success") or verified.get("complete") is not True
                    or verified.get("account_id") != account_id):
                return {**result, "success": False, "failed": 1,
                        "error_code": verified.get("error_code") or "email_recheck_incomplete",
                        "error": verified.get("error") or "删除前邮箱复核未完成，未发送删除；下轮自动重试"}
            initially_empty = {row["user_id"] for row in targets if identity_email_state(row) == "empty"}
            snapshot = verified
            present = {row["user_id"]: row for row in snapshot["members"]}
            await self.identity.remember_official(snapshot)
            for member in targets:
                latest = present.get(member["user_id"])
                if latest is not None and not latest.get("email") and (
                        member["user_id"] not in initially_empty or identity_email_state(latest) != "empty"):
                    result["deferred"] += 1
                    result["results"].append({"uid": member["user_id"], "error_code": "identity_email_missing",
                        "error": "邮箱字段未完整返回，未判定匿名，未发送删除；下轮自动重试"})
            targets = [present[row["user_id"]] for row in targets
                       if row["user_id"] in initially_empty and row["user_id"] in present
                       and identity_email_state(present[row["user_id"]]) == "empty"]
        for uid in cached:
            if uid not in present and (only_uid is None or uid == only_uid):
                settled = await self.finalize(team_id, account_id, uid)
                result["reconciled" if settled["success"] else "failed"] += 1

        named_allowed = True
        for member in targets:
            uid = member["user_id"]
            member = present.get(uid)
            if member is None:
                if uid in cached:
                    settled = await self.finalize(team_id, account_id, uid)
                    result["reconciled" if settled["success"] else "failed"] += 1
                continue
            if identity_email_state(member) != "empty":
                continue
            # Removing the owning login would remove control of the workspace,
            # not a customer's seat. Surface this explicitly instead of hiding it.
            if member.get("role") in ("account-owner", "owner"):
                result["failed"] += 1
                result["results"].append({"uid": uid, "error_code": "workspace_owner",
                                          "error": "母号所有者未返回邮箱，不能作为客户席位删除"})
                continue
            if budget is not None:
                if budget["remaining"] <= 0:
                    result["deferred"] += 1
                    continue
                budget["remaining"] -= 1
                budget["last_attempted_team"] = team_id
            result["attempted"] += 1
            async with self.Session() as db:
                current = await db.get(Team, team_id)
                if not current or current.account_id != account_id or current.status == "deleted":
                    result["failed"] += 1
                    break
                identity = await db.scalar(select(MemberIdentity).where(
                    MemberIdentity.account_id == account_id, MemberIdentity.user_id == uid))
                if identity:
                    identity.evidence_type = "anonymous_removal_requested"
                await db.commit()
                audit_business_event("member.anonymous_cleanup_requested", "team",
                    target_type="team_member", target_id=uid,
                    message="两次完整名单均明确返回空邮箱，开始移除",
                    details={"team_id": team_id, "account_id": account_id, "member_user_id": uid,
                             "email_evidence": "explicit_empty_confirmed_twice"})
                try:
                    response = await asyncio.wait_for(
                        (self.transport or team_service.chatgpt_service).delete_member(
                            token, account_id, uid, db, identifier=f"anonymous-cleanup:{team_id}", email=None),
                        timeout=30)
                except asyncio.TimeoutError:
                    response = {"success": False, "error_code": "delete_timeout",
                                "error": "删除响应超时，将查询实际名单确认结果"}
            # A 200/204/202 response, or a lost response, is not proof of absence.
            verified = await self.identity.read_snapshot(team_id)
            complete = (verified.get("success") and verified.get("complete") is True
                        and verified.get("account_id") == account_id)
            if complete:
                snapshot = verified
                present = {row["user_id"]: row for row in verified["members"]}
            absent = complete and uid not in present
            if absent:
                settled = await self.finalize(team_id, account_id, uid)
                result["kicked" if settled["success"] else "failed"] += 1
                result["results"].append({
                    "uid": uid, "team_id": team_id, "absence_verified": True,
                    "authorization_state": "anonymous_uid_without_authorization", **settled})
            else:
                result["failed"] += 1
                result["results"].append({
                    "uid": uid, "absence_verified": False, "status_code": response.get("status_code"),
                    "error_code": response.get("error_code") or "removal_not_visible",
                    "error": response.get("error") or "删除已请求，名单尚未确认离开；下轮自动核验",
                })
            if response.get("status_code") == 429 or not complete:
                named_allowed = False
                break
        result["success"] = result["failed"] == 0
        if include_unlicensed and named_allowed:
            # Provider deletion can become visible on the next scan. Reconcile
            # persisted local grants/mappings even when there is no target left
            # to delete; a previous HTTP response is not itself proof of absence.
            async with self.Session() as db:
                missing_emails = set((await db.scalars(select(TeamEmailMapping.email).where(
                    TeamEmailMapping.team_id == team_id,
                    TeamEmailMapping.status.in_(("invited", "joined"))))).all())
                missing_emails.update((await db.scalars(select(RedemptionRecord.email).where(
                    RedemptionRecord.team_id == team_id, RedemptionRecord.account_id == account_id,
                    RedemptionRecord.status == "active"))).all())
                identities = list((await db.scalars(select(MemberIdentity).where(
                    MemberIdentity.team_id == team_id, MemberIdentity.account_id == account_id,
                    MemberIdentity.email.is_not(None),
                    or_(MemberIdentity.last_removed_at.is_(None),
                        MemberIdentity.verified_at > MemberIdentity.last_removed_at)))).all())
                missing_emails.update(item.email for item in identities)
                missing_emails = {email.strip().lower() for email in missing_emails if email}
                present_emails = {str(row.get("email") or "").strip().lower() for row in present.values()}
                present_emails.update(str(row.get("email") or "").strip().lower() for row in snapshot["invites"])
                known_present_emails = {item.email.strip().lower() for item in identities if item.user_id in present}
                candidates = []
                if not any(not row.get("email") for row in present.values()):
                    for email in missing_emails - present_emails - known_present_emails:
                        if (email and email != str(team.email or "").lower()
                                and not await self.email_authorized(db, team_id, account_id, email)
                                and not await self.invitation_committing(db, team_id, account_id, email)):
                            candidates.append(email)
            for email in candidates:
                settled = await self.finalize_email(team_id, account_id, email)
                result["reconciled" if settled["success"] else "failed"] += 1
                result["results"].append({"email": email, "absence_verified": True,
                                          "reconciled": True, **settled})
            # Reuse the last complete roster, but recheck authorization for every
            # individual deletion. Cache age and historical manual invites are not grants.
            named = [row for row in present.values() if row.get("email")]
            named += [{"email": row["email"], "user_id": None, "role": None}
                      for row in snapshot["invites"] if row.get("email")
                      and row["email"] not in {member.get("email") for member in named}]
            for member in named:
                email, uid = member["email"].lower(), member.get("user_id")
                async with self.Session() as db:
                    current = await db.get(Team, team_id)
                    if not current or current.account_id != account_id or current.status == "deleted":
                        result["failed"] += 1
                        break
                    if member.get("role") in ("account-owner", "owner") or email == str(current.email or "").lower():
                        continue
                    if await self.email_authorized(db, team_id, account_id, email):
                        continue
                    if await self.invitation_committing(db, team_id, account_id, email):
                        result["deferred"] += 1
                        continue
                    if budget is not None:
                        if budget["remaining"] <= 0:
                            result["deferred"] += 1
                            continue
                        budget["remaining"] -= 1
                        budget["last_attempted_team"] = team_id
                    result["attempted"] += 1
                    await db.rollback()
                    transport = self.transport or team_service.chatgpt_service
                    try:
                        response = await asyncio.wait_for(
                            transport.delete_member(token, account_id, uid, db,
                                identifier=f"authorization-cleanup:{team_id}", email=email,
                                cleanup_verified=True)
                            if uid else transport.delete_invite(token, account_id, email, db,
                                identifier=f"authorization-cleanup:{team_id}", cleanup_verified=True), 30)
                    except asyncio.TimeoutError:
                        response = {"success": False, "error_code": "delete_timeout",
                                    "error": "删除响应超时，将核查实际名单"}
                verified = await self.identity.read_snapshot(team_id)
                complete = (verified.get("success") and verified.get("complete") is True
                            and verified.get("account_id") == account_id)
                absent = complete and not any(
                    row.get("email") == email or (uid and row.get("user_id") == uid)
                    for row in verified["members"] + verified["invites"])
                if absent:
                    settled = await self.finalize_email(team_id, account_id, email)
                    result["kicked" if settled["success"] else "failed"] += 1
                    result["results"].append({"email": email, "uid": uid,
                        "authorization_state": "email_card_authorization_missing",
                        "absence_verified": True, **settled})
                else:
                    result["failed"] += 1
                    result["results"].append({"email": email, "uid": uid, "absence_verified": False,
                        "status_code": response.get("status_code"),
                        "error_code": response.get("error_code") or "removal_not_visible",
                        "error": response.get("error") or "上游名单尚未确认离开，下轮自动核查"})
                if response.get("status_code") == 429 or not complete:
                    break
        result["success"] = result["failed"] == 0
        return result

    async def run(self):
        from app.services.settings import settings_service
        async with self.Session() as db:
            enabled = await settings_service.get_setting(db, "auto_kick_unauthorized_enabled", "false")
            if str(enabled).lower() not in ("true", "1", "yes", "on"):
                return {"enabled": False, "success": True, "checked": 0, "kicked": 0, "failed": 0}
            raw_batch = await settings_service.get_setting(db, "auto_kick_unauthorized_batch_size", "100")
            try:
                batch = max(1, min(1000, int(raw_batch)))
            except (TypeError, ValueError):
                batch = 100
            # Sale switches do not exempt a workspace from authorization cleanup.
            ids = list((await db.scalars(select(Team.id).where(
                Team.pool_type == "normal", Team.status != "deleted",
                Team.account_id.is_not(None),
            ).order_by(Team.id))).all())
        ids = [team_id for team_id in ids if team_id > self._cursor] + [
            team_id for team_id in ids if team_id <= self._cursor]
        semaphore = asyncio.Semaphore(3)
        budget = {"remaining": batch}

        async def clean(team_id):
            async with semaphore:
                return await self.clean_team(team_id, budget=budget, include_unlicensed=True)

        results = await asyncio.gather(*(clean(team_id) for team_id in ids))
        if budget.get("last_attempted_team") is not None:
            self._cursor = budget["last_attempted_team"]
        return {"enabled": True, "success": all(row["success"] for row in results),
                "checked": len(results), "kicked": sum(row.get("kicked", 0) for row in results),
                "reconciled": sum(row.get("reconciled", 0) for row in results),
                "failed": sum(row.get("failed", 0) for row in results),
                "deferred": sum(row.get("deferred", 0) for row in results), "results": results}


anonymous_member_cleanup = AnonymousMemberCleanup()
