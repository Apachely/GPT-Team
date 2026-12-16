"""Platform-only distribution and growth from actual funded consumption."""
import json
import sqlite3
import unittest
from datetime import timedelta
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.dependencies.auth import require_agent
from app.models import (
    Account, AgentCdk, AgentCommissionLedger, AgentLevel, AgentOrderItem,
    AgentPricePolicy, AgentPricePolicyItem, AgentReferral, AgentWallet, CardProduct,
    CommerceBenefit, CommerceMembership, DistributionGrant, ImportedCdk, QualifiedConsumption, Setting,
)
from app.routes import agent_portal
from app.services.agent_commerce import CommerceError, agent_commerce_service as commerce
from app.services.commerce_v3 import commerce_v3 as v3
from app.services.commerce_reconciliation import reconcile_commerce
from app.services.imported_cdk import imported_cdk_service
from app.services.agent_cdk import reserve_funds
from app.services.agent_registration import agent_registration_service, InviteError
from app.utils.time_utils import get_now
from scripts.migrate_platform_distribution import migrate, PROTECTED


class PlatformDistributionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add_all([Account(id=i, username=f"fixture{i}", email=f"fixture{i}@example.test",
                password_hash="fixture", role="super_admin" if i == 1 else "agent", status="active",
                distribution_enabled=i == 2, cdk_enabled=True,
                billing_parent_id={3: 2, 5: 4}.get(i)) for i in range(1, 6)])
            await db.flush()
            db.add_all([AgentWallet(agent_id=i, balance=100000) for i in range(2, 6)])
            db.add_all([
                Setting(key="commerce_v3_enabled", value="true"),
                Setting(key="agent_customer_referral_reward_bps", value="500"),
                Setting(key="agent_platform_commission_bps", value="500"),
                AgentLevel(rank=0, name="Member", discount_bps=10000, consumption_threshold=0),
                AgentLevel(rank=1, name="Member Plus", discount_bps=9000, consumption_threshold=1500),
                DistributionGrant(account_id=2, active=True, can_delegate=True, version=1),
                CardProduct(id=1, sku="PLATFORM-ONLY", name="Fixture", standard_price=1000,
                    pickup_price=800, status="active"),
            ])
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def price(self, db, buyer, quantity=1, channel=None):
        return await v3.price(db, buyer, await db.get(CardProduct, 1), quantity, channel)

    async def buy(self, buyer, quantity=1, key="buy"):
        async with self.Session() as db:
            quote = await v3.quote(db, buyer, 1, quantity)
            await db.commit()
            result = await commerce.purchase_and_generate_codes(db, agent_id=buyer, product_id=1,
                quantity=quantity, quote_id=quote.id, idempotency_key=key)
            self.assertTrue(result["success"], result)
            return result

    async def policy(self, db, amount, version=2):
        policy = AgentPricePolicy(agent_id=2, mode="percent", value=0, enabled=True,
                                  pricing_semantics_version=2)
        db.add(policy)
        await db.flush()
        db.add(AgentPricePolicyItem(policy_id=policy.id, product_id=1, mode="fixed",
            value=amount, fixed_markup_minor=amount if version == 2 else None,
            pricing_semantics_version=version, enabled=True))
        await db.flush()

    async def test_no_markup_spread_and_added_markup_are_exclusive_of_referral(self):
        async with self.Session() as db:
            plain = await self.price(db, 3)
            self.assertEqual((plain["unit_price"], plain["edges"][0]["amount"]), (1000, 200))
            self.assertIsNone(plain["referral"])
            self.assertEqual(plain["commission_rate_bps"], 0)
            await self.policy(db, 200)
            marked = await self.price(db, 3)
            self.assertEqual((marked["unit_price"], marked["edges"][0]["amount"]), (1200, 400))
            self.assertEqual(marked["qualified_amount"], 1200)
            self.assertEqual(marked["channel_id"], 2)
            self.assertIsNone(marked["referral"])
            other = await self.price(db, 5)
            self.assertEqual((other["referral"]["to_agent_id"], other["referral"]["amount"]), (4, 50))
            self.assertEqual(other["edges"], [])

    async def test_legacy_low_absolute_price_cannot_lower_real_sale_price(self):
        async with self.Session() as db:
            await self.policy(db, 200, version=1)
            result = await self.price(db, 3)
            self.assertEqual(result["unit_price"], 1000)
            self.assertEqual(result["edges"][0]["amount"], 200)
            with self.assertRaises(CommerceError) as ctx:
                await self.price(db, 2, channel=2)
            self.assertEqual(ctx.exception.code, "SELF_COMMISSION")

    async def test_explicit_alternate_channel_cannot_bypass_direct_distributor(self):
        async with self.Session() as db:
            await self.policy(db, 200)
            await v3.configure_grant(db, await db.get(Account, 1), await db.get(Account, 4))
            self.assertEqual((await self.price(db, 3))["unit_price"], 1200)
            with self.assertRaises(CommerceError) as ctx:
                await self.price(db, 3, channel=4)
            self.assertEqual(ctx.exception.code, "CHANNEL_MISMATCH")
            with self.assertRaises(CommerceError) as ctx:
                await self.price(db, 5, channel=2)
            self.assertEqual(ctx.exception.code, "CHANNEL_MISMATCH")

    async def test_old_depth_setting_does_not_limit_members_but_cycles_still_fail(self):
        async with self.Session() as db:
            db.add(Setting(key="agent_referral_max_depth", value="1"))
            (await db.get(Account, 4)).billing_parent_id = 3
            await db.flush()
            parent, depth, _root = await agent_registration_service.child_relationship(db, 5)
            self.assertEqual((parent, depth), (5, 5))
            (await db.get(Account, 2)).billing_parent_id = 5
            await db.flush()
            with self.assertRaises(InviteError):
                await agent_registration_service.child_relationship(db, 5)

    async def test_only_direct_ordinary_inviter_receives_reward(self):
        async with self.Session() as db:
            (await db.get(Account, 4)).billing_parent_id = 2
            result = await self.price(db, 5)
            self.assertEqual(result["referral"]["to_agent_id"], 4)
            self.assertEqual([(e["to_agent_id"], e["amount"]) for e in result["edges"]], [(2, 200)])
            (await db.get(Account, 5)).billing_parent_id = 5
            self.assertIsNone((await self.price(db, 5))["referral"])

    async def test_both_buyer_types_upgrade_from_orders_and_refunds_reverse_growth(self):
        distributor = await self.buy(2, 2, "distributor-pickup")
        member = await self.buy(5, 2, "member-consumption")
        async with self.Session() as db:
            self.assertEqual((await db.get(CommerceMembership, 2)).qualified_amount, 1600)
            self.assertEqual((await db.get(CommerceMembership, 5)).qualified_amount, 2000)
            self.assertEqual((await self.price(db, 2))["unit_price"], 720)
            self.assertEqual((await self.price(db, 5))["unit_price"], 900)
            self.assertIsNone(await db.get(CommerceMembership, 4))
            await db.rollback()
            self.assertTrue((await commerce.admin_refund_order(db, order_id=distributor["order"].id))["success"])
            self.assertTrue((await commerce.admin_refund_order(db, order_id=member["order"].id))["success"])
            self.assertEqual((await self.price(db, 2))["unit_price"], 800)
            self.assertEqual((await self.price(db, 5))["unit_price"], 1000)
            self.assertTrue((await reconcile_commerce(db))["passed"])

    async def test_admin_pickup_ratio_and_seller_membership_affect_next_quote(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.metadata_json = '{"pickup_discount_bps":7500}'
            self.assertEqual((await self.price(db, 2))["unit_price"], 750)
            quote = await v3.quote(db, 3, 1, 1)
            db.add(CommerceMembership(account_id=2, qualified_amount=2000))
            await db.flush()
            self.assertEqual((await self.price(db, 2))["unit_price"], 675)
            self.assertEqual((await self.price(db, 3))["edges"][0]["amount"], 325)
            with self.assertRaisesRegex(CommerceError, "已变化"):
                await v3.accept_quote(db, quote.id, 3, 1, 1)

    async def test_promotion_preserves_history_detaches_visibility_and_invalidates_quote(self):
        paid = await self.buy(3)
        async with self.Session() as db:
            child = await db.get(Account, 3)
            ref = AgentReferral(agent_id=3, billing_parent_id=2, root_agent_id=2,
                                depth=2, referral_code="historical", status="active")
            db.add(ref)
            await db.flush()
            quote = await v3.quote(db, 3, 1, 1)
            before = await db.scalar(select(AgentOrderItem.pricing_snapshot_json).where(
                AgentOrderItem.order_id == paid["order"].id))
            with self.assertRaises(CommerceError):
                await v3.configure_grant(db, await db.get(Account, 2), child)
            grant = await v3.configure_grant(db, await db.get(Account, 1), child)
            self.assertIsNone(child.billing_parent_id)
            self.assertIsNone(grant.parent_id)
            self.assertFalse(grant.can_delegate)
            self.assertEqual(ref.billing_parent_id, 2)
            self.assertNotIn(3, await agent_portal._descendant_ids(db, 2))
            self.assertIsNone((await agent_portal._agent_summary(db, 3))["invited_by"])
            self.assertEqual((await agent_portal._visible_purchase_channel(db, child))["source_kind"], "platform")
            self.assertEqual(await db.scalar(select(AgentOrderItem.pricing_snapshot_json).where(
                AgentOrderItem.order_id == paid["order"].id)), before)
            self.assertEqual(await db.scalar(select(CommerceBenefit.amount)), 200)
            with self.assertRaises(CommerceError) as changed:
                await v3.accept_quote(db, quote.id, 3, 1, 1)
            self.assertEqual(changed.exception.code, "SELF_COMMISSION")
            await v3.configure_grant(db, await db.get(Account, 1), child, active=False)
            self.assertIsNone(child.billing_parent_id)

    async def issue_native(self, key="native-one", amount="16.00"):
        from decimal import Decimal
        code = "CDK-" + key.upper()
        minor = int(Decimal(amount) * 100)
        async with self.Session() as db:
            await reserve_funds(db, agent_id=2, amount=minor, idempotency_key=f"cdk:{key}")
            db.add(AgentCdk(code_hash=agent_portal._cdk_digest(code), generated_by_agent_id=2,
                recipient_type="agent", recipient_account_id="*", face_value=minor,
                debit_amount=minor, reserved_amount=minor, idempotency_key=key, status="unused"))
            await db.commit()
        return code

    async def redeem_native(self, code, recipient=3):
        async with self.Session() as db:
            return await agent_portal._redeem_generated_cdk(
                agent_portal.CdkRedeemRequest(code=code),
                redeemer={"kind": "agent", "canonical_id": str(recipient)}, db=db)

    async def test_native_topup_transfers_once_without_growth_and_never_self(self):
        code = await self.issue_native()
        async with self.Session() as db:
            self.assertIsNone(await db.get(CommerceMembership, 2))
        with self.assertRaises(Exception) as ctx:
            await self.redeem_native(code, 2)
        self.assertEqual(ctx.exception.status_code, 409)
        first = await self.redeem_native(code)
        repeated = await self.redeem_native(code)
        self.assertEqual(first["id"], repeated["id"])
        async with self.Session() as db:
            self.assertIsNone(await db.get(CommerceMembership, 2))
            self.assertIsNone(await db.get(CommerceMembership, 3))
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)
            self.assertEqual((await self.price(db, 2))["unit_price"], 800)
            self.assertEqual(await db.scalar(select(func.sum(AgentWallet.balance))), 400000)

    async def test_topup_never_calls_consumption_even_on_retry(self):
        code = await self.issue_native()
        with patch.object(v3, "consumption", side_effect=RuntimeError("topup must not add growth")) as growth:
            await self.redeem_native(code)
            await self.redeem_native(code)
            growth.assert_not_called()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentCdk.status)), "redeemed")
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 101600)
            self.assertIsNone(await db.get(CommerceMembership, 2))
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)

    async def test_unused_expired_and_refunded_native_cards_never_count_growth(self):
        expired = await self.issue_native("native-expiry-001")
        refunded = await self.issue_native("native-refund-001")
        async with self.Session() as db:
            row = await db.scalar(select(AgentCdk).where(AgentCdk.idempotency_key == "native-expiry-001"))
            row.expires_at = get_now() - timedelta(seconds=1)
            refund_id = await db.scalar(select(AgentCdk.id).where(AgentCdk.idempotency_key == "native-refund-001"))
            await db.commit()
            await agent_portal.refund_agent_cdk(refund_id, principal={"principal_id": 1}, db=db)
        for code in (expired, refunded):
            with self.assertRaises(Exception) as ctx:
                await self.redeem_native(code)
            self.assertEqual(ctx.exception.status_code, 409)
        async with self.Session() as db:
            self.assertIsNone(await db.get(CommerceMembership, 2))
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)
            self.assertEqual(await db.scalar(select(func.sum(AgentWallet.balance))), 400000)

    async def test_imported_insufficient_funding_keeps_card_unused_and_no_growth(self):
        async with self.Session() as db:
            result = await imported_cdk_service.import_codes(db, owner_agent_id=2,
                codes=["LOCAL-NO-FUNDS"], purpose="balance", balance_amount=1600,
                idempotency_key="insufficient-funds-import")
            self.assertTrue(result["success"], result)
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.balance = 0
            await db.commit()
            result = await imported_cdk_service.redeem(db, code="LOCAL-NO-FUNDS", redeemer_kind="agent", redeemer_id=3)
            self.assertFalse(result["success"])
            self.assertIsNone(await db.get(CommerceMembership, 2))
            row = await db.scalar(select(ImportedCdk))
            self.assertEqual(row.status, "unused")
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)

    async def test_imported_topup_transfers_once_without_growth(self):
        async with self.Session() as db:
            result = await imported_cdk_service.import_codes(db, owner_agent_id=2,
                codes=["LOCAL-TOPUP-A", "LOCAL-TOPUP-B"], purpose="balance", balance_amount=1600,
                idempotency_key="local-topup-import")
            self.assertTrue(result["success"], result)
            self.assertIsNone(await db.get(CommerceMembership, 2))
        async with self.Session() as db:
            first = await imported_cdk_service.redeem(db, code="LOCAL-TOPUP-A", redeemer_kind="agent", redeemer_id=3)
            self.assertTrue(first["success"], first)
            repeat = await imported_cdk_service.redeem(db, code="LOCAL-TOPUP-A", redeemer_kind="agent", redeemer_id=3)
            self.assertTrue(repeat["idempotent"])
            other = await imported_cdk_service.redeem(db, code="LOCAL-TOPUP-B", redeemer_kind="agent", redeemer_id=5)
            self.assertFalse(other["success"], other)
            self.assertEqual(other["error_code"], "CDK_DOWNSTREAM_ONLY")
        async with self.Session() as db:
            self.assertIsNone(await db.get(CommerceMembership, 2))
            self.assertIsNone(await db.get(CommerceMembership, 3))
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 0)
            self.assertEqual(await db.scalar(select(func.sum(AgentWallet.balance))), 400000)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 98400)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 101600)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 5)), 100000)
            self.assertEqual(await db.scalar(select(func.count(ImportedCdk.id)).where(ImportedCdk.status == "unused")), 1)

    async def test_migration_is_dry_run_idempotent_preserves_financial_tables_and_qualifications(self):
        async with self.Session() as db:
            target = await db.get(Account, 2)
            target.billing_parent_id = 4
            await db.commit()
        async with self.engine.connect() as connection:
            raw = await connection.get_raw_connection()
            dump = [line async for line in raw.driver_connection.iterdump()]
        db = sqlite3.connect(":memory:")
        try:
            db.executescript("\n".join(dump))
            before = {t: db.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall() for t in PROTECTED}
            result = migrate(db)
            self.assertFalse(result["already_applied"])
            self.assertEqual(db.execute("SELECT billing_parent_id FROM accounts WHERE id=2").fetchone()[0], 4)
            migrate(db, apply=True)
            self.assertTrue(migrate(db, apply=True)["already_applied"])
            self.assertIsNone(db.execute("SELECT billing_parent_id FROM accounts WHERE id=2").fetchone()[0])
            self.assertEqual(db.execute("SELECT distribution_enabled FROM accounts WHERE id=2").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='agent_customer_referral_reward_bps'").fetchone()[0], "500")
            for t, rows in before.items():
                self.assertEqual([tuple(r) for r in db.execute(f'SELECT * FROM "{t}" ORDER BY 1')], rows, t)
        finally:
            db.close()

    async def test_retirement_moves_entire_subtree_keeps_money_orders_and_existing_distributors(self):
        from scripts.retire_member_to_platform import migrate as retire, fingerprints
        await self.buy(3)
        async with self.Session() as db:
            (await db.get(Account, 2)).agent_no = "AG-TEST1234"
            (await db.get(Account, 4)).billing_parent_id = 3
            await db.commit()
        async with self.engine.connect() as connection:
            raw = await connection.get_raw_connection()
            dump = [line async for line in raw.driver_connection.iterdump()]
        with sqlite3.connect(":memory:") as db:
            db.executescript("\n".join(dump))
            before = fingerprints(db)
            plan = retire(db, "AG-TEST1234", actor_id=1)
            self.assertEqual(plan["descendant_ids"], [3, 4, 5])
            self.assertEqual(db.execute("SELECT status FROM accounts WHERE id=2").fetchone()[0], "active")
            result = retire(db, "AG-TEST1234", actor_id=1, apply=True)
            self.assertEqual(result["preserved_balance_minor"], 100200)
            self.assertEqual(db.execute("SELECT status FROM accounts WHERE id=2").fetchone()[0], "deleted")
            self.assertEqual(db.execute("SELECT count(*) FROM accounts WHERE billing_parent_id IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(before, fingerprints(db))
            self.assertTrue(retire(db, "AG-TEST1234", actor_id=1, apply=True)["already_applied"])

    async def test_retirement_rejects_wrong_number_non_admin_and_frozen_funds(self):
        from scripts.retire_member_to_platform import migrate as retire
        async with self.Session() as db:
            (await db.get(Account, 2)).agent_no = "AG-TEST1234"
            await db.commit()
        async with self.engine.connect() as connection:
            raw = await connection.get_raw_connection()
            dump = [line async for line in raw.driver_connection.iterdump()]
        with sqlite3.connect(":memory:") as db:
            db.executescript("\n".join(dump))
            with self.assertRaisesRegex(ValueError, "not found"):
                retire(db, "AG-MISSING0", actor_id=1, apply=True)
            with self.assertRaisesRegex(ValueError, "administrator"):
                retire(db, "AG-TEST1234", actor_id=3, apply=True)
            db.execute("UPDATE agent_wallets SET frozen_amount=100 WHERE agent_id=2")
            db.commit()
            with self.assertRaisesRegex(ValueError, "Frozen funds"):
                retire(db, "AG-TEST1234", actor_id=1, apply=True)
            self.assertEqual(db.execute("SELECT status FROM accounts WHERE id=2").fetchone()[0], "active")
            result = retire(db, "AG-TEST1234", actor_id=1, apply=True, preserve_unsettled_funds=True)
            self.assertEqual(result["preserved_frozen_minor"], 100)
            self.assertEqual(db.execute("SELECT frozen_amount FROM agent_wallets WHERE agent_id=2").fetchone()[0], 100)
