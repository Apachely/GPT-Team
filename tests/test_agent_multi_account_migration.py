"""Add agent policy fields without reinterpreting products or prior purchases."""

import sqlite3
import unittest
from contextlib import closing

from app.db_migrations import _ensure_multi_account_warranty_schema


class AgentMultiAccountMigrationTests(unittest.TestCase):
    def test_existing_products_orders_and_wallets_survive_repeatable_policy_migration(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE card_products (
                    id INTEGER PRIMARY KEY, sku TEXT UNIQUE, name TEXT,
                    has_warranty BOOLEAN, warranty_hours INTEGER,
                    valid_hours_after_redeem INTEGER, first_redeem_days INTEGER,
                    delivery_mode TEXT, seat_allocation_mode TEXT,
                    standard_price INTEGER, seat_type TEXT
                );
                INSERT INTO card_products VALUES
                    (1,'NORMAL','Normal card',0,NULL,720,30,'invite','redeem',100,'standard'),
                    (13,'FIVE-REPLACEMENTS','Five replacements 72h',1,72,72,30,'invite','redeem',500,'premium'),
                    (20,'JSON','Credential card',1,24,24,30,'json','order',300,'standard');
                CREATE TABLE redemption_codes (
                    id INTEGER PRIMARY KEY, code TEXT UNIQUE, status TEXT,
                    product_id INTEGER, reusable_by_seat BOOLEAN
                );
                INSERT INTO redemption_codes VALUES
                    (1,'OLD-AGENT-UNUSED','unused',13,0),
                    (2,'OLD-AGENT-USED','used',13,0);
                CREATE TABLE agent_order_items (id INTEGER PRIMARY KEY, product_snapshot_json TEXT);
                INSERT INTO agent_order_items VALUES
                    (1,'{"sku":"FIVE-REPLACEMENTS","has_warranty":true,"warranty_hours":72}');
                CREATE TABLE agent_wallets (agent_id INTEGER PRIMARY KEY, balance INTEGER);
                INSERT INTO agent_wallets VALUES (2,9400);
            """)
            product_columns = [row[1] for row in db.execute("PRAGMA table_info(card_products)")]
            original_products = db.execute("SELECT * FROM card_products ORDER BY id").fetchall()
            original_orders = db.execute("SELECT * FROM agent_order_items").fetchall()
            original_wallets = db.execute("SELECT * FROM agent_wallets").fetchall()
            changes = []
            _ensure_multi_account_warranty_schema(db.cursor(), changes)
            self.assertTrue(changes)
            self.assertEqual(db.execute(
                "SELECT " + ",".join(product_columns) + " FROM card_products ORDER BY id"
            ).fetchall(), original_products)
            self.assertEqual(db.execute("""SELECT redemption_policy,max_redemptions,max_bindings,
                warranty_start_mode,warranty_duration_hours,activation_window_hours
                FROM card_products ORDER BY id""").fetchall(), [
                    ("standard", None, None, None, None, None),
                    ("standard", None, None, None, None, None),
                    ("standard", None, None, None, None, None),
                ])
            self.assertEqual(db.execute("SELECT code,status,redemption_policy FROM redemption_codes ORDER BY id").fetchall(), [
                ("OLD-AGENT-UNUSED", "unused", "standard"),
                ("OLD-AGENT-USED", "used", "standard"),
            ])
            db.execute("""UPDATE card_products SET redemption_policy='multi_account',
                max_redemptions=5,max_bindings=1,warranty_start_mode='first_success',
                warranty_duration_hours=72,activation_window_hours=720 WHERE id=13""")
            configured_products = db.execute("SELECT * FROM card_products ORDER BY id").fetchall()
            configured_codes = db.execute("SELECT * FROM redemption_codes ORDER BY id").fetchall()
            repeated_changes = []
            _ensure_multi_account_warranty_schema(db.cursor(), repeated_changes)
            self.assertEqual(repeated_changes, [])
            self.assertEqual(db.execute("SELECT * FROM card_products ORDER BY id").fetchall(), configured_products)
            self.assertEqual(db.execute("SELECT * FROM redemption_codes ORDER BY id").fetchall(), configured_codes)
            self.assertEqual(db.execute("SELECT * FROM agent_order_items").fetchall(), original_orders)
            self.assertEqual(db.execute("SELECT * FROM agent_wallets").fetchall(), original_wallets)

    def test_product_upgrade_is_independent_of_redemption_table_and_defaults_future_legacy_inserts(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE card_products (id INTEGER PRIMARY KEY, name TEXT);
                INSERT INTO card_products VALUES (1,'Existing product');
            """)
            _ensure_multi_account_warranty_schema(db.cursor(), [])
            db.execute("INSERT INTO card_products (id,name) VALUES (2,'Legacy writer product')")
            self.assertEqual(db.execute("SELECT id,name,redemption_policy FROM card_products ORDER BY id").fetchall(), [
                (1, "Existing product", "standard"),
                (2, "Legacy writer product", "standard"),
            ])
            changes = []
            _ensure_multi_account_warranty_schema(db.cursor(), changes)
            self.assertEqual(changes, [])
