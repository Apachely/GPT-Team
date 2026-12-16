"""Legacy boolean migration keeps ordinary and terminated card history intact."""
import sqlite3
import unittest
from contextlib import closing

from app.db_migrations import _ensure_multi_account_warranty_schema


class LegacyMultiAccountSchemaTests(unittest.TestCase):
    def test_additive_migration_preserves_cards_and_history_and_is_repeatable(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE redemption_codes (
                    id INTEGER PRIMARY KEY, code TEXT UNIQUE, status TEXT,
                    reusable_by_seat BOOLEAN, created_at TEXT, valid_until_at TEXT
                );
                CREATE TABLE redemption_records (
                    id INTEGER PRIMARY KEY, code TEXT, email TEXT, status TEXT
                );
                INSERT INTO redemption_codes VALUES
                    (1,'SYNTHETIC-ORDINARY','unused',0,'2026-01-01','2026-02-01'),
                    (2,'SYNTHETIC-LEGACY','used',1,'2026-01-01','2026-02-01'),
                    (3,'SYNTHETIC-DESTROYED','destroyed',1,'2026-01-01','2026-02-01');
                INSERT INTO redemption_records VALUES
                    (1,'SYNTHETIC-LEGACY','old@example.com','active'),
                    (2,'SYNTHETIC-DESTROYED','history@example.com','revoked');
            """)
            cards_before = db.execute("SELECT * FROM redemption_codes ORDER BY id").fetchall()
            records_before = db.execute("SELECT * FROM redemption_records ORDER BY id").fetchall()
            changes = []
            _ensure_multi_account_warranty_schema(db.cursor(), changes)
            self.assertTrue(changes)
            self.assertEqual(db.execute("""SELECT id,code,status,reusable_by_seat,created_at,valid_until_at
                FROM redemption_codes ORDER BY id""").fetchall(), cards_before)
            self.assertEqual(db.execute("SELECT * FROM redemption_records ORDER BY id").fetchall(), records_before)
            self.assertEqual(db.execute("""SELECT redemption_policy,warranty_state,used_redemptions,
                max_redemptions,max_bindings,warranty_started_at,warranty_deadline FROM redemption_codes ORDER BY id""").fetchall(), [
                    ("standard", "inactive", 0, None, None, None, None),
                    ("multi_account", "migration_required", None, None, None, None, None),
                    ("multi_account", "migration_required", None, None, None, None, None),
                ])
            first_result = db.execute("SELECT * FROM redemption_codes ORDER BY id").fetchall()
            repeated_changes = []
            _ensure_multi_account_warranty_schema(db.cursor(), repeated_changes)
            self.assertEqual(repeated_changes, [])
            self.assertEqual(db.execute("SELECT * FROM redemption_codes ORDER BY id").fetchall(), first_result)
            self.assertEqual(db.execute("SELECT * FROM redemption_records ORDER BY id").fetchall(), records_before)
