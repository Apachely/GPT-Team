import asyncio
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account, AgentOrder, AgentWallet, CardProduct, CustomerAccount, CustomerWallet,
    ImportedCdk, ManualInventoryItem, Team, WalletLedger,
)
from app.services.imported_cdk import ImportedCdkService
from app.utils.time_utils import get_now


class ImportedCdkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.temp_dir.name) / 'cdk.db'}", connect_args={"timeout": 15})
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        self.key_patch = patch("app.services.imported_cdk.settings", SimpleNamespace(effective_encryption_key="test-imported-cdk-key"))
        self.crypto_patch = patch("app.services.imported_cdk.encryption_service", SimpleNamespace(
            encrypt_token=lambda value: "encrypted:" + value,
            decrypt_token=lambda value: value.removeprefix("encrypted:"),
        ))
        self.key_patch.start()
        self.crypto_patch.start()
        self.service = ImportedCdkService()
        async with self.Session() as db:
            db.add_all([
                Account(id=1, username="issuer", email="issuer@example.test", password_hash="test", role="agent", status="active", distribution_enabled=True),
                Account(id=2, username="member", email="member@example.test", password_hash="test", role="agent", status="active", distribution_enabled=False),
                Account(id=3, username="other", email="other@example.test", password_hash="test", role="agent", status="active", distribution_enabled=True),
                AgentWallet(agent_id=1, balance=500), AgentWallet(agent_id=2, balance=0), AgentWallet(agent_id=3, balance=500),
                CustomerAccount(id=1, customer_id="customer-test", email="customer@example.test", status="active", billing_agent_id=1),
                CustomerWallet(customer_id=1, balance=0),
                CardProduct(id=1, sku="IMPORTED-CDK", name="Card", standard_price=100, pickup_price=90, status="active"),
            ])
            await db.flush()
            await db.execute(update(Account).where(Account.id == 2).values(billing_parent_id=1))
            await db.commit()

    async def asyncTearDown(self):
        self.crypto_patch.stop()
        self.key_patch.stop()
        await self.engine.dispose()
        self.temp_dir.cleanup()

    async def _import(self, codes=None, **kwargs):
        async with self.Session() as db:
            return await self.service.import_codes(db, owner_agent_id=kwargs.pop("owner_agent_id", 1),
                codes=codes or ["External-Abc-001"], purpose=kwargs.pop("purpose", "balance"),
                balance_amount=kwargs.pop("balance_amount", 100), idempotency_key=kwargs.pop("idempotency_key", "import-batch-001"), **kwargs)

    async def _redeem(self, code="External-Abc-001", *, kind="agent", recipient=2):
        async with self.Session() as db:
            return await self.service.redeem(db, code=code, redeemer_kind=kind, redeemer_id=recipient)

    async def test_import_is_unfunded_idempotent_case_sensitive_and_duplicates_are_atomic(self):
        first = await self._import([" External-Abc-001 ", "External-Abc-001", "external-abc-001"], sale_price_minor=1)
        self.assertTrue(first["success"], first)
        self.assertEqual(first["imported_count"], 2)
        self.assertEqual(first["duplicate_count"], 1)
        retry = await self._import(["External-Abc-001", "external-abc-001"], sale_price_minor=1)
        self.assertTrue(retry["idempotent"], retry)
        conflict = await self._import(["External-Abc-001", "External-Abc-002"], owner_agent_id=3, idempotency_key="other-owner-batch")
        self.assertEqual(conflict["error_code"], "CDK_ALREADY_REGISTERED")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(ImportedCdk.id))), 2)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 500)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_same_import_key_cannot_change_benefit(self):
        await self._import()
        changed = await self._import(balance_amount=101)
        self.assertEqual(changed["error_code"], "IDEMPOTENCY_CONFLICT")

    async def test_unrelated_accounts_cannot_redeem_and_no_funds_or_claim_change(self):
        await self._import()
        async with self.Session() as db:
            (await db.get(Account, 2)).billing_parent_id = 3
            (await db.get(CustomerAccount, 1)).billing_agent_id = 3
            await db.commit()
        for kind, recipient in (("agent", 2), ("customer", "customer-test")):
            result = await self._redeem(kind=kind, recipient=recipient)
            self.assertEqual(result["error_code"], "CDK_DOWNSTREAM_ONLY")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status)), "unused")
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 500)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_unprivileged_import_and_cross_owner_disable_are_rejected(self):
        denied = await self._import(owner_agent_id=2)
        self.assertEqual(denied["error_code"], "CDK_NOT_AUTHORIZED")
        imported = await self._import()
        async with self.Session() as db:
            disabled = await self.service.disable_code(db, owner_agent_id=3, cdk_id=imported["items"][0]["id"])
            self.assertEqual(disabled["error_code"], "CDK_NOT_FOUND")
            listing = await self.service.list_codes(db, owner_agent_id=3)
            self.assertEqual(listing["items"], [])
        redeemed = await self._redeem()
        self.assertTrue(redeemed["success"], redeemed)

    async def test_balance_redemption_is_equal_funded_transfer_and_keeps_relationship(self):
        await self._import(sale_price_minor=1)
        redeemed = await self._redeem()
        self.assertTrue(redeemed["success"], redeemed)
        self.assertEqual((redeemed["balance_amount"], redeemed["debit_amount"]), (100, 100))
        retry = await self._redeem()
        self.assertTrue(retry["idempotent"], retry)
        other = await self._redeem(recipient=3)
        self.assertEqual(other["error_code"], "CDK_UNAVAILABLE")
        async with self.Session() as db:
            balances = dict((await db.execute(select(AgentWallet.agent_id, AgentWallet.balance))).all())
            self.assertEqual(balances, {1: 400, 2: 100, 3: 500})
            self.assertEqual(await db.scalar(select(func.sum(WalletLedger.amount))), 0)
            self.assertEqual((await db.get(Account, 2)).billing_parent_id, 1)

    async def test_customer_redemption_is_funded_and_never_rebinds_seller(self):
        await self._import()
        redeemed = await self._redeem(kind="customer", recipient="customer-test")
        self.assertTrue(redeemed["success"], redeemed)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(CustomerWallet.balance)), 100)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 400)
            self.assertEqual((await db.get(CustomerAccount, 1)).billing_agent_id, 1)

    async def test_funded_credit_repays_debt_without_counting_recharge_growth(self):
        async with self.Session() as db:
            await db.execute(update(AgentWallet).where(AgentWallet.agent_id == 2).values(frozen_amount=60))
            await db.commit()
        await self._import()
        result = await self._redeem()
        self.assertTrue(result["success"], result)
        self.assertEqual((result["debit_amount"], result["credited_amount"], result["debt_offset_amount"]), (100, 40, 60))
        retry = await self._redeem()
        self.assertTrue(retry["idempotent"])
        self.assertEqual((retry["credited_amount"], retry["debt_offset_amount"]), (40, 60))
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 2))
            self.assertEqual((wallet.balance, wallet.frozen_amount, wallet.cumulative_recharge), (40, 0, 0))
            account = await db.get(Account, 2)
            self.assertEqual((account.total_recharge_amount, account.total_consumption_amount, account.current_level_rank), (0, 0, 0))
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 3)

    async def test_insufficient_funds_does_not_consume_code_and_can_retry_after_topup(self):
        await self._import(balance_amount=600)
        failed = await self._redeem()
        self.assertFalse(failed["success"], failed)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status)), "unused")
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)
            await db.execute(update(AgentWallet).where(AgentWallet.agent_id == 1).values(balance=600))
            await db.commit()
        successful = await self._redeem()
        self.assertTrue(successful["success"], successful)

    async def test_self_redemption_and_revoked_distributor_do_not_consume_code(self):
        await self._import()
        self.assertEqual((await self._redeem(recipient=1))["error_code"], "CDK_SELF_REDEMPTION")
        async with self.Session() as db:
            await db.execute(update(Account).where(Account.id == 1).values(distribution_enabled=False))
            await db.commit()
        self.assertEqual((await self._redeem())["error_code"], "CDK_NOT_AUTHORIZED")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status)), "unused")
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_disable_never_refunds_unfunded_import(self):
        imported = await self._import()
        async with self.Session() as db:
            disabled = await self.service.disable_code(db, owner_agent_id=1, cdk_id=imported["items"][0]["id"])
            self.assertTrue(disabled["success"], disabled)
        self.assertEqual((await self._redeem())["error_code"], "CDK_UNAVAILABLE")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 500)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_two_redeemers_only_one_can_credit(self):
        await self._import()
        results = await asyncio.gather(self._redeem(recipient=2), self._redeem(recipient=3))
        self.assertEqual(sum(bool(result["success"]) for result in results), 1, results)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 400)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 2)

    async def test_disable_and_redemption_race_has_one_terminal_result(self):
        imported = await self._import()
        async def disable():
            async with self.Session() as db:
                return await self.service.disable_code(db, owner_agent_id=1, cdk_id=imported["items"][0]["id"])
        results = await asyncio.gather(disable(), self._redeem())
        self.assertEqual(sum(bool(result["success"]) for result in results), 1, results)
        async with self.Session() as db:
            cdk = await db.scalar(select(ImportedCdk))
            self.assertIn(cdk.status, {"disabled", "redeemed"})
            expected_balance = 400 if cdk.status == "redeemed" else 500
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), expected_balance)

    async def test_expired_code_cannot_transfer_funds(self):
        await self._import(expires_at=get_now() + timedelta(days=1))
        async with self.Session() as db:
            await db.execute(update(ImportedCdk).values(expires_at=get_now() - timedelta(seconds=1)))
            await db.commit()
        self.assertEqual((await self._redeem())["error_code"], "CDK_UNAVAILABLE")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)
            listing = await self.service.list_codes(db, owner_agent_id=1, status="expired")
            self.assertEqual(listing["total"], 1)

    async def test_old_database_gets_import_table_once_without_rewriting_wallets(self):
        from app.db_migrations import AGENT_COMMERCE_TABLES, _ensure_agent_commerce_schema
        self.assertIn("imported_cdks", AGENT_COMMERCE_TABLES)
        old_path = Path(self.temp_dir.name) / "old-cdk.db"
        with closing(sqlite3.connect(Path(self.temp_dir.name) / "cdk.db")) as source:
            with closing(sqlite3.connect(old_path)) as db:
                source.backup(db)
                db.execute("DROP TABLE imported_cdks")
                wallets_before = db.execute("SELECT agent_id,balance,frozen_amount FROM agent_wallets ORDER BY agent_id").fetchall()
                _ensure_agent_commerce_schema(db, old_path)
                self.assertIn("debt_offset_amount", {row[1] for row in db.execute("PRAGMA table_info(imported_cdks)")})
                db.execute("""INSERT INTO imported_cdks
                    (owner_agent_id,code_hash,code_encrypted,import_batch_key,import_fingerprint,
                     purpose,balance_amount,quantity,status,created_at)
                    VALUES (1,'test-hash','encrypted:External-Abc-001','test-batch','test-fingerprint',
                            'balance',100,1,'unused','2026-09-14 00:00:00')""")
                db.commit()
                _ensure_agent_commerce_schema(db, old_path)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM imported_cdks").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT agent_id,balance,frozen_amount FROM agent_wallets ORDER BY agent_id").fetchall(), wallets_before)

    async def test_product_redemption_uses_pickup_price_and_links_delivery_to_redeemer(self):
        imported = await self._import(purpose="product", balance_amount=None, product_id=1, quantity=2, sale_price_minor=1)
        self.assertTrue(imported["success"], imported)
        result = await self._redeem()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["debit_amount"], 180)
        self.assertEqual(len(result["codes"]), 2)
        retry = await self._redeem()
        self.assertEqual(retry["order_id"], result["order_id"])
        self.assertEqual(retry["codes"], result["codes"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 1)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 320)
            self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 2)), 0)
            cdk = await db.scalar(select(ImportedCdk))
            self.assertEqual((cdk.redeemed_kind, cdk.redeemed_account_id), ("agent", "2"))

    async def test_product_failure_rolls_back_wallet_and_code_claim(self):
        await self._import(purpose="product", balance_amount=None, product_id=1)
        async with self.Session() as db:
            await db.execute(update(CardProduct).where(CardProduct.id == 1).values(status="inactive"))
            await db.commit()
        self.assertFalse((await self._redeem())["success"])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(ImportedCdk.status)), "unused")
            self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 0)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_unsupported_reservation_delivery_cannot_be_imported(self):
        for delivery_mode, delivery_type in (("json", "cdk"), ("invite", "manual_text")):
            with self.subTest(delivery_mode=delivery_mode, delivery_type=delivery_type):
                async with self.Session() as db:
                    await db.execute(update(CardProduct).where(CardProduct.id == 1).values(
                        sale_mode="reservation", delivery_mode=delivery_mode, delivery_type=delivery_type))
                    await db.commit()
                result = await self._import(purpose="product", balance_amount=None, product_id=1)
                self.assertEqual(result["error_code"], "UNSUPPORTED_RESERVATION_DELIVERY")
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(ImportedCdk.id))), 0)
            self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)

    async def test_product_config_change_is_rechecked_before_debit_and_code_consumption(self):
        imported = await self._import(purpose="product", balance_amount=None, product_id=1)
        self.assertTrue(imported["success"], imported)
        for delivery_mode, delivery_type in (("json", "cdk"), ("invite", "manual_file")):
            with self.subTest(delivery_mode=delivery_mode, delivery_type=delivery_type):
                async with self.Session() as db:
                    await db.execute(update(CardProduct).where(CardProduct.id == 1).values(
                        sale_mode="reservation", delivery_mode=delivery_mode, delivery_type=delivery_type))
                    await db.commit()
                rejected = await self._redeem()
                self.assertEqual(rejected["error_code"], "UNSUPPORTED_RESERVATION_DELIVERY")
                async with self.Session() as db:
                    row = await db.scalar(select(ImportedCdk))
                    self.assertEqual((row.status, row.debit_amount, row.order_id), ("unused", None, None))
                    self.assertEqual(await db.scalar(select(func.count(AgentOrder.id))), 0)
                    self.assertEqual(await db.scalar(select(func.count(WalletLedger.id))), 0)
                    self.assertEqual(await db.scalar(select(AgentWallet.balance).where(AgentWallet.agent_id == 1)), 500)
        async with self.Session() as db:
            await db.execute(update(CardProduct).where(CardProduct.id == 1).values(
                sale_mode="instant", delivery_mode="invite", delivery_type="cdk"))
            await db.commit()
        self.assertTrue((await self._redeem())["success"])

    async def test_distinct_codes_for_same_product_remain_distinct_sales(self):
        await self._import(["External-Abc-001", "External-Abc-002"], purpose="product", balance_amount=None, product_id=1)
        self.assertTrue((await self._redeem("External-Abc-001"))["success"])
        self.assertTrue((await self._redeem("External-Abc-002"))["success"])
        from app.routes.agent_portal import _commerce_order_rows
        async with self.Session() as db:
            rows, duplicate_count = await _commerce_order_rows(db, get_now() - timedelta(days=1), get_now() + timedelta(days=1), 1)
            self.assertEqual(len(rows), 2)
            self.assertEqual(duplicate_count, 0)

    async def test_manual_delivery_is_only_revealed_after_admin_delivery(self):
        async with self.Session() as db:
            await db.execute(update(CardProduct).where(CardProduct.id == 1).values(product_type="manual", fulfillment_mode="manual", delivery_type="manual_text"))
            db.add(ManualInventoryItem(product_id=1, payload_encrypted="encrypted:manual-payload", payload_kind="text", status="in_stock"))
            await db.commit()
        await self._import(purpose="product", balance_amount=None, product_id=1)
        result = await self._redeem()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["manual_delivery_items"], [])
        async with self.Session() as db:
            await db.execute(update(ManualInventoryItem).values(status="delivered", delivered_at=get_now()))
            await db.execute(update(AgentOrder).where(AgentOrder.id == result["order_id"]).values(fulfillment_status="fulfilled"))
            await db.commit()
        delivered = await self._redeem()
        self.assertEqual(delivered["manual_delivery_items"][0]["payload"], "manual-payload")
        self.assertEqual((await self._redeem(recipient=3))["error_code"], "CDK_UNAVAILABLE")

    async def test_reservation_retry_fetches_later_delivery_and_hides_refunded_codes(self):
        async with self.Session() as db:
            await db.execute(update(CardProduct).where(CardProduct.id == 1).values(sale_mode="reservation", fulfillment_mode="manual", fulfillment_trigger="admin_release"))
            db.add(Team(id=1, email="reservation@example.test", access_token_encrypted="unused", team_name="Reservation", current_members=0, reserved_members=0, max_members=6, status="active"))
            await db.commit()
        await self._import(purpose="product", balance_amount=None, product_id=1)
        result = await self._redeem()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["codes"], [])
        from app.services.agent_commerce import agent_commerce_service
        async with self.Session() as db:
            fulfilled = await agent_commerce_service.fulfill_preorder(db, order_id=result["order_id"], allow_manual=True)
            self.assertTrue(fulfilled["success"], fulfilled)
        later = await self._redeem()
        self.assertTrue(later["idempotent"])
        self.assertEqual(len(later["codes"]), 1)
        async with self.Session() as db:
            refunded = await agent_commerce_service.admin_refund_order(db, order_id=result["order_id"])
            self.assertTrue(refunded["success"], refunded)
        self.assertEqual((await self._redeem())["codes"], [])


if __name__ == "__main__":
    unittest.main()
