import sqlite3
import unittest

from app.services.retired_data import inspect_deleted, purge_deleted


class RetiredDataTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE teams(id INTEGER PRIMARY KEY,status TEXT,current_members INT,reserved_members INT);
            CREATE TABLE team_accounts(id INTEGER PRIMARY KEY,team_id INT REFERENCES teams(id) ON DELETE CASCADE);
            CREATE TABLE team_seat_pools(id INTEGER PRIMARY KEY,team_id INT REFERENCES teams(id) ON DELETE CASCADE,
                reserved_count INT,remote_member_count INT);
            CREATE TABLE orders(id INTEGER PRIMARY KEY,team_id INT REFERENCES teams(id) ON DELETE CASCADE,amount INT);
            CREATE TABLE operation_logs(id INTEGER PRIMARY KEY,created_at TEXT,request_id TEXT,source TEXT,
                actor_type TEXT,actor_id TEXT,actor_name TEXT,auth_method TEXT,action TEXT,category TEXT,
                target_type TEXT,target_id TEXT,result TEXT,message TEXT,details_json TEXT);
            INSERT INTO teams VALUES(1,'deleted',0,0),(2,'active',0,0),(3,'deleted',0,0),(4,'deleted',0,0);
            INSERT INTO team_accounts VALUES(1,1);
            INSERT INTO team_seat_pools VALUES(1,1,0,0);
            INSERT INTO orders VALUES(1,3,12345);
        """)

    def tearDown(self):
        self.db.close()

    def test_unused_deleted_team_is_hard_deleted_with_audit_and_no_order_change(self):
        plan = inspect_deleted(self.db, "teams", 1)
        self.assertTrue(plan["eligible"])
        result = purge_deleted(self.db, "teams", 1, plan["fingerprint"], actor="test")
        self.assertTrue(result["deleted"])
        self.assertIsNone(self.db.execute("SELECT 1 FROM teams WHERE id=1").fetchone())
        self.assertEqual(self.db.execute("SELECT amount FROM orders").fetchone()[0], 12345)
        self.assertEqual(self.db.execute("SELECT count(*) FROM operation_logs").fetchone()[0], 1)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_active_referenced_and_highest_ids_are_not_purgeable(self):
        for row_id in (2, 3, 4):
            plan = inspect_deleted(self.db, "teams", row_id)
            self.assertFalse(plan["eligible"])
            with self.assertRaises(ValueError):
                purge_deleted(self.db, "teams", row_id, plan["fingerprint"], actor="test")
        self.assertEqual(self.db.execute("SELECT count(*) FROM teams").fetchone()[0], 4)

    def test_new_reference_after_preview_is_blocked_even_with_cascade(self):
        plan = inspect_deleted(self.db, "teams", 1)
        self.db.execute("INSERT INTO orders VALUES(2,1,100)")
        self.db.commit()
        with self.assertRaises(ValueError):
            purge_deleted(self.db, "teams", 1, plan["fingerprint"], actor="test")
        self.assertEqual(self.db.execute("SELECT count(*) FROM teams").fetchone()[0], 4)
        self.assertEqual(self.db.execute("SELECT count(*) FROM orders").fetchone()[0], 2)

    def test_undeclared_reference_and_audit_failure_are_safe(self):
        plan = inspect_deleted(self.db, "teams", 1)
        self.db.executescript("CREATE TABLE future_jobs(id INTEGER PRIMARY KEY,target_team_id INT);"
                             "INSERT INTO future_jobs VALUES(1,1);")
        self.assertFalse(inspect_deleted(self.db, "teams", 1)["eligible"])
        self.db.executescript("DELETE FROM future_jobs; DROP TABLE operation_logs;")
        with self.assertRaises(sqlite3.OperationalError):
            purge_deleted(self.db, "teams", 1, plan["fingerprint"], actor="test")
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM teams WHERE id=1").fetchone())
        self.assertEqual(self.db.execute("SELECT count(*) FROM team_accounts").fetchone()[0], 1)
