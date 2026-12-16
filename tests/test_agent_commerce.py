import unittest
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account,
    AgentCodeAllocation,
    AgentCommissionLedger,
    AgentLevel,
    AgentOrder,
    AgentOrderItem,
    AgentPricePolicy,
    AgentPricePolicyItem,
    AgentWallet,
    CardProduct,
    ProductLevelPrice,
    RechargeCard,
    RedemptionCode,
    SeatReservation,
    Team,
    TeamSeatPool,
    WalletLedger,
)
from app.services.agent_commerce import AgentCommerceService, compute_level
from app.services.redemption import RedemptionService
from app.services.seat_inventory import SeatInventoryError, seat_inventory_service
from app.utils.time_utils import get_now


class AgentCommerceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        self.service = AgentCommerceService(hmac_secret=b"unit-test-hmac-secret")

    async def asyncTearDown(self):
        await self.engine.dispose()

    @staticmethod
    def _account(account_id, *, parent_id=None, rank=0):
        return Account(
            id=account_id,
            agent_uuid=f"00000000-0000-0000-0000-{account_id:012d}",
            username=f"agent-{account_id}",
            email=f"agent-{account_id}@example.test",
            password_hash="test-only-hash",
            status="active",
            billing_parent_id=parent_id,
            current_level_rank=rank,
        )

    async def _seed_product_and_agents(
        self,
        session,
        *,
        buyer_balance=1_000,
        standard_price=100,
        with_parent=False,
        parent_markup_bps=None,
        parent_balance=0,
    ):
        parent = self._account(1) if with_parent else None
        buyer = self._account(2, parent_id=1 if with_parent else None)
        product = CardProduct(
            id=1,
            sku="TEAM-30",
            name="Team Card 30",
            standard_price=standard_price,
            validity_days=30,
            status="active",
        )
        if parent is not None:
            session.add(parent)
            await session.flush()
            session.add(AgentWallet(agent_id=1, balance=parent_balance))
        session.add_all([
            buyer,
            product,
            AgentWallet(agent_id=2, balance=buyer_balance),
        ])
        await session.flush()
        if parent_markup_bps is not None:
            policy = AgentPricePolicy(
                agent_id=1,
                mode="percent",
                value=0,
                max_markup_bps=0,
                enabled=True,
            )
            session.add(policy)
            await session.flush()
            fixed_price = standard_price + (
                standard_price * parent_markup_bps + 9_999
            ) // 10_000
            session.add(AgentPricePolicyItem(
                policy_id=policy.id,
                product_id=product.id,
                mode="fixed",
                value=fixed_price,
                fixed=fixed_price,
                max_markup_bps=0,
                enabled=True,
            ))
        await session.commit()
        return buyer, parent, product

    async def test_compute_level_manual_wins_and_only_consumption_qualifies(self):
        levels = [
            AgentLevel(rank=0, name="L0", recharge_threshold=0, consumption_threshold=0),
            AgentLevel(rank=1, name="L1", recharge_threshold=500, consumption_threshold=700),
            AgentLevel(rank=2, name="L2", recharge_threshold=1_000, consumption_threshold=1_500),
        ]
        self.assertEqual(compute_level(1, 5_000, 5_000, levels), 1)
        self.assertEqual(compute_level(None, 1_000, 0, levels), 0)
        self.assertEqual(compute_level(None, 0, 700, levels), 1)

    async def test_disabled_level_does_not_upgrade_on_recharge(self):
        async with self.Session() as session:
            agent = self._account(2)
            session.add_all([
                agent,
                AgentLevel(
                    rank=0,
                    name="L0",
                    recharge_threshold=0,
                    consumption_threshold=0,
                    enabled=True,
                ),
                AgentLevel(
                    rank=2,
                    name="disabled-L2",
                    recharge_threshold=500,
                    consumption_threshold=500,
                    enabled=False,
                ),
                RechargeCard(
                    code_hash=self.service.code_hash("RC-DISABLED-LEVEL"),
                    amount=500,
                    status="unused",
                ),
            ])
            await session.commit()

            result = await self.service.redeem_recharge_card(
                session,
                agent_id=2,
                plaintext_code="RC-DISABLED-LEVEL",
            )
            await session.refresh(agent)

        self.assertTrue(result["success"])
        self.assertEqual(result["level_rank"], 0)
        self.assertEqual(agent.total_recharge_amount, 500)
        self.assertEqual(agent.current_level_rank, 0)

    async def test_fixed_sku_policy_is_absolute_downstream_price(self):
        async with self.Session() as session:
            buyer, _, product = await self._seed_product_and_agents(
                session,
                with_parent=True,
                standard_price=100,
            )
            buyer.current_level_rank = 1
            product.max_markup_bps = 5_000
            policy = AgentPricePolicy(
                agent_id=1,
                mode="percent",
                value=0,
                max_markup_bps=5_000,
                enabled=True,
            )
            session.add(policy)
            await session.flush()
            session.add(AgentPricePolicyItem(
                policy_id=policy.id,
                product_id=product.id,
                mode="fixed",
                value=120,
                max_markup_bps=5_000,
                enabled=True,
            ))
            session.add(ProductLevelPrice(
                product_id=product.id,
                level_rank=1,
                price=150,
            ))
            await session.commit()

            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=product.id,
                quantity=2,
                idempotency_key="fixed-absolute-price",
            )
            order_item = (await session.execute(
                select(AgentOrderItem).where(
                    AgentOrderItem.order_id == result["order"].id,
                )
            )).scalar_one()
            wallets = {
                row.agent_id: row.balance
                for row in (await session.execute(select(AgentWallet))).scalars().all()
            }

        self.assertTrue(result["success"])
        self.assertEqual(order_item.acquisition_price_snapshot, 100)
        self.assertEqual(order_item.unit_price, 120)
        self.assertEqual(result["order"].total_amount, 240)
        self.assertEqual(wallets[2], 760)
        self.assertEqual(wallets[1], 40)

    async def test_downstream_fixed_price_is_clamped_to_reseller_cost(self):
        async with self.Session() as session:
            root = self._account(1)
            reseller = self._account(2, parent_id=1)
            buyer = self._account(3, parent_id=2)
            product = CardProduct(
                id=1,
                sku="TEAM-CHAIN",
                name="Team Chain Card",
                standard_price=100,
                validity_days=30,
                status="active",
            )
            session.add_all([
                root,
                reseller,
                buyer,
                product,
                AgentLevel(
                    rank=0,
                    name="L0",
                    recharge_threshold=0,
                    consumption_threshold=0,
                    enabled=True,
                ),
            ])
            await session.flush()
            root_policy = AgentPricePolicy(
                agent_id=1, mode="percent", value=0, enabled=True,
            )
            reseller_policy = AgentPricePolicy(
                agent_id=2, mode="percent", value=0, enabled=True,
            )
            session.add_all([root_policy, reseller_policy])
            await session.flush()
            session.add_all([
                AgentPricePolicyItem(
                    policy_id=root_policy.id,
                    product_id=product.id,
                    mode="fixed",
                    value=120,
                    fixed=120,
                    enabled=True,
                ),
                AgentPricePolicyItem(
                    policy_id=reseller_policy.id,
                    product_id=product.id,
                    mode="fixed",
                    value=110,
                    fixed=110,
                    enabled=True,
                ),
            ])
            await session.commit()

            result = await self.service.get_agent_price(
                session, agent_id=buyer.id, product_id=product.id,
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["unit_price"], 120)

    async def test_legacy_percent_pricing_is_rejected(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session, with_parent=True)
            session.add(AgentPricePolicy(
                agent_id=1,
                mode="percent",
                value=600,
                max_markup_bps=500,
                enabled=True,
            ))
            await session.commit()
            result = await self.service.get_agent_price(
                session,
                agent_id=2,
                product_id=1,
            )

        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "INVALID_PRICE_POLICY")

    async def test_inventory_product_rejection_has_no_purchase_side_effects(self):
        async with self.Session() as session:
            buyer, _, product = await self._seed_product_and_agents(session)
            buyer_id = buyer.id
            product_id = product.id
            product.supply_mode = "inventory"
            await session.commit()

            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=buyer_id,
                product_id=product_id,
                quantity=2,
                idempotency_key="inventory-unavailable",
            )
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == buyer_id)
            )).scalar_one()
            order_count = int((await session.execute(
                select(func.count(AgentOrder.id))
            )).scalar_one())
            ledger_count = int((await session.execute(
                select(func.count(WalletLedger.id))
            )).scalar_one())
            code_count = int((await session.execute(
                select(func.count(RedemptionCode.id))
            )).scalar_one())
            allocation_count = int((await session.execute(
                select(func.count(AgentCodeAllocation.id))
            )).scalar_one())
            buyer = await session.get(Account, buyer_id)

        self.assertFalse(result["success"])
        self.assertEqual(
            result["error_code"],
            "INVENTORY_DELIVERY_UNAVAILABLE",
        )
        self.assertEqual(wallet.balance, 1_000)
        self.assertEqual(wallet.cumulative_spend, 0)
        self.assertEqual(buyer.total_consumption_amount, 0)
        self.assertEqual(order_count, 0)
        self.assertEqual(ledger_count, 0)
        self.assertEqual(code_count, 0)
        self.assertEqual(allocation_count, 0)

    async def test_order_allocation_reserves_compatible_seat_atomically(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            product.seat_allocation_mode = "order"
            product.delivery_delay_minutes = 30
            product.valid_hours_after_redeem = 4
            session.add(Team(
                id=10,
                email="owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-10",
                current_members=1,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await session.commit()

            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="reserve-last-seat",
            )
            reservation = (await session.execute(select(SeatReservation))).scalar_one()
            code = (await session.execute(select(RedemptionCode))).scalar_one()
            team = await session.get(Team, 10)
            listing = await RedemptionService().get_all_codes(session)
            listed = next(item for item in listing["codes"] if item["code"] == code.code)

        self.assertTrue(result["success"])
        self.assertEqual(team.reserved_members, 1)
        self.assertEqual(team.current_members, 1)
        self.assertEqual(reservation.status, "reserved")
        self.assertEqual(reservation.team_id, 10)
        self.assertGreaterEqual((code.available_at - code.created_at).total_seconds(), 29 * 60)
        self.assertEqual(code.absolute_expires_at, code.available_at + timedelta(hours=4))
        self.assertEqual(listed["display_status"], "reserved")
        self.assertEqual(listed["display_status_label"], "占用未兑换")
        self.assertEqual(listed["timer_status"], "buffering")
        self.assertEqual(listed["reservation_team_id"], 10)
        self.assertEqual(listed["created_by_agent_id"], 2)
        self.assertEqual(listed["creator_type"], "agent")
        self.assertEqual(listed["creator_label"], "agent-2")
        self.assertEqual(listed["creator_reference"], "agent-2@example.test")
        self.assertIsNotNone(listed["timer_starts_at"])
        self.assertIsNotNone(listed["usage_expires_at"])
        self.assertFalse(listed["can_delete"])
        self.assertEqual(listed["delete_action"], "refund")
        self.assertEqual(listed["delete_action_label"], "退此卡")
        self.assertIsNotNone(listed["agent_order_id"])

    async def _seed_direct_allocation(self, session, *, team_id, seat_type):
        _, _, product = await self._seed_product_and_agents(session)
        order = AgentOrder(
            agent_id=2,
            idempotency_key=f"direct-{seat_type}-{team_id}",
            total_amount=100,
        )
        session.add(order)
        await session.flush()
        item = AgentOrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=1,
            unit_price=100,
            line_total=100,
        )
        session.add(item)
        await session.flush()
        code = RedemptionCode(
            code=f"DIRECT-{seat_type.upper()}-{team_id}",
            product_id=product.id,
            created_by_agent_id=2,
            seat_type=seat_type,
        )
        session.add(code)
        await session.flush()
        allocation = AgentCodeAllocation(
            agent_id=2,
            order_item_id=item.id,
            redemption_code_id=code.id,
            seat_type=seat_type,
        )
        session.add(allocation)
        await session.flush()
        return product, code, allocation, item

    async def test_standard_reservation_rechecks_team_status_during_claim(self):
        async with self.Session() as session:
            team = Team(
                id=14,
                email="owner14@example.test",
                access_token_encrypted="test-token",
                account_id="acct-14",
                current_members=0,
                reserved_members=0,
                max_members=1,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            )
            session.add(team)
            await session.flush()
            product, code, allocation, item = await self._seed_direct_allocation(
                session,
                team_id=team.id,
                seat_type="standard",
            )
            await session.commit()

            original_execute = session.execute
            transitioned = False

            async def execute_after_delete(statement, *args, **kwargs):
                nonlocal transitioned
                table = getattr(statement, "table", None)
                if not transitioned and getattr(table, "name", None) == "teams":
                    transitioned = True
                    await original_execute(
                        update(Team).where(Team.id == team.id).values(status="deleted")
                    )
                return await original_execute(statement, *args, **kwargs)

            with patch.object(session, "execute", new=execute_after_delete):
                with self.assertRaises(SeatInventoryError):
                    await seat_inventory_service.reserve_for_allocation(
                        session,
                        product_id=product.id,
                        agent_id=2,
                        order_item_id=item.id,
                        allocation=allocation,
                        redemption_code=code,
                        warranty_required=False,
                        seat_type="standard",
                        available_at=get_now(),
                        expires_at=get_now() + timedelta(hours=1),
                    )
            await session.commit()
            await session.refresh(team)
            reservation_count = int(await session.scalar(select(func.count(SeatReservation.id))) or 0)

        self.assertTrue(transitioned)
        self.assertEqual(team.status, "deleted")
        self.assertEqual(team.reserved_members, 0)
        self.assertEqual(reservation_count, 0)

    async def test_premium_reservation_rechecks_team_expiry_during_claim(self):
        async with self.Session() as session:
            team = Team(
                id=15,
                email="owner15@example.test",
                access_token_encrypted="test-token",
                account_id="acct-15",
                current_members=0,
                reserved_members=0,
                max_members=1,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            )
            session.add(team)
            await session.flush()
            pool = TeamSeatPool(
                team_id=team.id,
                seat_type="premium",
                provider_seat_type="prolite",
                manual_limit=1,
                remote_member_count=0,
                reserved_count=0,
                enabled=True,
            )
            session.add(pool)
            product, code, allocation, item = await self._seed_direct_allocation(
                session,
                team_id=team.id,
                seat_type="premium",
            )
            await session.commit()

            original_execute = session.execute
            transitioned = False
            expired_at = get_now() - timedelta(seconds=1)

            async def execute_after_expiry(statement, *args, **kwargs):
                nonlocal transitioned
                table = getattr(statement, "table", None)
                if not transitioned and getattr(table, "name", None) == "team_seat_pools":
                    transitioned = True
                    await original_execute(
                        update(Team).where(Team.id == team.id).values(expires_at=expired_at)
                    )
                return await original_execute(statement, *args, **kwargs)

            with patch.object(session, "execute", new=execute_after_expiry):
                with self.assertRaises(SeatInventoryError):
                    await seat_inventory_service.reserve_for_allocation(
                        session,
                        product_id=product.id,
                        agent_id=2,
                        order_item_id=item.id,
                        allocation=allocation,
                        redemption_code=code,
                        warranty_required=False,
                        seat_type="premium",
                        available_at=get_now(),
                        expires_at=get_now() + timedelta(hours=1),
                    )
            await session.commit()
            await session.refresh(team)
            await session.refresh(pool)
            reservation_count = int(await session.scalar(select(func.count(SeatReservation.id))) or 0)

        self.assertTrue(transitioned)
        self.assertEqual(team.expires_at, expired_at)
        self.assertEqual(pool.reserved_count, 0)
        self.assertEqual(reservation_count, 0)

    async def test_redeem_mode_allocation_is_not_marked_as_occupied(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            session.add(Team(
                id=13,
                email="owner13@example.test",
                access_token_encrypted="test-token",
                account_id="acct-13",
                current_members=0,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await session.commit()
            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=product.id,
                quantity=1,
                idempotency_key="redeem-mode-no-reservation",
            )
            self.assertTrue(result["success"])
            listing = await RedemptionService().get_all_codes(session)
            listed = next(item for item in listing["codes"] if item["code"] == result["codes"][0])

        self.assertEqual(listed["display_status"], "unused")
        self.assertEqual(listed["display_status_label"], "未使用")
        self.assertEqual(listed["timer_status"], "on_redeem")
        self.assertIsNone(listed["usage_expires_at"])

    async def test_refunded_order_card_is_distinct_from_manually_destroyed_card(self):
        async with self.Session() as session:
            product, refunded_code, allocation, _item = await self._seed_direct_allocation(
                session,
                team_id=31,
                seat_type="standard",
            )
            destroyed_code = RedemptionCode(
                code="MANUAL-DESTROYED-31",
                product_id=product.id,
                status="destroyed",
                created_by_agent_id=2,
                seat_type="standard",
            )
            session.add(destroyed_code)
            await session.commit()
            result = await self.service.admin_refund_allocation(
                session, order_id=_item.order_id, allocation_id=allocation.id,
            )
            self.assertTrue(result["success"], result)

            listing = await RedemptionService().get_all_codes(session)
            refunded = next(item for item in listing["codes"] if item["code"] == refunded_code.code)
            destroyed = next(item for item in listing["codes"] if item["code"] == destroyed_code.code)
            refunded_filter = await RedemptionService().get_all_codes(session, status="refunded")
            destroyed_filter = await RedemptionService().get_all_codes(session, status="destroyed")

        self.assertEqual(refunded["display_status"], "refunded")
        self.assertEqual(refunded["display_status_label"], "已退款")
        self.assertEqual(destroyed["display_status"], "destroyed")
        self.assertEqual(destroyed["display_status_label"], "已销毁")
        self.assertEqual([item["code"] for item in refunded_filter["codes"]], [refunded_code.code])
        self.assertEqual([item["code"] for item in destroyed_filter["codes"]], [destroyed_code.code])

    async def test_order_allocations_rotate_across_equal_capacity_teams(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            product.seat_allocation_mode = "order"
            product.valid_hours_after_redeem = 4
            session.add_all([
                Team(
                    id=20,
                    email="owner20@example.test",
                    access_token_encrypted="test-token-20",
                    account_id="org-workspace-20",
                    current_members=0,
                    reserved_members=0,
                    max_members=2,
                    status="active",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                ),
                Team(
                    id=21,
                    email="owner21@example.test",
                    access_token_encrypted="test-token-21",
                    account_id="org-workspace-21",
                    current_members=0,
                    reserved_members=0,
                    max_members=2,
                    status="active",
                    pool_type="normal",
                    warranty_seat_enabled=False,
                ),
            ])
            await session.commit()

            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="rotate-equal-inventory",
            )
            reservations = list((await session.execute(
                select(SeatReservation).order_by(SeatReservation.id)
            )).scalars().all())

        self.assertTrue(result["success"])
        self.assertEqual([item.team_id for item in reservations], [20, 21])

    async def test_order_allocation_inventory_shortage_rolls_back_wallet_and_order(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            product.seat_allocation_mode = "order"
            product.valid_hours_after_redeem = 4
            session.add(Team(
                id=11,
                email="owner2@example.test",
                access_token_encrypted="test-token",
                account_id="acct-11",
                current_members=1,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await session.commit()

            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="reserve-too-many",
            )
            wallet = (await session.execute(select(AgentWallet))).scalar_one()
            order_count = int((await session.execute(select(func.count(AgentOrder.id)))).scalar_one())
            reservation_count = int((await session.execute(select(func.count(SeatReservation.id)))).scalar_one())
            team = await session.get(Team, 11)
            await session.refresh(team)

        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "SEAT_INVENTORY_UNAVAILABLE")
        self.assertEqual(wallet.balance, 1_000)
        self.assertEqual(order_count, 0)
        self.assertEqual(reservation_count, 0)
        self.assertEqual(team.reserved_members, 0)

    async def test_unredeemed_absolute_expiry_releases_seat_and_marks_delivery(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            product.seat_allocation_mode = "order"
            product.valid_hours_after_redeem = 4
            session.add(Team(
                id=12,
                email="owner3@example.test",
                access_token_encrypted="test-token",
                account_id="acct-12",
                current_members=0,
                reserved_members=0,
                max_members=1,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await session.commit()
            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="expire-unredeemed",
            )
            self.assertTrue(result["success"])
            reservation = (await session.execute(select(SeatReservation))).scalar_one()
            code = await session.get(RedemptionCode, reservation.redemption_code_id)
            reservation.expires_at = get_now() - timedelta(seconds=1)
            code.absolute_expires_at = reservation.expires_at
            await session.commit()

            stats = await seat_inventory_service.expire_unredeemed(session)
            allocation = (await session.execute(select(AgentCodeAllocation))).scalar_one()
            code = (await session.execute(select(RedemptionCode))).scalar_one()
            team = await session.get(Team, 12)

        self.assertEqual(stats["released"], 1)
        self.assertEqual(team.reserved_members, 0)
        self.assertEqual(allocation.status, "expired_unredeemed")
        self.assertEqual(code.status, "expired")

    async def test_recharge_card_can_only_credit_once_without_upgrading_level(self):
        async with self.Session() as session:
            agent = self._account(2)
            session.add_all([
                agent,
                AgentLevel(
                    rank=0, name="L0", recharge_threshold=0,
                    consumption_threshold=0,
                ),
                AgentLevel(
                    rank=2, name="L2", recharge_threshold=500,
                    consumption_threshold=1_000,
                ),
                RechargeCard(
                    code_hash=self.service.code_hash("RC-TEST-ONE"),
                    amount=500,
                    status="unused",
                ),
            ])
            await session.commit()

            first = await self.service.redeem_recharge_card(
                session, agent_id=2, plaintext_code="RC-TEST-ONE",
            )
            second = await self.service.redeem_recharge_card(
                session, agent_id=2, plaintext_code="RC-TEST-ONE",
            )

            card = (await session.execute(select(RechargeCard))).scalar_one()
            wallet = (await session.execute(select(AgentWallet))).scalar_one()
            ledger_count = (await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "recharge",
                )
            )).scalar_one()
            await session.refresh(agent)

        self.assertTrue(first["success"])
        self.assertEqual(first["balance"], 500)
        self.assertFalse(second["success"])
        self.assertEqual(second["error_code"], "RECHARGE_CARD_ALREADY_REDEEMED")
        self.assertEqual(card.status, "redeemed")
        self.assertEqual(wallet.balance, 500)
        self.assertEqual(ledger_count, 1)
        self.assertEqual(agent.total_recharge_amount, 500)
        self.assertEqual(agent.current_level_rank, 0)

    async def test_insufficient_balance_rolls_back_every_purchase_side_effect(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(
                session, buyer_balance=99, standard_price=100,
            )
            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="insufficient-one",
            )

            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()
            order_count = (await session.execute(
                select(func.count(AgentOrder.id))
            )).scalar_one()
            code_count = (await session.execute(
                select(func.count(RedemptionCode.id))
            )).scalar_one()
            ledger_count = (await session.execute(
                select(func.count(WalletLedger.id))
            )).scalar_one()

        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "INSUFFICIENT_BALANCE")
        self.assertEqual(wallet.balance, 99)
        self.assertEqual(order_count, 0)
        self.assertEqual(code_count, 0)
        self.assertEqual(ledger_count, 0)

    async def test_purchase_generates_allocated_codes(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="generate-two",
            )
            allocations = list((await session.execute(
                select(AgentCodeAllocation)
                .options(__import__("sqlalchemy").orm.selectinload(
                    AgentCodeAllocation.redemption_code
                ))
                .order_by(AgentCodeAllocation.id)
            )).scalars().all())
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()

        self.assertTrue(result["success"])
        self.assertEqual(len(result["codes"]), 2)
        self.assertEqual(len(set(result["codes"])), 2)
        self.assertEqual(wallet.balance, 800)
        self.assertEqual(len(allocations), 2)
        self.assertTrue(all(row.status == "allocated" for row in allocations))
        self.assertTrue(all(row.redemption_code.status == "unused" for row in allocations))

    async def test_idempotent_purchase_debits_only_once(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            first = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="same-request",
            )
            second = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="same-request",
            )
            conflict = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="same-request",
            )
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()
            order_count = (await session.execute(
                select(func.count(AgentOrder.id))
            )).scalar_one()
            purchase_ledgers = (await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "purchase",
                )
            )).scalar_one()

        self.assertTrue(first["success"])
        self.assertTrue(second["success"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["codes"], first["codes"])
        self.assertFalse(conflict["success"])
        self.assertEqual(conflict["error_code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(wallet.balance, 800)
        self.assertEqual(order_count, 1)
        self.assertEqual(purchase_ledgers, 1)

    async def test_two_level_price_difference_credits_parent(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(
                session,
                with_parent=True,
                standard_price=100,
                parent_markup_bps=2_000,
            )
            result = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="two-level-margin",
            )
            wallets = {
                row.agent_id: row.balance
                for row in (await session.execute(select(AgentWallet))).scalars().all()
            }
            commission = (await session.execute(
                select(AgentCommissionLedger).where(
                    AgentCommissionLedger.commission_type == "commission",
                )
            )).scalar_one()

        self.assertTrue(result["success"])
        self.assertEqual(result["order"].total_amount, 240)
        self.assertEqual(wallets[2], 760)
        self.assertEqual(wallets[1], 40)
        self.assertEqual(commission.amount, 40)
        self.assertEqual(commission.from_agent_id, 2)
        self.assertEqual(commission.to_agent_id, 1)

    async def test_allocation_redemption_code_is_unique(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="allocation-unique",
            )
            self.assertTrue(purchase["success"])
            original = (await session.execute(select(AgentCodeAllocation))).scalar_one()
            original_redemption_code_id = original.redemption_code_id
            extra_order = AgentOrder(
                agent_id=2,
                idempotency_key="allocation-extra-order",
                request_fingerprint="extra",
                total_amount=0,
                status="paid",
            )
            session.add(extra_order)
            await session.flush()
            extra_item = AgentOrderItem(
                order_id=extra_order.id,
                product_id=1,
                quantity=1,
                unit_price=0,
                line_total=0,
            )
            session.add(extra_item)
            await session.flush()
            session.add(AgentCodeAllocation(
                order_item_id=extra_item.id,
                redemption_code_id=original_redemption_code_id,
                status="allocated",
            ))
            with self.assertRaises(IntegrityError):
                await session.commit()
            await session.rollback()

            count = (await session.execute(
                select(func.count(AgentCodeAllocation.id)).where(
                    AgentCodeAllocation.redemption_code_id == original_redemption_code_id,
                )
            )).scalar_one()

        self.assertEqual(count, 1)

    async def test_refund_destroys_codes_and_reverses_commission(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(
                session,
                with_parent=True,
                standard_price=100,
                parent_markup_bps=2_000,
            )
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="refund-order",
            )
            refund = await self.service.admin_refund_order(
                session, order_id=purchase["order"].id,
            )
            retry = await self.service.admin_refund_order(
                session, order_id=purchase["order"].id,
            )
            allocations = list((await session.execute(
                select(AgentCodeAllocation)
                .options(__import__("sqlalchemy").orm.selectinload(
                    AgentCodeAllocation.redemption_code
                ))
            )).scalars().all())
            wallets = {
                row.agent_id: row.balance
                for row in (await session.execute(select(AgentWallet))).scalars().all()
            }
            commission_types = list((await session.execute(
                select(AgentCommissionLedger.commission_type)
                .order_by(AgentCommissionLedger.id)
            )).scalars().all())
            ledger_types = list((await session.execute(
                select(WalletLedger.ledger_type).order_by(WalletLedger.id)
            )).scalars().all())
            reversal_count = int((await session.execute(
                select(func.count(AgentCommissionLedger.id)).where(
                    AgentCommissionLedger.commission_type == "commission_reversal",
                )
            )).scalar_one())
            refund_ledger_count = int((await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "refund",
                )
            )).scalar_one())

        self.assertTrue(refund["success"])
        self.assertTrue(retry["success"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(wallets[2], 1_000)
        self.assertEqual(wallets[1], 0)
        self.assertTrue(all(row.status == "voided" for row in allocations))
        self.assertTrue(all(
            row.redemption_code.status == "destroyed" for row in allocations
        ))
        self.assertEqual(
            commission_types, ["commission", "commission_reversal"],
        )
        self.assertIn("refund", ledger_types)
        self.assertIn("commission_reversal", ledger_types)
        self.assertEqual(reversal_count, 1)
        self.assertEqual(refund_ledger_count, 1)

    async def test_single_card_refund_only_voids_one_allocation(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(
                session,
                with_parent=True,
                standard_price=100,
                parent_markup_bps=2_000,
            )
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="single-card-refund",
            )
            allocations = list((await session.execute(
                select(AgentCodeAllocation).order_by(AgentCodeAllocation.id)
            )).scalars().all())
            allocation_ids = [allocation.id for allocation in allocations]

            first = await self.service.admin_refund_allocation(
                session,
                order_id=purchase["order"].id,
                allocation_id=allocation_ids[0],
            )
            retry = await self.service.admin_refund_allocation(
                session,
                order_id=purchase["order"].id,
                allocation_id=allocations[0].id,
            )

            order = await session.get(AgentOrder, purchase["order"].id)
            allocation_rows = list((await session.execute(
                select(AgentCodeAllocation)
                .options(__import__("sqlalchemy").orm.selectinload(
                    AgentCodeAllocation.redemption_code
                ))
                .order_by(AgentCodeAllocation.id)
            )).scalars().all())
            wallets = {
                row.agent_id: row.balance
                for row in (await session.execute(select(AgentWallet))).scalars().all()
            }
            reversals = list((await session.execute(
                select(AgentCommissionLedger).where(
                    AgentCommissionLedger.commission_type == "commission_reversal",
                )
            )).scalars().all())
            refund_ledger_count = int((await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "refund",
                )
            )).scalar_one())

        self.assertTrue(first["success"])
        self.assertEqual(first["refunded_amount"], 120)
        self.assertTrue(retry["success"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(order.status, "paid")
        self.assertEqual(order.refunded_amount, 120)
        self.assertEqual(allocation_rows[0].status, "voided")
        self.assertEqual(allocation_rows[0].redemption_code.status, "destroyed")
        self.assertEqual(allocation_rows[1].status, "allocated")
        self.assertEqual(allocation_rows[1].redemption_code.status, "unused")
        self.assertEqual(wallets[2], 880)
        self.assertEqual(wallets[1], 20)
        self.assertEqual([row.amount for row in reversals], [-20])
        self.assertEqual(refund_ledger_count, 1)

    async def test_single_card_refund_does_not_treat_other_voiding_as_refunded(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="single-card-not-refunded",
            )
            allocation = (await session.execute(
                select(AgentCodeAllocation)
            )).scalar_one()
            code = await session.get(RedemptionCode, allocation.redemption_code_id)
            allocation.status = "voided"
            allocation.voided_at = get_now()
            code.status = "destroyed"
            await session.commit()
            order_id = purchase["order"].id
            allocation_id = allocation.id

            result = await self.service.admin_refund_allocation(
                session,
                order_id=order_id,
                allocation_id=allocation_id,
            )
            order = await session.get(AgentOrder, order_id)
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()
            refund_count = int((await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "refund",
                )
            )).scalar_one())

        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "ALLOCATION_ALREADY_REDEEMED")
        self.assertEqual(order.refunded_amount, 0)
        self.assertEqual(wallet.balance, 900)
        self.assertEqual(refund_count, 0)

    async def test_single_card_refund_releases_only_its_reserved_seat(self):
        async with self.Session() as session:
            _, _, product = await self._seed_product_and_agents(session)
            product.seat_allocation_mode = "order"
            product.valid_hours_after_redeem = 4
            session.add(Team(
                id=31,
                email="refund-owner@example.test",
                access_token_encrypted="test-token",
                account_id="acct-refund-31",
                current_members=0,
                reserved_members=0,
                max_members=2,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=False,
            ))
            await session.commit()
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="single-card-reservation-refund",
            )
            allocations = list((await session.execute(
                select(AgentCodeAllocation).order_by(AgentCodeAllocation.id)
            )).scalars().all())

            result = await self.service.admin_refund_allocation(
                session,
                order_id=purchase["order"].id,
                allocation_id=allocations[0].id,
            )
            team = await session.get(Team, 31)
            reservations = list((await session.execute(
                select(SeatReservation).order_by(SeatReservation.id)
            )).scalars().all())

        self.assertTrue(result["success"])
        self.assertEqual(team.reserved_members, 1)
        self.assertEqual(team.status, "active")
        self.assertEqual(reservations[0].status, "voided")
        self.assertEqual(reservations[0].release_reason, "allocation_refunded")
        self.assertEqual(reservations[1].status, "reserved")

    async def test_refunding_each_card_marks_order_refunded_after_last_card(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=2,
                idempotency_key="refund-each-card",
            )
            allocations = list((await session.execute(
                select(AgentCodeAllocation).order_by(AgentCodeAllocation.id)
            )).scalars().all())
            allocation_ids = [allocation.id for allocation in allocations]

            first = await self.service.admin_refund_allocation(
                session,
                order_id=purchase["order"].id,
                allocation_id=allocation_ids[0],
            )
            order_after_first = await session.get(AgentOrder, purchase["order"].id)
            await session.refresh(order_after_first)
            first_status = order_after_first.status
            first_refunded_amount = order_after_first.refunded_amount

            second = await self.service.admin_refund_allocation(
                session,
                order_id=purchase["order"].id,
                allocation_id=allocation_ids[1],
            )
            order = await session.get(AgentOrder, purchase["order"].id)
            await session.refresh(order)
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()

        self.assertTrue(first["success"])
        self.assertEqual(first_status, "paid")
        self.assertEqual(first_refunded_amount, 100)
        self.assertTrue(second["success"])
        self.assertEqual(order.status, "refunded")
        self.assertEqual(order.refunded_amount, order.total_amount)
        self.assertEqual(wallet.balance, 1_000)

    async def test_refund_rejects_redeemed_allocation_without_side_effects(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(session)
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="refund-redeemed-code",
            )
            order_id = purchase["order"].id
            allocation = (await session.execute(
                select(AgentCodeAllocation).options(
                    __import__("sqlalchemy").orm.selectinload(
                        AgentCodeAllocation.redemption_code
                    )
                )
            )).scalar_one()
            allocation_id = allocation.id
            allocation.status = "redeemed"
            allocation.redeemed_at = get_now()
            allocation.redemption_code.status = "used"
            allocation.redemption_code.used_at = get_now()
            await session.commit()

            refund = await self.service.admin_refund_order(
                session, order_id=order_id,
            )
            order = await session.get(AgentOrder, order_id)
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 2)
            )).scalar_one()
            allocation_status, code_status = (await session.execute(
                select(
                    AgentCodeAllocation.status,
                    RedemptionCode.status,
                ).join(
                    RedemptionCode,
                    RedemptionCode.id == AgentCodeAllocation.redemption_code_id,
                ).where(AgentCodeAllocation.id == allocation_id)
            )).one()

        self.assertFalse(refund["success"])
        self.assertEqual(refund["error_code"], "ALLOCATION_ALREADY_REDEEMED")
        self.assertEqual(order.status, "paid")
        self.assertEqual(wallet.balance, 900)
        self.assertEqual(allocation_status, "redeemed")
        self.assertEqual(code_status, "used")

    async def test_refund_freezes_spent_commission_without_negative_balance(self):
        async with self.Session() as session:
            await self._seed_product_and_agents(
                session,
                with_parent=True,
                standard_price=100,
                parent_markup_bps=2_000,
            )
            purchase = await self.service.purchase_and_generate_codes(
                session,
                agent_id=2,
                product_id=1,
                quantity=1,
                idempotency_key="refund-frozen-commission",
            )
            order_id = purchase["order"].id
            parent_wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 1)
            )).scalar_one()
            parent_wallet.balance = 0
            await session.commit()

            refund = await self.service.admin_refund_order(
                session, order_id=order_id,
            )
            retry = await self.service.admin_refund_order(
                session, order_id=order_id,
            )
            order = await session.get(AgentOrder, order_id)
            allocation = (await session.execute(
                select(AgentCodeAllocation).options(
                    __import__("sqlalchemy").orm.selectinload(
                        AgentCodeAllocation.redemption_code
                    )
                )
            )).scalar_one()
            parent_wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == 1)
            )).scalar_one()
            debt_ledger_count = int((await session.execute(
                select(func.count(WalletLedger.id)).where(
                    WalletLedger.ledger_type == "commission_debt",
                )
            )).scalar_one())
            reversal_count = int((await session.execute(
                select(func.count(AgentCommissionLedger.id)).where(
                    AgentCommissionLedger.commission_type == "commission_reversal",
                )
            )).scalar_one())

        self.assertTrue(refund["success"])
        self.assertEqual(refund["debt_amount"], 20)
        self.assertTrue(retry["success"])
        self.assertEqual(retry["debt_amount"], 0)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(order.status, "refunded")
        self.assertEqual(allocation.status, "voided")
        self.assertEqual(allocation.redemption_code.status, "destroyed")
        self.assertEqual(parent_wallet.balance, 0)
        self.assertEqual(parent_wallet.frozen_amount, 20)
        self.assertEqual(debt_ledger_count, 1)
        self.assertEqual(reversal_count, 1)


if __name__ == "__main__":
    unittest.main()
