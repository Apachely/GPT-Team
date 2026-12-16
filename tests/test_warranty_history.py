import unittest
import app.register.models
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    RedemptionCode,
    RedemptionRecord,
    Team,
    TeamAccount,
    TeamEmailMapping,
)
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now
import app.services.warranty as warranty_module


class HistoryTeamStub:
    def __init__(self):
        self.sync_calls = []
        self.remove_calls = []

    @staticmethod
    def _normalize_member_email(email):
        return str(email or "").strip().lower()

    async def sync_team_info(self, team_id, db_session):
        self.sync_calls.append(team_id)
        return {"success": True, "member_emails": ["buyer@example.com"]}

    async def remove_invite_or_member(
        self,
        team_id,
        email,
        db_session,
        sync_redemption_records=True,
    ):
        self.remove_calls.append((team_id, email))
        return {"success": True, "message": "removed", "error": None}


class WarrantyHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        warranty_module._query_rate_limit.clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_upstream_banned_does_not_enable_reuse_and_preserves_history(self):
        async with self.session_factory() as session:
            now = get_now()
            team = Team(id=940,email="owner@example.com",access_token_encrypted="fixture",account_id="fixture",team_name="Unavailable",status="banned",pool_type="normal")
            code = RedemptionCode(code="BANNED-MANUAL",status="used",has_warranty=True,warranty_days=30,used_at=now-timedelta(days=1),warranty_expires_at=now+timedelta(days=29))
            record = RedemptionRecord(email="buyer@example.com",code=code.code,team_id=940,account_id="fixture",status="active")
            session.add_all([team,code,record]);await session.commit()
            service = WarrantyService();service.team_service = HistoryTeamStub()
            result = await service.check_warranty_status(session,code=code.code)
            self.assertFalse(result['can_reuse']);self.assertTrue(result['manual_review_required'])
            self.assertEqual(len(result['records']),1);self.assertEqual(len(result['banned_teams']),1)
            for state in ('active','revoked'):
                record.status=state;await session.commit()
                checked=await service.validate_warranty_reuse(session,code.code,"buyer@example.com")
                self.assertFalse(checked['can_reuse']);self.assertTrue(checked['manual_review_required'])
                await session.refresh(record);await session.refresh(code)
                self.assertEqual(record.status,state);self.assertEqual(code.status,'used')
            self.assertEqual(service.team_service.sync_calls,[])

    async def test_failed_remote_sync_does_not_revoke_record_or_open_reuse(self):
        from unittest.mock import AsyncMock
        async with self.session_factory() as session:
            now=get_now()
            session.add(Team(id=941,email="owner@example.com",access_token_encrypted="fixture",account_id="fixture",status="active",pool_type="normal"))
            code=RedemptionCode(code="SYNC-MANUAL",status="used",has_warranty=True,warranty_days=30,used_at=now-timedelta(days=1),warranty_expires_at=now+timedelta(days=29))
            record=RedemptionRecord(email="buyer@example.com",code=code.code,team_id=941,account_id="fixture",status="active")
            session.add_all([code,record]);await session.commit()
            service=WarrantyService();service.team_service=HistoryTeamStub()
            service.team_service.sync_team_info=AsyncMock(return_value={'success':False,'member_emails':[]})
            checked=await service.validate_warranty_reuse(session,code.code,'buyer@example.com')
            self.assertFalse(checked['can_reuse']);self.assertTrue(checked['manual_review_required'])
            await session.refresh(record)
            self.assertEqual(record.status,'active');self.assertIsNone(record.revoked_at)

    async def test_email_query_returns_closed_history_and_does_not_sync(self):
        async with self.session_factory() as session:
            team = Team(
                id=901,
                email="owner@example.com",
                access_token_encrypted="encrypted",
                account_id="account-901",
                team_name="History Team",
                status="active",
                pool_type="normal",
            )
            session.add(team)
            now = get_now()
            for index, record_status in enumerate(("revoked", "expired"), start=1):
                code_value = f"HISTORY-{index}"
                session.add(RedemptionCode(
                    code=code_value,
                    status="expired",
                    has_warranty=True,
                    warranty_days=30,
                    used_at=now - timedelta(days=3 + index),
                    warranty_expires_at=now - timedelta(days=1),
                ))
                session.add(RedemptionRecord(
                    email="buyer@example.com",
                    code=code_value,
                    team_id=901,
                    account_id="account-901",
                    redeemed_at=now - timedelta(days=3 + index),
                    status=record_status,
                    revoked_at=now - timedelta(days=1),
                    revoke_reason="auto_usage_expired",
                ))
            await session.commit()

            service = WarrantyService()
            stub = HistoryTeamStub()
            service.team_service = stub
            result = await service.check_warranty_status(session, email="buyer@example.com")

            self.assertTrue(result["success"])
            self.assertEqual({row["record_status"] for row in result["records"]}, {"revoked", "expired"})
            self.assertTrue(all(row["revoked_at"] for row in result["records"]))
            self.assertEqual(stub.sync_calls, [])

    async def test_code_query_with_missing_team_returns_history_instead_of_500(self):
        async with self.session_factory() as session:
            now = get_now()
            session.add(RedemptionCode(
                code="MISSING-TEAM",
                status="used",
                has_warranty=False,
                seat_type="standard",
                used_at=now - timedelta(days=2),
                used_by_email="buyer@example.com",
                used_team_id=9999,
            ))
            session.add(RedemptionRecord(
                email="buyer@example.com",
                code="MISSING-TEAM",
                team_id=9999,
                account_id="missing-account",
                redeemed_at=now - timedelta(days=2),
                status="revoked",
                revoked_at=now - timedelta(days=1),
                revoke_reason="team_deleted",
                seat_type="premium",
            ))
            await session.commit()

            service = WarrantyService()
            stub = HistoryTeamStub()
            service.team_service = stub
            result = await service.check_warranty_status(session, code="MISSING-TEAM")

            self.assertTrue(result["success"])
            self.assertEqual(len(result["records"]), 1)
            self.assertEqual(result["records"][0]["team_status"], "deleted")
            self.assertEqual(result["records"][0]["record_status"], "revoked")
            self.assertEqual(result["records"][0]["email"], "buyer@example.com")
            self.assertEqual(result["records"][0]["seat_type"], "premium")
            self.assertEqual(result["records"][0]["seat_type_label"], "高级席位")
            self.assertEqual(stub.sync_calls, [])

    async def test_unused_code_query_exposes_configured_seat_type_without_email(self):
        async with self.session_factory() as session:
            session.add(RedemptionCode(
                code="UNUSED-PREMIUM",
                status="unused",
                has_warranty=False,
                seat_type="premium",
            ))
            await session.commit()

            service = WarrantyService()
            service.team_service = HistoryTeamStub()
            result = await service.check_warranty_status(session, code="UNUSED-PREMIUM")

            self.assertTrue(result["success"])
            self.assertEqual(len(result["records"]), 1)
            self.assertIsNone(result["records"][0]["email"])
            self.assertEqual(result["records"][0]["seat_type"], "premium")
            self.assertEqual(result["records"][0]["seat_type_label"], "高级席位")

    async def test_used_normal_code_without_absolute_expiry_gets_usage_period_expiry(self):
        async with self.session_factory() as session:
            now = get_now()
            session.add(RedemptionCode(
                code="NORMAL-USAGE-EXPIRY",
                status="used",
                has_warranty=False,
                used_at=now - timedelta(hours=2),
                used_by_email="buyer@example.com",
                used_team_id=9998,
            ))
            session.add(RedemptionRecord(
                email="buyer@example.com",
                code="NORMAL-USAGE-EXPIRY",
                team_id=9998,
                account_id="missing-account",
                redeemed_at=now - timedelta(hours=2),
                status="active",
            ))
            await session.commit()

            service = WarrantyService()
            service.team_service = HistoryTeamStub()
            result = await service.check_warranty_status(session, code="NORMAL-USAGE-EXPIRY")

            self.assertTrue(result["success"])
            expiry = result["records"][0]["expires_at"]
            self.assertIsNotNone(expiry)
            expected = now - timedelta(hours=2) + timedelta(days=30)
            self.assertLess(abs((datetime.fromisoformat(expiry) - expected).total_seconds()), 5)

    async def test_delete_team_preserves_redemption_history_and_soft_deletes_team(self):
        async with self.session_factory() as session:
            team = Team(
                id=902,
                email="owner-902@example.com",
                access_token_encrypted="encrypted",
                account_id="account-902",
                team_name="Retire Team",
                status="active",
                pool_type="normal",
            )
            session.add(team)
            session.add(RedemptionCode(
                code="DELETE-HISTORY",
                status="used",
                used_team_id=902,
                used_by_email="buyer@example.com",
                used_at=get_now() - timedelta(days=1),
            ))
            session.add(RedemptionRecord(
                email="buyer@example.com",
                code="DELETE-HISTORY",
                team_id=902,
                account_id="account-902",
                status="active",
            ))
            session.add(TeamAccount(
                team_id=902,
                account_id="account-902",
                is_primary=True,
            ))
            session.add(TeamEmailMapping(
                team_id=902,
                email="buyer@example.com",
                status="joined",
            ))
            await session.commit()

            result = await TeamService().delete_team(902, session)
            self.assertTrue(result["success"])
            self.assertIn("兑换历史已保留", result["message"])
            deleted_team = await session.get(Team, 902)
            record = (await session.execute(
                select(RedemptionRecord).where(RedemptionRecord.code == "DELETE-HISTORY")
            )).scalar_one_or_none()
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "DELETE-HISTORY")
            )).scalar_one()
            account = (await session.execute(
                select(TeamAccount).where(TeamAccount.team_id == 902)
            )).scalar_one_or_none()
            mapping = (await session.execute(
                select(TeamEmailMapping).where(TeamEmailMapping.team_id == 902)
            )).scalar_one_or_none()

            self.assertEqual(deleted_team.status, "deleted")
            self.assertEqual(record.status, "revoked")
            self.assertEqual(record.revoke_reason, "team_deleted")
            self.assertIsNotNone(account)
            self.assertIsNotNone(mapping)
            self.assertEqual(mapping.status, "removed")
            self.assertEqual(code.used_team_id, 902)

    async def test_closed_history_reconciles_terminal_state_without_remote_call(self):
        async with self.session_factory() as session:
            now = get_now()
            session.add(RedemptionCode(
                code="CLOSED-KICK",
                status="used",
                has_warranty=False,
                used_by_email="buyer@example.com",
                used_team_id=903,
                used_at=now - timedelta(days=60),
            ))
            session.add(RedemptionRecord(
                email="buyer@example.com",
                code="CLOSED-KICK",
                team_id=903,
                account_id="account-903",
                redeemed_at=now - timedelta(days=60),
                status="expired",
                revoked_at=now - timedelta(days=30),
                revoke_reason="auto_usage_expired",
            ))
            session.add(Team(
                id=903,
                email="owner-903@example.com",
                access_token_encrypted="encrypted",
                account_id="account-903",
                team_name="Closed Kick Team",
                status="active",
                pool_type="normal",
            ))
            await session.commit()

            service = WarrantyService()
            stub = HistoryTeamStub()
            service.team_service = stub
            result = await service.kick_and_destroy_expired_warranty_code(session, "CLOSED-KICK")

            self.assertTrue(result["success"])
            self.assertEqual(result["category"], "expired")
            self.assertEqual(result["action"], "terminal_state_reconciled")
            self.assertTrue(result["destroyed"])
            self.assertEqual(stub.remove_calls, [])
            code = (await session.execute(
                select(RedemptionCode).where(RedemptionCode.code == "CLOSED-KICK")
            )).scalar_one()
            self.assertEqual(code.status, "destroyed")


if __name__ == "__main__":
    unittest.main()
