import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account,
    AgentCodeAllocation,
    AgentOrder,
    AgentOrderItem,
    AgentWallet,
    CardProduct,
    RedemptionCode,
    RedemptionRecord,
    Team,
    TeamEmailMapping,
)
from app.services.redemption import RedemptionService
from app.services.team import team_service
from app.utils.time_utils import get_now


class CodeDestructionTests(unittest.IsolatedAsyncioTestCase):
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
        self.service = RedemptionService()

    async def asyncTearDown(self):
        await self.engine.dispose()

    @staticmethod
    def _team(team_id=1):
        return Team(
            id=team_id,
            email=f"owner-{team_id}@example.test",
            access_token_encrypted="token",
            account_id=f"acct-{team_id}",
            team_name=f"Team {team_id}",
            current_members=2,
            max_members=6,
            status="active",
            pool_type="normal",
        )

    async def test_destroy_used_code_removes_member_and_closes_record(self):
        async with self.Session() as session:
            team = self._team()
            code = RedemptionCode(
                code="DESTROY-USED-001",
                status="used",
                used_by_email="member@example.test",
                used_team_id=team.id,
                used_at=get_now(),
                pool_type="normal",
            )
            session.add(team)
            await session.flush()
            session.add(code)
            await session.flush()
            record = RedemptionRecord(
                email="member@example.test",
                code=code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="active",
            )
            session.add(record)
            await session.commit()

            removal = AsyncMock(return_value={"success": True, "message": "成员已删除"})
            with patch.object(team_service, "remove_invite_or_member", new=removal):
                result = await self.service.destroy_code_and_dependencies(code.code, session)

            self.assertTrue(result["success"], result)
            removal.assert_awaited_once_with(
                team.id,
                "member@example.test",
                session,
                sync_redemption_records=False,
            )
            await session.refresh(code)
            await session.refresh(record)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "admin_code_destroyed")

    async def test_member_removal_destroys_bound_code_without_second_remote_call(self):
        async with self.Session() as session:
            team = self._team()
            code = RedemptionCode(
                code="MEMBER-REMOVE-DESTROY",
                status="used",
                used_by_email="member@example.test",
                used_team_id=team.id,
                used_at=get_now(),
                pool_type="normal",
            )
            mapping = TeamEmailMapping(
                team_id=team.id,
                email="member@example.test",
                status="joined",
                source="redeem",
            )
            session.add(team)
            await session.flush()
            session.add_all([code, mapping])
            await session.flush()
            record = RedemptionRecord(
                email="member@example.test",
                code=code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="active",
            )
            session.add(record)
            await session.commit()

            with patch.object(team_service, "ensure_access_token", new=AsyncMock(return_value="access")), \
                 patch.object(team_service.chatgpt_service, "delete_member", new=AsyncMock(return_value={"success": True})), \
                 patch.object(team_service, "sync_team_info", new=AsyncMock(return_value={"success": True})), \
                 patch.object(team_service, "_reset_error_status", new=AsyncMock(return_value=None)), \
                 patch.object(team_service, "remove_invite_or_member", new=AsyncMock()) as nested_removal:
                result = await team_service.delete_team_member(
                    team.id,
                    "user-member",
                    session,
                    email="member@example.test",
                )

            self.assertTrue(result["success"], result)
            nested_removal.assert_not_awaited()
            await session.refresh(code)
            await session.refresh(record)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "admin_member_removed")

    async def test_destroy_unredeemed_order_code_refunds_and_voids_allocation(self):
        async with self.Session() as session:
            agent = Account(
                id=10,
                username="destroy-refund-agent",
                email="destroy-refund-agent@example.test",
                password_hash="test-only",
                role="agent",
                status="active",
            )
            agent_id = agent.id
            product = CardProduct(
                id=10,
                sku="DESTROY-REFUND",
                name="Destroy refund product",
                standard_price=500,
                status="active",
            )
            session.add_all([agent, product])
            await session.flush()
            session.add(AgentWallet(agent_id=agent.id, balance=0))
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="destroy-refund-order",
                status="paid",
                total_amount=500,
                refunded_amount=0,
            )
            session.add(order)
            await session.flush()
            item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=500,
                acquisition_price_snapshot=500,
                unit_price=500,
                line_total=500,
            )
            session.add(item)
            await session.flush()
            code = RedemptionCode(
                code="DESTROY-ORDER-001",
                status="unused",
                pool_type="normal",
                product_id=product.id,
                created_by_agent_id=agent.id,
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=item.id,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.commit()

            result = await self.service.destroy_code_and_dependencies(code.code, session)

            self.assertTrue(result["success"], result)
            self.assertTrue(result["refunded"])
            await session.refresh(code)
            await session.refresh(allocation)
            await session.refresh(order)
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == agent_id)
            )).scalar_one()
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(allocation.status, "voided")
            self.assertEqual(order.status, "refunded")
            self.assertEqual(order.refunded_amount, 500)
            self.assertEqual(wallet.balance, 500)

    async def test_destroy_already_revoked_order_code_converges_terminal_state(self):
        async with self.Session() as session:
            team = self._team()
            agent = Account(
                id=20,
                username="revoked-order-agent",
                email="revoked-order-agent@example.test",
                password_hash="test-only",
                role="agent",
                status="active",
            )
            product = CardProduct(
                id=20,
                sku="REVOKED-ORDER",
                name="Revoked order product",
                standard_price=500,
                status="active",
            )
            session.add_all([team, agent, product])
            await session.flush()
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="revoked-order",
                status="paid",
                total_amount=500,
            )
            session.add(order)
            await session.flush()
            item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=500,
                acquisition_price_snapshot=500,
                unit_price=500,
                line_total=500,
            )
            session.add(item)
            await session.flush()
            code = RedemptionCode(
                code="REVOKED-BUT-USED-001",
                status="used",
                used_by_email="removed@example.test",
                used_team_id=team.id,
                used_at=get_now(),
                pool_type="normal",
                product_id=product.id,
                created_by_agent_id=agent.id,
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=item.id,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=code.used_at,
            )
            record = RedemptionRecord(
                email="removed@example.test",
                code=code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="revoked",
                revoked_at=get_now(),
                revoke_reason="manual",
            )
            session.add_all([allocation, record])
            await session.commit()

            removal = AsyncMock(return_value={"success": True, "message": "成员已不存在"})
            with patch.object(team_service, "remove_invite_or_member", new=removal):
                result = await self.service.destroy_code_and_dependencies(code.code, session)

            self.assertTrue(result["success"], result)
            await session.refresh(code)
            await session.refresh(allocation)
            await session.refresh(record)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(allocation.status, "expired_redeemed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "manual")

    async def test_refund_redeemed_allocation_removes_member_before_wallet_refund(self):
        async with self.Session() as session:
            team = self._team(team_id=30)
            agent = Account(
                id=30,
                username="active-refund-agent",
                email="active-refund-agent@example.test",
                password_hash="test-only",
                role="agent",
                status="active",
            )
            product = CardProduct(
                id=30,
                sku="ACTIVE-REFUND",
                name="Active refund product",
                standard_price=600,
                status="active",
            )
            session.add_all([team, agent, product])
            await session.flush()
            agent_id = int(agent.id)
            session.add(AgentWallet(agent_id=agent.id, balance=0))
            order = AgentOrder(
                agent_id=agent.id,
                idempotency_key="active-refund-order",
                status="paid",
                total_amount=600,
                refunded_amount=0,
            )
            session.add(order)
            await session.flush()
            item = AgentOrderItem(
                order_id=order.id,
                product_id=product.id,
                quantity=1,
                standard_price_snapshot=600,
                acquisition_price_snapshot=600,
                unit_price=600,
                line_total=600,
            )
            session.add(item)
            await session.flush()
            code = RedemptionCode(
                code="ACTIVE-REFUND-001",
                status="used",
                used_by_email="active-member@example.test",
                used_team_id=team.id,
                used_at=get_now(),
                pool_type="normal",
                product_id=product.id,
                created_by_agent_id=agent.id,
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent.id,
                order_item_id=item.id,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=code.used_at,
            )
            record = RedemptionRecord(
                email="active-member@example.test",
                code=code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="active",
            )
            session.add_all([allocation, record])
            await session.commit()

            removal = AsyncMock(return_value={"success": True, "message": "成员已删除"})
            with patch.object(team_service, "remove_invite_or_member", new=removal):
                result = await self.service.destroy_and_refund_agent_allocation(
                    order.id,
                    allocation.id,
                    session,
                )

            self.assertTrue(result["success"], result)
            removal.assert_awaited_once_with(
                team.id,
                "active-member@example.test",
                session,
                sync_redemption_records=False,
            )
            await session.refresh(code)
            await session.refresh(record)
            await session.refresh(allocation)
            await session.refresh(order)
            wallet = (await session.execute(
                select(AgentWallet).where(AgentWallet.agent_id == agent_id)
            )).scalar_one()
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "admin_allocation_refund")
            self.assertEqual(allocation.status, "voided")
            self.assertEqual(order.status, "refunded")
            self.assertEqual(order.refunded_amount, 600)
            self.assertEqual(wallet.balance, 600)

    async def test_bulk_destroy_partial_failure_is_not_reported_as_success(self):
        async with self.Session() as session:
            team = self._team()
            free_code = RedemptionCode(
                code="BULK-DESTROY-FREE",
                status="unused",
                pool_type="normal",
            )
            used_code = RedemptionCode(
                code="BULK-DESTROY-FAIL",
                status="used",
                used_by_email="blocked@example.test",
                used_team_id=team.id,
                used_at=get_now(),
                pool_type="normal",
            )
            free_code_value = free_code.code
            used_code_value = used_code.code
            session.add(team)
            await session.flush()
            session.add_all([free_code, used_code])
            await session.flush()
            session.add(RedemptionRecord(
                email="blocked@example.test",
                code=used_code.code,
                team_id=team.id,
                account_id=team.account_id,
                status="active",
            ))
            await session.commit()

            removal = AsyncMock(return_value={"success": False, "error": "母号 Token 已失效"})
            with patch.object(team_service, "remove_invite_or_member", new=removal):
                result = await self.service.bulk_destroy_codes_and_dependencies(
                    [free_code_value, used_code_value],
                    session,
                )

            self.assertFalse(result["success"])
            self.assertTrue(result["partial_success"])
            self.assertEqual(result["success_count"], 1)
            self.assertEqual(result["failed_count"], 1)
            self.assertEqual(result["failed_items"][0]["code"], used_code_value)
            await session.refresh(free_code)
            await session.refresh(used_code)
            self.assertEqual(free_code.status, "destroyed")
            self.assertEqual(used_code.status, "used")


if __name__ == "__main__":
    unittest.main()
