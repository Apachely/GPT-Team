import sqlite3
import unittest

from app.db_migrations import _migrate_agent_fixed_pricing


class PricingPreservationTests(unittest.TestCase):
    def test_all_legacy_price_values_survive_first_and_repeated_migration(self):
        with sqlite3.connect(':memory:') as connection:
            connection.executescript('''
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, description TEXT, created_at TEXT, updated_at TEXT);
                CREATE TABLE agent_price_policies (id INTEGER PRIMARY KEY, mode TEXT, value INTEGER, percent INTEGER, fixed INTEGER, max_markup_bps INTEGER);
                CREATE TABLE agent_price_policy_items (id INTEGER PRIMARY KEY, mode TEXT, value INTEGER, percent INTEGER, fixed INTEGER);
                CREATE TABLE product_level_prices (id INTEGER PRIMARY KEY, price INTEGER);
                CREATE TABLE card_products (id INTEGER PRIMARY KEY, max_markup_bps INTEGER);
                INSERT INTO settings VALUES ('agent_max_markup_bps', '1750', 'existing', 'old', 'old');
                INSERT INTO settings VALUES ('agent_referral_max_depth', '5', 'existing', 'old', 'old');
                INSERT INTO agent_price_policies VALUES (1, 'percent', 1000, 1000, NULL, 1750), (2, 'fixed', 123, NULL, 123, 1500);
                INSERT INTO agent_price_policy_items VALUES (1, 'percent', 800, 800, NULL), (2, 'fixed_markup', 100, NULL, 100);
                INSERT INTO product_level_prices VALUES (1, 800), (2, 500);
                INSERT INTO card_products VALUES (1, 1750), (2, 2500);
            ''')
            tables = ['agent_price_policies', 'agent_price_policy_items', 'product_level_prices', 'card_products']
            before = {table: connection.execute(f'SELECT * FROM {table} ORDER BY id').fetchall() for table in tables}
            for _ in range(2):
                _migrate_agent_fixed_pricing(connection.cursor(), [])
                for table in tables:
                    self.assertEqual(connection.execute(f'SELECT * FROM {table} ORDER BY id').fetchall(), before[table])
                self.assertEqual(connection.execute("SELECT value, updated_at FROM settings WHERE key='agent_max_markup_bps'").fetchone(), ('1750', 'old'))
                self.assertEqual(connection.execute("SELECT value FROM settings WHERE key='agent_referral_max_depth'").fetchone(), ('5',))
            self.assertEqual(connection.execute("SELECT value FROM settings WHERE key='agent_fixed_pricing_v3_migrated'").fetchone(), ('true',))
