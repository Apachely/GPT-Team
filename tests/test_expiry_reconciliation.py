import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    AgentCodeAllocation,
    RedemptionCode,
    RedemptionRecord,
    SeatReservation,
    Setting,
    Team,
    TeamEmailMapping,
    WarrantyBinding,
)
from app.services.lifecycle_lock import lock_code_lifecycle
from app.services.redemption import RedemptionService
from app.services.seat_inventory import seat_inventory_service
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class ExpiryReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        settings_service.clear_cache()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    @staticmethod
    def _team(team_id: int) -> Team:
        return Team(
            id=team_id,
            email=f"owner-{team_id}@example.com",
            access_token_encrypted="encrypted",
            account_id=f"account-{team_id}",
            team_name=f"Team {team_id}",
            current_members=1,
            max_members=5,
            status="active",
            pool_type="normal",
        )

    async def test_active_record_without_code_binding_is_scanned_and_destroyed(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="RECORD-SOURCE-OF-TRUTH",
                status="used",
                has_warranty=False,
                valid_hours_after_redeem=1,
                used_at=None,
                used_by_email=None,
                used_team_id=None,
            )
            record = RedemptionRecord(
                email="record-owner@example.com",
                code=code.code,
                team_id=1001,
                account_id="account-1001",
                redeemed_at=redeemed_at,
                status="active",
            )
            session.add_all([
                self._team(1001),
                code,
                record,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()
            service.team_service.remove_invite_or_member = AsyncMock(
                return_value={"success": True, "message": "removed", "error": None}
            )

            updated = await RedemptionService().update_code(
                code.code,
                session,
                valid_hours_after_use=1,
            )
            self.assertTrue(updated["success"], updated)
            await session.refresh(code)
            self.assertEqual(code.used_at, redeemed_at)
            self.assertEqual(
                code.valid_until_at,
                redeemed_at + timedelta(hours=1),
            )
            self.assertEqual(code.status, "expired")

            scan = await service.scan_expired_warranty_codes(session)
            self.assertTrue(scan["success"], scan)
            self.assertEqual(scan["total"], 1)
            self.assertEqual(scan["codes"][0]["code"], code.code)
            self.assertEqual(scan["codes"][0]["record_count"], 1)
            self.assertIsNone(scan["codes"][0]["email"])
            self.assertIsNone(scan["codes"][0]["team_id"])

            result = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )

            self.assertTrue(result["success"], result)
            self.assertEqual(result["category"], "expired")
            self.assertTrue(result["destroyed"])
            service.team_service.remove_invite_or_member.assert_awaited_once_with(
                1001,
                "record-owner@example.com",
                session,
                sync_redemption_records=False,
            )
            await session.refresh(code)
            await session.refresh(record)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "auto_hourly_expired")

    async def test_expired_uid_bound_record_uses_uid_delete_instead_of_email_lookup(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="UID-EXPIRY-CLEANUP",
                status="used",
                has_warranty=False,
                valid_hours_after_redeem=1,
                used_at=redeemed_at,
                used_by_email="hidden@example.com",
                used_team_id=1003,
            )
            record = RedemptionRecord(
                email="hidden@example.com",
                code=code.code,
                team_id=1003,
                account_id="account-1003",
                redeemed_at=redeemed_at,
                status="active",
                member_user_id="official-member-1003",
            )
            session.add_all([
                self._team(1003),
                code,
                record,
                WarrantyBinding(
                    card_id=1,
                    record_id=None,
                    slot_no=1,
                    email="hidden@example.com",
                    team_id=1003,
                    account_id="account-1003",
                    state="joined",
                    member_user_id="official-member-1003",
                    seat_type="standard",
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.flush()
            binding = await session.scalar(select(WarrantyBinding).where(
                WarrantyBinding.team_id == 1003,
            ))
            binding.card_id = code.id
            binding.record_id = record.id
            await session.commit()

            service = WarrantyService()
            service.team_service.delete_team_member = AsyncMock(
                return_value={"success": True, "message": "成员已删除", "error": None}
            )
            service.team_service.remove_invite_or_member = AsyncMock()

            result = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )

            self.assertTrue(result["success"], result)
            service.team_service.delete_team_member.assert_awaited_once_with(
                1003,
                "official-member-1003",
                session,
                email="hidden@example.com",
                sync_redemption_records=False,
            )
            service.team_service.remove_invite_or_member.assert_not_awaited()

    async def test_expired_code_with_closed_history_reconciles_once(self):
        redeemed_at = get_now() - timedelta(days=2)
        async with self.Session() as session:
            code = RedemptionCode(
                code="CLOSED-HISTORY-RECONCILE",
                status="expired",
                has_warranty=False,
                valid_hours_after_redeem=1,
                used_at=redeemed_at,
                used_by_email="closed@example.com",
                used_team_id=1002,
            )
            record = RedemptionRecord(
                email="closed@example.com",
                code=code.code,
                team_id=1002,
                account_id="account-1002",
                redeemed_at=redeemed_at,
                status="revoked",
                revoked_at=get_now() - timedelta(days=1),
                revoke_reason="team_reimported_after_delete",
            )
            session.add_all([
                self._team(1002),
                code,
                record,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()
            service.team_service.remove_invite_or_member = AsyncMock()
            first_run = await service.run_warranty_auto_kick(session)

            self.assertTrue(first_run["success"], first_run)
            self.assertEqual(first_run["scanned"], 1)
            self.assertEqual(first_run["processed"], 1)
            self.assertEqual(first_run["destroyed"], 1)
            self.assertEqual(
                first_run["results"][0]["action"],
                "terminal_state_reconciled",
            )
            service.team_service.remove_invite_or_member.assert_not_awaited()
            await session.refresh(code)
            self.assertEqual(code.status, "destroyed")

            second_run = await service.run_warranty_auto_kick(session)
            self.assertTrue(second_run["success"], second_run)
            self.assertEqual(second_run["scanned"], 0)
            self.assertEqual(second_run["processed"], 0)
            self.assertEqual(second_run["destroyed"], 0)

    async def test_admin_duration_change_updates_candidate_immediately(self):
        used_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="ADMIN-DURATION-CANDIDATE",
                status="used",
                has_warranty=False,
                valid_hours_after_redeem=2,
                used_at=used_at,
                used_by_email="duration@example.com",
                used_team_id=1003,
            )
            session.add_all([
                self._team(1003),
                code,
                RedemptionRecord(
                    email="duration@example.com",
                    code=code.code,
                    team_id=1003,
                    account_id="account-1003",
                    redeemed_at=used_at,
                    status="active",
                ),
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            service = WarrantyService()
            before = await service.scan_expired_warranty_codes(session)
            self.assertEqual(before["total"], 1)

            extended = await RedemptionService().update_code(
                code.code,
                session,
                valid_hours_after_use=4,
            )
            self.assertTrue(extended["success"], extended)
            after_extension = await service.scan_expired_warranty_codes(session)
            self.assertEqual(after_extension["total"], 0)
            await session.refresh(code)
            self.assertEqual(code.status, "used")

            shortened = await RedemptionService().update_code(
                code.code,
                session,
                valid_hours_after_use=1,
            )
            self.assertTrue(shortened["success"], shortened)
            after_shortening = await service.scan_expired_warranty_codes(session)
            self.assertEqual(after_shortening["total"], 1)
            self.assertEqual(
                after_shortening["codes"][0]["code"],
                code.code,
            )
            await session.refresh(code)
            self.assertEqual(code.status, "expired")

    async def test_hourly_duration_precedes_longer_warranty(self):
        used_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="HOURLY-BEFORE-WARRANTY",
                status="used",
                has_warranty=True,
                warranty_days=30,
                warranty_expires_at=used_at + timedelta(days=30),
                valid_hours_after_redeem=2,
                used_at=used_at,
                used_by_email="warranty@example.com",
                used_team_id=1004,
            )
            record = RedemptionRecord(
                email="warranty@example.com",
                code=code.code,
                team_id=1004,
                account_id="account-1004",
                redeemed_at=used_at,
                status="active",
                is_warranty_redemption=True,
            )
            session.add_all([
                self._team(1004),
                code,
                record,
                Setting(key="warranty_expiration_mode", value="refresh_on_redeem"),
            ])
            await session.commit()

            scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertEqual(scan["total"], 1)
            computed_expiry = datetime.fromisoformat(
                scan["codes"][0]["expires_at"]
            )
            self.assertAlmostEqual(
                (computed_expiry - (used_at + timedelta(hours=2))).total_seconds(),
                0,
                delta=2,
            )

            changed = RedemptionService()._sync_code_status_fields(code)
            self.assertTrue(changed)
            self.assertEqual(code.status, "expired")
            self.assertGreater(code.warranty_expires_at, get_now())

    async def test_destroyed_and_terminal_order_codes_reject_duration_changes(self):
        now = get_now()
        async with self.Session() as session:
            destroyed = RedemptionCode(
                code="DESTROYED-DURATION-EDIT",
                status="destroyed",
                valid_hours_after_redeem=2,
                used_at=now - timedelta(hours=3),
            )
            terminal_order = RedemptionCode(
                code="TERMINAL-ORDER-DURATION-EDIT",
                status="unused",
                valid_hours_after_redeem=4,
                available_at=now - timedelta(hours=6),
                absolute_expires_at=now - timedelta(hours=2),
                valid_until_at=now - timedelta(hours=2),
            )
            session.add_all([destroyed, terminal_order])
            await session.flush()
            session.add(SeatReservation(
                team_id=1005,
                product_id=1005,
                agent_id=1005,
                order_item_id=1005,
                allocation_id=1005,
                redemption_code_id=terminal_order.id,
                status="expired_unredeemed",
                available_at=terminal_order.available_at,
                expires_at=terminal_order.absolute_expires_at,
            ))
            await session.commit()

            destroyed_result = await RedemptionService().update_code(
                destroyed.code,
                session,
                valid_hours_after_use=8,
            )
            terminal_result = await RedemptionService().update_code(
                terminal_order.code,
                session,
                valid_hours_after_use=8,
            )

            self.assertFalse(destroyed_result["success"])
            self.assertIn("已销毁", destroyed_result["error"])
            self.assertFalse(terminal_result["success"])
            self.assertIn("已进入终态", terminal_result["error"])
            await session.refresh(destroyed)
            await session.refresh(terminal_order)
            self.assertEqual(destroyed.valid_hours_after_redeem, 2)
            self.assertEqual(terminal_order.valid_hours_after_redeem, 4)

    async def test_closed_old_history_does_not_shorten_current_active_lifecycle(self):
        old_use = get_now() - timedelta(days=10)
        current_use = get_now() - timedelta(minutes=30)
        async with self.Session() as session:
            hourly = RedemptionCode(
                code="CURRENT-HOURLY-LIFECYCLE",
                status="used",
                has_warranty=True,
                warranty_hours=1,
                valid_hours_after_redeem=2,
                used_at=old_use,
                used_by_email="current-hourly@example.com",
                used_team_id=1006,
            )
            warranty = RedemptionCode(
                code="CURRENT-WARRANTY-LIFECYCLE",
                status="used",
                has_warranty=True,
                warranty_hours=2,
                used_at=old_use,
                used_by_email="current-warranty@example.com",
                used_team_id=1006,
            )
            session.add_all([
                self._team(1006),
                hourly,
                warranty,
                RedemptionRecord(
                    email="old-hourly@example.com",
                    code=hourly.code,
                    team_id=1006,
                    account_id="account-1006",
                    redeemed_at=old_use,
                    status="revoked",
                    revoked_at=old_use + timedelta(hours=1),
                    revoke_reason="manual",
                ),
                RedemptionRecord(
                    email="current-hourly@example.com",
                    code=hourly.code,
                    team_id=1006,
                    account_id="account-1006",
                    redeemed_at=current_use,
                    status="active",
                ),
                RedemptionRecord(
                    email="old-warranty@example.com",
                    code=warranty.code,
                    team_id=1006,
                    account_id="account-1006",
                    redeemed_at=old_use,
                    status="revoked",
                    revoked_at=old_use + timedelta(hours=1),
                    revoke_reason="manual",
                ),
                RedemptionRecord(
                    email="current-warranty@example.com",
                    code=warranty.code,
                    team_id=1006,
                    account_id="account-1006",
                    redeemed_at=current_use,
                    status="active",
                ),
                Setting(key="warranty_expiration_mode", value="first_use"),
            ])
            await session.commit()
            hourly_code = hourly.code
            warranty_code = warranty.code

            scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertEqual(scan["total"], 0, scan)

            hourly_update = await RedemptionService().update_code(
                hourly_code,
                session,
                valid_hours_after_use=2,
            )
            warranty_update = await RedemptionService().update_code(
                warranty_code,
                session,
                warranty_hours=2,
            )
            self.assertTrue(hourly_update["success"], hourly_update)
            self.assertTrue(warranty_update["success"], warranty_update)
            await session.refresh(hourly)
            await session.refresh(warranty)
            self.assertEqual(hourly.used_at, current_use)
            self.assertEqual(
                hourly.valid_until_at,
                current_use + timedelta(hours=2),
            )
            self.assertEqual(warranty.used_at, current_use)
            self.assertEqual(
                warranty.warranty_expires_at,
                current_use + timedelta(hours=2),
            )

    async def test_auto_expiry_uses_remote_removal_without_manual_restore_side_effect(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            team = self._team(1007)
            code = RedemptionCode(
                code="REMOTE-REMOVAL-AUTO-EXPIRY",
                status="used",
                has_warranty=False,
                valid_hours_after_redeem=1,
                used_at=redeemed_at,
                used_by_email="remote-expiry@example.com",
                used_team_id=1007,
            )
            record = RedemptionRecord(
                email="remote-expiry@example.com",
                code=code.code,
                team_id=1007,
                account_id="account-1007",
                redeemed_at=redeemed_at,
                status="active",
            )
            mapping = TeamEmailMapping(
                team_id=1007,
                email="remote-expiry@example.com",
                status="joined",
                source="sync",
            )
            session.add_all([team, code, record, mapping])
            await session.commit()

            service = WarrantyService()
            service.team_service.get_team_members = AsyncMock(return_value={
                "success": True,
                "members": [{
                    "email": "remote-expiry@example.com",
                    "status": "joined",
                    "user_id": "user-1007",
                }],
                "total": 1,
                "error": None,
            })
            service.team_service.ensure_access_token = AsyncMock(return_value="token")
            delete_member = patch.object(service.team_service.chatgpt_service, "delete_member", AsyncMock(return_value={
                "success": True,
                "message": "removed",
                "error": None,
            }))
            delete_member.start()
            self.addCleanup(delete_member.stop)
            service.team_service.sync_team_info = AsyncMock(return_value={
                "success": True,
                "message": "synced",
                "error": None,
            })
            service.team_service._reset_error_status = AsyncMock()

            result = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )

            self.assertTrue(result["success"], result)
            await session.refresh(code)
            await session.refresh(record)
            await session.refresh(mapping)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "auto_hourly_expired")
            self.assertEqual(mapping.status, "removed")

    async def test_partial_remote_failure_keeps_code_active_until_all_targets_close(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="PARTIAL-REMOTE-EXPIRY",
                status="used",
                has_warranty=False,
                valid_hours_after_redeem=1,
                used_at=redeemed_at,
                used_by_email="second@example.com",
                used_team_id=1009,
            )
            first = RedemptionRecord(
                email="first@example.com",
                code=code.code,
                team_id=1008,
                account_id="account-1008",
                redeemed_at=redeemed_at,
                status="active",
            )
            second = RedemptionRecord(
                email="second@example.com",
                code=code.code,
                team_id=1009,
                account_id="account-1009",
                redeemed_at=redeemed_at,
                status="active",
            )
            session.add_all([self._team(1008), self._team(1009), code, first, second])
            await session.commit()

            service = WarrantyService()

            async def partial_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                self.assertFalse(sync_redemption_records)
                if team_id == 1008:
                    return {"success": True, "message": "removed", "error": None}
                return {"success": False, "message": None, "error": "temporary"}

            service.team_service.remove_invite_or_member = partial_remove
            partial = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )
            self.assertFalse(partial["success"], partial)
            await session.refresh(code)
            await session.refresh(first)
            await session.refresh(second)
            self.assertEqual(code.status, "used")
            self.assertEqual(first.status, "active")
            self.assertEqual(second.status, "active")

            service.team_service.remove_invite_or_member = AsyncMock(return_value={
                "success": True,
                "message": "removed",
                "error": None,
            })
            completed = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )
            self.assertTrue(completed["success"], completed)
            self.assertTrue(completed["destroyed"])
            await session.refresh(code)
            await session.refresh(second)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(second.status, "revoked")

    async def test_partial_first_use_failure_keeps_original_expiry_for_retry(self):
        first_use = get_now() - timedelta(hours=3)
        recent_use = get_now() - timedelta(minutes=20)
        async with self.Session() as session:
            code = RedemptionCode(
                code="PARTIAL-FIRST-USE-RETRY",
                status="used",
                has_warranty=True,
                warranty_hours=1,
                warranty_expires_at=first_use + timedelta(hours=1),
                used_at=first_use,
                used_by_email="recent@example.com",
                used_team_id=1015,
            )
            first = RedemptionRecord(
                email="old@example.com",
                code=code.code,
                team_id=1014,
                account_id="account-1014",
                redeemed_at=first_use,
                status="active",
            )
            recent = RedemptionRecord(
                email="recent@example.com",
                code=code.code,
                team_id=1015,
                account_id="account-1015",
                redeemed_at=recent_use,
                status="active",
            )
            session.add_all([
                self._team(1014),
                self._team(1015),
                code,
                first,
                recent,
                Setting(key="warranty_expiration_mode", value="first_use"),
            ])
            await session.commit()

            service = WarrantyService()

            async def partial_remove(
                team_id,
                email,
                db_session,
                sync_redemption_records=True,
            ):
                if team_id == 1014:
                    return {"success": True, "message": "removed", "error": None}
                return {"success": False, "message": None, "error": "temporary"}

            service.team_service.remove_invite_or_member = partial_remove
            partial = await service.kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )
            self.assertFalse(partial["success"], partial)
            await session.refresh(code)
            await session.refresh(first)
            self.assertEqual(first.status, "active")
            self.assertEqual(code.warranty_expires_at, first_use + timedelta(hours=1))

            service.team_service.remove_invite_or_member = AsyncMock(return_value={
                "success": True,
                "message": "removed",
                "error": None,
            })
            completed_stats = await service.run_warranty_auto_kick(session)
            completed = completed_stats["results"][0]

            self.assertTrue(completed["success"], completed)
            self.assertTrue(completed["destroyed"])
            await session.refresh(code)
            await session.refresh(recent)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(recent.status, "revoked")

    async def test_redeemed_history_corrects_false_unredeemed_terminal_state(self):
        redeemed_at = get_now() - timedelta(days=2)
        async with self.Session() as session:
            code = RedemptionCode(
                code="ORDER-TERMINAL-CONFLICT",
                status="expired",
                used_at=redeemed_at,
                valid_hours_after_redeem=1,
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=redeemed_at,
            )
            session.add(allocation)
            await session.flush()
            reservation = SeatReservation(
                team_id=1,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="expired_unredeemed",
                expires_at=redeemed_at + timedelta(hours=1),
            )
            session.add_all([
                reservation,
                RedemptionRecord(
                    email="closed-order@example.com",
                    code=code.code,
                    team_id=1,
                    account_id="account-1",
                    redeemed_at=redeemed_at,
                    status="revoked",
                    revoked_at=redeemed_at + timedelta(hours=1),
                    revoke_reason="manual",
                ),
            ])
            await session.commit()

            result = await WarrantyService().kick_and_destroy_expired_warranty_code(
                session,
                code.code,
            )
            self.assertTrue(result["success"], result)
            await session.refresh(allocation)
            await session.refresh(reservation)
            self.assertEqual(allocation.status, "expired_redeemed")
            self.assertEqual(reservation.status, "expired_redeemed")

    async def test_closed_agent_order_uses_allocation_timer_and_is_destroyed(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="CLOSED-ORDER-ALLOCATION-TIMER",
                status="unused",
                used_at=None,
                valid_hours_after_redeem=2,
                valid_until_at=None,
            )
            session.add(code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=redeemed_at,
            )
            session.add_all([
                allocation,
                RedemptionRecord(
                    email="closed-order@example.com",
                    code=code.code,
                    team_id=1,
                    account_id="account-1",
                    redeemed_at=redeemed_at,
                    status="revoked",
                    revoked_at=redeemed_at + timedelta(minutes=30),
                    revoke_reason="admin_member_removed",
                ),
            ])
            await session.commit()

            service = WarrantyService()
            service.team_service.remove_invite_or_member = AsyncMock()
            stats = await service.run_warranty_auto_kick(session)

            self.assertEqual(stats["scanned"], 1, stats)
            self.assertEqual(stats["destroyed"], 1, stats)
            service.team_service.remove_invite_or_member.assert_not_awaited()
            await session.refresh(code)
            await session.refresh(allocation)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(allocation.status, "expired_redeemed")
            second_stats = await service.run_warranty_auto_kick(session)
            self.assertEqual(second_stats["scanned"], 0, second_stats)

    async def test_closed_non_order_code_remains_reusable_after_manual_revoke(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="CLOSED-NON-ORDER-REUSABLE",
                status="unused",
                used_at=None,
                valid_hours_after_redeem=1,
            )
            session.add_all([
                code,
                RedemptionRecord(
                    email="reusable@example.com",
                    code=code.code,
                    team_id=1,
                    account_id="account-1",
                    redeemed_at=redeemed_at,
                    status="revoked",
                    revoked_at=redeemed_at + timedelta(minutes=30),
                    revoke_reason="manual",
                ),
            ])
            await session.commit()

            stats = await WarrantyService().run_warranty_auto_kick(session)

            self.assertEqual(stats["scanned"], 0, stats)
            await session.refresh(code)
            self.assertEqual(code.status, "unused")

    async def test_stale_expiry_candidate_rechecks_admin_duration_extension(self):
        redeemed_at = get_now() - timedelta(hours=2)
        async with self.Session() as session:
            code = RedemptionCode(
                code="STALE-CANDIDATE-EXTENDED",
                status="used",
                used_at=redeemed_at,
                used_by_email="extended@example.com",
                used_team_id=1010,
                valid_hours_after_redeem=1,
                valid_until_at=redeemed_at + timedelta(hours=1),
            )
            session.add_all([
                self._team(1010),
                code,
                RedemptionRecord(
                    email="extended@example.com",
                    code=code.code,
                    team_id=1010,
                    account_id="account-1010",
                    redeemed_at=redeemed_at,
                    status="active",
                ),
            ])
            await session.commit()

            stale_scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertEqual(stale_scan["total"], 1)
            update_result = await RedemptionService().update_code(
                code.code,
                session,
                valid_hours_after_use=8,
            )
            self.assertTrue(update_result["success"], update_result)

            service = WarrantyService()
            service.scan_expired_warranty_codes = AsyncMock(return_value=stale_scan)
            service.team_service.remove_invite_or_member = AsyncMock()
            stats = await service.run_warranty_auto_kick(session)

            self.assertEqual(stats["destroyed"], 0, stats)
            self.assertEqual(stats["skipped"], 1, stats)
            self.assertEqual(stats["results"][0]["skip_reason"], "not_expired")
            service.team_service.remove_invite_or_member.assert_not_awaited()
            await session.refresh(code)
            self.assertEqual(code.status, "used")
            self.assertGreater(code.valid_until_at, get_now())

    async def test_manual_revoke_then_stale_auto_scan_closes_expired_agent_order(self):
        redeemed_at = get_now() - timedelta(hours=3)
        async with self.Session() as session:
            code = RedemptionCode(
                code="MANUAL-REVOKE-ORDER-EXPIRY",
                status="used",
                used_at=redeemed_at,
                used_by_email="manual-order@example.com",
                used_team_id=1018,
                valid_hours_after_redeem=1,
                valid_until_at=redeemed_at + timedelta(hours=1),
            )
            session.add_all([
                self._team(1018),
                code,
                RedemptionRecord(
                    email="manual-order@example.com",
                    code=code.code,
                    team_id=1018,
                    account_id="account-1018",
                    redeemed_at=redeemed_at,
                    status="active",
                ),
            ])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=redeemed_at,
            )
            session.add(allocation)
            await session.commit()

            service = WarrantyService()
            stale_scan = await service.scan_expired_warranty_codes(session)
            self.assertEqual(stale_scan["total"], 1)
            revoked = await RedemptionService().revoke_team_email_records(
                session,
                1018,
                "manual-order@example.com",
                "admin_member_removed",
            )
            await session.commit()
            self.assertEqual(revoked["revoked_records"], 1)
            await session.refresh(code)
            await session.refresh(allocation)
            self.assertEqual(code.status, "expired")
            self.assertEqual(allocation.status, "expired_redeemed")
            validation = await RedemptionService().validate_code(code.code, session)
            self.assertFalse(validation["valid"], validation)
            self.assertIn("不能重复兑换", validation["reason"])

            service.scan_expired_warranty_codes = AsyncMock(return_value=stale_scan)
            stats = await service.run_warranty_auto_kick(session)

            self.assertEqual(stats["destroyed"], 1, stats)
            await session.refresh(code)
            await session.refresh(allocation)
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(allocation.status, "expired_redeemed")

    async def test_manual_revoke_keeps_live_agent_order_consumed_until_original_expiry(self):
        redeemed_at = get_now() - timedelta(hours=1)
        async with self.Session() as session:
            code = RedemptionCode(
                code="MANUAL-REVOKE-LIVE-ORDER",
                status="used",
                used_at=redeemed_at,
                used_by_email="live-order@example.com",
                used_team_id=1019,
                valid_hours_after_redeem=4,
                valid_until_at=redeemed_at + timedelta(hours=4),
            )
            session.add_all([
                self._team(1019),
                code,
                RedemptionRecord(
                    email="live-order@example.com",
                    code=code.code,
                    team_id=1019,
                    account_id="account-1019",
                    redeemed_at=redeemed_at,
                    status="active",
                ),
            ])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="redeemed",
                redeemed_at=redeemed_at,
            )
            session.add(allocation)
            await session.commit()

            revoked = await RedemptionService().revoke_team_email_records(
                session,
                1019,
                "live-order@example.com",
                "admin_invite_revoked",
            )
            await session.commit()

            self.assertEqual(revoked["revoked_records"], 1)
            self.assertEqual(revoked["restored_codes"], 0)
            await session.refresh(code)
            await session.refresh(allocation)
            self.assertEqual(code.status, "used")
            self.assertEqual(code.used_at, redeemed_at)
            self.assertEqual(
                code.valid_until_at,
                redeemed_at + timedelta(hours=4),
            )
            self.assertEqual(allocation.status, "redeemed")
            validation = await RedemptionService().validate_code(code.code, session)
            self.assertFalse(validation["valid"], validation)
            self.assertIn("不能重复兑换", validation["reason"])
            scan = await WarrantyService().scan_expired_warranty_codes(session)
            self.assertEqual(scan["total"], 0, scan)

    async def test_unredeemed_expiry_rechecks_latest_reservation_deadline(self):
        now = get_now()
        async with self.Session() as session:
            team = self._team(1011)
            team.reserved_members = 1
            code = RedemptionCode(
                code="RESERVATION-EXTENDED-BEFORE-RELEASE",
                status="unused",
                available_at=now - timedelta(hours=2),
                absolute_expires_at=now - timedelta(hours=1),
                valid_until_at=now - timedelta(hours=1),
                valid_hours_after_redeem=1,
            )
            session.add_all([team, code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.flush()
            reservation = SeatReservation(
                team_id=team.id,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
                available_at=code.available_at,
                expires_at=code.absolute_expires_at,
            )
            session.add(reservation)
            await session.commit()
            reservation_id = reservation.id
            code_id = code.id

            @asynccontextmanager
            async def extend_before_release(_code):
                async with self.Session() as other:
                    other_reservation = await other.get(SeatReservation, reservation_id)
                    other_code = await other.get(RedemptionCode, code_id)
                    future = get_now() + timedelta(hours=4)
                    other_reservation.expires_at = future
                    other_code.absolute_expires_at = future
                    other_code.valid_until_at = future
                    await other.commit()
                yield

            with patch(
                "app.services.seat_inventory.lock_code_lifecycle",
                new=extend_before_release,
            ):
                stats = await seat_inventory_service.expire_unredeemed(session)

            self.assertEqual(stats, {"scanned": 1, "released": 0})
            await session.refresh(reservation)
            await session.refresh(team)
            self.assertEqual(reservation.status, "reserved")
            self.assertEqual(team.reserved_members, 1)

    async def test_unredeemed_expiry_skips_an_active_redemption_claim(self):
        now = get_now()
        async with self.Session() as session:
            team = self._team(1020)
            team.reserved_members = 1
            code = RedemptionCode(
                code="RESERVATION-CLAIM-IN-PROGRESS",
                status="unused",
                available_at=now - timedelta(hours=2),
                absolute_expires_at=now - timedelta(minutes=1),
                valid_until_at=now - timedelta(minutes=1),
                redeeming_token="active-claim",
                redeeming_at=now,
            )
            session.add_all([team, code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.flush()
            reservation = SeatReservation(
                team_id=team.id,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
                available_at=code.available_at,
                expires_at=code.absolute_expires_at,
            )
            session.add(reservation)
            await session.commit()

            stats = await seat_inventory_service.expire_unredeemed(session)

            self.assertEqual(stats, {"scanned": 1, "released": 0})
            await session.refresh(team)
            await session.refresh(code)
            await session.refresh(allocation)
            await session.refresh(reservation)
            self.assertEqual(team.reserved_members, 1)
            self.assertEqual(code.status, "unused")
            self.assertEqual(allocation.status, "allocated")
            self.assertEqual(reservation.status, "reserved")

    async def test_release_reservation_rejects_a_stale_second_transition(self):
        async with self.Session() as seed:
            team = self._team(1021)
            team.reserved_members = 2
            code = RedemptionCode(code="RESERVATION-CAS-ONE-WINNER", status="unused")
            seed.add_all([team, code])
            await seed.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            seed.add(allocation)
            await seed.flush()
            reservation = SeatReservation(
                team_id=team.id,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
            )
            seed.add(reservation)
            await seed.commit()
            reservation_id = reservation.id

        async with self.Session() as first, self.Session() as second:
            first_copy = await first.get(SeatReservation, reservation_id)
            second_copy = await second.get(SeatReservation, reservation_id)
            first_result = await seat_inventory_service.release_reservation(
                first,
                first_copy,
                status="expired_unredeemed",
                reason="absolute_expiry",
            )
            await first.commit()
            second_result = await seat_inventory_service.release_reservation(
                second,
                second_copy,
                status="voided",
                reason="order_refunded",
            )
            await second.commit()

        async with self.Session() as verify:
            team = await verify.get(Team, 1021)
            allocation = (await verify.execute(
                select(AgentCodeAllocation).where(
                    AgentCodeAllocation.redemption_code_id == code.id,
                )
            )).scalar_one()
            reservation = await verify.get(SeatReservation, reservation_id)
            self.assertTrue(first_result)
            self.assertFalse(second_result)
            self.assertEqual(team.reserved_members, 1)
            self.assertEqual(allocation.status, "expired_unredeemed")
            self.assertEqual(reservation.status, "expired_unredeemed")

    async def test_admin_invite_rejects_order_reserved_card(self):
        async with self.Session() as session:
            code = RedemptionCode(
                code="ADMIN-ORDER-RESERVED-REJECTED",
                status="unused",
                pool_type="normal",
            )
            session.add_all([self._team(1012), code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.flush()
            session.add(SeatReservation(
                team_id=1012,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
            ))
            await session.commit()

            prepared = await TeamService()._prepare_admin_invite_code(
                code.code,
                session,
            )
            self.assertFalse(prepared["success"])
            self.assertEqual(
                prepared["error_code"],
                "agent_order_code_not_allowed",
            )
            with self.assertRaisesRegex(ValueError, "代理订单卡"):
                await RedemptionService().bind_admin_invite_code(
                    session,
                    code,
                    "blocked@example.com",
                    await session.get(Team, 1012),
                    "standard",
                )

    async def test_admin_invite_retirement_skips_active_card_binding(self):
        now = get_now()
        enabled_since = now - timedelta(days=60)
        async with self.Session() as session:
            session.add_all([
                self._team(1013),
                TeamEmailMapping(
                    team_id=1013,
                    email="managed-admin@example.com",
                    status="joined",
                    source="admin_add",
                    is_admin_invited=True,
                    created_at=now - timedelta(days=45),
                    last_seen_at=now,
                ),
                Setting(key="auto_kick_admin_invited_enabled", value="true"),
                Setting(
                    key="auto_kick_admin_invited_enabled_since",
                    value=enabled_since.isoformat(),
                ),
                Setting(key="auto_kick_admin_invited_period_days", value="30"),
            ])
            await session.commit()

            service = WarrantyService()
            stale_scan = await service.scan_admin_invited_expired_members(session)
            self.assertEqual(stale_scan["total"], 1)

            code = RedemptionCode(
                code="ADMIN-INVITE-ACTIVE-CARD",
                status="used",
                used_at=now - timedelta(days=1),
                used_by_email="managed-admin@example.com",
                used_team_id=1013,
                valid_hours_after_redeem=72,
            )
            session.add_all([
                code,
                RedemptionRecord(
                    email="managed-admin@example.com",
                    code=code.code,
                    team_id=1013,
                    account_id="account-1013",
                    redeemed_at=now - timedelta(days=1),
                    status="active",
                ),
            ])
            await session.commit()

            fresh_scan = await service.scan_admin_invited_expired_members(session)
            self.assertEqual(fresh_scan["total"], 0)
            service.team_service.remove_invite_or_member = AsyncMock()
            result = await service.kick_admin_invited_expired_member(
                session,
                1013,
                "managed-admin@example.com",
            )

            self.assertEqual(result["category"], "skipped")
            self.assertEqual(result["skip_reason"], "managed_by_active_redemption")
            service.team_service.remove_invite_or_member.assert_not_awaited()

    async def test_releasing_reservation_does_not_reactivate_expired_team(self):
        async with self.Session() as session:
            team = self._team(1016)
            team.status = "expired"
            team.reserved_members = 1
            code = RedemptionCode(
                code="EXPIRED-TEAM-RELEASE",
                status="unused",
            )
            session.add_all([team, code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.flush()
            reservation = SeatReservation(
                team_id=team.id,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
            )
            session.add(reservation)
            await session.commit()

            released = await seat_inventory_service.release_reservation(
                session,
                reservation,
                status="expired_unredeemed",
                reason="absolute_expiry",
            )
            await session.commit()

            self.assertTrue(released)
            await session.refresh(team)
            self.assertEqual(team.status, "expired")

    async def test_delete_team_voids_stranded_reservations(self):
        async with self.Session() as session:
            team = self._team(1017)
            team.reserved_members = 0
            code = RedemptionCode(
                code="DELETE-TEAM-STRANDED-RESERVATION",
                status="unused",
            )
            session.add_all([team, code])
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=1,
                order_item_id=1,
                redemption_code_id=code.id,
                status="allocated",
            )
            session.add(allocation)
            await session.flush()
            reservation = SeatReservation(
                team_id=team.id,
                product_id=1,
                agent_id=1,
                order_item_id=1,
                allocation_id=allocation.id,
                redemption_code_id=code.id,
                status="reserved",
            )
            session.add(reservation)
            await session.commit()

            result = await TeamService().delete_team(team.id, session)

            self.assertTrue(result["success"], result)
            self.assertEqual(result["voided_reservations"], 1)
            await session.refresh(team)
            await session.refresh(code)
            await session.refresh(allocation)
            await session.refresh(reservation)
            self.assertEqual(team.status, "deleted")
            self.assertEqual(code.status, "destroyed")
            self.assertEqual(allocation.status, "voided")
            self.assertEqual(reservation.status, "voided")

    async def test_failed_terminal_reconciliation_rolls_back_before_next_code(self):
        redeemed_at = get_now() - timedelta(days=2)
        async with self.Session() as session:
            codes = []
            for value in ("ROLLBACK-FIRST", "ROLLBACK-SECOND"):
                code = RedemptionCode(
                    code=value,
                    status="expired",
                    used_at=redeemed_at,
                    valid_hours_after_redeem=1,
                )
                codes.append(code)
                session.add(code)
                session.add(RedemptionRecord(
                    email=f"{value.lower()}@example.com",
                    code=value,
                    team_id=1,
                    account_id="account-1",
                    redeemed_at=redeemed_at,
                    status="revoked",
                    revoked_at=redeemed_at + timedelta(hours=1),
                    revoke_reason="manual",
                ))
            await session.commit()

            original = seat_inventory_service.mark_redeemed_expired

            async def fail_first(db_session, code):
                if code == "ROLLBACK-FIRST":
                    raise RuntimeError("simulated inventory failure")
                return await original(db_session, code)

            with patch.object(
                seat_inventory_service,
                "mark_redeemed_expired",
                side_effect=fail_first,
            ):
                service = WarrantyService()
                first_result = await service.kick_and_destroy_expired_warranty_code(
                    session,
                    "ROLLBACK-FIRST",
                )
                second_result = await service.kick_and_destroy_expired_warranty_code(
                    session,
                    "ROLLBACK-SECOND",
                )

            self.assertFalse(first_result["success"], first_result)
            self.assertTrue(second_result["success"], second_result)
            await session.refresh(codes[0])
            await session.refresh(codes[1])
            self.assertEqual(codes[0].status, "expired")
            self.assertEqual(codes[1].status, "destroyed")

    async def test_admin_duration_update_waits_for_code_lifecycle_lock(self):
        async with self.Session() as session:
            code = RedemptionCode(
                code="SERIALIZED-DURATION-EDIT",
                status="unused",
                valid_hours_after_redeem=2,
            )
            session.add(code)
            await session.commit()

            async with lock_code_lifecycle(code.code):
                update_task = asyncio.create_task(
                    RedemptionService().update_code(
                        code.code,
                        session,
                        valid_hours_after_use=4,
                    )
                )
                await asyncio.sleep(0)
                self.assertFalse(update_task.done())

            result = await update_task
            self.assertTrue(result["success"], result)
            await session.refresh(code)
            self.assertEqual(code.valid_hours_after_redeem, 4)


if __name__ == "__main__":
    unittest.main()
