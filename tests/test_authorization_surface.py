"""Exercise declared authorization guards on the actual production route table."""
import json
import os
from pathlib import Path
import re
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from fastapi.routing import APIRoute, iter_route_contexts
from app.database import get_db
from app.models import AgentOrder
from app.services.account_auth import account_session_payload
import test_security_repair as helpers


def dependencies(dependant):
    for item in dependant.dependencies:
        yield item.call
        yield from dependencies(item)


class AuthorizationSurfaceTests(IsolatedAsyncioTestCase):
    asyncSetUp = helpers.SecurityRepairTests.asyncSetUp
    asyncTearDown = helpers.SecurityRepairTests.asyncTearDown
    config = helpers.SecurityRepairTests.config
    session = helpers.SecurityRepairTests.session
    account = helpers.SecurityRepairTests.account

    async def test_declared_privileged_routes_deny_anonymous_and_wrong_roles(self):
        from app.main import app as production
        routes = [route for route in iter_route_contexts(production.routes)
                  if isinstance(route.original_route, APIRoute)]
        self.app.router.routes = production.routes
        overrides = patch.dict(production.dependency_overrides,
                               {get_db: self.app.dependency_overrides[get_db]})
        overrides.start()
        self.addCleanup(overrides.stop)
        guards = {"require_admin", "require_super_admin_session", "require_session_admin",
                  "require_agent", "require_principal", "get_principal", "get_current_user"}
        admin_guards = {"require_admin", "require_super_admin_session", "require_session_admin"}
        agent = await self.account()
        records = []
        targets = []
        for route in routes:
            calls = list(dependencies(route.dependant))
            names = {getattr(call, "__name__", "") for call in calls}
            api_guard = any(getattr(call, "__module__", "") == "app.services.api_keys" for call in calls)
            if not guards.intersection(names) and not api_guard:
                continue
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                url = re.sub(r"\{[^}]+\}", "1", route.path)
                targets.append((method, url, names, api_guard))
        self.assertGreater(len(targets), 150)
        try:
            for method, url, names, api_guard in targets:
                identities = ["anonymous", "invalid-api-key"]
                if admin_guards.intersection(names):
                    identities.append("agent")
                for identity in identities:
                    self.client.cookies.clear()
                    headers = {"Accept": "application/json"}
                    if identity == "agent":
                        self.session({"user": account_session_payload(agent, "password")})
                    elif identity == "invalid-api-key":
                        headers["X-Admin-API-Key"] = "not-a-valid-synthetic-key"
                    response = await self.client.request(method, url, json={} if method != "GET" else None,
                                                         headers=headers)
                    records.append({"method": method, "path": url, "identity": identity,
                                    "status": response.status_code, "guards": sorted(names)})
                    with self.subTest(method=method, path=url, identity=identity):
                        self.assertIn(response.status_code, (401, 403), response.text[:400])
        finally:
            directory = os.environ.get("AUDIT_EVIDENCE_RUN_DIR")
            if directory:
                Path(directory, "authorization-route-matrix.json").write_text(
                    json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    async def test_other_agent_cannot_read_download_or_cancel_order(self):
        owner, other = await self.account(), await self.account()
        async with self.Session() as db:
            order = AgentOrder(agent_id=owner.id, idempotency_key="cross-owner",
                               total_amount=100, status="paid")
            db.add(order)
            await db.commit()
            order_id = order.id
        self.session({"user": account_session_payload(other, "password")})
        for method, path in (
            ("GET", f"/agent/orders/{order_id}"),
            ("GET", f"/agent/orders/{order_id}/download"),
            ("POST", f"/agent/orders/{order_id}/cancel"),
        ):
            response = await self.client.request(method, path, headers={"X-Workspace-Data": "1"}, json={})
            self.assertEqual(response.status_code, 404, response.text)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentOrder, order_id)).status, "paid")
