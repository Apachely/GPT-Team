"""Platform collects recharges regardless of the distribution relationship."""
import unittest
import test_agent_portal as fixtures
from app.models import Account, AgentChannelProfile, AgentReferral, CustomerAccount, Setting
from app.routes.agent_portal import _customer_purchase_channel, _visible_purchase_channel
from app.services.cdk_scope import current_downstream_ids, recharge_distributor
from app.services.settings import settings_service


class RechargeChannelOwnershipTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.AgentPortalRouteTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.AgentPortalRouteTests.asyncSetUp(self)
        async with self.Session() as db:
            first = await db.get(Account, 1)
            first.distribution_enabled = True
            (await db.get(Account, 2)).billing_parent_id = 1
            (await db.get(Account, 2)).distribution_enabled = False
            db.add_all([
                Account(id=i, username=f"member-{i}", email=f"member-{i}@example.test",
                        password_hash="unused", role="agent", status="active", billing_parent_id=i-1)
                for i in range(3, 13)
            ])
            db.add_all([
                AgentChannelProfile(agent_id=1, enabled=True, contact_type="email", contact_value="seller@example.test"),
                AgentChannelProfile(agent_id=2, enabled=True, contact_type="email", contact_value="not-the-seller@example.test"),
            ])
            db.add(Setting(key="agent_card_purchase_url", value="https://platform.example.test/shop"))
            await db.commit()

    async def test_every_depth_uses_platform_without_changing_inviter(self):
        async with self.Session() as db:
            for account_id in (2, 3, 12):
                account = await db.get(Account, account_id)
                before = account.billing_parent_id
                channel = await _visible_purchase_channel(db, account)
                self.assertIsNone(channel["source_agent_id"])
                self.assertEqual(channel["source_kind"], "platform")
                self.assertEqual(channel["contact_value"], "")
                self.assertEqual(account.billing_parent_id, before)
            self.assertEqual(len(await current_downstream_ids(db, 1)), 11)

    async def test_deleted_or_missing_parent_is_platform_even_with_historical_referral(self):
        async with self.Session() as db:
            (await db.get(Account, 2)).status = "deleted"
            db.add(AgentReferral(agent_id=3, billing_parent_id=1, root_agent_id=1,
                                referral_code="obsolete-reference", status="active"))
            await db.flush()
            for account_id in (3, 12):
                channel = await _visible_purchase_channel(db, await db.get(Account, account_id))
                self.assertEqual(channel["source_kind"], "platform")
                self.assertEqual(channel["purchase_url"], "https://platform.example.test/shop")
            (await db.get(Account, 3)).billing_parent_id = None
            await db.flush()
            self.assertIsNone(await recharge_distributor(db, await db.get(Account, 3)))

    async def test_distributor_boundary_and_cycles_do_not_inherit_old_owner(self):
        async with self.Session() as db:
            second = await db.get(Account, 2)
            second.distribution_enabled = True
            await db.flush()
            self.assertEqual((await _visible_purchase_channel(db, second))["source_kind"], "platform")
            self.assertIsNone((await _visible_purchase_channel(db, await db.get(Account, 12)))["source_agent_id"])
            self.assertEqual(await current_downstream_ids(db, 1), [])
            second.distribution_enabled = False
            second.billing_parent_id = 12
            await db.flush()
            self.assertIsNone(await recharge_distributor(db, await db.get(Account, 3)))

    async def test_customer_namespace_resolves_same_distributor_and_platform_fallback(self):
        async with self.Session() as db:
            customer = CustomerAccount(customer_id="legacy-test", billing_agent_id=12, status="active")
            channel = await _customer_purchase_channel(db, customer)
            self.assertIsNone(channel["source_agent_id"])
            self.assertEqual(channel["contact_value"], "")
            (await db.get(Account, 2)).status = "deleted"
            await db.flush()
            self.assertEqual((await _customer_purchase_channel(db, customer))["source_kind"], "platform")
