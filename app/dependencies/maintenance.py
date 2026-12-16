"""Pause new public redemptions without blocking recovery or administration."""
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.services.settings import settings_service


async def require_redemptions_open(db: AsyncSession = Depends(get_db)):
    enabled = await settings_service.get_setting(db, "maintenance_enabled", "false", use_cache=False)
    if settings_service._setting_bool(enabled):
        raise HTTPException(503, "系统维护中，暂不接受新的兑换或邀请，请稍后再试",
                            headers={"Retry-After": "60", "Cache-Control": "no-store"})
