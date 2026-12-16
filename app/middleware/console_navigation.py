"""Retire legacy console HTML navigation without changing its business APIs."""
import re
from urllib.parse import urlencode, urlsplit

from starlette.datastructures import Headers, QueryParams
from starlette.responses import RedirectResponse


PAGE_DESTINATIONS = {
    "/admin": "/admin-v2/",
    "/admin/codes": "/admin-v2/catalog?tab=codes",
    "/admin/card-products": "/admin-v2/catalog?tab=products",
    "/admin/records": "/admin-v2/transactions?tab=records",
    "/admin/deliveries": "/admin-v2/transactions?tab=deliveries",
    "/admin/support": "/admin-v2/transactions?tab=support",
    "/admin/agent-orders": "/admin-v2/transactions?tab=orders",
    "/admin/agents": "/admin-v2/agents?tab=agents",
    "/admin/agents/applications": "/admin-v2/agents?tab=applications",
    "/admin/agent-levels": "/admin-v2/agents?tab=levels",
    "/admin/agent-pricing": "/admin-v2/agents?tab=pricing",
    "/admin/product-level-prices": "/admin-v2/agents?tab=pricing",
    "/admin/agent-pricing/product-level-prices": "/admin-v2/agents?tab=pricing",
    "/admin/wallet-ledger": "/admin-v2/agents?tab=wallet",
    "/admin/recharge-cards": "/admin-v2/agents?tab=recharge",
    "/admin/settings": "/admin-v2/settings",
    "/admin/announcement": "/admin-v2/settings?tab=announcements",
    "/admin/announcements": "/admin-v2/settings?tab=announcements",
    "/admin/api-keys": "/admin-v2/settings?tab=api-keys",
    "/admin/smtp": "/admin-v2/settings?tab=mail",
    "/admin/agent-invites": "/admin-v2/settings?tab=invites",
    "/admin/agent-invite-codes": "/admin-v2/settings?tab=invites",
    "/admin/operation-logs": "/admin-v2/settings?tab=audit",
    "/agent": "/agent-v2/",
    "/agent/products": "/agent-v2/",
    "/agent/orders": "/agent-v2/orders",
    "/agent/support": "/agent-v2/support",
    "/agent/ledger": "/agent-v2/funds",
    "/agent/recharge": "/agent-v2/funds",
    "/agent/cdks/page": "/agent-v2/cdks",
    "/agent/distribution/announcements/page": "/agent-v2/announcements",
    "/agent/network": "/agent-v2/network?tab=network",
    "/agent/invites": "/agent-v2/network?tab=invites",
    "/agent/pricing": "/agent-v2/network?tab=pricing",
    "/agent/level": "/agent-v2/level",
    "/agent/profile": "/agent-v2/profile",
}

JSON_ASSET_PATHS = frozenset({
    "/admin/json-assets", "/admin/json-assets/import", "/admin/json-assets/jobs/table",
})


def console_destination(path: str, query: QueryParams) -> str | None:
    path = path.rstrip("/")
    target = PAGE_DESTINATIONS.get(path)
    if path in JSON_ASSET_PATHS:
        section = query.get("section", "jobs")
        if path.endswith("/import") or section in {"mailbox_pool", "import"}:
            target = "/admin-v2/mailboxes"
        elif section in {"deliveries", "support"}:
            target = "/admin-v2/transactions?" + urlencode({"tab": section})
        else:
            tab = section if section in {"jobs", "assets", "history"} else "jobs"
            target = "/admin-v2/accounts?" + urlencode({"tab": tab})
    detail = re.fullmatch(r"/agent/orders/([0-9]+)", path)
    if detail:
        target = "/agent-v2/orders?" + urlencode({"order": detail[1]})
    if target is None:
        return None
    parsed = urlsplit(target)
    # Keep bookmarks' filters, but never let an old tab/section override its page.
    aliases = {"per_page": "size"}
    if path in {"/admin", "/admin/codes"}:
        aliases["search"] = "q"
    if path == "/admin/records":
        aliases["email"] = "q"
    if path == "/admin/operation-logs":
        aliases["keyword"] = "q"
    if parsed.path == "/admin-v2/mailboxes":
        aliases["mailbox_status"] = "status"
    params = [(aliases.get(key, key), value) for key, value in query.multi_items()
              if key not in {"tab", "section", "legacy", "order"}]
    params.extend(QueryParams(parsed.query).multi_items())
    return parsed.path + ("?" + urlencode(params) if params else "")


class ConsoleNavigationMiddleware:
    """Send every retired browser page straight to its replacement console page.

    The old HTML consoles are gone, so a bookmarked or typed legacy URL is not
    an error to explain any more: it simply continues on the new console at the
    matching page (filters carried over). ``/admin`` and ``/agent`` are the
    public entry points. JSON projections, downloads and login pages keep
    flowing through untouched because the new consoles depend on them.
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _is_page_navigation(headers: Headers) -> bool:
        """True when a real browser is navigating (not an XHR/API fetch)."""
        fetch_dest = (headers.get("sec-fetch-dest") or "").strip().lower()
        if fetch_dest == "document":
            # An explicit document navigation wins even if the caller also
            # attached data headers, as the old bookmark tests do.
            return True
        if fetch_dest:
            return False
        # No Sec-Fetch-Dest (older browser, bookmark opener, plain client):
        # fall back to the data-request markers the consoles always send.
        data_request = (
            headers.get("x-workspace-data") == "1"
            or "application/json" in headers.get("accept", "").lower()
        )
        return not data_request

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in {"GET", "HEAD"}:
            headers = Headers(scope=scope)
            path = scope["path"].rstrip("/") or "/"
            if self._is_page_navigation(headers):
                # These are real screens or business endpoints, not retired
                # pages, so they must reach their own route.
                auth_paths = {
                    "/admin/login", "/agent/login", "/agent/register", "/agent/forgot-password",
                    "/agent/reset-password", "/agent/application-status", "/agent/auth/status",
                }
                attachment = re.fullmatch(
                    r"/agent/orders/[0-9]+/download"
                    r"|/admin/codes/export"
                    r"|/admin/teams/[0-9]+/export-json"
                    r"|/admin/json-assets/accounts/[0-9]+/(?:asset-download|export/cpa)",
                    path,
                ) is not None
                if path not in auth_paths and not attachment:
                    query = QueryParams(scope.get("query_string", b""))
                    destination = console_destination(path, query)
                    if destination is not None:
                        response = RedirectResponse(destination, status_code=307, headers={
                            "Cache-Control": "no-store",
                            "Vary": "Accept, X-Workspace-Data, Sec-Fetch-Dest",
                        })
                        await response(scope, receive, send)
                        return
        await self.app(scope, receive, send)
