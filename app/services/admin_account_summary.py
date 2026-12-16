"""Read-only customer aggregates and pricing-aligned membership projections."""
from sqlalchemy import and_, func, or_, select

from app.models import Account, AgentLevel, AgentWallet, CommerceMembership, DistributionGrant
from app.services.commerce_v3 import commerce_v3
from app.utils.time_utils import get_now


def authorized_distributor(now, *, v3):
    conditions = [Account.status == "active", Account.distribution_enabled.is_(True)]
    if v3:
        conditions.append(select(DistributionGrant.id).where(
            DistributionGrant.account_id == Account.id,
            DistributionGrant.parent_id.is_(None),
            DistributionGrant.active.is_(True),
            or_(DistributionGrant.expires_at.is_(None), DistributionGrant.expires_at > now),
        ).correlate(Account).exists())
    return and_(*conditions)


async def account_summary(db, *, keyword=None):
    v3 = await commerce_v3.uses_rules(db)
    scope = [Account.role == "agent"]
    if keyword and keyword.strip():
        scope.append(or_(*(column.icontains(keyword.strip(), autoescape=True) for column in
            (Account.username, Account.email, Account.display_name, Account.agent_no, Account.agent_uuid))))
    counts = (await db.execute(select(
        func.count(Account.id),
        func.count(Account.id).filter(Account.status == "active"),
        func.count(Account.id).filter(authorized_distributor(get_now(), v3=v3)),
        func.count(Account.id).filter(Account.status == "disabled"),
        func.count(Account.id).filter(Account.status == "deleted"),
        func.count(Account.id).filter(Account.status == "pending"),
    ).where(*scope))).one()
    # The wallet total intentionally includes every agent, independent of page/filter.
    balance = await db.scalar(select(func.coalesce(func.sum(AgentWallet.balance), 0)).join(
        Account, Account.id == AgentWallet.agent_id).where(Account.role == "agent"))
    return dict(zip(("total", "active", "distributors", "disabled", "deleted", "pending"), map(int, counts)),
                available_balance_minor=int(balance or 0), scope="keyword_all_statuses",
                balance_scope="all_agents")


async def account_pricing_projection(db, accounts):
    ids = [row.id for row in accounts]
    if not ids:
        return {}
    levels = {row.rank: row for row in (await db.scalars(select(AgentLevel).where(
        AgentLevel.enabled.is_(True)))).all()}
    v3 = await commerce_v3.uses_rules(db)
    members = {row.account_id: row for row in (await db.scalars(select(
        CommerceMembership).where(CommerceMembership.account_id.in_(ids)))).all()} if v3 else {}
    now = get_now()
    authorized = set((await db.scalars(select(Account.id).where(
        Account.id.in_(ids), authorized_distributor(now, v3=v3)))).all())
    result = {}
    for account in accounts:
        rank = int(account.current_level_rank or 0)
        if v3:
            member = members.get(account.id)
            amount = int(member.qualified_amount or 0) if member else 0
            rank = max((level.rank for level in levels.values()
                        if amount >= int(level.consumption_threshold or 0)), default=0)
            if account.manual_level is not None and (
                    member is None or member.manual_until is None or member.manual_until > now):
                rank = int(account.manual_level)
        level = levels.get(rank)
        result[account.id] = {
            "current_level_rank": rank,
            "level_name": level.name if level else f"L{rank}",
            "discount_bps": int(level.discount_bps) if level else 10000,
            "distribution_enabled": account.id in authorized,
            "distribution_status_label": "已授权" if account.id in authorized else "未授权",
            "customer_type": "distributor" if account.id in authorized else "direct" if account.billing_parent_id else "platform",
            "customer_type_label": "已授权分销" if account.id in authorized else "直属客户" if account.billing_parent_id else "平台客户",
            "customer_type_description": ("已获得分销授权，可使用专属分销页面" if account.id in authorized else
                "由关联客户提供采购与售后支持" if account.billing_parent_id else "直接接入平台，暂无直属客户"),
        }
    return result
