"""Invitation transactions against synthetic file-backed SQLite, with no I/O services."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Account, AgentApplication, AgentInviteCode, AgentInviteUse, AgentReferral, AgentWallet, Setting
import app.register.models  # Include referenced metadata without starting the application.
from app.services.agent_registration import InviteError, agent_registration_service as service


class InvitationIntegrityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "invitation.sqlite"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 20})
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add(AgentInviteCode(invite_type="admin", code_hash=service.invite_hash("TEST-INVITE"),
                                   max_uses=100, depth=1, status="active"))
            db.add(Setting(key="agent_referral_max_depth", value="3"))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    async def register(self, suffix):
        async with self.Session() as db:
            return await service.reserve_and_create_application(
                db, invite_code="TEST-INVITE", username=f"agent-{suffix}",
                email=f"agent-{suffix}@example.test", password_hash="unused-test-hash",
            )

    async def review(self, application_id, approved):
        async with self.Session() as db:
            if approved:
                return await service.approve_application(db, application_id, note="approved test")
            return await service.reject_application(db, application_id, "rejected test")

    async def test_competing_reviews_commit_one_coherent_outcome(self):
        account, application = await self.register("review")
        results = await asyncio.gather(self.review(application.id, True), self.review(application.id, False), return_exceptions=True)
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)
        self.assertEqual(sum(isinstance(r, InviteError) for r in results), 1, results)
        async with self.Session() as db:
            app = await db.get(AgentApplication, application.id)
            acc = await db.get(Account, account.id)
            invite = await db.get(AgentInviteCode, 1)
            usage = await db.scalar(select(AgentInviteUse).where(AgentInviteUse.application_id == application.id))
            wallets = await db.scalar(select(func.count(AgentWallet.id)).where(AgentWallet.agent_id == account.id))
            refs = await db.scalar(select(func.count(AgentReferral.id)).where(AgentReferral.agent_id == account.id))
            approved = app.status == "approved"
            self.assertEqual(acc.status, "active" if approved else "disabled")
            self.assertEqual(usage.status, "consumed" if approved else "released")
            self.assertEqual((invite.reserved_uses, invite.consumed_uses), (0, int(approved)))
            self.assertEqual((wallets, refs), (int(approved), int(approved)))
            self.assertEqual(app.review_note, "approved test" if approved else "rejected test")

    async def test_parallel_reservations_never_lose_counts(self):
        results = await asyncio.gather(*(self.register(f"concurrent-{i}") for i in range(4)))
        self.assertEqual(len(results), 4)
        async with self.Session() as db:
            invite = await db.get(AgentInviteCode, 1)
            uses = await db.scalar(select(func.count(AgentInviteUse.id)).where(AgentInviteUse.status == "reserved"))
            self.assertEqual((invite.reserved_uses, uses), (4, 4))
        await asyncio.gather(*(self.review(app.id, i % 2 == 0) for i, (_, app) in enumerate(results)))
        async with self.Session() as db:
            invite = await db.get(AgentInviteCode, 1)
            self.assertEqual((invite.reserved_uses, invite.consumed_uses), (0, 2))

    async def test_finite_code_admits_only_available_capacity(self):
        async with self.Session() as db:
            invite = await db.get(AgentInviteCode, 1)
            invite.max_uses = 1
            await db.commit()
        results = await asyncio.gather(self.register("finite-a"), self.register("finite-b"), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, InviteError) for r in results), 1, results)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 1)
            invite = await db.get(AgentInviteCode, 1)
            self.assertEqual(invite.reserved_uses, 1)

    async def test_failed_provisioning_rolls_back_review_and_counters(self):
        account, application = await self.register("rollback")
        with patch.object(type(service), "provision_account", side_effect=InviteError("test provisioning failure")):
            with self.assertRaises(InviteError):
                await self.review(application.id, True)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentApplication, application.id)).status, "pending")
            self.assertEqual((await db.get(Account, account.id)).status, "pending")
            invite = await db.get(AgentInviteCode, 1)
            self.assertEqual((invite.reserved_uses, invite.consumed_uses), (1, 0))
            self.assertEqual(await db.scalar(select(AgentInviteUse.status)), "reserved")

    async def test_missing_reservation_rejects_without_committing_review(self):
        _, application = await self.register("missing-use")
        async with self.Session() as db:
            usage = await db.scalar(select(AgentInviteUse))
            usage.status = "released"
            await db.commit()
        with self.assertRaises(InviteError):
            await self.review(application.id, False)
        async with self.Session() as db:
            self.assertEqual((await db.get(AgentApplication, application.id)).status, "pending")
            self.assertEqual((await db.get(AgentInviteCode, 1)).reserved_uses, 1)

    async def test_creation_uses_live_parent_chain_and_shared_switch(self):
        async with self.Session() as db:
            for i in range(1, 4):
                db.add(Account(id=i, username=f"level-{i}", email=f"level-{i}@example.test", role="agent",
                               password_hash="unused", status="active", billing_parent_id=i - 1 if i > 1 else None))
            await db.commit()
            self.assertEqual(await service.child_relationship(db, 2), (2, 3, 1))
            self.assertTrue((await service.invite_creation_policy(db, 2))["can_create"])
            denied = await service.invite_creation_policy(db, 3)
            self.assertFalse(denied["can_create"])
            self.assertIn("没有权限创建邀请码", denied["reason"])
            # No Referral rows are required to calculate the actual account depth.
            with self.assertRaises(InviteError):
                await service.child_relationship(db, 3)
            db.add(Setting(key="agent_invite_creation_enabled", value="false"))
            await db.commit()
        async with self.Session() as db:
            self.assertFalse((await service.invite_creation_policy(db, 1))["can_create"])
            # The creation switch deliberately does not revoke valid existing codes.
            self.assertIsNotNone(await service.validate_invite(db, "TEST-INVITE"))

    async def test_manual_provisioning_writes_matching_wallet_and_referral(self):
        async with self.Session() as db:
            parent = Account(username="parent", email="parent@example.test", role="agent", status="active", password_hash="unused")
            child = Account(username="child", email="child@example.test", role="agent", status="active", password_hash="unused")
            db.add_all([parent, child])
            await db.flush()
            relation = await service.child_relationship(db, parent.id)
            await service.provision_account(db, child, relation)
            await db.commit()
            referral = await db.scalar(select(AgentReferral).where(AgentReferral.agent_id == child.id))
            self.assertEqual((child.billing_parent_id, referral.billing_parent_id, referral.root_agent_id, referral.depth),
                             (parent.id, parent.id, parent.id, 2))
            self.assertIsNotNone(await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == child.id)))

    async def test_existing_invite_tracks_reparenting_without_trusting_old_snapshot(self):
        async with self.Session() as db:
            root = Account(username="root", email="root@example.test", role="agent", status="active", password_hash="unused")
            owner = Account(username="owner", email="owner@example.test", role="agent", status="active", password_hash="unused")
            db.add_all([root, owner])
            await db.flush()
            invite = AgentInviteCode(invite_type="agent", agent_id=owner.id, root_agent_id=owner.id,
                                     depth=2, max_uses=10, status="active", code_hash=service.invite_hash("REPARENT"))
            db.add(invite)
            owner.billing_parent_id = root.id
            await db.commit()
            self.assertEqual(await service._validate_referral_relationship(db, invite), (owner.id, 3, root.id))
            invite.depth = 5
            owner.billing_parent_id = None
            await db.commit()
            self.assertIsNotNone(await service.validate_invite(db, "REPARENT"))
            self.assertEqual(await service._validate_referral_relationship(db, invite), (owner.id, 2, owner.id))
            # Current depth and cycles remain decisive even when the old snapshot looks valid.
            owner.billing_parent_id = root.id
            root.billing_parent_id = owner.id
            await db.commit()
            with self.assertRaises(InviteError):
                await service.validate_invite(db, "REPARENT")
            root.billing_parent_id = None
            owner.status = "disabled"
            await db.commit()
            with self.assertRaisesRegex(InviteError, "邀请人不可用"):
                await service.validate_invite(db, "REPARENT")


if __name__ == "__main__":
    unittest.main()
