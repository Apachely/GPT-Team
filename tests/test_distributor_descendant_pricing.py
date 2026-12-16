"""Distributor pricing follows the same current tree as recharge ownership."""
import json
import unittest
from datetime import timedelta

from sqlalchemy import func, select

from app.models import (
    Account, AgentCommissionLedger, AgentOrder, AgentOrderItem, AgentPricePolicy,
    AgentPricePolicyItem, AgentReferral, AgentWallet, CardProduct, CommerceBenefit,
    CommerceMembership, DistributionGrant, Setting,
)
from app.services.agent_commerce import CommerceError
from app.services.commerce_v3 import commerce_v3 as v3, digest
from app.utils.time_utils import get_now
from tests import test_commerce_v3 as fixtures


class DistributorDescendantPricingTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.CommerceV3Tests.asyncTearDown
    policy = fixtures.CommerceV3Tests.policy

    async def asyncSetUp(self):
        await fixtures.CommerceV3Tests.asyncSetUp(self)
        async with self.Session() as db:
            await self.policy(db, 2, mode="fixed", value=200)
            (await db.get(Account, 4)).billing_parent_id = 3
            (await db.get(Account, 5)).billing_parent_id = 4
            await db.commit()

    async def test_all_descendants_inherit_markup_once_without_reparenting(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            for account_id, parent_id in ((3, 2), (4, 3), (5, 4)):
                with self.subTest(account_id=account_id):
                    price = await v3.price(db, account_id, product, 1)
                    self.assertEqual(price["unit_price"], 1200)
                    self.assertEqual(price["channel_id"], 2)
                    self.assertEqual(len(price["edges"]), 1)
                    self.assertEqual(price["edges"][0]["to_agent_id"], 2)
                    self.assertEqual(price["edges"][0]["unit_markup"], 200)
                    self.assertEqual(price["edges"][0]["unit_spread"], 200)
                    self.assertEqual((await db.get(Account, account_id)).billing_parent_id, parent_id)

    async def test_percent_markup_uses_buyers_membership_not_intermediate_price(self):
        async with self.Session() as db:
            item = await db.scalar(select(AgentPricePolicyItem))
            item.mode, item.percent_bps, item.fixed_markup_minor = "percent", 1000, None
            db.add(CommerceMembership(account_id=5, qualified_amount=2000))
            price = await v3.price(db, 5, await db.get(CardProduct, 1), 1)
            self.assertEqual((price["base_unit"], price["unit_price"]), (950, 1045))
            self.assertEqual(price["edges"][0]["unit_markup"], 95)

    async def test_channel_cannot_be_omitted_or_forged_to_bypass_markup(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            for channel_id in (None, 2):
                price = await v3.price(db, 5, product, 1, channel_id)
                self.assertEqual(price["unit_price"], 1200)
            for channel_id in (0, 3, 5, 999):
                with self.assertRaises(CommerceError) as caught:
                    await v3.price(db, 5, product, 1, channel_id)
                self.assertEqual(caught.exception.code, "CHANNEL_MISMATCH")

    async def test_ordinary_inviter_keeps_direct_reward_not_ancestor_rewards(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            direct = await v3.price(db, 3, product, 1)
            self.assertIsNone(direct["referral"])
            indirect = await v3.price(db, 5, product, 2)
            self.assertEqual(indirect["referral"],
                {"to_agent_id": 4, "rate_bps": 500, "amount": 100})
            self.assertEqual([edge["to_agent_id"] for edge in indirect["edges"]], [2])

    async def test_recharge_owner_resolution_has_no_old_depth_cutoff(self):
        async with self.Session() as db:
            for account_id in range(6, 16):
                db.add(Account(id=account_id, username=f"depth-{account_id}",
                    email=f"depth-{account_id}@example.test", role="agent", status="active",
                    password_hash="test", billing_parent_id=account_id - 1))
            await db.flush()
            price = await v3.price(db, 15, await db.get(CardProduct, 1), 1)
            self.assertEqual((price["channel_id"], price["unit_price"]), (2, 1200))

    async def test_deleted_parent_breaks_channel_without_historical_fallback(self):
        async with self.Session() as db:
            (await db.get(Account, 3)).status = "deleted"
            db.add(AgentReferral(agent_id=5, billing_parent_id=2, root_agent_id=2,
                                referral_code="historical-only", status="active"))
            await db.flush()
            price = await v3.price(db, 5, await db.get(CardProduct, 1), 1)
            self.assertEqual(price["unit_price"], 1000)
            self.assertIsNone(price["channel_id"])
            self.assertEqual(price["edges"], [])

    async def test_unset_parent_and_cycle_do_not_inherit_a_stale_channel(self):
        async with self.Session() as db:
            middle = await db.get(Account, 3)
            product = await db.get(CardProduct, 1)
            for parent_id in (None, 5):
                middle.billing_parent_id = parent_id
                await db.flush()
                price = await v3.price(db, 5, product, 1)
                self.assertIsNone(price["channel_id"])
                self.assertEqual(price["unit_price"], 1000)

    async def test_disabled_intermediate_preserves_current_distributor_ownership(self):
        async with self.Session() as db:
            (await db.get(Account, 3)).status = "disabled"
            await db.flush()
            price = await v3.price(db, 5, await db.get(CardProduct, 1), 1)
            self.assertEqual((price["channel_id"], price["unit_price"]), (2, 1200))

    async def test_promoted_distributor_detaches_and_descendants_use_new_owner(self):
        async with self.Session() as db:
            await v3.configure_grant(db, await db.get(Account, 1), await db.get(Account, 4))
            await self.policy(db, 4, mode="fixed", value=100)
            product = await db.get(CardProduct, 1)
            own = await v3.price(db, 4, product, 1)
            self.assertEqual((own["channel"], own["unit_price"]), ("wholesale", 800))
            self.assertEqual(own["edges"], [])
            child = await v3.price(db, 5, product, 1)
            self.assertEqual((child["channel_id"], child["unit_price"]), (4, 1100))
            self.assertEqual([edge["to_agent_id"] for edge in child["edges"]], [4])
            self.assertIsNone(child["referral"])

    async def test_revoked_expired_and_product_restricted_grants_do_not_charge(self):
        async with self.Session() as db:
            grant = await db.get(DistributionGrant, 1)
            product = await db.get(CardProduct, 1)
            for field, value in (("active", False), ("expires_at", get_now() - timedelta(seconds=1)),
                                 ("product_ids", [])):
                old = getattr(grant, field)
                setattr(grant, field, value)
                price = await v3.price(db, 5, product, 1)
                self.assertEqual(price["unit_price"], 1000)
                self.assertIsNone(price["channel_id"])
                setattr(grant, field, old)

    async def test_disabled_markup_keeps_spread_and_direct_referral(self):
        async with self.Session() as db:
            db.add(Setting(key="agent_markup_disabled", value="true"))
            price = await v3.price(db, 5, await db.get(CardProduct, 1), 1)
            self.assertEqual((price["unit_price"], price["channel_id"]), (1000, 2))
            self.assertEqual(price["edges"][0]["unit_markup"], 0)
            self.assertEqual(price["edges"][0]["amount"], 200)
            self.assertEqual(price["referral"]["to_agent_id"], 4)

    async def test_old_ordinary_policy_is_not_an_additional_markup(self):
        async with self.Session() as db:
            db.add(AgentPricePolicy(agent_id=3, mode="fixed", value=9999,
                                   pricing_semantics_version=2, enabled=True))
            price = await v3.price(db, 5, await db.get(CardProduct, 1), 1)
            self.assertEqual(price["unit_price"], 1200)
            self.assertEqual([p["owner"] for p in price["policies"]], [2])

    async def test_quote_persists_resolved_owner_and_rejects_price_drift(self):
        async with self.Session() as db:
            quote = await v3.quote(db, 5, 1, 1)
            self.assertEqual(quote.channel_account_id, 2)
            self.assertEqual((await v3.accept_quote(db, quote.id, 5, 1, 1)).id, quote.id)
            (await db.scalar(select(AgentPricePolicyItem))).fixed_markup_minor = 300
            with self.assertRaises(CommerceError) as caught:
                await v3.accept_quote(db, quote.id, 5, 1, 1)
            self.assertEqual(caught.exception.code, "QUOTE_CHANGED")

    async def test_old_underpriced_unpaid_quote_cannot_be_charged(self):
        async with self.Session() as db:
            quote = await v3.quote(db, 5, 1, 1)
            snapshot = dict(quote.snapshot)
            snapshot.update(channel_id=None, channel="platform", unit_price=1000, total=1000,
                            qualified_amount=1000, edges=[], grants=[], policies=[])
            quote.snapshot, quote.fingerprint = snapshot, digest(snapshot)
            quote.channel_account_id = None
            await db.commit()
            result = await self.legacy.purchase_and_generate_codes(db, agent_id=5,
                product_id=1, quantity=1, quote_id=quote.id, idempotency_key="old-underpriced")
            self.assertFalse(result["success"])
            self.assertEqual(result["error_code"], "QUOTE_CHANGED")
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(
                AgentWallet.agent_id == 5)), 100000)
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 0)

    async def test_catalog_price_reports_resolved_distributor(self):
        async with self.Session() as db:
            price = await self.legacy.get_agent_price(db, agent_id=5, product_id=1)
            self.assertTrue(price["success"], price)
            self.assertEqual((price["unit_price"], price["channel_id"]), (1200, 2))

    async def test_order_replay_and_refund_preserve_both_exact_beneficiaries(self):
        async with self.Session() as db:
            quote_id = (await v3.quote(db, 5, 1, 2)).id
            await db.commit()
            first = await self.legacy.purchase_and_generate_codes(db, agent_id=5,
                product_id=1, quantity=2, quote_id=quote_id, idempotency_key="descendant-buy")
            self.assertTrue(first["success"], first)
            order_id = first["order"].id
            self.assertEqual(first["order"].total_amount, 2400)
            replay = await self.legacy.purchase_and_generate_codes(db, agent_id=5,
                product_id=1, quantity=2, quote_id=quote_id, idempotency_key="descendant-replay")
            self.assertTrue(replay["success"], replay)
            self.assertEqual(replay["order"].id, order_id)
        async with self.Session() as db:
            for account_id, balance in ((2, 100800), (3, 100000), (4, 100100), (5, 97600)):
                self.assertEqual(await db.scalar(select(AgentWallet.balance).where(
                    AgentWallet.agent_id == account_id)), balance)
            self.assertEqual(await db.scalar(select(func.count(CommerceBenefit.id))), 2)
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == order_id))
            self.assertEqual(json.loads(item.pricing_snapshot_json)["channel_id"], 2)
            (await db.scalar(select(AgentPricePolicyItem))).fixed_markup_minor = 900
            (await db.get(Account, 5)).billing_parent_id = None
            await db.commit()
            refunded = await self.legacy.admin_refund_order(db, order_id=order_id)
            self.assertTrue(refunded["success"], refunded)
        async with self.Session() as db:
            for account_id in (2, 3, 4, 5):
                self.assertEqual(await db.scalar(select(AgentWallet.balance).where(
                    AgentWallet.agent_id == account_id)), 100000)
            self.assertEqual(await db.scalar(select(func.sum(AgentCommissionLedger.amount))), 0)
            self.assertEqual((await db.get(CommerceMembership, 5)).qualified_amount, 0)
