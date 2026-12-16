"""Real process termination before/after commit, followed by durable replay."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class CommerceCrashTests(unittest.TestCase):
    def test_process_termination_atomicity_and_event_replay(self):
        worker = Path(__file__).with_name("commerce_v3_crash_worker.py")
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "fixture.db"
            for action, expected in (("setup", 0), ("before_commit", 72), ("after_commit", 73), ("resume", 0)):
                child = subprocess.run([sys.executable, str(worker), str(database), action],
                    capture_output=True, timeout=90)
                self.assertEqual(child.returncode, expected, child.stderr.decode("utf-8", "replace"))
                with closing(sqlite3.connect(database)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    committed = action in ("after_commit", "resume")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_orders").fetchone()[0], int(committed))
                    self.assertEqual(db.execute("SELECT balance FROM agent_wallets WHERE agent_id=3").fetchone()[0],
                        1000 if committed else 2000)
                    self.assertEqual(db.execute("SELECT balance FROM agent_wallets WHERE agent_id=2").fetchone()[0],
                        50 if committed else 0)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM commerce_benefits").fetchone()[0], int(committed))
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM commerce_events WHERE kind='benefit_posted'").fetchone()[0],
                        int(committed))
