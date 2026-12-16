"""Current downstream ownership for every distributor CDK entry point."""
from sqlalchemy import select

from app.models import Account, CustomerAccount
from app.services.agent_commerce import CommerceError


async def recharge_distributor(db, account, *, include_self=False):
    """Use current ownership only; stop at a distributor or a broken chain."""
    if account is None or account.role != "agent" or account.status not in ("active", "disabled"):
        return None
    if account.distribution_enabled:
        return account if include_self and account.status == "active" else None
    if not account.billing_parent_id:
        return None
    chain = select(Account.id, Account.billing_parent_id, Account.role, Account.status,
                   Account.distribution_enabled).where(Account.id == account.billing_parent_id).cte(recursive=True)
    # UNION (not UNION ALL) bounds corrupt cyclic relationships without truncating valid depth.
    chain = chain.union(select(Account.id, Account.billing_parent_id, Account.role, Account.status,
                               Account.distribution_enabled).join(chain, Account.id == chain.c.billing_parent_id)
        .where(chain.c.role == "agent", chain.c.status.in_(("active", "disabled")),
               chain.c.distribution_enabled.is_(False)))
    return await db.scalar(select(Account).join(chain, Account.id == chain.c.id).where(
        chain.c.role == "agent", chain.c.status == "active", chain.c.distribution_enabled.is_(True),
        chain.c.id != account.id))


async def current_downstream_ids(db, owner_id):
    tree = select(Account.id).where(
        Account.billing_parent_id == owner_id, Account.role == "agent",
        Account.status.in_(("active", "disabled")), Account.distribution_enabled.is_(False)).cte(recursive=True)
    tree = tree.union(select(Account.id).join(tree, Account.billing_parent_id == tree.c.id).where(
        Account.role == "agent", Account.status.in_(("active", "disabled")),
        Account.distribution_enabled.is_(False)))
    return list((await db.scalars(select(tree.c.id).where(tree.c.id != owner_id).order_by(tree.c.id))).all())


async def require_downstream_recipient(db, owner_id, kind, account_id):
    allowed = False
    if kind == "agent":
        try:
            target_id = int(account_id)
        except (ValueError, TypeError):
            target_id = None
        target = await db.get(Account, target_id) if target_id else None
        distributor = await recharge_distributor(db, target)
        allowed = bool(target and target.status == "active" and distributor and distributor.id == owner_id)
    elif kind == "customer":
        target = await db.scalar(select(CustomerAccount).where(
            CustomerAccount.customer_id == str(account_id), CustomerAccount.status == "active"))
        seller = await db.get(Account, target.billing_agent_id) if target and target.billing_agent_id else None
        distributor = await recharge_distributor(db, seller, include_self=True)
        allowed = bool(distributor and distributor.id == owner_id)
    if not allowed:
        raise CommerceError("CDK_DOWNSTREAM_ONLY", "分销 CDK 仅限发行人的当前下级客户使用，不能给自己或其他客户使用")
