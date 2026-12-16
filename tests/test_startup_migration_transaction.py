"""Exercise the complete startup migration against an existing commerce DB."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
import app.models  # noqa: F401
import app.register.models  # noqa: F401
from app.db_migrations import run_auto_migration
from app.models import Account, AgentReferral, AgentWallet, DistributionGrant, Setting


class StartupMigrationTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "legacy-commerce.sqlite"
        engine = create_engine(f"sqlite:///{self.path}")
        try:
            Base.metadata.create_all(engine)
            with Session(engine) as session:
                session.add(Account(id=91, username="legacy-customer", email="legacy@example.test",
                                    password_hash="test-only", role="agent", status="active"))
                session.flush()
                session.add(AgentWallet(agent_id=91, balance=531, frozen_amount=17,
                                        cumulative_recharge=900, cumulative_spend=352))
                session.add(Setting(key="legacy-preserved-setting", value="unchanged"))
                session.commit()
        finally:
            engine.dispose()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("ALTER TABLE accounts DROP COLUMN distribution_enabled")
            connection.execute("ALTER TABLE agent_channel_profiles DROP COLUMN contact_confirmed_at")
            connection.execute("ALTER TABLE agent_channel_profiles DROP COLUMN contact_policy_version")
            connection.execute("DROP TABLE imported_cdks")
            connection.commit()

    def wallet_snapshot(self, connection):
        return connection.execute(
            "SELECT agent_id,balance,frozen_amount,cumulative_recharge,cumulative_spend FROM agent_wallets"
        ).fetchall()

    def test_existing_database_can_start_twice_without_nested_transaction_or_data_loss(self):
        with closing(sqlite3.connect(self.path)) as connection:
            before = self.wallet_snapshot(connection)
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
            # Even an ignored INSERT of the already present commission setting
            # starts a SQLite transaction. A second startup must work as well.
            run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(self.wallet_snapshot(connection), before)
            self.assertEqual(connection.execute(
                "SELECT value FROM settings WHERE key='legacy-preserved-setting'"
            ).fetchone(), ("unchanged",))
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM settings WHERE key='agent_platform_commission_bps'"
            ).fetchone(), (1,))
            self.assertEqual(connection.execute(
                "SELECT distribution_enabled FROM accounts WHERE id=91"
            ).fetchone(), (0,))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM imported_cdks").fetchone(), (0,))
            self.assertIn("contact_confirmed_at", {r[1] for r in connection.execute(
                "PRAGMA table_info(agent_channel_profiles)")})
            self.assertIn("contact_policy_version", {r[1] for r in connection.execute(
                "PRAGMA table_info(agent_channel_profiles)")})
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_later_migration_failure_rolls_back_early_alter_and_seed_together(self):
        with closing(sqlite3.connect(self.path)) as connection:
            before = self.wallet_snapshot(connection)
        with patch("app.db_migrations.get_db_path", return_value=self.path), patch(
            "app.db_migrations._ensure_agent_referral_parent_consistency",
            side_effect=RuntimeError("injected later migration failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected later migration failure"):
                run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}
            self.assertNotIn("distribution_enabled", columns)
            self.assertIsNone(connection.execute(
                "SELECT value FROM settings WHERE key='agent_platform_commission_bps'"
            ).fetchone())
            self.assertEqual(self.wallet_snapshot(connection), before)
        # The failed attempt must leave the database available for a clean retry.
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()

    def seed_legacy_parent(self):
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
        engine = create_engine(f"sqlite:///{self.path}")
        try:
            with Session(engine) as session:
                session.add_all([
                    Account(id=92, username="legacy-parent", email="parent@example.test",
                            password_hash="test-only", role="agent", status="active",
                            agent_no="AG-STARTUP92", distribution_enabled=True),
                    Account(id=93, username="fixture-admin", email="admin@example.test",
                            password_hash="test-only", role="super_admin", status="active"),
                ])
                session.flush()
                session.add(DistributionGrant(account_id=92, active=True, can_delegate=True))
                session.add(AgentReferral(agent_id=91, billing_parent_id=92, root_agent_id=92,
                                          depth=2, referral_code="STARTUP-REFERRAL"))
                session.commit()
        finally:
            engine.dispose()

    def test_legacy_parent_is_still_backfilled_before_explicit_platform_migration(self):
        self.seed_legacy_parent()
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT billing_parent_id FROM accounts WHERE id=91"
            ).fetchone(), (92,))

    def test_platform_migration_and_retirement_survive_two_complete_startups(self):
        from scripts.migrate_platform_distribution import migrate
        from scripts.retire_member_to_platform import migrate as retire
        self.seed_legacy_parent()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("UPDATE accounts SET billing_parent_id=92 WHERE id=91")
            connection.commit()
            before_wallet = self.wallet_snapshot(connection)
            before_referrals = connection.execute("SELECT * FROM agent_referrals").fetchall()
            migrate(connection, apply=True)
            result = retire(connection, "AG-STARTUP92", actor_id=93, apply=True)
            self.assertEqual(result["descendant_ids"], [91])
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
            run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT billing_parent_id FROM accounts WHERE id=91"
            ).fetchone(), (None,))
            self.assertEqual(connection.execute(
                "SELECT status FROM accounts WHERE id=92"
            ).fetchone(), ("deleted",))
            self.assertEqual(self.wallet_snapshot(connection), before_wallet)
            self.assertEqual(connection.execute("SELECT * FROM agent_referrals").fetchall(), before_referrals)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
