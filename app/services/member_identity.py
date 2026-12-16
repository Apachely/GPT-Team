"""Resolve identities from official evidence; names alone never authorize removal."""
import asyncio
import hashlib
import re

from fastapi import HTTPException
from sqlalchemy import select, update, case, and_, or_
from sqlalchemy.exc import IntegrityError

from app.database import AsyncSessionLocal
from app.member_identity_models import MemberIdentity, MemberIdentityChallenge
from app.models import Team, WarrantyBinding, RedemptionRecord
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now


async def readable_workspace(db, team_id):
    """A rebuilt local row may provide credentials for the exact same workspace."""
    team = await db.get(Team, team_id)
    if not team or team.status != "deleted":
        return team
    if not team.account_id:
        return None
    matches = list((await db.scalars(select(Team).where(
        Team.account_id == team.account_id, Team.status.in_(("active", "full")),
        Team.identity_status != "invalid",
    ).limit(2))).all())
    return matches[0] if len(matches) == 1 else None


def identity_email(item):
    """Missing/boolean verified_email is normal; conflicting real emails are not."""
    from email_validator import validate_email, EmailNotValidError
    profile = item.get("profile") if isinstance(item.get("profile"), dict) else {}
    values = [item.get(k) for k in ("email", "email_address", "user_email", "verified_email")] + [profile.get("email")]
    emails = set()
    for value in values:
        if value is None or isinstance(value, bool) or value == "":
            continue
        if not isinstance(value, str):
            raise ValueError("Invalid identity email")
        try:
            emails.add(validate_email(value.strip(), check_deliverability=False).normalized.lower())
        except EmailNotValidError:
            raise ValueError("Invalid identity email") from None
    if len(emails) > 1:
        raise ValueError("Conflicting identity emails")
    return next(iter(emails), None)


def identity_email_state(item):
    """An omitted field or verification boolean is not proof of an empty email."""
    if identity_email(item):
        return "present"
    if item.get("email_state") == "missing":
        return "missing"
    profile = item.get("profile") if isinstance(item.get("profile"), dict) else {}
    fields = [(item, key) for key in ("email", "email_address", "user_email")]
    fields.append((profile, "email"))
    if any(key in source and (source[key] is None or source[key] == "")
           for source, key in fields):
        return "empty"
    return "missing"


class EmailEvidenceMissing(ValueError):
    pass


def name_hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


class SnapshotReadError(ValueError):
    def __init__(self, response):
        self.status_code = response.get("status_code")
        code = str(response.get("error_code") or "provider_read_failed")
        self.error_code = code if re.fullmatch(r"[\w.-]{1,80}", code) else "provider_read_failed"
        super().__init__("Provider roster request failed")


