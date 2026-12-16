"""多公告管理服务。"""
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytz
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Account, AgentLevel, Announcement
from app.services.agent_commerce import compute_level
from app.utils.time_utils import get_now, to_app_timezone_iso
from app.utils.redaction import mask_email_for_display


class AnnouncementService:
    """提供公告 CRUD、排序及前台有效窗口查询。"""

    CUSTOMER_TYPES = {"platform": "平台客户", "direct": "直属客户", "distributor": "已授权分销"}

    @staticmethod
    def _customer_type(account: Account) -> str:
        if account.distribution_enabled:
            return "distributor"
        return "direct" if account.billing_parent_id is not None else "platform"

    @staticmethod
    async def _authorized_owner(session: AsyncSession, owner_agent_id: int) -> Account:
        raise PermissionError("公告统一由平台管理员发布，分销公告管理已关闭")

    @staticmethod
    def _target_values(values: Optional[List[int]], *, minimum: int) -> List[int]:
        if values is None:
            return []
        if not isinstance(values, list) or len(values) > 10_000:
            raise ValueError("公告可见范围格式不正确")
        if any(type(value) is not int or value < minimum for value in values):
            raise ValueError("公告可见范围必须使用有效的整数编号")
        return sorted(set(values))

    async def _targets(
        self, session: AsyncSession, *, target_scope: Optional[str],
        target_level_ranks: Optional[List[int]], target_account_ids: Optional[List[int]],
        target_customer_types: Optional[List[str]],
        enabled: bool, owner_agent_id: Optional[int], existing: Optional[Announcement] = None,
    ) -> tuple[str, List[int], List[int], List[str]]:
        ranks = self._target_values(target_level_ranks if target_level_ranks is not None else (
            existing.target_level_ranks if existing else []), minimum=0)
        account_ids = self._target_values(target_account_ids if target_account_ids is not None else (
            existing.target_account_ids if existing else []), minimum=1)
        customer_types = target_customer_types if target_customer_types is not None else (
            existing.target_customer_types if existing else [])
        if not isinstance(customer_types, list) or len(customer_types) > 3 or any(
            not isinstance(value, str) or value not in self.CUSTOMER_TYPES for value in customer_types
        ):
            raise ValueError("请选择有效的公告客户类型")
        customer_types = sorted(set(customer_types))
        if owner_agent_id is not None and set(customer_types) - {"direct"}:
            raise ValueError("客户公告仅能选择自己关联的直属客户类型")
        if target_scope is not None:
            scope = target_scope
        elif target_level_ranks is not None or target_account_ids is not None or target_customer_types is not None:
            # Even an explicitly emptied selection stays targeted. Omitting
            # the new fields entirely is the legacy all-audience behavior.
            scope = "selected"
        else:
            scope = existing.target_scope if existing else "all"
        if scope not in {"all", "selected"}:
            raise ValueError("请选择有效的公告可见范围")
        if scope == "selected":
            if enabled and not ranks and not account_ids and not customer_types:
                raise ValueError("指定范围公告至少选择一个客户类型、会员阶段或用户后才能发布")
            if ranks:
                valid_ranks = set((await session.scalars(select(AgentLevel.rank).where(
                    AgentLevel.rank.in_(ranks), AgentLevel.enabled.is_(True),
                ))).all())
                if valid_ranks != set(ranks):
                    raise ValueError("所选会员阶段不存在或已停用")
            if account_ids:
                conditions = [Account.id.in_(account_ids), Account.role == "agent", Account.status == "active"]
                if owner_agent_id is not None:
                    conditions.append(Account.billing_parent_id == owner_agent_id)
                valid_accounts = set((await session.scalars(select(Account.id).where(*conditions))).all())
                if valid_accounts != set(account_ids):
                    raise ValueError("所选用户不存在、已停用或不在可管理的客户范围内")
        return scope, ranks, account_ids, customer_types

    @staticmethod
    def _normalize_audience(value: Optional[str]) -> str:
        audience = "user" if value is None else value
        if audience not in {"user", "agent", "all"}:
            raise ValueError("请选择有效的公告发布范围")
        return audience

    @staticmethod
    def _normalize_display_mode(value: Optional[str]) -> str:
        mode = "scroll" if value is None else value
        if mode not in {"scroll", "modal", "both"}:
            raise ValueError("请选择有效的公告展示形式")
        return mode

    @staticmethod
    def _normalize_template(value: Optional[str]) -> str:
        template = "notice" if value is None else value
        if template not in {"notice", "promo", "maintenance", "urgent", "policy"}:
            raise ValueError("请选择有效的公告模板")
        return template

    @staticmethod
    def _normalize_title(value: Optional[str]) -> str:
        title = str(value or "").strip() or "系统公告"
        if len(title) > 255:
            raise ValueError("公告标题不能超过 255 个字符")
        return title

    @staticmethod
    def _normalize_window(
        starts_at: Optional[datetime],
        ends_at: Optional[datetime],
    ) -> tuple[Optional[datetime], Optional[datetime]]:
        timezone = pytz.timezone(settings.timezone)

        def local_naive(value: Optional[datetime]) -> Optional[datetime]:
            if value is None or value.tzinfo is None:
                return value
            return value.astimezone(timezone).replace(tzinfo=None)

        starts_at = local_naive(starts_at)
        ends_at = local_naive(ends_at)
        if starts_at and ends_at and starts_at >= ends_at:
            raise ValueError("结束时间必须晚于开始时间")
        return starts_at, ends_at

    @staticmethod
    def serialize(announcement: Announcement) -> Dict[str, Any]:
        def iso(value: Optional[datetime]) -> Optional[str]:
            return to_app_timezone_iso(value)

        owner = announcement.__dict__.get("owner")
        return {
            "id": announcement.id,
            "title": announcement.title,
            "markdown": announcement.markdown or "",
            "audience": announcement.audience,
            "display_mode": announcement.display_mode or "scroll",
            "template": announcement.template or "notice",
            "owner_agent_id": announcement.owner_agent_id,
            "owner_agent_no": owner.agent_no if owner else None,
            "owner_display_name": (owner.display_name or owner.username) if owner else None,
            "target_scope": announcement.target_scope or "all",
            "target_level_ranks": announcement.target_level_ranks or [],
            "target_account_ids": announcement.target_account_ids or [],
            "target_customer_types": announcement.target_customer_types or [],
            "enabled": bool(announcement.enabled),
            "is_pinned": bool(announcement.is_pinned),
            "sort_order": int(announcement.sort_order or 0),
            "starts_at": iso(announcement.starts_at),
            "ends_at": iso(announcement.ends_at),
            "created_at": iso(announcement.created_at),
            "updated_at": iso(announcement.updated_at),
        }

    @staticmethod
    def public_projection(announcement: Announcement) -> Dict[str, Any]:
        return {
            "id": announcement.id, "title": announcement.title, "markdown": announcement.markdown or "",
            "updated_at": to_app_timezone_iso(announcement.updated_at),
            "ends_at": to_app_timezone_iso(announcement.ends_at),
            "source": "platform" if announcement.owner_agent_id is None else "distribution",
            "display_mode": announcement.display_mode or "scroll",
            "template": announcement.template or "notice",
            "is_pinned": bool(announcement.is_pinned),
        }

    async def options(self, session: AsyncSession, *, owner_agent_id: Optional[int] = None,
        authorize_owner: bool = True) -> Dict[str, Any]:
        if owner_agent_id is not None and authorize_owner:
            await self._authorized_owner(session, owner_agent_id)
        levels = list((await session.scalars(select(AgentLevel).where(AgentLevel.enabled.is_(True)).order_by(AgentLevel.rank))).all())
        conditions = [Account.role == "agent", Account.status == "active"]
        if owner_agent_id is not None:
            conditions.append(Account.billing_parent_id == owner_agent_id)
        accounts = list((await session.scalars(select(Account).where(*conditions).order_by(Account.id))).all())
        from app.services.commerce_v3 import commerce_v3
        v3 = await commerce_v3.uses_rules(session)
        projections = []
        for item in accounts:
            rank = (await commerce_v3.rank(session, item))["rank"]
            projections.append({"id": item.id, "username": item.username, "display_name": item.display_name,
                "email": mask_email_for_display(item.email) if owner_agent_id else item.email,
                "current_level_rank": rank})
        return {
            "customer_types": [{"value": value, "label": label} for value, label in self.CUSTOMER_TYPES.items()
                if owner_agent_id is None or value == "direct"],
            "levels": [{"rank": item.rank, "name": f"会员阶段 {item.rank}"} for item in levels],
            "accounts": projections,
        }

    async def list_all(self, session: AsyncSession, *, owner_agent_id: Optional[int] = None) -> List[Announcement]:
        if owner_agent_id is not None:
            await self._authorized_owner(session, owner_agent_id)
        query = select(Announcement)
        if owner_agent_id is not None:
            query = query.where(Announcement.owner_agent_id == owner_agent_id)
        result = await session.execute(
            query.order_by(
                Announcement.is_pinned.desc(),
                Announcement.sort_order.asc(),
                Announcement.id.asc(),
            )
        )
        return list(result.scalars().all())

    async def list_active(
        self,
        session: AsyncSession,
        now: Optional[datetime] = None,
        *,
        audience: str = "user",
        account_id: Optional[int] = None,
        owner_agent_id: Optional[int] = None,
    ) -> List[Announcement]:
        if audience not in {"user", "agent"}:
            raise ValueError("请选择有效的公告接收端")
        current = now or get_now()
        # account_id belongs only to accounts. Storefront CustomerAccount UUIDs
        # and anonymous clients must never be interpreted as member identities.
        account = None
        if type(account_id) is int and account_id > 0:
            account = await session.scalar(select(Account).where(
                Account.id == account_id, Account.role == "agent", Account.status == "active",
            ))
        level_rank = None
        customer_type = self._customer_type(account) if account else None
        from app.services.commerce_v3 import commerce_v3
        from app.services.agent_commerce import CommerceError
        v3 = await commerce_v3.uses_rules(session)
        if account is not None:
            levels = list((await session.scalars(select(AgentLevel).where(AgentLevel.enabled.is_(True)))).all())
            if v3:
                level_rank = (await commerce_v3.rank(session, account))["rank"]
                if customer_type == "distributor":
                    try:
                        await commerce_v3.grant_path(session, account.id)
                    except CommerceError:
                        customer_type = "direct" if account.billing_parent_id else "platform"
            else:
                level_rank = (await commerce_v3.rank(session, account))["rank"]
        result = await session.execute(
            select(Announcement)
            .where(
                Announcement.enabled.is_(True),
                Announcement.audience.in_([audience, "all"]),
                Announcement.owner_agent_id.is_(None),
                or_(Announcement.starts_at.is_(None), Announcement.starts_at <= current),
                or_(Announcement.ends_at.is_(None), Announcement.ends_at > current),
            )
            .order_by(Announcement.is_pinned.desc(), Announcement.sort_order.asc(), Announcement.id.asc())
        )
        visible = []
        for item in result.scalars().all():
            if not (item.markdown or "").strip():
                continue
            if item.target_scope == "all":
                visible.append(item)
            elif item.target_scope == "selected" and account is not None:
                if item.owner_agent_id is not None and item.owner_agent_id not in {account.id, account.billing_parent_id}:
                    continue
                if (account.id in (item.target_account_ids or [])
                    or level_rank in (item.target_level_ranks or [])
                    or customer_type in (item.target_customer_types or [])):
                    visible.append(item)
        return visible

    async def get(self, session: AsyncSession, announcement_id: int, *, actor_owner_id: Optional[int] = None) -> Optional[Announcement]:
        if actor_owner_id is not None:
            await self._authorized_owner(session, actor_owner_id)
        query = select(Announcement).where(Announcement.id == announcement_id)
        if actor_owner_id is not None:
            query = query.where(Announcement.owner_agent_id == actor_owner_id)
        return await session.scalar(query)

    async def create(
        self,
        session: AsyncSession,
        *,
        title: str,
        markdown: str = "",
        audience: Optional[str] = None,
        display_mode: Optional[str] = None,
        template: Optional[str] = None,
        enabled: bool = False,
        sort_order: int = 0,
        starts_at: Optional[datetime] = None,
        ends_at: Optional[datetime] = None,
        owner_agent_id: Optional[int] = None,
        target_scope: Optional[str] = None,
        target_level_ranks: Optional[List[int]] = None,
        target_account_ids: Optional[List[int]] = None,
        target_customer_types: Optional[List[str]] = None,
    ) -> Announcement:
        if owner_agent_id is not None:
            await self._authorized_owner(session, owner_agent_id)
        if enabled and not str(markdown or "").strip():
            raise ValueError("公告正文不能为空")
        starts_at, ends_at = self._normalize_window(starts_at, ends_at)
        scope, ranks, account_ids, customer_types = await self._targets(session, target_scope=target_scope,
            target_level_ranks=target_level_ranks, target_account_ids=target_account_ids,
            target_customer_types=target_customer_types,
            enabled=enabled, owner_agent_id=owner_agent_id)
        announcement = Announcement(
            title=self._normalize_title(title),
            audience=self._normalize_audience(audience),
            display_mode=self._normalize_display_mode(display_mode),
            template=self._normalize_template(template),
            owner_agent_id=owner_agent_id, target_scope=scope,
            target_level_ranks=ranks, target_account_ids=account_ids,
            target_customer_types=customer_types,
            markdown=str(markdown or "").strip(),
            enabled=bool(enabled),
            sort_order=int(sort_order),
            starts_at=starts_at,
            ends_at=ends_at,
        )
        session.add(announcement)
        await session.commit()
        await session.refresh(announcement)
        return announcement

    async def update(
        self,
        session: AsyncSession,
        announcement_id: int,
        *,
        title: str,
        markdown: str,
        enabled: bool,
        sort_order: int,
        starts_at: Optional[datetime],
        ends_at: Optional[datetime],
        audience: Optional[str] = None,
        display_mode: Optional[str] = None,
        template: Optional[str] = None,
        actor_owner_id: Optional[int] = None,
        target_scope: Optional[str] = None,
        target_level_ranks: Optional[List[int]] = None,
        target_account_ids: Optional[List[int]] = None,
        target_customer_types: Optional[List[str]] = None,
    ) -> Optional[Announcement]:
        announcement = await self.get(session, announcement_id, actor_owner_id=actor_owner_id)
        if announcement is None:
            return None
        if enabled and (announcement.owner_agent_id is not None or not str(markdown or "").strip()):
            raise ValueError("仅可发布正文非空的平台公告")
        starts_at, ends_at = self._normalize_window(starts_at, ends_at)
        next_audience = self._normalize_audience(audience) if audience is not None else announcement.audience
        next_mode = self._normalize_display_mode(display_mode) if display_mode is not None else announcement.display_mode
        next_template = self._normalize_template(template) if template is not None else announcement.template
        scope, ranks, account_ids, customer_types = await self._targets(session, target_scope=target_scope,
            target_level_ranks=target_level_ranks, target_account_ids=target_account_ids,
            target_customer_types=target_customer_types,
            enabled=enabled, owner_agent_id=announcement.owner_agent_id, existing=announcement)
        announcement.title = self._normalize_title(title)
        announcement.audience = next_audience
        announcement.display_mode = next_mode
        announcement.template = next_template
        announcement.target_scope = scope
        announcement.target_level_ranks = ranks
        announcement.target_account_ids = account_ids
        announcement.target_customer_types = customer_types
        announcement.markdown = str(markdown or "").strip()
        announcement.enabled = bool(enabled)
        announcement.sort_order = int(sort_order)
        announcement.starts_at = starts_at
        announcement.ends_at = ends_at
        announcement.updated_at = get_now()
        await session.commit()
        await session.refresh(announcement)
        return announcement

    async def delete(self, session: AsyncSession, announcement_id: int, *, actor_owner_id: Optional[int] = None) -> bool:
        if actor_owner_id is not None:
            await self._authorized_owner(session, actor_owner_id)
        conditions = [Announcement.id == announcement_id]
        if actor_owner_id is not None:
            conditions.append(Announcement.owner_agent_id == actor_owner_id)
        result = await session.execute(
            delete(Announcement).where(*conditions)
        )
        await session.commit()
        return bool(result.rowcount)

    async def set_enabled(
        self,
        session: AsyncSession,
        announcement_id: int,
        enabled: bool,
        *, actor_owner_id: Optional[int] = None,
    ) -> Optional[Announcement]:
        announcement = await self.get(session, announcement_id, actor_owner_id=actor_owner_id)
        if announcement is None:
            return None
        if enabled:
            if announcement.owner_agent_id is not None or not (announcement.markdown or "").strip():
                raise ValueError("仅可发布正文非空的平台公告")
            await self._targets(session, target_scope=announcement.target_scope,
                target_level_ranks=announcement.target_level_ranks, target_account_ids=announcement.target_account_ids,
                target_customer_types=announcement.target_customer_types,
                enabled=enabled, owner_agent_id=announcement.owner_agent_id, existing=announcement)
        announcement.enabled = bool(enabled)
        announcement.updated_at = get_now()
        await session.commit()
        await session.refresh(announcement)
        return announcement

    async def set_pinned(self, session: AsyncSession, announcement_id: int, pinned: bool):
        announcement = await self.get(session, announcement_id)
        if announcement is None:
            return None
        if announcement.owner_agent_id is not None:
            raise ValueError("历史分销公告不能置顶")
        announcement.is_pinned = bool(pinned)
        announcement.updated_at = get_now()
        await session.commit()
        await session.refresh(announcement)
        return announcement

    async def reorder(self, session: AsyncSession, ordered_ids: List[int]) -> List[Announcement]:
        normalized_ids = list(dict.fromkeys(int(item) for item in ordered_ids))
        if not normalized_ids:
            raise ValueError("排序列表不能为空")

        result = await session.execute(
            select(Announcement).where(Announcement.id.in_(normalized_ids))
        )
        announcements = list(result.scalars().all())
        if len(announcements) != len(normalized_ids):
            raise ValueError("排序列表包含不存在的公告")

        order_map = {announcement_id: index for index, announcement_id in enumerate(normalized_ids)}
        current = get_now()
        for announcement in announcements:
            announcement.sort_order = order_map[announcement.id]
            announcement.updated_at = current
        await session.commit()
        return await self.list_all(session)

    async def update_legacy_default(
        self,
        session: AsyncSession,
        *,
        enabled: bool,
        markdown: str,
    ) -> Announcement:
        """旧接口仅更新用户端公告，不接触代理端或两端公告。"""
        result = await session.execute(
            select(Announcement).where(Announcement.audience == "user",
                Announcement.owner_agent_id.is_(None), Announcement.target_scope == "all").order_by(
                Announcement.sort_order.asc(),
                Announcement.id.asc(),
            ).limit(1)
        )
        announcement = result.scalar_one_or_none()
        if announcement is None:
            return await self.create(
                session,
                title="系统公告",
                markdown=markdown,
                enabled=enabled,
                sort_order=0,
            )

        announcement.markdown = str(markdown or "").strip()
        announcement.enabled = bool(enabled)
        announcement.updated_at = get_now()
        await session.commit()
        await session.refresh(announcement)
        return announcement


announcement_service = AnnouncementService()
