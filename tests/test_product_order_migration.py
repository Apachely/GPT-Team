import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from scripts.migrate_product_order_allocation import migrate_product


class ProductOrderMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "migration.db"
        self.connection = sqlite3.connect(self.db_path)
        self.connection.executescript(
            """
            CREATE TABLE card_products (
                id INTEGER PRIMARY KEY, name TEXT, seat_type TEXT,
                valid_hours_after_redeem INTEGER, delivery_delay_minutes INTEGER,
                seat_allocation_mode TEXT, updated_at TEXT
            );
            CREATE TABLE teams (
                id INTEGER PRIMARY KEY, pool_type TEXT, status TEXT, expires_at TEXT,
                warranty_seat_enabled INTEGER, max_members INTEGER,
                current_members INTEGER, reserved_members INTEGER
            );
            CREATE TABLE team_seat_pools (
                id INTEGER PRIMARY KEY, team_id INTEGER, seat_type TEXT, enabled INTEGER,
                manual_limit INTEGER, remote_member_count INTEGER, reserved_count INTEGER
            );
            CREATE TABLE agent_orders (id INTEGER PRIMARY KEY, created_at TEXT);
            CREATE TABLE agent_order_items (
                id INTEGER PRIMARY KEY, order_id INTEGER, product_id INTEGER,
                product_snapshot_json TEXT
            );
            CREATE TABLE redemption_codes (
                id INTEGER PRIMARY KEY, product_id INTEGER, status TEXT, created_at TEXT,
                expires_at TEXT, available_at TEXT, absolute_expires_at TEXT,
                valid_until_at TEXT, used_team_id INTEGER, used_at TEXT,
                seat_type TEXT, has_warranty INTEGER
            );
            CREATE TABLE agent_code_allocations (
                id INTEGER PRIMARY KEY, redemption_code_id INTEGER, agent_id INTEGER,
                order_item_id INTEGER, status TEXT, allocated_at TEXT
            );
            CREATE TABLE seat_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER, product_id INTEGER,
                agent_id INTEGER, order_item_id INTEGER, allocation_id INTEGER,
                redemption_code_id INTEGER, status TEXT, reserved_at TEXT,
                available_at TEXT, expires_at TEXT, redeemed_at TEXT, released_at TEXT,
                release_reason TEXT, seat_type TEXT
            );
            """
        )
        self.connection.execute(
            "INSERT INTO card_products VALUES (5, 'Premium product', 'premium', 720, 0, 'redeem', NULL)"
        )
        self.connection.execute(
            "INSERT INTO teams VALUES (1, 'normal', 'active', NULL, 0, 2, 2, 0)"
        )
        self.connection.execute(
            "INSERT INTO team_seat_pools VALUES (1, 1, 'premium', 1, 5, 1, 0)"
        )
        self.connection.execute("INSERT INTO agent_orders VALUES (1, '2026-09-03 10:00:00')")
        self.connection.execute(
            "INSERT INTO agent_order_items VALUES (1, 1, 5, ?)",
            (json.dumps({"seat_allocation_mode": "redeem"}),),
        )
        self.connection.executemany(
            "INSERT INTO redemption_codes VALUES (?, 5, ?, '2026-09-03 10:00:00', NULL, NULL, NULL, ?, ?, ?, 'premium', 0)",
            [
                (1, "unused", None, None, None),
                (2, "used", "2026-10-03 10:05:00", 1, "2026-09-03 10:05:00"),
            ],
        )
        self.connection.executemany(
            "INSERT INTO agent_code_allocations VALUES (?, ?, 9, 1, ?, '2026-09-03 10:00:00')",
            [(1, 1, "allocated"), (2, 2, "redeemed")],
        )
        self.connection.commit()

    def tearDown(self):
        self.connection.close()
        self.temp_dir.cleanup()

    def test_migrates_live_cards_and_inventory(self):
        result = migrate_product(
            self.connection,
            5,
            apply=True,
            now=datetime(2026, 9, 3, 11, 0, 0),
        )

        self.assertEqual(result["migrated_reserved"], 1)
        self.assertEqual(result["migrated_redeemed"], 1)
        self.assertEqual(
            self.connection.execute(
                "SELECT seat_allocation_mode FROM card_products WHERE id = 5"
            ).fetchone()[0],
            "order",
        )
        self.assertEqual(
            self.connection.execute(
                "SELECT reserved_count FROM team_seat_pools WHERE id = 1"
            ).fetchone()[0],
            1,
        )
        reservations = self.connection.execute(
            "SELECT status, expires_at FROM seat_reservations ORDER BY redemption_code_id"
        ).fetchall()
        self.assertEqual([row[0] for row in reservations], ["reserved", "redeemed"])
        self.assertTrue(all(row[1].startswith("2026-10-03 10:00:00") for row in reservations))
        used_card = self.connection.execute(
            "SELECT available_at, absolute_expires_at, valid_until_at FROM redemption_codes WHERE id = 2"
        ).fetchone()
        self.assertTrue(all(value.startswith("2026-09-03 10:00:00") or value.startswith("2026-10-03 10:00:00") for value in used_card))
        snapshot = json.loads(self.connection.execute(
            "SELECT product_snapshot_json FROM agent_order_items WHERE id = 1"
        ).fetchone()[0])
        self.assertEqual(snapshot["seat_allocation_mode"], "order")


if __name__ == "__main__":
    unittest.main()
