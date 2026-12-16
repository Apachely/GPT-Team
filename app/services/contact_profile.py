"""Distributor contact readiness; declarations do not prove provider reachability."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, AgentApplication, AgentChannelProfile

CONTACT_POLICY_VERSION = 1
CONTACT_POLICY_NOTICE = (
    "请确认该联系方式真实有效且能够联系到本人。提供虚假或失效联系方式经核实后，"
    "平台将取消分销资格及相关权益，并按可追溯账目扣回返佣及折扣优惠。"
)


def normalize_contact(contact_type: str | None, contact_value: str | None) -> tuple[str, str]:
    kind = (contact_type or "").strip().lower()
    kind = {"微信": "wechat", "邮箱": "email", "电话": "phone", "网址": "url",
            "其他": "other"}.get(kind, kind)
    value = (contact_value or "").strip()
    if kind not in {"wechat", "qq", "telegram", "email", "phone", "url", "other"}:
        raise ValueError("请选择有效的联系方式类型")
    if not value or len(value) > 255 or any(unicodedata.category(c).startswith("C") for c in value):
        raise ValueError("请填写有效联系方式，不能仅为空白或包含隐藏字符")
    if kind == "qq" and not re.fullmatch(r"[1-9][0-9]{4,11}", value):
        raise ValueError("请填写有效的 QQ 号码")
    if kind == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ValueError("请填写有效的联系邮箱")
    if kind == "phone" and not re.fullmatch(r"\+?[0-9][0-9 ()-]{4,24}", value):
        raise ValueError("请填写有效的联系电话")
    if kind == "wechat" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{5,19}|[1-9][0-9]{4,11}", value):
        raise ValueError("请填写有效的微信号或可搜索的绑定号码")
    if kind == "telegram" and not re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", value):
        raise ValueError("请填写有效的 Telegram 用户名")
    if kind == "other" and (len(value) < 5 or len(set(value.lower())) < 3):
        raise ValueError("请填写可以实际联系到你的完整联系方式")
    if kind == "url":
        try:
            parsed = urlsplit(value)
            valid = (parsed.scheme in {"http", "https"} and parsed.hostname
                     and not parsed.username and not parsed.password
                     and not any(c.isspace() for c in value) and "\\" not in value)
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("联系网址必须是完整的 http/https 地址且不能包含账号密码")
    return kind, value


async def contact_readiness(db: AsyncSession, account_id: int) -> dict[str, bool]:
    row = (await db.execute(select(
        Account.distribution_enabled,
        AgentChannelProfile.enabled, AgentChannelProfile.contact_type, AgentChannelProfile.contact_value,
        AgentChannelProfile.contact_confirmed_at, AgentChannelProfile.contact_policy_version,
    ).outerjoin(AgentChannelProfile, AgentChannelProfile.agent_id == Account.id)
      .where(Account.id == account_id))).one_or_none()
    required = bool(row and row[0])
    ready = False
    if row and row[1]:
        try:
            normalize_contact(row[2], row[3])
            ready = not required or bool(row[4] and row[5] == CONTACT_POLICY_VERSION)
        except ValueError:
            pass
    return {"contact_required": required, "contact_ready": ready,
            "contact_profile_required": required and not ready}


async def own_application_contact(db: AsyncSession, account_id: int) -> dict[str, str] | None:
    """Suggest private application data only to its owner, without publishing it."""
    rows = (await db.execute(select(AgentApplication.contact_type, AgentApplication.contact_value)
        .where(AgentApplication.account_id == account_id, AgentApplication.status == "approved",
               AgentApplication.contact_value.is_not(None))
        .order_by(AgentApplication.updated_at.desc(), AgentApplication.id.desc()).limit(5))).all()
    for kind, value in rows:
        try:
            kind, value = normalize_contact(kind, value)
        except ValueError:
            continue
        return {"contact_type": kind, "contact_value": value}
    return None
