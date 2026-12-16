"""Rehearse additive payment upgrades on a populated, synthetic old database."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app.database import Base
from app.db_migrations import run_auto_migration
from app.models import Account, AgentWallet
import app.register.models


class EpayMigrationTests(unittest.TestCase):
    def test_populated_old_payment_table_upgrades_twice_without_changing_finances(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "old-payments.sqlite"
            engine = create_engine(f"sqlite:///{path}")
            try:
                Base.metadata.create_all(engine)
                with Session(engine) as db:
                    db.add(Account(id=1, username="legacy-qa", email="legacy-qa@example.test",
                                   password_hash="unused", role="agent", status="active"))
                    db.flush()
                    db.add(AgentWallet(agent_id=1, balance=1234))
                    db.commit()
            finally:
                engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                db.execute("DROP TABLE epay_recharge_orders")
                db.execute("""CREATE TABLE epay_recharge_orders (
                    id INTEGER PRIMARY KEY, order_no VARCHAR(64) UNIQUE,
                    agent_id INTEGER REFERENCES accounts(id), amount_minor INTEGER,
                    payment_type VARCHAR(32), status VARCHAR(16), gateway_trade_no VARCHAR(128),
                    callback_count INTEGER, last_callback_status VARCHAR(32),
                    last_callback_at DATETIME, callback_payload_hash VARCHAR(64),
                    paid_at DATETIME, failure_reason VARCHAR(255),
                    created_at DATETIME, updated_at DATETIME)""")
                db.execute("""INSERT INTO epay_recharge_orders
                    (id,order_no,agent_id,amount_minor,payment_type,status,gateway_trade_no,callback_count,created_at)
                    VALUES(1,'QA-OLD-PAID',1,1234,'alipay','paid','QA-OLD-TRADE',2,'2026-09-01 00:00:00')""")
                db.commit()
                before = db.execute("SELECT * FROM agent_wallets").fetchall()
                old = db.execute("SELECT id,order_no,amount_minor,status,gateway_trade_no,callback_count FROM epay_recharge_orders").fetchall()
            with patch("app.db_migrations.get_db_path", return_value=path):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT * FROM agent_wallets").fetchall(), before)
                self.assertEqual(db.execute("SELECT id,order_no,amount_minor,status,gateway_trade_no,callback_count FROM epay_recharge_orders").fetchall(), old)
                self.assertEqual(db.execute("SELECT payment_amount_minor,fee_amount_minor,debt_offset_minor,request_key,expires_at FROM epay_recharge_orders").fetchone(),
                                 (1234, 0, 0, None, None))
                indexes = {row[1] for row in db.execute("PRAGMA index_list(epay_recharge_orders)")}
                self.assertIn("idx_epay_recharge_orders_gateway_trade", indexes)
                self.assertIn("idx_epay_recharge_orders_agent_request", indexes)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