class MemberIdentityService:
    def __init__(self, session_factory=None, reader=None):
        self.Session = session_factory or AsyncSessionLocal
        self.reader = reader

    async def remember_member_rows(self, db, team, members, *, expected_account_id=None):
        """Cache official IDs and attach only unique official email evidence to grants."""
        if not team or not team.account_id or team.status == "deleted":
            return
        if expected_account_id is not None:
            current_account = await db.scalar(select(Team.account_id).where(Team.id == team.id))
            if current_account != expected_account_id or team.account_id != expected_account_id:
                return
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        elif dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            return
        observed_member_ids = set()
        for raw in members:
            if not isinstance(raw, dict):
                continue
            try:
                email = identity_email(raw)
                if identity_email_state(raw) == "missing":
                    continue
            except (TypeError, ValueError):
                continue
            user_id = raw.get("id") or raw.get("user_id")
            seat = raw.get("seat_type")
            if not isinstance(user_id, str) or not user_id or seat not in ("standard", "default", "premium", "prolite"):
                continue
            display_name = str(raw.get("name") or raw.get("display_name") or "")[:255]
            seat_type = "premium" if seat in ("premium", "prolite") else "standard"
            if raw.get("role") in ("standard-user", "member"):
                observed_member_ids.add(user_id)
            # An official member ID is durable evidence even when the provider
            # withholds the member's email.  Keep a previously observed email
            # (and any conflict quarantine) intact when a later observation is
            # anonymous.
            if email is None:
                stmt = insert(MemberIdentity).values(team_id=team.id, account_id=team.account_id, user_id=user_id,
                    email=None, provider_email_present=False, display_name=display_name, seat_type=seat_type,
                    evidence_type="official_member_id", verified_at=get_now(), created_at=get_now())
                stmt = stmt.on_conflict_do_update(index_elements=["account_id", "user_id"], set_={
                    "provider_email_present": False,
                    "display_name": stmt.excluded.display_name, "seat_type": stmt.excluded.seat_type,
                    "verified_at": stmt.excluded.verified_at,
                    "evidence_type": case(
                        (MemberIdentity.evidence_type == "email_conflict", "email_conflict"),
                        (MemberIdentity.evidence_type == "removed_unauthorized", "removed_unauthorized"),
                        (MemberIdentity.evidence_type == "anonymous_removal_requested", "anonymous_removal_requested"),
                        (MemberIdentity.email.is_(None), "official_member_id"),
                        else_=MemberIdentity.evidence_type),
                })
                await db.execute(stmt)
                continue
            stmt = insert(MemberIdentity).values(team_id=team.id, account_id=team.account_id, user_id=user_id,
                email=email, provider_email_present=True, display_name=display_name, seat_type=seat_type,
                evidence_type="official_email", verified_at=get_now(), created_at=get_now())
            conflict = or_(MemberIdentity.evidence_type == "email_conflict", and_(
                MemberIdentity.email.is_not(None), MemberIdentity.email != stmt.excluded.email))
            stmt = stmt.on_conflict_do_update(index_elements=["account_id", "user_id"], set_={
                "provider_email_present": True,
                "email": case((MemberIdentity.email.is_(None), stmt.excluded.email), else_=MemberIdentity.email),
                "display_name": stmt.excluded.display_name, "seat_type": stmt.excluded.seat_type,
                "verified_at": stmt.excluded.verified_at,
                "evidence_type": case((conflict, "email_conflict"),
                    (MemberIdentity.evidence_type == "removed_unauthorized", "removed_unauthorized"),
                    else_="official_email"),
            })
            await db.execute(stmt)

        # Persist a grant's immutable provider ID as soon as official email
        # evidence establishes it. Never assign ownership from name/time or
        # overwrite a previously established ID when provider evidence changes.
        identities = list((await db.scalars(select(MemberIdentity).where(
            MemberIdentity.account_id == team.account_id,
            MemberIdentity.email.is_not(None)))).all())
        by_email = {}
        for identity in identities:
            by_email.setdefault(identity.email, []).append(identity)
        for email, candidates in by_email.items():
            if len(candidates) != 1 or candidates[0].evidence_type not in ("official_email", "removed_unauthorized"):
                continue
            identity = candidates[0]
            if identity.user_id not in observed_member_ids:
                continue
            await db.execute(update(WarrantyBinding).where(
                WarrantyBinding.team_id == team.id, WarrantyBinding.account_id == team.account_id,
                WarrantyBinding.email == email, WarrantyBinding.member_user_id.is_(None),
                WarrantyBinding.state.in_(("reserved", "invited", "joined", "releasing", "review")),
                WarrantyBinding.seat_type == identity.seat_type,
            ).values(member_user_id=identity.user_id))
            await db.execute(update(RedemptionRecord).where(
                RedemptionRecord.team_id == team.id, RedemptionRecord.account_id == team.account_id,
                RedemptionRecord.email == email, RedemptionRecord.member_user_id.is_(None),
                RedemptionRecord.status == "active", RedemptionRecord.seat_type == identity.seat_type,
            ).values(member_user_id=identity.user_id, identity_verified_at=get_now(),
                     identity_evidence_type="official_email"))

    async def read_snapshot(self, team_id, *, require_seat=True):
        if self.reader:
            return await self.reader(team_id)
        from app.services.chatgpt import ChatGPTService
        service = ChatGPTService()
        async def run():
            async with self.Session() as db:
                team = await readable_workspace(db, team_id)
                from app.utils.team_identity import is_usable_account_id
                if not team or not is_usable_account_id(team.account_id) or team.status == "deleted":
                    raise ValueError("Workspace unavailable")
                account_id = team.account_id
                token = encryption_service.decrypt_token(team.access_token_encrypted)
                if not token:
                    raise ValueError("No credential")
                headers = {"Authorization": f"Bearer {token}", "chatgpt-account-id": account_id}
                base = f"{service.BASE_URL}/accounts/{account_id}"
                async def get(url):
                    response = await asyncio.wait_for(service._make_request("GET", url, headers,
                        db_session=db, identifier="member-identity-read", max_retries=1), 20)
                    data = response.get("data")
                    if not response.get("success"):
                        raise SnapshotReadError(response)
                    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                        raise ValueError("Incomplete provider list")
                    if type(data.get("total")) is not int or data["total"] < 0:
                        raise ValueError("Invalid provider total")
                    return data
                members, ids, expected = [], set(), None
                for page in range(20):
                    data = await get(f"{base}/users?limit=50&offset={page * 50}")
                    if expected is not None and expected != data["total"]:
                        raise ValueError("Provider changed during pagination")
                    expected = data["total"]
                    if len(data["items"]) > 50:
                        raise ValueError("Oversized page")
                    for raw in data["items"]:
                        if not isinstance(raw, dict):
                            raise ValueError("Invalid member")
                        user_id = raw.get("id") or raw.get("user_id")
                        seat = raw.get("seat_type")
                        if (not isinstance(user_id, str) or not user_id or user_id in ids
                                or (require_seat and seat not in ("default", "standard", "premium", "prolite"))):
                            raise ValueError("Ambiguous member identity or seat")
                        ids.add(user_id)
                        email_state = identity_email_state(raw)
                        if email_state == "missing":
                            raise EmailEvidenceMissing()
                        members.append({"user_id": user_id, "email": identity_email(raw),
                            "email_state": email_state,
                            "name": str(raw.get("name") or raw.get("display_name") or "")[:255],
                            "seat_type": "premium" if seat in ("premium", "prolite") else "standard", "role": raw.get("role")})
                    more = any(data.get(k) for k in ("has_more", "has_next_page", "next_cursor", "next", "next_page"))
                    if len(members) == expected:
                        if more:
                            raise ValueError("Unread page")
                        break
                    if len(members) > expected or len(data["items"]) != 50:
                        raise ValueError("Truncated members")
                else:
                    raise ValueError("Member page limit")
                data = await get(f"{base}/invites")
                if len(data["items"]) != data["total"] or any(data.get(k) for k in ("has_more", "has_next_page", "next_cursor", "next", "next_page")):
                    raise ValueError("Truncated invitations")
                invites = []
                for raw in data["items"]:
                    if not isinstance(raw, dict):
                        raise ValueError("Invalid invite")
                    seat = raw.get("seat_type")
                    if require_seat and seat not in ("default", "standard", "premium", "prolite"):
                        raise ValueError("Unknown invite seat")
                    # Retain every returned invitation conservatively, even unfamiliar states.
                    if identity_email_state(raw) == "missing":
                        raise EmailEvidenceMissing()
                    invites.append({"email": identity_email(raw), "seat_type": "premium" if seat in ("premium", "prolite") else "standard"})
                await db.refresh(team)
                original = await db.get(Team, team_id, populate_existing=True)
                if (team.account_id != account_id or team.status == "deleted"
                        or not original or original.account_id != account_id):
                    raise ValueError("Workspace changed")
                return {"success": True, "complete": True, "team_id": team_id, "account_id": account_id,
                    "members": members, "invites": invites}
        try:
            return await asyncio.wait_for(run(), 65)
        except EmailEvidenceMissing:
            return {"success": False, "complete": False, "error_code": "identity_email_missing",
                    "error": "上游名单缺少邮箱字段，不能判定为匿名；未发送删除，下轮自动重试"}
        except SnapshotReadError as exc:
            return {"success": False, "complete": False, "status_code": exc.status_code,
                    "error_code": exc.error_code,
                    "error": f"上游成员名单请求失败（HTTP {exc.status_code or '未知'} / {exc.error_code}），未发送删除"}
        except asyncio.TimeoutError:
            return {"success": False, "complete": False, "error_code": "roster_timeout",
                    "error": "上游名单读取超时，未发送删除；系统将自动重试"}
        except Exception:
            return {"success": False, "complete": False, "error_code": "incomplete_roster",
                    "error": "官方成员或邀请名单未完整核实，未发送删除；系统将自动重试"}
        finally:
            for client in list(service._sessions.values()):
                try:
                    await client.close()
                except Exception:
                    pass

    async def remember_official(self, snapshot):
        if not snapshot.get("success") or snapshot.get("complete") is not True:
            return
        async with self.Session() as db:
            team = await db.get(Team, snapshot["team_id"])
            if not team or team.account_id != snapshot["account_id"] or team.status == "deleted":
                return
            await self.remember_member_rows(db, team, snapshot["members"], expected_account_id=snapshot["account_id"])
            try:
                await db.commit()
            except IntegrityError:
                # Another observer inserted the same immutable identity. A later read can reuse it.
                await db.rollback()

    async def lookup(self, account_id, email):
        async with self.Session() as db:
            matches = list((await db.scalars(select(MemberIdentity).where(MemberIdentity.account_id == account_id,
                MemberIdentity.email == email,
                MemberIdentity.evidence_type.in_(("official_email", "removed_unauthorized"))))).all())
            if len(matches) != 1:
                return None
            row = matches[0]
            return {"user_id": row.user_id, "name": row.display_name, "seat_type": row.seat_type}

    async def inspect(self, team_id, email, *, snapshot=None, remember=True):
        snapshot = snapshot if snapshot is not None else await self.read_snapshot(team_id)
        if not snapshot.get("success") or snapshot.get("complete") is not True:
            return snapshot
        if snapshot.get("team_id") != team_id:
            return {"success": False, "error": "工作区身份不匹配"}
        if remember:
            await self.remember_official(snapshot)
        exact = [m for m in snapshot["members"] if m.get("email") == email]
        known = await self.lookup(snapshot["account_id"], email)
        async with self.Session() as db:
            bound_ids = set((await db.scalars(select(WarrantyBinding.member_user_id).where(
                WarrantyBinding.team_id == team_id, WarrantyBinding.account_id == snapshot["account_id"],
                WarrantyBinding.email == email, WarrantyBinding.member_user_id.is_not(None),
                WarrantyBinding.state.in_(("reserved", "invited", "joined", "releasing", "review")),
            ))).all())
            bound_ids.update((await db.scalars(select(RedemptionRecord.member_user_id).where(
                RedemptionRecord.team_id == team_id, RedemptionRecord.account_id == snapshot["account_id"],
                RedemptionRecord.email == email, RedemptionRecord.member_user_id.is_not(None),
                RedemptionRecord.identity_evidence_type == "official_email",
                RedemptionRecord.status == "active",
            ))).all())
            conflicts = await db.scalar(select(MemberIdentity.id).where(
                MemberIdentity.account_id == snapshot["account_id"],
                MemberIdentity.evidence_type == "email_conflict",
                or_(MemberIdentity.email == email, MemberIdentity.user_id.in_(bound_ids)),
            ).limit(1))
        if len(bound_ids) > 1 or conflicts:
            return {"success": False, "error": "绑定成员 ID 或官方邮箱证据发生冲突，未移除账号"}
        bound_id = next(iter(bound_ids), None)
        if bound_id:
            known = {"user_id": bound_id}
        # The binding is durable official evidence even when the identity
        # cache was not written in the same transaction.  Treat it as the
        # same UID source for absence checks instead of falling back to email.
        known_user_id = (known or {}).get("user_id")
        if len(exact) > 1:
            return {"success": False, "error": "同邮箱对应多个官方成员，无法自动核实"}
        if (bound_id or known) and exact and exact[0]["user_id"] != known["user_id"]:
            return {"success": False, "error": "当前邮箱对应的成员 ID 与原绑定不同，未移除账号"}
        target = next((m for m in snapshot["members"] if known_user_id and m["user_id"] == known_user_id), None)
        if target is None and not bound_id:
            target = exact[0] if exact else None
        if target and target.get("email") not in (None, email):
            return {"success": False, "error": "成员邮箱证据发生冲突，未移除账号"}
        invited = [i for i in snapshot["invites"] if i.get("email") == email]
        if len(invited) > 1:
            return {"success": False, "error": "存在多条同邮箱邀请，需等待官方同步"}
        chosen = target or (invited[0] if invited else None)
        # A known UID lets us ignore unrelated anonymous members.  Anonymous
        # invites remain conservative because invites do not expose a UID and
        # could still represent the same pending grant.
        absence_verified = not chosen and not any(not i.get("email") for i in snapshot["invites"]) and (
            known_user_id is not None or not any(not m.get("email") for m in snapshot["members"]))
        # An email-only request cannot safely bind to an anonymous provider
        # row. Mark this separately so the redemption flow can release the
        # pending operation and ask for another email instead of waiting.
        anonymous_uid_unmatched = bool(
            not chosen
            and known_user_id is None
            and (
                any(not m.get("email") for m in snapshot["members"])
                or any(not i.get("email") for i in snapshot["invites"])
            )
        )
        return {"success": True, "complete": True, "present": chosen is not None, "account_id": snapshot["account_id"],
            "absence_verified": bool(absence_verified),
            "anonymous_uid_unmatched": anonymous_uid_unmatched,
            "status": "joined" if target else "invited" if chosen else None,
            "seat_type": chosen["seat_type"] if chosen else None, "user_id": target["user_id"] if target else None,
            "known_user_id": known_user_id,
            "member_name": target.get("name") if target else None,
            "member_role": target.get("role") if target else None,
            "standard_count": sum(x["seat_type"] == "standard" for x in snapshot["members"] + snapshot["invites"]),
            "premium_count": sum(x["seat_type"] == "premium" for x in snapshot["members"] + snapshot["invites"])}

    async def verify_absence(self, evidence):
        failure = {"success": False, "complete": False, "error": "无法完整核实原成员及邀请"}
        email, user_id = evidence.get("email"), evidence.get("user_id")
        if not email or not evidence.get("account_id") or evidence.get("target") not in ("member", "invite"):
            return failure
        if evidence["target"] == "member" and not user_id:
            return failure
        async with self.Session() as db:
            team = await readable_workspace(db, evidence.get("team_id"))
            if not team or team.account_id != evidence["account_id"] or team.status == "deleted":
                return failure
        # Seat metadata is required for allocation, but not for proving that an
        # exact UID/email no longer exists. Both paths share pagination validation.
        snapshot = await self.read_snapshot(evidence.get("team_id"), require_seat=False)
        if not snapshot.get("success") or snapshot.get("complete") is not True:
            return {**failure, "error": snapshot.get("error") or failure["error"],
                    "error_code": snapshot.get("error_code"), "status_code": snapshot.get("status_code")}
        if snapshot.get("account_id") != evidence.get("account_id"):
            return failure
        if any(not i.get("email") for i in snapshot["invites"]):
            return failure
        # Without a durable member ID, another anonymous member can still be the old account.
        if not user_id and any(not m.get("email") for m in snapshot["members"]):
            return failure
        return {"success": True, "complete": True, "account_id": snapshot["account_id"],
            "present": any((user_id and m["user_id"] == user_id) or m.get("email") == email for m in snapshot["members"])
                or any(i.get("email") == email for i in snapshot["invites"])}

    async def _binding(self, db, token, binding_id):
        from app.services.multi_account_warranty import multi_account_warranty_service
        card = await multi_account_warranty_service._session_card(db, token)
        await db.refresh(card)
        await multi_account_warranty_service._assert_usable(db, card)
        binding = await db.get(WarrantyBinding, binding_id, populate_existing=True)
        if not binding or binding.card_id != card.id or binding.state not in ("reserved", "invited", "joined", "review"):
            raise HTTPException(409, "绑定已变化，请刷新卡密信息")
        team = await db.get(Team, binding.team_id, populate_existing=True)
        if not team or not binding.account_id or team.account_id != binding.account_id or team.status == "deleted":
            raise HTTPException(409, "工作区身份已变化，不能继续识别")
        return card, binding

    async def reconcile(self, db, token, binding_id):
        """Automatically observe the original grant without changing membership or quota."""
        from app.services.multi_account_warranty import multi_account_warranty_service, write_transaction
        async with write_transaction(db):
            card, binding = await self._binding(db, token, binding_id)
            expected = (card.warranty_version, binding.version, binding.team_id,
                        binding.account_id, binding.email, binding.seat_type)
        observed = await self.inspect(expected[2], expected[4])
        async with write_transaction(db):
            card, binding = await self._binding(db, token, binding_id)
            current = (card.warranty_version, binding.version, binding.team_id,
                       binding.account_id, binding.email, binding.seat_type)
            if current != expected:
                raise HTTPException(409, "核验期间卡密或绑定已变化，请刷新后重试")
            verified, absent, state = False, False, "unavailable"
            message = observed.get("error") or "官方成员或邀请名单未完整核实，请稍后重试；未移除账号"
            if observed.get("success") and observed.get("complete") is True:
                if observed.get("account_id") != binding.account_id:
                    raise HTTPException(409, "工作区身份已变化，请刷新后重试")
                if observed.get("present"):
                    allowed = observed.get("seat_type") == binding.seat_type and (
                        observed.get("status") == "invited" or observed.get("member_role") in ("standard-user", "member"))
                    if allowed:
                        verified, state = True, "identified"
                        message = "已按成员 ID 自动核实账号，可返回继续换绑，无需修改显示名。" if observed.get("user_id") else "已核实该邮箱的待接受邀请，可返回继续换绑。"
                    else:
                        state, message = "unresolved", "成员角色或席位类型与原绑定不符，暂未执行移除或兑换。"
                elif observed.get("absence_verified"):
                    verified, absent, state = True, True, "absent"
                    message = "已完整核实旧账号及邀请不在原 Team，可返回继续换绑；确认后会重新核实，无需修改显示名。"
                else:
                    state, message = "unresolved", "原绑定尚无可靠成员 ID，官方名单仍有无法关联的成员或邀请；暂不能确认旧账号已离开，请稍后重试。"
            member_id = observed.get("user_id") or observed.get("known_user_id")
            return {"success": True, "verified": verified, "absent": absent, "state": state,
                "binding_id": binding.id, "message": message,
                "member_id_hint": "…" + member_id[-6:] if member_id else None,
                "warranty": await multi_account_warranty_service.snapshot(db, card)}

    async def begin_challenge(self, db, token, binding_id):
        # Older pages may still call this route; never generate a new name challenge.
        return await self.reconcile(db, token, binding_id)

    async def check_challenge(self, db, token, binding_id, challenge_id):
        from app.services.multi_account_warranty import write_transaction
        async with write_transaction(db):
            card, binding = await self._binding(db, token, binding_id)
            row = await db.get(MemberIdentityChallenge, challenge_id)
            if not row or row.card_id != card.id or row.binding_id != binding.id:
                raise HTTPException(404, "校验记录不存在")
        # A legacy challenge's name/expiry no longer decides identity. Recheck
        # the live card-scoped grant using official IDs and email evidence.
        return await self.reconcile(db, token, binding_id)


member_identity_service = MemberIdentityService()
