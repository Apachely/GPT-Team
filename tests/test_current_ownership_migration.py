import sqlite3
import unittest
from app.db_migrations import _ensure_customer_billing_agent_consistency


class CurrentOwnershipMigrationTests(unittest.TestCase):
    def test_historical_card_backfill_never_recreates_current_platform_ownership(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE customer_accounts(customer_id TEXT,billing_agent_id INTEGER);
                CREATE TABLE agent_cdks(id INTEGER,generated_by_agent_id INTEGER,recipient_type TEXT,
                    recipient_account_id TEXT,status TEXT,redeemed_account_id TEXT,redeemed_at TEXT);
                INSERT INTO customer_accounts VALUES('fixture',NULL);
                INSERT INTO agent_cdks VALUES(1,7,'customer','fixture','redeemed','fixture','2026-01-01');
            """)
            _ensure_customer_billing_agent_consistency(db.cursor(), [])
            self.assertEqual(db.execute("SELECT billing_agent_id FROM customer_accounts").fetchone(), (7,))
            db.executescript("""
                INSERT INTO settings VALUES('commerce_platform_distribution_v1','done');
                UPDATE customer_accounts SET billing_agent_id=NULL;
            """)
            for _ in range(2):
                _ensure_customer_billing_agent_consistency(db.cursor(), [])
            self.assertEqual(db.execute("SELECT billing_agent_id FROM customer_accounts").fetchone(), (None,))
