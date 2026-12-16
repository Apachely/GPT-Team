"""Public channel identity; no account relationship or price policy changes."""
import re

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, AgentChannelProfile


def channel_return_path(value: str | None) -> str:
    """Login may return only to a local, canonical channel page."""
    value = str(value or "")
    return value if re.fullmatch(r"/channel/[A-Za-z0-9_-]{1,36}", value) else ""


async def public_channel(session: AsyncSession, agent_no: str):
    row = (await session.execute(select(Account, AgentChannelProfile).join(
        AgentChannelProfile, AgentChannelProfile.agent_id == Account.id,
    ).where(
        Account.agent_no == agent_no, Account.role == "agent", Account.status == "active",
        Account.distribution_enabled.is_(True), Account.cdk_enabled.is_(True),
        AgentChannelProfile.enabled.is_(True),
    ))).first()
    if row is None:
        raise HTTPException(status_code=404, detail="兑换页面不存在或已关闭")
    return row
