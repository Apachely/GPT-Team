import sqlite3
import unittest
from contextlib import closing

from app.db_migrations import _ensure_pickup_price_schema


class PickupPriceMigrationTests(unittest.TestCase):
    def test_upgrade_rounds_once_and_keeps_old_orders_and_manual_prices(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE card_products (id INTEGER PRIMARY KEY, standard_price INTEGER);
                INSERT INTO card_products VALUES (1, 101), (2, 100), (3, 0);
                CREATE TABLE agent_order_items (
                    id INTEGER PRIMARY KEY, standard_price_snapshot INTEGER,
                    acquisition_price_snapshot INTEGER, unit_price INTEGER
                );
                INSERT INTO agent_order_items VALUES (1, 100, 90, 120);
            """)
            _ensure_pickup_price_schema(db.cursor())
            self.assertEqual(db.execute("SELECT pickup_price FROM card_products ORDER BY id").fetchall(), [(91,), (90,), (0,)])
            self.assertEqual(db.execute("SELECT standard_price_snapshot, acquisition_price_snapshot, unit_price, pickup_price_snapshot, agent_markup_amount, pricing_snapshot_json FROM agent_order_items").fetchone(), (100, 90, 120, None, None, None))
            db.execute("UPDATE card_products SET pickup_price=70 WHERE id=1")
            db.execute("UPDATE card_products SET pickup_price=NULL WHERE id=2")
            _ensure_pickup_price_schema(db.cursor())
            self.assertEqual(db.execute("SELECT pickup_price FROM card_products ORDER BY id").fetchall(), [(70,), (None,), (0,)])


if __name__ == "__main__":
    unittest.main()
