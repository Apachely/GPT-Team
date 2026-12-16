"""Bounded SSE snapshots backed by committed task records, not worker memory."""
import asyncio
import hashlib
import json
import time
from contextlib import asynccontextmanager

from anyio import CancelScope
from fastapi import HTTPException
from fastapi.responses import StreamingResponse


@asynccontextmanager
async def snapshot_session(factory):
    session = factory()
    try:
        yield session
    finally:
        with CancelScope(shield=True):
            await session.close()


def snapshot_stream(request, load, *, terminal=lambda value: False, interval=1.0):
    async def generate():
        previous = request.headers.get("Last-Event-ID", "")
        started = heartbeat = time.monotonic()
        yield "retry: 2000\n\n"
        # A reconnect revalidates authorization and never keeps a DB session open.
        while time.monotonic() - started < 120:
            if await request.is_disconnected():
                return
            try:
                value = await load()
                if value is None:
                    yield 'event: unavailable\ndata: {"message":"任务不存在或访问权限已失效"}\n\n'
                    return
                data = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                revision = hashlib.sha256(data.encode()).hexdigest()[:24]
                if revision != previous:
                    yield f"id: {revision}\nevent: snapshot\ndata: {data}\n\n"
                    previous = revision
                if terminal(value):
                    yield 'event: done\ndata: {}\n\n'
                    return
                if time.monotonic() - heartbeat >= 15:
                    yield ": heartbeat\n\n"
                    heartbeat = time.monotonic()
                await asyncio.sleep(interval)
            except HTTPException:
                yield 'event: unavailable\ndata: {"message":"访问权限已失效，请刷新页面"}\n\n'
                return

    return StreamingResponse(generate(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store, no-cache, private", "X-Accel-Buffering": "no",
        "X-Content-Type-Options": "nosniff",
    })
