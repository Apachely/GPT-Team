"""Admin-only persisted dispatch configuration and meaningful cleanup audits."""
import ast
import logging
from contextlib import asynccontextmanager
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import test_agent_registration_switch as fixtures
from app.services.redemption_dispatch import configured_concurrency


class DispatchSettingsTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentRegistrationSwitchTests.asyncSetUp
    asyncTearDown = fixtures.AgentRegistrationSwitchTests.asyncTearDown
    config = fixtures.AgentRegistrationSwitchTests.config
    login = fixtures.AgentRegistrationSwitchTests.login

    async def test_admin_changes_limit_without_restart_and_invalid_input_is_rejected(self):
        path = "/admin/settings/redemption-queue"
        self.assertEqual((await self.client.get(path)).json()["concurrency"], 1)
        for limit in (3, 10, 1):
            response = await self.client.post(path, json={"concurrency": limit})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual((await self.client.get(path)).json()["concurrency"], limit)
            async with self.Session() as db:
                self.assertEqual(await configured_concurrency(db), limit)
        for value in (0, 11, -1, 1.5, True, "3", None):
            response = await self.client.post(path, json={"concurrency": value})
            self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.post(path, json={"concurrency": 2, "other": 1})
        self.assertEqual(response.status_code, 422)
        self.assertEqual((await self.client.get(path)).json()["concurrency"], 1)

    async def test_customer_and_anonymous_cannot_change_concurrency(self):
        path = "/admin/settings/redemption-queue"
        await self.login(2)
        self.assertEqual((await self.client.post(path, json={"concurrency": 3})).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual((await self.client.get(path)).status_code, 401)
        self.assertEqual((await self.client.post(path, json={"concurrency": 3})).status_code, 401)


class CleanupAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_checks_are_silent_but_removals_reconciliation_and_failures_are_retained(self):
        from app.services.anonymous_cleanup import anonymous_member_cleanup
        from app.services.settings import settings_service
        from app.services.warranty import warranty_service
        source = (Path(__file__).resolve().parents[1] / "app/main.py").read_text(encoding="utf-8")
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "scheduled_member_security_cleanup")
        audits = []
        @asynccontextmanager
        async def audit(*args, **kwargs):
            details = {}
            audits.append(details)
            yield details
        @asynccontextmanager
        async def session():
            yield object()
        namespace = {"audit_system_task": audit, "AsyncSessionLocal": session, "logger": logging.getLogger(__name__)}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app/main.py", "exec"), namespace)
        for stats, skipped in (
            ({"enabled": False}, True),
            ({"enabled": True, "checked": 50, "kicked": 0, "failed": 0}, True),
            ({"enabled": True, "kicked": 1}, False),
            ({"enabled": True, "reconciled": 1}, False),
            ({"enabled": True, "failed": 1}, False),
        ):
            audits.clear()
            with patch.object(anonymous_member_cleanup, "run", AsyncMock(return_value=stats)), \
                 patch.object(settings_service, "get_setting", AsyncMock(return_value="true")), \
                 patch.object(warranty_service, "reconcile_standard_seat_invites", AsyncMock(return_value={})):
                await namespace["scheduled_member_security_cleanup"]()
            self.assertEqual(audits[0]["_audit_skip"], skipped)
