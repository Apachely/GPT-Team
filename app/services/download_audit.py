"""Delivery request facts; a sent response is not proof of a local file save."""
import asyncio
import ipaddress
import hashlib
import logging
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response
from app.models import CredentialDownloadEvent, CustomerActionReceipt
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)


def client_metadata(request):
    # Forwarded headers are not client assertions we can trust. A trusted edge
    # must be configured in the ASGI server before it supplies scope.client.
    host = request.client.host if request.client else ""
    try:
        ip = str(ipaddress.ip_address(host))
    except ValueError:
        ip = None
    agent = " ".join(request.headers.get("user-agent", "").split())[:512] or None
    return {"ip_address":ip, "user_agent":agent}


class DownloadResponse(Response):
    def __init__(self, *, bind, event_id=None, receipt_id=None, **kwargs):
        super().__init__(**kwargs)
        self.bind, self.event_id = bind, event_id
        self.receipt_id = receipt_id

    async def _finish(self, outcome):
        try:
            async with AsyncSession(bind=self.bind, expire_on_commit=False) as db:
                if self.receipt_id:
                    await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id==self.receipt_id,
                        CustomerActionReceipt.outcome=="accepted").values(outcome=outcome,completed_at=get_now(),
                            bytes_returned=len(self.body) if outcome=="sent" else 0,
                            content_sha256=hashlib.sha256(self.body).hexdigest() if outcome=="sent" else None))
                await db.execute(update(CredentialDownloadEvent).where(CredentialDownloadEvent.id == self.event_id,
                    CredentialDownloadEvent.outcome == "prepared").values(outcome=outcome,
                        http_status=200 if outcome == "sent" else 499, completed_at=get_now(),
                        bytes_returned=len(self.body) if outcome == "sent" else 0,
                        content_sha256=hashlib.sha256(self.body).hexdigest() if outcome=="sent" else None,
                        message=None if outcome == "sent" else "响应发送中断"))
                await db.commit()
        except Exception:
            logger.error("download audit completion unconfirmed event_id=%s", self.event_id)

    async def __call__(self, scope, receive, send):
        outcome = "failed"
        try:
            await super().__call__(scope, receive, send)
            outcome = "sent"
        finally:
            task = asyncio.create_task(self._finish(outcome))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
