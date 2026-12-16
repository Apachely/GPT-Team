import sqlite3
import tempfile
import unittest
import app.register.models
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine

from app.models import AssetReservation
from app.db_migrations import _ensure_asset_reservation_history, run_auto_migration


OLD_RESERVATIONS = """
CREATE TABLE asset_reservations (
    id INTEGER NOT NULL PRIMARY KEY,
    asset_id INTEGER NOT NULL UNIQUE REFERENCES credential_assets(id) ON DELETE RESTRICT,
    redemption_code_id INTEGER NOT NULL UNIQUE REFERENCES redemption_codes(id) ON DELETE RESTRICT,
    order_id INTEGER REFERENCES agent_orders(id) ON DELETE SET NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'reserved',
    reserved_at DATETIME NOT NULL, expires_at DATETIME, released_at DATETIME,
    consumed_at DATETIME, release_reason VARCHAR(128),
    CONSTRAINT ck_asset_reservations_status CHECK (status IN ('reserved', 'released', 'consumed'))
)
"""


class JsonReservationMigrationTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript("""
            CREATE TABLE credential_assets (id INTEGER PRIMARY KEY);
            CREATE TABLE redemption_codes (id INTEGER PRIMARY KEY);
            CREATE TABLE agent_orders (id INTEGER PRIMARY KEY);
        """)
        self.connection.execute(OLD_RESERVATIONS)
        for name in ("credential_assets", "redemption_codes", "agent_orders"):
            self.connection.executemany(f"INSERT INTO {name} VALUES (?)", [(n,) for n in range(1, 10)])
        self.connection.executemany(
            "INSERT INTO asset_reservations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (11, 1, 1, 1, "released", "2026-09-01", "2026-10-01", "2026-09-02", None, "order_refunded"),
                (12, 2, 2, 2, "reserved", "2026-09-02", "2026-10-02", None, None, None),
                (13, 3, 3, 3, "consumed", "2026-09-03", "2026-10-03", None, "2026-09-04", None),
            ],
        )
        self.connection.execute("CREATE INDEX custom_reservation_order ON asset_reservations (order_id)")
        self.connection.executescript("""
            CREATE TABLE reservation_audit (reservation_id INTEGER, status TEXT);
            CREATE TRIGGER custom_reservation_audit AFTER INSERT ON asset_reservations
            BEGIN INSERT INTO reservation_audit VALUES (NEW.id, NEW.status); END;
        """)
        self.connection.commit()

    def tearDown(self):
        self.connection.close()

    def migrate(self):
        self.connection.execute("BEGIN IMMEDIATE")
        applied = []
        try:
            _ensure_asset_reservation_history(self.connection.cursor(), applied)
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise
        return applied

    def rows(self):
        return self.connection.execute("SELECT * FROM asset_reservations ORDER BY id").fetchall()

    def test_migration_preserves_all_history_and_repeated_startup_is_noop(self):
        before = self.rows()
        self.assertTrue(self.migrate())
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.migrate(), [])
        self.assertEqual(self.rows(), before)
        objects = dict(self.connection.execute(
            "SELECT name, type FROM sqlite_master WHERE name IN ('custom_reservation_order', 'custom_reservation_audit')"
        ))
        self.assertEqual(objects, {"custom_reservation_order": "index", "custom_reservation_audit": "trigger"})
        self.connection.execute(
            "INSERT INTO asset_reservations (asset_id, redemption_code_id, order_id, status, reserved_at) "
            "VALUES (1, 4, 4, 'reserved', '2026-09-05')"
        )
        self.assertEqual(self.connection.execute("SELECT status FROM reservation_audit").fetchall(), [("reserved",)])

    def test_released_asset_can_be_reused_but_live_consumed_and_code_stay_unique(self):
        self.migrate()
        self.connection.execute(
            "INSERT INTO asset_reservations (asset_id, redemption_code_id, reserved_at) VALUES (1, 4, '2026-09-05')"
        )
        for asset, code, status in ((1, 5, "reserved"), (2, 5, "reserved"), (3, 5, "reserved"), (4, 1, "released")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(
                    "INSERT INTO asset_reservations (asset_id, redemption_code_id, status, reserved_at) VALUES (?, ?, ?, '2026-09-05')",
                    (asset, code, status),
                )
        self.connection.commit()
        self.migrate()
        self.assertEqual(len(self.rows()), 4)

    def test_invalid_foreign_key_fails_atomically_without_removing_old_constraint(self):
        self.connection.execute("PRAGMA foreign_keys=OFF")
        self.connection.execute("UPDATE asset_reservations SET asset_id=999 WHERE id=11")
        self.connection.commit()
        self.connection.execute("PRAGMA foreign_keys=ON")
        before = self.rows()
        with self.assertRaises(sqlite3.IntegrityError):
            self.migrate()
        self.assertEqual(self.rows(), before)
        self.assertIsNone(self.connection.execute(
            "SELECT name FROM sqlite_master WHERE name='asset_reservations_history_new'"
        ).fetchone())
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                "INSERT INTO asset_reservations (asset_id, redemption_code_id, reserved_at) VALUES (2, 4, '2026-09-05')"
            )

    def test_unexpected_columns_or_incoming_references_are_not_discarded(self):
        self.connection.execute("ALTER TABLE asset_reservations ADD COLUMN custom_note TEXT")
        self.connection.commit()
        with self.assertRaisesRegex(RuntimeError, "columns"):
            self.migrate()
        self.connection.execute("ALTER TABLE asset_reservations DROP COLUMN custom_note")
        self.connection.execute("CREATE TABLE custom_reference (id INTEGER REFERENCES asset_reservations(id))")
        self.connection.commit()
        before = self.rows()
        with self.assertRaisesRegex(RuntimeError, "foreign key"):
            self.migrate()
        self.assertEqual(self.rows(), before)

    def test_real_startup_upgrades_existing_table_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            engine = create_engine(f"sqlite:///{path}")
            AssetReservation.metadata.create_all(engine)
            engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                db.execute("DROP TABLE asset_reservations")
                db.execute(OLD_RESERVATIONS)
                db.commit()
            with patch("app.db_migrations.get_db_path", return_value=path):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                indexes = {row[1]: row for row in db.execute("PRAGMA index_list(asset_reservations)")}
                self.assertEqual(indexes["uq_asset_reservations_active_asset"][2], 1)
                self.assertEqual(indexes["uq_asset_reservations_active_asset"][4], 1)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
