"""Proof-scoped public queue status; no card codes or user credentials in URLs."""
from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models import RedemptionQueueEvent
from app.services import redemption_queue
from app.services.download_audit import client_metadata
from app.services.request_limits import retry_after
from app.utils.time_utils import to_app_timezone_iso

router=APIRouter(prefix="/tasks")
HEADERS={"Cache-Control":"no-store, private","Referrer-Policy":"no-referrer"}


def limit(request,action,maximum=120):
    if retry_after("redemption-task-"+action,client_metadata(request)["ip_address"] or "unknown",limit=maximum):
        raise HTTPException(429,"查询过于频繁，请稍后再试",headers={"Retry-After":"10"})


@router.post("/lookup")
async def lookup(request:Request):
    limit(request,"lookup",30)
    try:
        body=await request.json()
    except ValueError:
        raise HTTPException(422,"查询参数无效")
    if not isinstance(body,dict):
        raise HTTPException(422,"查询参数无效")
    return JSONResponse(await redemption_queue.lookup(body.get("confirmation_token")),headers=HEADERS)


@router.get("/{token}")
async def status(token:str,request:Request):
    limit(request,"status")
    return JSONResponse(await redemption_queue.get_status(token),headers=HEADERS)


@router.get("/{token}/history")
async def history(token:str,request:Request,after:int=Query(0,ge=0)):
    limit(request,"history")
    async with AsyncSessionLocal() as db:
        job=await redemption_queue._by_token(db,token)
        events=(await db.scalars(select(RedemptionQueueEvent).where(RedemptionQueueEvent.task_id==job.id,
            RedemptionQueueEvent.id>after).order_by(RedemptionQueueEvent.id).limit(200))).all()
        return JSONResponse({"events":[{"id":item.id,"stage":item.stage,"message":item.message,"time":to_app_timezone_iso(item.created_at)} for item in events],
            "next_after":events[-1].id if events else after},headers=HEADERS)


@router.get("/{token}/events")
async def events(token:str,request:Request):
    limit(request,"events",60)
    from app.services.task_stream import snapshot_stream
    await redemption_queue.get_status(token)
    return snapshot_stream(request,lambda:redemption_queue.get_status(token),interval=1,
        terminal=lambda value:value["status"] in {"completed","failed","cancelled","needs_review"})


@router.post("/{token}/cancel")
async def cancel(token:str,request:Request):
    limit(request,"cancel",30)
    return JSONResponse(await redemption_queue.cancel(token),headers=HEADERS)
