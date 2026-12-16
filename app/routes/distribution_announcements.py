"""Explicitly authorized distributors manage only their own announcements."""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_agent
from app.services.announcements import announcement_service

router = APIRouter(prefix="/agent/distribution/announcements", tags=["distribution-announcements"])
NO_STORE = {"Cache-Control": "no-store, private", "Vary": "Cookie"}


class AnnouncementWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_mode: Literal["scroll", "modal", "both"] | None = None
    title: str = Field("系统公告", min_length=1, max_length=255)
    markdown: str = Field("", max_length=100_000)
    audience: Literal["user", "agent", "all"] = "all"
    enabled: bool = False
    sort_order: int = Field(0, ge=-1_000_000, le=1_000_000)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    target_scope: Literal["all", "selected"] | None = None
    target_level_ranks: list[StrictInt] | None = Field(None, max_length=10_000)
    target_account_ids: list[StrictInt] | None = Field(None, max_length=10_000)
    target_customer_types: list[Literal["platform", "direct", "distributor"]] | None = Field(None, max_length=3)


class AnnouncementToggleRequest(BaseModel):
    enabled: bool


async def require_owner(principal: dict = Depends(require_agent), db: AsyncSession = Depends(get_db)) -> int:
    owner_id = int(principal["principal_id"])
    try:
        await announcement_service._authorized_owner(db, owner_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return owner_id


def _response(item, *, status_code: int = 200):
    if item is None:
        raise HTTPException(status_code=404, detail="公告不存在")
    return JSONResponse({"success": True, "announcement": announcement_service.serialize(item)},
        status_code=status_code, headers=NO_STORE)


@router.get("")
async def list_announcements(owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    items = await announcement_service.list_all(db, owner_agent_id=owner_id)
    return JSONResponse({"success": True, "announcements": [announcement_service.serialize(item) for item in items]}, headers=NO_STORE)


@router.get("/options")
async def announcement_options(owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    return JSONResponse({"success": True, **await announcement_service.options(db, owner_agent_id=owner_id)}, headers=NO_STORE)


@router.post("")
async def create_announcement(payload: AnnouncementWriteRequest, owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    try:
        item = await announcement_service.create(db, owner_agent_id=owner_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _response(item, status_code=201)


@router.put("/{announcement_id}")
async def update_announcement(announcement_id: int, payload: AnnouncementWriteRequest,
    owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    try:
        item = await announcement_service.update(db, announcement_id, actor_owner_id=owner_id, **payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _response(item)


@router.delete("/{announcement_id}")
async def delete_announcement(announcement_id: int, owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    deleted = await announcement_service.delete(db, announcement_id, actor_owner_id=owner_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="公告不存在")
    return JSONResponse({"success": True}, headers=NO_STORE)


@router.post("/{announcement_id}/enabled")
async def enable_announcement(announcement_id: int, payload: AnnouncementToggleRequest,
    owner_id: int = Depends(require_owner), db: AsyncSession = Depends(get_db)):
    try:
        item = await announcement_service.set_enabled(db, announcement_id, payload.enabled, actor_owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _response(item)
