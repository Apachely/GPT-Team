"""Versioned commercial contracts, including pause, refunds and permission boundaries."""
import json
import asyncio
from pathlib import Path
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account, AgentCodeAllocation, AgentCommissionLedger, AgentLevel, AgentOrder,
    AgentOrderItem, AgentPricePolicy, AgentPricePolicyItem, AgentWallet, CardProduct,
    CommerceBenefit, CommerceEvent, CommerceMembership, DistributionGrant,
    QualifiedConsumption, Setting, WalletLedger,
)
from app.services.agent_commerce import AgentCommerceService, CommerceError
from app.services.commerce_v3 import commerce_v3 as v3
from app.services.commerce_reconciliation import reconcile_commerce
from app.utils.time_utils import get_now


class CommerceV3Tests(unittest.IsolatedAsyncioTestCase):
    async def test_combined_distributor_and_referral_budget_rejected_before_payment(self):
        async with self.Session() as db:
            await self.policy(db, 2, value=0)
            (await db.get(CardProduct, 1)).pickup_price = 1
            (await db.get(Account, 4)).billing_parent_id = 3
            with self.assertRaises(CommerceError) as caught:
                await v3.quote(db, 4, 1, 1)
            self.assertEqual(caught.exception.code, "COMMISSION_BUDGET_EXCEEDED")
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 0)
            self.assertEqual((await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 4))).balance, 100000)

    async def test_posting_budget_covers_legacy_and_is_idempotent(self):
        async with self.Session() as db:
            db.add(AgentOrder(id=900, agent_id=3, total_amount=100, idempotency_key="budget-order"))
            await db.flush()
            first = await self.legacy._adjust_wallet(db, agent_id=2, amount=90,
                ledger_type="commission", idempotency_key="budget-1", reference_type="agent_order", reference_id=900)
            again = await self.legacy._adjust_wallet(db, agent_id=2, amount=90,
                ledger_type="commission", idempotency_key="budget-1", reference_type="agent_order", reference_id=900)
            self.assertEqual(first.id, again.id)
            with self.assertRaises(CommerceError) as caught:
                await self.legacy._adjust_wallet(db, agent_id=5, amount=11,
                    ledger_type="referral_reward", idempotency_key="budget-2", reference_type="agent_order", reference_id=900)
            self.assertEqual(caught.exception.code, "COMMISSION_BUDGET_EXCEEDED")
            self.assertEqual((await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 5))).balance, 100000)

    async def test_tampered_deferred_benefit_cannot_exceed_snapshot(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.metadata_json = json.dumps({"settlement_delay_hours": 1})
            await db.commit()
        result = await self.buy(key="budget-delayed")
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            benefit = await db.scalar(select(CommerceBenefit).where(CommerceBenefit.amount > 0))
            benefit.ready_at = get_now() - timedelta(seconds=1)
            benefit.amount += 1
            item = await db.get(AgentOrderItem, benefit.order_item_id)
            order = await db.get(AgentOrder, item.order_id)
            with self.assertRaises(CommerceError) as caught:
                await v3.post_benefit(db, benefit, order, item)
            self.assertEqual(caught.exception.code, "INVALID_COMMISSION_BUDGET")
            self.assertIsNone(benefit.commission_ledger_id)

    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temporary.name) / 'test.db'}",
            connect_args={"timeout": 30})
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.legacy = AgentCommerceService(hmac_secret=b"test-only-v3")
        async with self.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
            await db.exec_driver_sql("PRAGMA foreign_keys=ON")
        async with self.Session() as db:
            db.add_all([Account(id=i, agent_uuid=f"v3-test-{i}", username=f"u{i}",
                email=f"u{i}@example.test", password_hash="test", status="active",
                role="super_admin" if i == 1 else "agent", distribution_enabled=False,
                billing_parent_id=2 if i in (3, 4) else None) for i in (1, 2, 3, 4, 5)])
            await db.flush()
            db.add_all([AgentWallet(agent_id=i, balance=100000) for i in (2, 3, 4, 5)])
            db.add_all([
                Setting(key="commerce_v3_enabled", value="true"),
                Setting(key="agent_platform_commission_bps", value="3"),
                Setting(key="agent_customer_referral_reward_bps", value="500"),
                AgentLevel(rank=0, name="L0", discount_bps=10000, consumption_threshold=0, recharge_threshold=0),
                AgentLevel(rank=1, name="L1", discount_bps=9500, consumption_threshold=1500, recharge_threshold=1),
                CardProduct(id=1, sku="V3-1", name="V3 product", standard_price=1000,
                    pickup_price=800, validity_days=30, status="active"),
                DistributionGrant(id=1, account_id=2, active=True, can_delegate=True,
                    remaining_depth=1, version=1),
            ])
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.temporary.cleanup()

    async def policy(self, db, account_id=2, *, mode="percent", value=1000, version=2):
        (await db.get(Account, account_id)).distribution_enabled = True
        policy = AgentPricePolicy(agent_id=account_id, mode="percent", value=0,
            enabled=True, pricing_semantics_version=2)
        db.add(policy)
        await db.flush()
        db.add(AgentPricePolicyItem(policy_id=policy.id, product_id=1, mode=mode,
            value=value, enabled=True, pricing_semantics_version=version,
            percent_bps=value if mode == "percent" and version == 2 else None,
            fixed_markup_minor=value if mode == "fixed" and version == 2 else None))
        await db.flush()

    async def buy(self, quantity=1, channel=None, key="buy"):
        async with self.Session() as db:
            quote = await v3.quote(db, 3, 1, quantity, channel)
            quote_id = quote.id
            await db.commit()
            return await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                product_id=1, quantity=quantity, idempotency_key=key, quote_id=quote_id)

    async def test_platform_uniform_price_and_ordinary_inviter_reward(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            invited = await v3.price(db, 3, product, 1)
            direct = await v3.price(db, 5, product, 1)
            self.assertEqual(invited["unit_price"], direct["unit_price"])
            self.assertEqual(invited["referral"]["to_agent_id"], 2)
            self.assertEqual(invited["referral"]["amount"], 50)
            self.assertEqual(invited["edges"], [])

    async def test_channel_same_buyer_basis_and_no_referral(self):
        async with self.Session() as db:
            db.add(CommerceMembership(account_id=4, qualified_amount=2000))
            await self.policy(db, 2, value=1000)
            admin, child = await db.get(Account, 1), await db.get(Account, 3)
            await v3.configure_grant(db, admin, child)
            await self.policy(db, 3, value=1000)
            (await db.get(Account, 4)).billing_parent_id = 3
            snapshot = await v3.price(db, 4, await db.get(CardProduct, 1), 1, 3)
            self.assertEqual(snapshot["base_unit"], 950)
            self.assertEqual([x["unit_markup"] for x in snapshot["edges"]], [95])
            self.assertEqual(snapshot["unit_price"], 1045)
            self.assertEqual(snapshot["edges"][0]["unit_spread"], 150)
            self.assertIsNone(snapshot["referral"])
            self.assertEqual(snapshot["qualified_amount"], 1045)

    async def test_legacy_absolute_price_not_double_added(self):
        async with self.Session() as db:
            await self.policy(db, mode="fixed", value=1200, version=1)
            snapshot = await v3.price(db, 3, await db.get(CardProduct, 1), 1, 2)
            self.assertEqual(snapshot["unit_price"], 1200)
            self.assertEqual(snapshot["edges"][0]["unit_markup"], 200)

    async def test_obsolete_fee_is_ignored_and_distributor_receives_spread_plus_markup(self):
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).max_markup_bps = 0
            db.add(Setting(key="agent_max_markup_bps", value="0"))
            await self.policy(db, mode="fixed", value=10000)
            snapshot = await v3.price(db, 3, await db.get(CardProduct, 1), 1, 2)
            self.assertEqual(snapshot["commission_rate_bps"], 0)
            self.assertEqual(snapshot["edges"][0]["fee"], 0)
            self.assertEqual(snapshot["edges"][0]["amount"], 10200)

    async def test_recharge_not_membership_and_refund_downgrade(self):
        async with self.Session() as db:
            buyer = await db.get(Account, 3)
            buyer.total_recharge_amount = 999999
            self.assertEqual((await v3.rank(db, buyer))["rank"], 0)
        result = await self.buy(quantity=2)
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            self.assertEqual((await v3.rank(db, await db.get(Account, 3)))["rank"], 1)
        async with self.Session() as db:
            result = await self.legacy.admin_refund_order(db, order_id=result["order"].id)
            self.assertTrue(result["success"], result)
        async with self.Session() as db:
            self.assertEqual((await v3.rank(db, await db.get(Account, 3)))["rank"], 0)
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 0)

    async def test_quote_ownership_quantity_expiry_and_price_drift(self):
        async with self.Session() as db:
            quote = await v3.quote(db, 3, 1, 1)
            with self.assertRaisesRegex(CommerceError, "报价不存在"):
                await v3.accept_quote(db, quote.id, 4, 1, 1)
            with self.assertRaisesRegex(CommerceError, "数量不一致"):
                await v3.accept_quote(db, quote.id, 3, 1, 2)
            quote.expires_at = get_now() - timedelta(seconds=1)
            with self.assertRaisesRegex(CommerceError, "已过期"):
                await v3.accept_quote(db, quote.id, 3, 1, 1)
            quote.expires_at = get_now() + timedelta(minutes=1)
            (await db.get(CardProduct, 1)).standard_price = 2000
            with self.assertRaisesRegex(CommerceError, "已变化"):
                await v3.accept_quote(db, quote.id, 3, 1, 1)

    async def test_quote_replay_one_charge_and_benefit(self):
        async with self.Session() as db:
            quote = await v3.quote(db, 3, 1, 1)
            quote_id = quote.id
            await db.commit()
            for i in range(10):
                result = await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                    product_id=1, quantity=1, idempotency_key=f"replay-{i}", quote_id=quote_id)
                self.assertTrue(result["success"], result)
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(CommerceBenefit.id))), 1)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 99000)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100050)

    async def test_refund_v3_when_new_quotes_paused(self):
        result = await self.buy()
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            setting = await db.scalar(select(Setting).where(Setting.key == "commerce_v3_enabled"))
            setting.value = "false"
            await db.commit()
            refunded = await self.legacy.admin_refund_order(db, order_id=result["order"].id)
            self.assertTrue(refunded["success"], refunded)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100000)
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 0)
            self.assertEqual(await db.scalar(select(CommerceBenefit.state)), "reversed")

    async def test_legacy_grace_is_ignored_and_manual_override_expires(self):
        async with self.Session() as db:
            buyer = await db.get(Account, 3)
            member = await v3.member(db, buyer)
            member.grace_rank, member.grace_until = 1, get_now() + timedelta(days=1)
            self.assertEqual((await v3.rank(db, buyer))["rank"], 0)
            member.grace_until = get_now() - timedelta(seconds=1)
            buyer.manual_level, member.manual_until = 1, get_now() - timedelta(seconds=1)
            self.assertEqual((await v3.rank(db, buyer))["rank"], 0)

    async def test_expired_membership_worker_is_durable_and_idempotent(self):
        async with self.Session() as db:
            buyer = await db.get(Account, 3)
            buyer.current_level_rank = buyer.manual_level = 1
            member = await v3.member(db, buyer)
            member.grace_rank = 1
            member.grace_until = member.manual_until = get_now() - timedelta(seconds=1)
            await db.commit()
            self.assertEqual(await v3.expire_membership_overrides(db), 1)
            self.assertEqual(await v3.expire_membership_overrides(db), 0)
        async with self.Session() as db:
            buyer = await db.get(Account, 3)
            self.assertIsNone(buyer.manual_level)
            self.assertEqual(buyer.current_level_rank, 0)
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 0)
            self.assertEqual(await db.scalar(select(func.count(CommerceEvent.id)).where(
                CommerceEvent.kind == "membership_override_expired")), 1)

    async def test_review_wallet_holds_reward_without_blocking_purchase(self):
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.funds_review_required = True
            await db.commit()
        self.assertTrue((await self.buy())["success"])
        async with self.Session() as db:
            benefit = await db.scalar(select(CommerceBenefit))
            self.assertEqual((benefit.state, benefit.reason, benefit.amount),
                ("held", "WALLET_RECONCILIATION_REQUIRED", 50))
            self.assertEqual(await db.scalar(select(func.count(AgentCommissionLedger.id))), 0)
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual(wallet.balance, 100000)
            wallet.funds_review_required = False
            benefit.ready_at = get_now() - timedelta(seconds=1)
            await db.commit()
            await v3.release_due(db)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100050)
            self.assertEqual(await db.scalar(select(CommerceBenefit.state)), "posted")

    async def test_reconciliation_detects_missing_money_and_passes_refunds(self):
        result = await self.buy(quantity=3)
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            result_check = await reconcile_commerce(db)
            self.assertTrue(result_check["passed"], result_check)
            member = await db.get(CommerceMembership, 3)
            member.qualified_amount += 1
            await db.flush()
            broken = await reconcile_commerce(db)
            self.assertFalse(broken["passed"])
            self.assertEqual(broken["items"][0]["check"], "membership_journal")
            await db.rollback()
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            await self.legacy._adjust_wallet(db, agent_id=2, amount=-wallet.balance,
                ledger_type="admin_adjust", idempotency_key="test-spend-commission")
            await db.commit()
            self.assertTrue((await self.legacy.admin_refund_order(db, order_id=result["order"].id))["success"])
        async with self.Session() as db:
            check = await reconcile_commerce(db)
            self.assertTrue(check["passed"], check)
            self.assertEqual(check["totals"]["reversed_minor"], 150)

    async def test_rollback_before_commit_and_replay_after_restart(self):
        async with self.Session() as db:
            quote_id = (await v3.quote(db, 3, 1, 1)).id
            await db.commit()
            with patch.object(v3, "settle", side_effect=RuntimeError("simulated termination before commit")):
                with self.assertRaises(RuntimeError):
                    await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                        product_id=1, quantity=1, quote_id=quote_id, idempotency_key="crash-replay")
        await self.engine.dispose()
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 0)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 100000)
            await db.rollback()
            result = await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                product_id=1, quantity=1, quote_id=quote_id, idempotency_key="crash-replay")
            self.assertTrue(result["success"], result)
        await self.engine.dispose()
        async with self.Session() as db:
            replay = await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                product_id=1, quantity=1, quote_id=quote_id, idempotency_key="crash-replay-new-request")
            self.assertTrue(replay["success"], replay)
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 1)
            self.assertTrue(await db.scalar(select(func.count(CommerceEvent.id))))
            check = await reconcile_commerce(db)
            self.assertTrue(check["passed"], check)

    async def test_permission_boundaries_and_parent_revocation(self):
        async with self.Session() as db:
            parent, child, stranger = [await db.get(Account, i) for i in (2, 3, 5)]
            with self.assertRaisesRegex(CommerceError, "平台管理员"):
                await v3.configure_grant(db, parent, stranger)
            with self.assertRaisesRegex(CommerceError, "平台管理员"):
                await v3.configure_grant(db, parent, child, can_delegate=True)
            grant = await v3.configure_grant(db, await db.get(Account, 1), child)
            self.assertEqual(grant.remaining_depth, 0)
            self.assertFalse(grant.can_delegate)
            (await db.get(Account, 4)).billing_parent_id = 3
            quote = await v3.quote(db, 4, 1, 1, child.id)
            grant.active = False
            with self.assertRaisesRegex(CommerceError, "失效"):
                await v3.accept_quote(db, quote.id, 4, 1, 1)

    async def test_scope_cap_expiry_and_version_conflict(self):
        async with self.Session() as db:
            admin, child = [await db.get(Account, i) for i in (1, 3)]
            with self.assertRaisesRegex(CommerceError, "转授权"):
                await v3.configure_grant(db, admin, child, can_delegate=True)
            with self.assertRaisesRegex(CommerceError, "不存在"):
                await v3.configure_grant(db, admin, child, product_ids=[999])
            with self.assertRaisesRegex(CommerceError, "有效期"):
                await v3.configure_grant(db, admin, child, expires_at=get_now() - timedelta(seconds=1))
            child_grant = await v3.configure_grant(db, admin, child,
                product_ids=[1], max_markup_bps=1000, expires_at=get_now() + timedelta(days=1))
            with self.assertRaisesRegex(CommerceError, "已被修改"):
                await v3.configure_grant(db, await db.get(Account, 1), child, expected_version=0)
            self.assertIsNone(child.billing_parent_id)
            await v3.configure_grant(db, await db.get(Account, 1), child,
                product_ids=[1], max_markup_bps=1000)
            self.assertIsNone(child_grant.parent_id)

    async def test_wholesale_counts_paid_consumption_but_never_reward(self):
        async with self.Session() as db:
            (await db.get(Account, 2)).distribution_enabled = True
            snapshot = await v3.price(db, 2, await db.get(CardProduct, 1), 2, wholesale=True)
            self.assertEqual(snapshot["total"], 1600)
            self.assertEqual(snapshot["qualified_amount"], 1600)
            self.assertEqual(snapshot["edges"], [])
            self.assertEqual(snapshot["reward_reason"], "WHOLESALE_NOT_REWARDED")

    async def test_channel_cap_and_platform_scope_narrowing(self):
        async with self.Session() as db:
            admin, child = [await db.get(Account, i) for i in (1, 3)]
            grant = await v3.configure_grant(db, admin, child, max_markup_bps=1500)
            (await db.get(Account, 4)).billing_parent_id = 3
            await self.policy(db, 3, value=2000)
            db.add(Setting(key="agent_max_markup_bps", value="1500"))
            await db.flush()
            with self.assertRaisesRegex(CommerceError, "上限"):
                await v3.price(db, 4, await db.get(CardProduct, 1), 1, 3)
            grant.product_ids = []
            with self.assertRaisesRegex(CommerceError, "未获"):
                await v3.grant_path(db, 3, 1)

    async def test_paid_legacy_preorder_fulfills_after_activation_once(self):
        async with self.Session() as db:
            (await db.scalar(select(Setting).where(Setting.key == "commerce_v3_enabled"))).value = "false"
            (await db.get(CardProduct, 1)).sale_mode = "reservation"
            await db.commit()
            result = await self.legacy.purchase_and_generate_codes(db, agent_id=3, product_id=1,
                quantity=2, idempotency_key="legacy-before-upgrade")
            self.assertTrue(result["success"], result)
        async with self.Session() as db:
            (await db.scalar(select(Setting).where(Setting.key == "commerce_v3_enabled"))).value = "true"
            order = await db.get(AgentOrder, result["order"].id)
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == order.id))
            await self.legacy._complete_preorder(db, order, item, get_now())
            await v3.settle_legacy_growth(db, order, item)
            await db.commit()
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 2000)
            self.assertEqual(await db.scalar(select(func.count(QualifiedConsumption.id))), 1)

    async def test_invalid_policy_rejected(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            for metadata in ('[]', 'invalid', '{"settlement_delay_hours": -1}', '{"referral_reward_bps":10001}'):
                product.metadata_json = metadata
                with self.assertRaisesRegex(CommerceError, "规则无效"):
                    await v3.price(db, 3, product, 1)

    async def test_pending_benefit_partial_refund_then_post(self):
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).metadata_json = '{"settlement_delay_hours":24}'
            await db.commit()
        result = await self.buy(quantity=3)
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            order = await db.get(AgentOrder, result["order"].id)
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == order.id))
            await v3.reverse(db, order, item, event_key="test-partial", position=0)
            benefit = await db.scalar(select(CommerceBenefit))
            self.assertEqual(benefit.reversed_amount, 50)
            benefit.ready_at = get_now() - timedelta(seconds=1)
            await db.commit()
            await v3.release_due(db)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100100)
            self.assertEqual(await db.scalar(select(AgentCommissionLedger.amount)), 100)

    async def test_pending_failure_does_not_rollback_next_benefit(self):
        async with self.Session() as db:
            (await db.get(CardProduct, 1)).metadata_json = '{"settlement_delay_hours":24}'
            await db.commit()
        for key in ("first", "second"):
            self.assertTrue((await self.buy(key=key))["success"])
        async with self.Session() as db:
            benefits = list((await db.scalars(select(CommerceBenefit).order_by(CommerceBenefit.id))).all())
            failed_id = benefits[0].id
            for benefit in benefits:
                benefit.ready_at = get_now() - timedelta(seconds=1)
            await db.commit()
            post = v3.post_benefit

            async def fail_first(session, benefit, order, item):
                if benefit.id == failed_id:
                    raise RuntimeError("simulated recipient failure")
                await post(session, benefit, order, item)

            with patch.object(v3, "post_benefit", side_effect=fail_first):
                await v3.release_due(db)
            self.assertEqual(await db.scalar(select(func.count(AgentCommissionLedger.id))), 1)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100050)
            failed = await db.get(CommerceBenefit, failed_id)
            self.assertEqual(failed.state, "pending")
            self.assertGreater(failed.ready_at, get_now())

    async def test_partial_then_remaining_full_refund_is_exact(self):
        result = await self.buy(quantity=3)
        self.assertTrue(result["success"], result)
        order_id = result["order"].id
        async with self.Session() as db:
            allocation_id = await db.scalar(select(AgentCodeAllocation.id).join(
                AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id
            ).where(AgentOrderItem.order_id == order_id).order_by(AgentCodeAllocation.id))
        async with self.Session() as db:
            refunded = await self.legacy.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id)
            self.assertTrue(refunded["success"], refunded)
            repeated = await self.legacy.admin_refund_allocation(db, order_id=order_id, allocation_id=allocation_id)
            self.assertTrue(repeated["idempotent"])
        async with self.Session() as db:
            refunded = await self.legacy.admin_refund_order(db, order_id=order_id)
            self.assertTrue(refunded["success"], refunded)
            self.assertEqual(refunded["refunded_amount"], 2000)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 100000)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 100000)
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 0)
            self.assertEqual(await db.scalar(select(func.sum(AgentCommissionLedger.amount))), 0)

    async def test_reservation_keeps_frozen_quote_until_fulfillment(self):
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.sale_mode = "reservation"
            await self.policy(db, mode="fixed", value=200)
            await db.commit()
        result = await self.buy(quantity=2, channel=2)
        self.assertTrue(result["success"], result)
        async with self.Session() as db:
            order = await db.get(AgentOrder, result["order"].id)
            item = await db.scalar(select(AgentOrderItem).where(AgentOrderItem.order_id == order.id))
            self.assertEqual(order.total_amount, 2400)
            self.assertIsNone(await db.get(CommerceMembership, 3))
            (await db.get(CardProduct, 1)).standard_price = 5000
            (await db.scalar(select(AgentPricePolicyItem))).fixed_markup_minor = 900
            await self.legacy._complete_preorder(db, order, item, get_now())
            await db.commit()
            self.assertEqual((await db.get(CommerceMembership, 3)).qualified_amount, 2400)
            self.assertEqual(await db.scalar(select(CommerceBenefit.amount)), 800)

    async def test_internal_reservation_retry_keeps_fingerprint(self):
        async with self.Session() as db:
            (await db.get(Account, 2)).distribution_enabled = True
            (await db.get(CardProduct, 1)).sale_mode = "reservation"
            await db.commit()
            for _ in range(2):
                async with db.begin():
                    result = await self.legacy._purchase_once(db, agent_id=2, product_id=1,
                        quantity=1, idempotency_key="internal-reservation", max_depth=None, use_pickup_price=True)
                    self.assertTrue(result["success"], result)
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 1)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 99200)

    async def test_one_hundred_concurrent_quote_replays_debit_once(self):
        async with self.Session() as db:
            quote_id = (await v3.quote(db, 3, 1, 1)).id
            await db.commit()

        async def purchase(index):
            async with self.Session() as db:
                return await self.legacy.purchase_and_generate_codes(db, agent_id=3,
                    product_id=1, quantity=1, quote_id=quote_id, idempotency_key=f"concurrent-{index}")

        results = await asyncio.gather(*(purchase(i) for i in range(100)))
        self.assertTrue(all(r["success"] for r in results))
        self.assertEqual(len({r["order"].id for r in results}), 1)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(CommerceBenefit.id))), 1)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 3)), 99000)

    async def test_refund_after_commission_spent_creates_debt_then_repayment(self):
        result = await self.buy()
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            wallet.balance = 0
            await db.commit()
            refunded = await self.legacy.admin_refund_order(db, order_id=result["order"].id)
            self.assertTrue(refunded["success"], refunded)
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual(wallet.frozen_amount, 50)
        self.assertTrue((await self.buy(key="repay-debt"))["success"])
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual(wallet.balance, 0)
            self.assertEqual(wallet.frozen_amount, 0)
            self.assertEqual(await db.scalar(select(func.sum(WalletLedger.amount)).where(
                WalletLedger.agent_id == 2, WalletLedger.ledger_type == "commission_debt_repayment")), -50)
