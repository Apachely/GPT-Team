"""管理员移除账号工作台记录。

账号不能直接硬删除：来源任务、审计和成品关联必须保留，否则旧任务会在
联合工作台重新出现。操作使用 archived_at 隐藏账号，历史数据不被破坏。
"""
from __future__ import annotations

from sqlalchemy import select

from app.register.models import RegisteredAccount

# 这些状态可以直接删除；已产出成品/正在加入必须 force。
SAFE_DELETE_JOIN_STATUSES = {"none", "failed", "waiting_seat", "pending_confirmation"}
PROTECTED_JOIN_STATUSES = {"joining", "switched"}


async def delete_accounts(db, account_ids: list[int], *, force: bool = False) -> dict:
    ids = list(dict.fromkeys(int(value) for value in account_ids))
    if not ids:
        raise ValueError("请选择至少一个账号")
    if len(ids) > 2000:
        raise ValueError("一次最多移除 2000 个账号")

    accounts = {row.id: row for row in (await db.scalars(
        select(RegisteredAccount).where(RegisteredAccount.id.in_(ids)))).all()}
    missing = [value for value in ids if value not in accounts]
    if missing:
        raise ValueError("部分账号不存在或已被删除，请刷新后重试")

    blocked = []
    for account in accounts.values():
        if account.asset_id:
            blocked.append(f"{account.email}(已产出成品)")
        elif account.join_status in PROTECTED_JOIN_STATUSES:
            blocked.append(f"{account.email}({account.join_status})")
    if blocked and not force:
        raise ValueError("以下账号已产出成品或正在加入，需再次确认才能删除：" + "、".join(blocked[:5]))

    emails = [account.email for account in accounts.values()]
    # Keep the row as an identity blocker for the source job and asset unions.
    # This prevents an archived account from reappearing as a pending job/asset.
    from app.utils.time_utils import get_now
    for account in accounts.values():
        account.archived_at = get_now()
    await db.commit()
    return {"deleted": len(ids), "archived": len(ids), "forced": bool(blocked), "emails": emails}
