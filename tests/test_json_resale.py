"""Refund/resale regressions using real transactions and disposable SQLite data."""
import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from sqlalchemy import event, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Account, AgentCodeAllocation, AgentOrder, AgentOrderItem, AgentWallet,
    AssetReservation, CardProduct, CredentialAsset, CredentialDeliveryRecord,
    RedemptionCode, WalletLedger,
)
from app.services.agent_commerce import AgentCommerceService
from app.services.encryption import encryption_service
from app.services.json_delivery import JsonDeliveryError, json_delivery_service
from app.services.redemption import RedemptionService
from app.utils.time_utils import get_now


class JsonResaleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "resale.sqlite3"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.db_path}", connect_args={"timeout": 30},
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        self.service = AgentCommerceService(hmac_secret=b"resale-test-only-secret")
        async with self.Session() as db:
            db.add_all([
                Account(id=n, username=f"buyer-{n}", email=f"buyer-{n}@example.test",
                        password_hash="test-only", role="agent", status="active")
                for n in (1, 2)
            ])
            db.add(CardProduct(id=1, sku="JSON-RESALE", name="JSON resale test", standard_price=100,
                               delivery_mode="json", status="active", validity_days=30,
                               valid_hours_after_redeem=720))
            await db.flush()
            db.add_all([AgentWallet(agent_id=n, balance=10000) for n in (1, 2)])
            db.add(CredentialAsset(
                id=1, asset_uuid="resale-asset", email_normalized="stock@example.test",
                payload_encrypted=encryption_service.encrypt_token('{"email":"stock@example.test","access_token":"fixture-resale-token"}'),
                payload_fingerprint="resale-payload", status="ready", seat_type="standard",
            ))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    async def purchase(self, key, *, buyer=1, quantity=1):
        async with self.Session() as db:
            return await self.service.purchase_and_generate_codes(
                db, agent_id=buyer, product_id=1, quantity=quantity, idempotency_key=key,
            )

    async def refund(self, order_id):
        async with self.Session() as db:
            return await self.service.admin_refund_order(db, order_id=order_id)

    async def balances(self):
        async with self.Session() as db:
            return dict((await db.execute(select(AgentWallet.agent_id, AgentWallet.balance))).all())

    async def reserve_code(self, value):
        async with self.Session() as db:
            code = RedemptionCode(code=value, status="unused", delivery_mode_snapshot="json")
            db.add(code)
            await db.flush()
            reservation = await json_delivery_service.reserve_asset(db, code)
            await db.commit()
            return code.id, reservation.id

    async def test_refund_resale_preserves_history_balance_and_new_delivery(self):
        first = await self.purchase("first")
        self.assertTrue(first["success"], first)
        refunded = await self.refund(first["order"].id)
        self.assertTrue(refunded["success"], refunded)
        second = await self.purchase("second", buyer=2)
        self.assertTrue(second["success"], second)
        self.assertNotEqual(first["codes"], second["codes"])
        self.assertEqual(await self.balances(), {1: 10000, 2: 9900})
        async with self.Session() as db:
            rows = list((await db.scalars(select(AssetReservation).order_by(AssetReservation.id))).all())
            self.assertEqual([r.status for r in rows], ["released", "reserved"])
            self.assertEqual([r.asset_id for r in rows], [1, 1])
            self.assertEqual([r.order_id for r in rows], [first["order"].id, second["order"].id])
            self.assertEqual(rows[0].release_reason, "order_refunded")
            self.assertIsNotNone(rows[0].released_at)
            old = await RedemptionService().validate_code(first["codes"][0], db)
            self.assertFalse(old["valid"])
            new_code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == second["codes"][0]))
            delivered = await json_delivery_service.prepare_delivery(db, new_code, order_id=second["order"].id)
            token = delivered["token"]
            await db.commit()
        async with self.Session() as db:
            record, payload = await json_delivery_service.consume_download(db, token)
            self.assertEqual(record.asset_id, 1)
            self.assertEqual(payload, {"email": "stock@example.test", "access_token": "fixture-resale-token"})
        failed = await self.purchase("cannot-resell-delivered")
        self.assertFalse(failed["success"])
        self.assertFalse((await self.refund(second["order"].id))["success"])
        self.assertEqual(await self.balances(), {1: 10000, 2: 9900})

    async def test_repeated_refund_does_not_release_the_new_order(self):
        first = await self.purchase("first")
        await self.refund(first["order"].id)
        second = await self.purchase("second")
        self.assertTrue(second["success"], second)
        again = await self.refund(first["order"].id)
        self.assertTrue(again["success"], again)
        self.assertTrue(again["idempotent"])
        self.assertEqual(await self.balances(), {1: 9900, 2: 10000})
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, 1)
            self.assertEqual(asset.status, "reserved")
            self.assertEqual(asset.reserved_order_id, second["order"].id)
            self.assertEqual(await db.scalar(select(func.count()).select_from(WalletLedger).where(
                WalletLedger.ledger_type == "refund",
            )), 1)

    async def test_multiple_refund_resale_cycles_and_purchase_idempotency(self):
        for n in range(4):
            result = await self.purchase(f"cycle-{n}")
            self.assertTrue(result["success"], result)
            again = await self.purchase(f"cycle-{n}")
            self.assertTrue(again["success"], again)
            self.assertTrue(again["idempotent"])
            self.assertEqual(again["order"].id, result["order"].id)
            self.assertTrue((await self.refund(result["order"].id))["success"])
        self.assertEqual(await self.balances(), {1: 10000, 2: 10000})
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssetReservation)), 4)
            self.assertEqual((await db.get(CredentialAsset, 1)).status, "ready")

    async def test_partial_refund_releases_only_its_asset_and_can_resell(self):
        async with self.Session() as db:
            db.add(CredentialAsset(asset_uuid="second-stock", email_normalized="second@example.test",
                                   payload_encrypted="test", payload_fingerprint="second", status="ready", seat_type="standard"))
            await db.commit()
        first = await self.purchase("two-assets", quantity=2)
        self.assertTrue(first["success"], first)
        async with self.Session() as db:
            allocation_id = await db.scalar(select(AgentCodeAllocation.id).join(
                AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            ).where(AgentOrderItem.order_id == first["order"].id).order_by(AgentCodeAllocation.id))
            await db.rollback()
            refunded = await self.service.admin_refund_allocation(
                db, order_id=first["order"].id, allocation_id=allocation_id,
            )
        self.assertTrue(refunded["success"], refunded)
        second = await self.purchase("partial-resale", buyer=2)
        self.assertTrue(second["success"], second)
        async with self.Session() as db:
            again = await self.service.admin_refund_allocation(
                db, order_id=first["order"].id, allocation_id=allocation_id,
            )
            self.assertTrue(again["idempotent"])
        self.assertEqual(await self.balances(), {1: 9900, 2: 9900})
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssetReservation).where(
                AssetReservation.status == "reserved",
            )), 2)

    async def test_failed_quantity_rolls_back_claims_codes_orders_and_money(self):
        first = await self.purchase("initial")
        await self.refund(first["order"].id)
        failed = await self.purchase("insufficient", quantity=2)
        self.assertFalse(failed["success"])
        self.assertEqual(await self.balances(), {1: 10000, 2: 10000})
        async with self.Session() as db:
            for model in (AssetReservation, AgentOrder, RedemptionCode):
                self.assertEqual(await db.scalar(select(func.count()).select_from(model)), 1)
            self.assertEqual((await db.get(CredentialAsset, 1)).status, "ready")
        self.assertTrue((await self.purchase("available-again"))["success"])

    async def test_concurrent_buyers_cannot_both_buy_the_released_account(self):
        first = await self.purchase("initial")
        await self.refund(first["order"].id)
        results = await asyncio.gather(
            self.purchase("race-1", buyer=1), self.purchase("race-2", buyer=2),
        )
        self.assertEqual(sum(bool(r["success"]) for r in results), 1, results)
        self.assertEqual(sum((await self.balances()).values()), 19900)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssetReservation).where(
                AssetReservation.status == "reserved",
            )), 1)

    async def test_stale_release_does_not_touch_new_reservation(self):
        code_id, reservation_id = await self.reserve_code("old")
        async with self.Session() as stale:
            old = await stale.get(AssetReservation, reservation_id)
            async with self.Session() as db:
                current = await db.get(AssetReservation, reservation_id)
                await json_delivery_service.release_reservation(db, current, "test-refund")
                await db.commit()
            new_code_id, _ = await self.reserve_code("new")
            self.assertNotEqual(code_id, new_code_id)
            changed = await json_delivery_service.release_reservation(stale, old, "stale-refund")
            self.assertFalse(changed)
            await stale.commit()
        async with self.Session() as db:
            asset = await db.get(CredentialAsset, 1)
            self.assertEqual(asset.status, "reserved")
            self.assertEqual(asset.reserved_code_id, new_code_id)

    async def test_refund_with_mismatched_asset_binding_rolls_back_every_change(self):
        first = await self.purchase("first")
        async with self.Session() as db:
            another = RedemptionCode(code="another", status="unused", delivery_mode_snapshot="json")
            db.add(another)
            await db.flush()
            asset = await db.get(CredentialAsset, 1)
            asset.reserved_code_id = another.id
            await db.commit()
        refund = await self.refund(first["order"].id)
        self.assertFalse(refund["success"])
        self.assertEqual(refund["error_code"], "REFUND_CONFLICT")
        self.assertEqual(await self.balances(), {1: 9900, 2: 10000})
        async with self.Session() as db:
            reservation = await db.scalar(select(AssetReservation))
            self.assertEqual(reservation.status, "reserved")
            self.assertIsNone(reservation.released_at)
            self.assertEqual((await db.get(AgentOrder, first["order"].id)).status, "paid")
            self.assertEqual(await db.scalar(select(func.count()).select_from(WalletLedger).where(
                WalletLedger.ledger_type == "refund",
            )), 0)

    async def test_consumed_history_blocks_accidentally_reopened_inventory(self):
        code_id, _ = await self.reserve_code("delivered")
        async with self.Session() as db:
            await json_delivery_service.prepare_delivery(db, await db.get(RedemptionCode, code_id))
            await db.commit()
            asset = await db.get(CredentialAsset, 1)
            asset.status = "ready"
            asset.reserved_code_id = None
            asset.delivered_at = None
            await db.commit()
        self.assertFalse((await self.purchase("must-not-reuse"))["success"])
        self.assertEqual(await self.balances(), {1: 10000, 2: 10000})
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssetReservation)), 1)

    async def test_concurrent_direct_claims_use_one_asset_once(self):
        async with self.Session() as db:
            codes = [RedemptionCode(code=f"direct-{n}", status="unused", delivery_mode_snapshot="json") for n in range(2)]
            db.add_all(codes)
            await db.commit()
            ids = [code.id for code in codes]
        async def claim(code_id):
            async with self.Session() as db:
                try:
                    code = await db.get(RedemptionCode, code_id)
                    await json_delivery_service.reserve_asset(db, code)
                    await db.commit()
                    return True
                except JsonDeliveryError:
                    await db.rollback()
                    return False
        results = await asyncio.gather(*(claim(code_id) for code_id in ids))
        self.assertEqual(results.count(True), 1, results)
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AssetReservation)), 1)

    async def test_expired_unredeemed_reservation_can_return_to_stock(self):
        code_id, reservation_id = await self.reserve_code("expired")
        async with self.Session() as db:
            reservation = await db.get(AssetReservation, reservation_id)
            reservation.expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
            result = await json_delivery_service.expire_reservations(db)
            self.assertEqual(result["released"], 1)
        new_code_id, _ = await self.reserve_code("after-expiry")
        self.assertNotEqual(new_code_id, code_id)

    async def test_database_keeps_code_unique_and_consumed_asset_exclusive(self):
        code_id, reservation_id = await self.reserve_code("reserved")
        async with self.Session() as db:
            code = RedemptionCode(code="different", status="unused", delivery_mode_snapshot="json")
            db.add(code)
            await db.commit()
            code2_id = code.id
        for state in ("reserved", "consumed"):
            async with self.Session() as db:
                await db.execute(update(AssetReservation).where(AssetReservation.id == reservation_id).values(status=state))
                await db.commit()
                db.add(AssetReservation(asset_id=1, redemption_code_id=code2_id, status="reserved"))
                with self.assertRaises(IntegrityError):
                    await db.commit()
        async with self.Session() as db:
            db.add(AssetReservation(asset_id=1, redemption_code_id=code_id, status="released"))
            with self.assertRaises(IntegrityError):
                await db.commit()


if __name__ == "__main__":
    unittest.main()
