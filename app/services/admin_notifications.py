"""Business-derived inbox; per-admin read markers never modify business state."""
from sqlalchemy import String, cast, func, literal, select, union_all
from sqlalchemy.dialects.sqlite import insert

from app.models import Account, AdminNotificationRead, AgentApplication, AgentOrder, WalletLedger, WarrantyTicket
from app.utils.time_utils import get_now


def feed():
    def item(model, kind, title, summary, href, when=None, revision=None):
        key=literal(kind+":")+cast(model.id,String)
        if revision is not None:
            key=key+literal(":")+cast(revision,String)
        return select(key.label("key"),literal(kind).label("category"),literal(title).label("title"),summary.label("summary"),
            href.label("href"),(when if when is not None else model.created_at).label("created_at"))
    orders=item(AgentOrder,"order","新订单",func.coalesce(Account.display_name,Account.username)+literal(" · 订单 #")+cast(AgentOrder.id,String),
        literal("/transactions?tab=orders&order=")+cast(AgentOrder.id,String)).join(Account,Account.id==AgentOrder.agent_id)
    wallet=item(WalletLedger,"recharge","充值到账",func.coalesce(Account.display_name,Account.username)+literal(" · 金额 ")+cast(WalletLedger.amount/100.0,String),
        literal("/agents?tab=wallet&agent_id=")+cast(WalletLedger.agent_id,String)).join(Account,Account.id==WalletLedger.agent_id).where(WalletLedger.ledger_type=="recharge")
    support=item(WarrantyTicket,"support","售后工单",literal("工单 #")+cast(WarrantyTicket.id,String)+literal(" · ")+func.substr(WarrantyTicket.reason,1,100),
        literal("/transactions?tab=support"))
    applications=item(AgentApplication,"application","会员申请",AgentApplication.email,literal("/agents?tab=applications"))
    return union_all(orders,wallet,support,applications).subquery()


def unread_condition(source, principal_id):
    return ~select(AdminNotificationRead.event_key).where(AdminNotificationRead.principal_id==principal_id,
        AdminNotificationRead.event_key==source.c.key).exists()


async def page(db,principal_id,*,unread=True,category="",page=1):
    source=feed()
    un=unread_condition(source,principal_id)
    statement=select(source,un.label("unread"))
    if unread:
        statement=statement.where(un)
    if category:
        statement=statement.where(source.c.category==category)
    total=await db.scalar(select(func.count()).select_from(statement.subquery()))
    count=await db.scalar(select(func.count()).select_from(source).where(un))
    rows=(await db.execute(statement.order_by(source.c.created_at.desc(),source.c.key.desc()).offset((page-1)*30).limit(30))).mappings().all()
    return {"unread_count":count,"total":total,"page":page,"items":[{**dict(row),"created_at":str(row["created_at"])} for row in rows]}


async def mark_read(db,principal_id,keys=None):
    source=feed()
    statement=select(literal(principal_id),source.c.key,literal(get_now())).where(unread_condition(source,principal_id))
    if keys is not None:
        statement=statement.where(source.c.key.in_(keys))
    await db.execute(insert(AdminNotificationRead).from_select(["principal_id","event_key","read_at"],statement).on_conflict_do_nothing())
    await db.commit()
