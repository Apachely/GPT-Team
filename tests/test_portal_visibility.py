"""Owner history, live customer relationships and bounded portal query costs."""
import json
import unittest

from sqlalchemy import event, select

import test_agent_portal as fixtures
from app.models import Account, AgentCdk, AgentChannelProfile, AgentReferral, AgentWallet, DistributionGrant, Setting


class PortalVisibilityTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.AgentPortalRouteTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.AgentPortalRouteTests.asyncSetUp(self)
        async with self.Session() as db:
            (await db.get(Account, 1)).distribution_enabled = True
            (await db.get(Account, 2)).distribution_enabled = False
            db.add(DistributionGrant(account_id=1, active=True))
            await db.commit()

    async def test_refunded_cdk_history_filter_keeps_ownership_and_totals(self):
        async with self.Session() as db:
            for number, owner, status in ((1, 1, "refunded"), (2, 1, "unused"), (3, 2, "refunded")):
                db.add(AgentCdk(code_hash=f"refund-view-{number}", generated_by_agent_id=owner,
                    recipient_type="agent", recipient_account_id="*", face_value=100,
                    debit_amount=100, status=status, idempotency_key=f"refund-view-{number}"))
            await db.commit()
        result = await self.client.get("/agent/cdks?status=refunded", headers=self.headers_a)
        self.assertEqual(result.status_code, 403, result.text)
        async with self.Session() as db:
            rows = (await db.scalars(select(AgentCdk).order_by(AgentCdk.id))).all()
            self.assertEqual([(r.generated_by_agent_id, r.status) for r in rows],
                             [(1, "refunded"), (1, "unused"), (2, "refunded")])

    async def test_direct_customer_contact_balance_and_spend_are_readable_without_secrets(self):
        async with self.Session() as db:
            child = await db.get(Account, 2)
            child.billing_parent_id, child.total_consumption_amount = 1, 456
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.balance, wallet.frozen_amount = 1234, 300
            db.add(AgentChannelProfile(agent_id=2, contact_type="QQ", contact_value="synthetic-contact", enabled=True))
            await db.commit()
        result = await self.client.get("/agent/network", headers={**self.headers_a, "X-Workspace-Data": "1"})
        row = result.json()["network"][0]
        self.assertEqual((row["email"], row["balance_minor"], row["consumption_minor"]),
                         ("b@example.test", 1234, 456))
        self.assertNotIn("contact_value", row)
        for secret in ("password_hash", "agent_uuid", "token", "code", "email_masked"):
            self.assertNotIn(secret, row)

    async def test_retired_issuer_management_does_not_leak_or_delete_history(self):
        async with self.Session() as db:
            for account_id in (1, 2):
                db.add(AgentCdk(code_hash=f"visibility-{account_id}", generated_by_agent_id=account_id,
                               recipient_type="bearer", recipient_account_id="*", face_value=100,
                               debit_amount=100, idempotency_key=f"visibility-{account_id}"))
            await db.commit()
        result = await self.client.get("/agent/cdks", headers=self.headers_a)
        self.assertEqual(result.status_code, 403, result.text)
        self.assertNotIn("items", result.json())
        for url in ("/agent/cdks/imported", "/agent/cdks/page"):
            response = await self.client.get(url, headers={**self.headers_a, "X-Workspace-Data": "1"})
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((await self.client.get("/agent/capabilities", headers=self.headers_a)).status_code, 200)
        async with self.Session() as db:
            self.assertEqual(len((await db.scalars(select(AgentCdk))).all()), 2)
        denied = await self.client.post("/agent/cdks", headers={**self.headers_a, "Idempotency-Key": "no-permission-1"},
                                        json={"face_value_yuan": "1.00"})
        self.assertEqual(denied.status_code, 403)
        async with self.Session() as db:
            (await db.get(Account, 1)).status = "disabled"
            await db.commit()
        denied = await self.client.get("/agent/cdks", headers=self.headers_a)
        self.assertEqual(denied.status_code, 403)

    async def test_direct_customers_paginate_search_and_keep_disabled_visible(self):
        async with self.Session() as db:
            db.add(Setting(key="commerce_v3_enabled", value="true"))
            for number in range(3, 28):
                db.add(Account(id=number, agent_no=f"AG-TEST{number:04}", username=f"child-{number}",
                               email=f"child-{number}@example.test", password_hash="unused",
                               role="agent", status="disabled" if number == 3 else "active",
                               billing_parent_id=1))
            await db.flush()
            detached = await db.get(Account, 2)
            detached.billing_parent_id = None
            db.add(AgentReferral(agent_id=2, billing_parent_id=1, root_agent_id=1,
                                referral_code="historical-only", status="active"))
            await db.commit()
        headers = {**self.headers_a, "X-Workspace-Data": "1"}
        first = (await self.client.get("/agent/network?per_page=20", headers=headers)).json()
        self.assertEqual(first["pagination"]["total"], 25)
        self.assertEqual(len(first["network"]), 20)
        self.assertEqual(first["network"][0]["status"], "disabled")
        self.assertNotIn(2, [row["id"] for row in first["network"]])
        second = (await self.client.get("/agent/network?page=2&per_page=20", headers=headers)).json()
        self.assertEqual(len(second["network"]), 5)
        self.assertFalse({row["id"] for row in first["network"]} & {row["id"] for row in second["network"]})
        disabled = (await self.client.get("/agent/network?status=disabled", headers=headers)).json()
        self.assertEqual([row["id"] for row in disabled["network"]], [3])
        searched = (await self.client.get("/agent/network?q=AG-TEST0027", headers=headers)).json()
        self.assertEqual([row["id"] for row in searched["network"]], [27])
        other = await self.client.get("/agent/network", headers={"X-Test-Agent": "2", "X-Workspace-Data": "1"})
        self.assertEqual(other.status_code, 403)

    async def test_customer_query_count_does_not_grow_per_row(self):
        async with self.Session() as db:
            for number in range(3, 23):
                db.add(Account(id=number, username=f"scale-{number}", email=f"scale-{number}@example.test",
                               password_hash="unused", role="agent", status="active", billing_parent_id=1))
            await db.commit()
        statements = []
        def count(*args):
            statements.append(args[2])
        event.listen(self.engine.sync_engine, "before_cursor_execute", count)
        try:
            samples = []
            for size in (1, 20):
                statements.clear()
                response = await self.client.get(f"/agent/network?per_page={size}",
                                                 headers={**self.headers_a, "X-Workspace-Data": "1"})
                self.assertEqual(response.status_code, 200, response.text)
                samples.append(len(statements))
            self.assertLessEqual(samples[1], samples[0] + 2, samples)
            statements.clear()
            response = await self.client.get("/agent/capabilities", headers=self.headers_a)
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(statements), 5)
            print(json.dumps({"network_sql_1_row": samples[0], "network_sql_20_rows": samples[1],
                              "capabilities_sql": len(statements)}))
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", count)
