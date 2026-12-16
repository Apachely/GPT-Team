import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
import app.register.models  # noqa: F401
from app.db_migrations import run_auto_migration, AGENT_LEVEL_PROGRESSION_MARKER
from app.models import Account, AgentOrder, AgentOrderItem, AgentWallet, CardProduct, Setting
from app.commerce_v3_migration import TABLES


class CommerceV3MigrationTests(unittest.TestCase):
    def test_additive_seed_keeps_old_distributors_money_and_orders_exactly(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "existing.db"
            engine = create_engine(f"sqlite:///{path}")
            Base.metadata.create_all(engine)
            with Session(engine) as db:
                db.add_all([
                    Account(id=i, agent_no=f"AG-TESTABC{i}", username=f"legacy{i}", email=f"legacy{i}@example.test",
                        password_hash="test", role="agent", status="active", distribution_enabled=i in (2, 3),
                        current_level_rank=2, total_consumption_amount=2400 if i == 2 else 0)
                    for i in (2, 3, 4)
                ])
                db.add(CardProduct(id=1, sku="old", name="old", standard_price=1200))
                db.flush()
                db.add_all([AgentWallet(agent_id=i, balance=50000 + i, frozen_amount=17) for i in (2, 3, 4)])
                order = AgentOrder(id=1, agent_id=2, status="partially_refunded", total_amount=2400,
                    refunded_amount=1200, fulfillment_status="fulfilled", idempotency_key="old")
                db.add(order)
                db.flush()
                db.add(AgentOrderItem(id=1, order_id=1, product_id=1, quantity=2, unit_price=1200,
                    line_total=2400, acquisition_price_snapshot=1000, pricing_snapshot_json='{"version":1}'))
                db.add_all([Setting(key="agent_platform_commission_bps", value="3"),
                    Setting(key="agent_customer_referral_reward_bps", value="0"),
                    Setting(key=AGENT_LEVEL_PROGRESSION_MARKER, value="true")])
                db.commit()
            engine.dispose()
            with closing(sqlite3.connect(path)) as db:
                for table in reversed(TABLES):
                    db.execute(f'DROP TABLE "{table}"')
                tables = ("agent_wallets", "wallet_ledgers", "agent_orders",
                    "agent_order_items", "agent_commission_ledgers", "card_products")
                before = {table: db.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in tables}
                account_fields = [row[1] for row in db.execute("PRAGMA table_info(accounts)") if row[1] != "current_level_rank"]
                account_query = 'SELECT ' + ','.join('"' + field + '"' for field in account_fields) + ' FROM accounts ORDER BY id'
                account_before = db.execute(account_query).fetchall()
                db.commit()
            with patch("app.db_migrations.get_db_path", return_value=path):
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                for table, rows in before.items():
                    self.assertEqual(db.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall(), rows, table)
                self.assertEqual(db.execute(account_query).fetchall(), account_before)
                self.assertEqual(db.execute("SELECT current_level_rank FROM accounts ORDER BY id").fetchall(), [(0,), (0,), (0,)])
                self.assertEqual(db.execute("SELECT account_id,active,can_delegate FROM distribution_grants ORDER BY account_id").fetchall(), [(2, 1, 0), (3, 1, 0)])
                self.assertEqual(db.execute("SELECT amount FROM qualified_consumption_ledgers ORDER BY id").fetchall(), [(2000,), (-1000,), (400,), (-200,)])
                self.assertEqual(db.execute("SELECT qualified_amount,grace_rank FROM commerce_memberships WHERE account_id=2").fetchone(), (1200, None))
                self.assertEqual(db.execute("SELECT value FROM settings WHERE key='agent_platform_commission_bps'").fetchone(), ("3",))
                self.assertEqual(db.execute("SELECT value FROM settings WHERE key='agent_customer_referral_reward_bps'").fetchone(), ("0",))
                once = {table: db.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in TABLES}
            with patch("app.db_migrations.get_db_path", return_value=path):
                run_auto_migration()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                for table, rows in once.items():
                    self.assertEqual(db.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall(), rows, table)
