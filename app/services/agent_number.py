"""Stable public agent numbers, separate from internal UUID identifiers."""
from __future__ import annotations

import re
import secrets
from typing import Any

from sqlalchemy import select


AGENT_NO_PREFIX = "AG-"
AGENT_NO_LENGTH = 8
AGENT_NO_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
AGENT_NO_PATTERN = re.compile(
    rf"^{re.escape(AGENT_NO_PREFIX)}[{AGENT_NO_ALPHABET}]{{{AGENT_NO_LENGTH}}}$"
)


def generate_agent_no() -> str:
    """Return a compact, non-sequential public identifier with 40 random bits."""
    suffix = "".join(secrets.choice(AGENT_NO_ALPHABET) for _ in range(AGENT_NO_LENGTH))
    return f"{AGENT_NO_PREFIX}{suffix}"


def is_agent_no(value: Any) -> bool:
    normalized = str(value or "").strip()
    return normalized == normalized.upper() and bool(AGENT_NO_PATTERN.fullmatch(normalized))


async def allocate_agent_no(db: Any, *, attempts: int = 32) -> str:
    """Allocate a currently unused number; the database unique index is final authority."""
    from app.models import Account

    for _ in range(attempts):
        candidate = generate_agent_no()
        exists = (await db.execute(
            select(Account.id).where(Account.agent_no == candidate).limit(1)
        )).scalar_one_or_none()
        if exists is None:
            return candidate
    raise RuntimeError("无法分配唯一会员编号")
