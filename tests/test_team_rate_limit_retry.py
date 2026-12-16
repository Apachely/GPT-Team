"""The retired hourly account-pause policy must not reappear."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import unittest

from app.db_migrations import _ensure_team_rate_limit_retry_schema
from app.services.team_seat_snapshot import BEIJING, persist, timestamp
from tests import test_team_seat_snapshot as fixtures


class RetiredRateLimitPolicyTests(unittest.TestCase):
    def test_compatible_schema_does_not_enroll_old_accounts(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE teams(id INTEGER PRIMARY KEY,status TEXT,redemption_enabled INTEGER)")
            db.execute("INSERT INTO teams VALUES(1,'error',0)")
            _ensure_team_rate_limit_retry_schema(db.cursor(), [])
            _ensure_team_rate_limit_retry_schema(db.cursor(), [])
            self.assertEqual(db.execute("SELECT status,redemption_enabled,redemption_retry_at FROM teams").fetchone(),
                             ("error", 0, None))

    def test_snapshot_429_backs_off_reader_without_closing_or_altering_account(self):
        fixture = fixtures.SeatSnapshotTests()
        fixture.setUp()
        try:
            db = fixture.db
            db.executescript("ALTER TABLE teams ADD COLUMN redemption_enabled INTEGER NOT NULL DEFAULT 1;"
                             "ALTER TABLE teams ADD COLUMN redemption_disabled_reason TEXT;")
            before = dict(db.execute("SELECT * FROM teams WHERE id=1").fetchone())
            now = datetime.now(BEIJING)
            self.assertEqual(persist(db, before, now, error_code="SEATS_HTTP_429", status="throttled"), "throttled")
            after = dict(db.execute("SELECT * FROM teams WHERE id=1").fetchone())
            for key in ("status", "redemption_enabled", "redemption_disabled_reason",
                        "identity_status", "identity_error", "reserved_members", "current_members"):
                self.assertEqual(after[key], before[key], key)
            self.assertGreater(timestamp(json.loads(after["remote_seat_capacity"])["_sync"]["next_attempt_at"]), now)
        finally:
            fixture.tearDown()

    def test_pause_and_hourly_retry_runtime_paths_are_removed(self):
        root = Path(__file__).resolve().parents[1]
        for file in ("app/main.py", "app/services/team_auto_sync.py", "app/services/team_live_sync.py",
                     "app/services/team_seat_snapshot.py", "app/services/team_rate_limit.py"):
            source = (root / file).read_text(encoding="utf-8")
            for removed in ("retry_rate_limited", "claim_retry", "pause_team", "_rate_limit_claim"):
                self.assertNotIn(removed, source, file)
