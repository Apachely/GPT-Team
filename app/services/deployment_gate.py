"""Keep external side effects behind the host updater's commit boundary."""
import asyncio
from functools import wraps
from pathlib import Path

from starlette.responses import JSONResponse

from app.config import settings


def paused():
    socket = settings.release_update_socket
    if not socket:
        return False
    try:
        return (Path(socket).parent / "maintenance").exists()
    except OSError:
        return True


def guarded_job(callback):
    @wraps(callback)
    async def run(*args, **kwargs):
        if not paused():
            return await callback(*args, **kwargs)
    return run


async def activate_after_commit(start, state):
    try:
        while paused():
            await asyncio.sleep(0.25)
        await start()
        state.business_ready = True
    except asyncio.CancelledError:
        raise
    except Exception:
        state.business_failed = True
        import logging
        logging.getLogger(__name__).exception("Business runtime activation failed; requests remain blocked")


class DeploymentGateMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] not in {"/ready", "/health"}:
            state = getattr(scope.get("app"), "state", None)
            booting = state is not None and getattr(state, "business_ready", True) is False
            updating = paused()
            if updating or booting:
                response = JSONResponse({"detail": "系统正在维护，请稍后重试",
                                         "code": "update_maintenance" if updating else "service_starting"}, status_code=503,
                                        headers={"Retry-After": "5", "Cache-Control": "no-store"})
                return await response(scope, receive, send)
        await self.app(scope, receive, send)
