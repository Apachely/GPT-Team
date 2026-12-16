import unittest
import asyncio
import hashlib
import json
import sqlite3
from unittest.mock import patch, AsyncMock
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.database import Base, get_db
from app.models import Account, AgentLevel, AgentWallet, EpayRechargeOrder, Setting, WalletLedger, QualifiedConsumption
from app.routes import epay
from app.services.epay import build_sign, money_to_minor, epay_service
from app.dependencies.auth import require_agent
from app.utils.time_utils import get_now
from app.db_migrations import _ensure_epay_recharge_fee_schema


def gateway_sign(values):
    """Independent implementation of the gateway's documented concatenation."""
    canonical = "&".join(f"{key}={values[key]}" for key in sorted(values)
                         if key not in ("sign", "sign_type") and values[key] not in ("", None))
    return hashlib.md5((canonical + "local-test-key").encode()).hexdigest()


class EpayProtocolTests(unittest.TestCase):
    def test_published_signing_rule_fixed_vector(self):
        self.assertEqual(build_sign({"e": "f", "a": "b", "c": "d", "empty": "", "sign_type": "MD5"},
                                    "TEST_KEY"), "f3e9cc0a6ad987579146ff770622169a")

    def test_amount_requires_exact_minor_units(self):
        for value in ("NaN", "Infinity", "1.001", "-1", "1e2", "", "0", " 1.00", "99999999999"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                money_to_minor(value)
        self.assertEqual(money_to_minor("12.34"), 1234)

    def test_legacy_fee_migration_is_repeatable_and_preserves_orders(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE epay_recharge_orders (id INTEGER PRIMARY KEY, amount_minor INTEGER, status TEXT)")
            db.execute("INSERT INTO epay_recharge_orders VALUES(7,1234,'paid')")
            changes = []
            _ensure_epay_recharge_fee_schema(db.cursor(), changes)
            second = []
            _ensure_epay_recharge_fee_schema(db.cursor(), second)
            self.assertEqual(second, [])
            self.assertEqual(db.execute(
                "SELECT id,amount_minor,status,payment_amount_minor,fee_amount_minor,request_key,expires_at "
                "FROM epay_recharge_orders").fetchone(), (7, 1234, "paid", 1234, 0, None, None))


class EpayRechargeRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = TemporaryDirectory()
        database_path = Path(self.tempdir.name) / "epay-test.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{database_path}",
            connect_args={"timeout": 30},
        )
        self.Session = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.Session() as db:
            db.add(
                Account(
                    id=1,
                    agent_uuid="epay-test-agent",
                    agent_no="AG-EPAYTEST",
                    username="epay-agent",
                    email="epay-agent@example.test",
                    password_hash="test-only",
                    role="agent",
                    status="active",
                )
            )
            db.add(AgentWallet(agent_id=1, balance=0))
            await db.commit()

        self.original_settings = {
            key: getattr(settings, key)
            for key in (
                "epay_enabled",
                "epay_gateway_url",
                "epay_pid",
                "epay_key",
                "epay_notify_url",
                "epay_return_url",
                "epay_min_amount_minor",
                "epay_max_amount_minor",
            )
        }
        settings.epay_enabled = True
        settings.epay_gateway_url = "https://pay.example.test/"
        settings.epay_pid = "1985"
        settings.epay_key = "local-test-key"
        settings.epay_notify_url = "http://127.0.0.1:8015/pay/epay/notify"
        settings.epay_return_url = "http://127.0.0.1:8015/pay/epay/return"
        settings.epay_min_amount_minor = 100
        settings.epay_max_amount_minor = 100_000_000

        self.app = FastAPI()
        self.app.include_router(epay.agent_router)
        self.app.include_router(epay.public_router)

        async def override_db():
            async with self.Session() as db:
                yield db

        async def override_agent():
            return {"principal_id": 1, "role": "agent", "display_name": "测试代理"}

        self.app.dependency_overrides[get_db] = override_db
        self.app.dependency_overrides[require_agent] = override_agent
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        for key, value in self.original_settings.items():
            setattr(settings, key, value)
        self.tempdir.cleanup()

    async def _create_order(self, amount="12.34"):
        response = await self.client.post(
            "/agent/recharge/online",
            json={"amount_yuan": amount, "payment_type": "alipay"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["order"]

    async def _set_fee_percent(self, value):
        async with self.Session() as db:
            row = await db.scalar(
                select(Setting).where(Setting.key == "epay_recharge_fee_bps")
            )
            if row is None:
                row = Setting(key="epay_recharge_fee_bps")
                db.add(row)
            row.value = str(int(round(float(value) * 100)))
            await db.commit()

    def _callback(self, order, *, money=None, sign="valid"):
        values = {
            "pid": "1985",
            "type": "alipay",
            "trade_no": "GATEWAY-TRADE-001",
            "out_trade_no": order["order_no"],
            "trade_status": "TRADE_SUCCESS",
            "money": money or order["payment_amount"],
            "sign_type": "MD5",
        }
        values["sign"] = gateway_sign(values) if sign == "valid" else "tampered"
        return values

    async def _wallet_state(self):
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            ledgers = list(
                (
                    await db.scalars(
                        select(WalletLedger).where(WalletLedger.agent_id == 1)
                    )
                ).all()
            )
            return wallet.balance, ledgers

    async def _admin_orders(self):
        from app.routes.agent_admin import list_epay_recharge_orders

        async with self.Session() as db:
            response = await list_epay_recharge_orders(
                request=None, agent_id=1, status_filter=None, page=1, per_page=50,
                db=db, principal={"principal_id": 99, "role": "super_admin"},
            )
            return json.loads(response.body)["items"]

    async def _save_merchant(self, **changes):
        from app.services.epay_config import MerchantSettings, save_config
        values = dict(enabled=True, gateway_url="https://pay.example.test/", pid="1985",
                      notify_url="http://127.0.0.1:8015/pay/epay/notify",
                      return_url="http://127.0.0.1:8015/pay/epay/return",
                      alipay_enabled=True, wxpay_enabled=True)
        async with self.Session() as db:
            return await save_config(db, MerchantSettings(**{**values, **changes}))

    async def test_merchant_secret_is_encrypted_write_only_and_blank_preserves(self):
        from app.services.epay_config import CONFIG_KEY, read_config
        output = await self._save_merchant(merchant_secret="replacement-test-only")
        self.assertTrue(output["key_configured"])
        self.assertNotIn("replacement-test-only", json.dumps(output))
        await self._save_merchant()
        async with self.Session() as db:
            self.assertEqual((await read_config(db)).epay_key, "replacement-test-only")
            value = await db.scalar(select(Setting.value).where(Setting.key == CONFIG_KEY))
            self.assertNotIn("replacement-test-only", value)

    async def test_admin_limit_round_trips_in_points_and_old_editors_preserve_it(self):
        from app.services.epay_config import public_config, read_config
        output = await self._save_merchant(max_amount_points="250.25")
        self.assertEqual(output["max_amount_points"], "250.25")
        self.assertEqual(output["min_amount_points"], "1")
        await self._save_merchant()
        async with self.Session() as db:
            saved = await read_config(db)
            self.assertEqual(saved.epay_max_amount_minor, 25025)
            self.assertEqual(public_config(saved)["max_amount_points"], "250.25")
        listing = (await self.client.get("/agent/recharge/online")).json()
        self.assertEqual(listing["max_amount_minor"], 25025)

    async def test_admin_limit_rejects_invalid_values_without_changing_settings(self):
        from app.services.epay_config import read_config
        await self._save_merchant(max_amount_points="250.25")
        for value in ("0", "-1", "0.99", "1.001", "NaN", "Infinity", "1000000.01", None, ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await self._save_merchant(max_amount_points=value)
            async with self.Session() as db:
                self.assertEqual((await read_config(db)).epay_max_amount_minor, 25025)

    async def test_admin_limit_applies_to_both_payment_methods_at_exact_cent_boundary(self):
        await self._save_merchant(max_amount_points="20.05")
        for method in ("alipay", "wxpay"):
            with self.subTest(method=method):
                accepted = await self.client.post("/agent/recharge/online", json={
                    "amount_points": "20.05", "payment_type": method,
                })
                self.assertEqual(accepted.status_code, 200, accepted.text)
                rejected = await self.client.post("/agent/recharge/online", json={
                    "amount_points": "20.06", "payment_type": method,
                })
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertIn("20.05", rejected.json()["detail"])
        async with self.Session() as db:
            rows = list((await db.scalars(select(EpayRechargeOrder))).all())
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row.amount_minor == 2005 for row in rows))
        self.assertEqual(await self._wallet_state(), (0, []))

    async def test_lowered_limit_preserves_old_order_callback_and_keeps_fee_separate(self):
        await self._set_fee_percent(5)
        old = await self._create_order("100")
        await self._save_merchant(max_amount_points="20")
        rejected = await self.client.post("/agent/recharge/online", json={"amount_points": "100"})
        self.assertEqual(rejected.status_code, 422)
        new = await self._create_order("20")
        self.assertEqual(new["amount_minor"], 2000)
        self.assertEqual(new["fee_amount_minor"], 100)
        self.assertEqual(new["payment_amount_minor"], 2100)
        callback = self._callback(old)
        for _ in range(2):
            settled = await self.client.get("/pay/epay/notify", params=callback)
            self.assertEqual(settled.text, "success")
        balance, ledgers = await self._wallet_state()
        self.assertEqual(balance, 10000)
        self.assertEqual(len(ledgers), 1)

    async def test_callbacks_generated_once_from_admin_origin_and_canonical_override(self):
        from starlette.requests import Request
        from app.services.epay_config import MerchantSettings, save_config, read_config
        request = Request({"type": "http", "scheme": "https", "path": "/admin/settings/epay",
                           "root_path": "", "headers": [(b"host", b"shop.example.test")]})
        payload = MerchantSettings(enabled=True, gateway_url="https://pay.example.test/", pid="1985")
        async with self.Session() as db:
            result = await save_config(db, payload, request=request)
            self.assertEqual(result["notify_url"], "https://shop.example.test/pay/epay/notify")
            self.assertEqual(result["return_url"], "https://shop.example.test/pay/epay/return")
        # Public checkout headers never rewrite the saved destinations.
        order = await self._create_order()
        from app.services.epay_config import decode
        async with self.Session() as db:
            row = await db.scalar(select(EpayRechargeOrder).where(EpayRechargeOrder.order_no == order["order_no"]))
            self.assertEqual(decode(row.merchant_config_encrypted)["epay_notify_url"], result["notify_url"])
        with patch.object(settings, "csrf_public_origin", "https://canonical.example.test"):
            async with self.Session() as db:
                result = await save_config(db, payload, request=request)
                self.assertEqual(result["return_url"], "https://canonical.example.test/pay/epay/return")

    async def test_closed_channel_blocks_create_and_redirect_but_accepts_paid_callback(self):
        order = await self._create_order()
        await self._save_merchant(alipay_enabled=False)
        listing = (await self.client.get("/agent/recharge/online")).json()
        self.assertEqual(listing["payment_types"], ["wxpay"])
        self.assertFalse(listing["items"][0]["can_pay"])
        denied = await self.client.post("/agent/recharge/online", json={"amount_points": "10", "payment_type": "alipay"})
        self.assertEqual(denied.status_code, 422)
        self.assertEqual((await self.client.get(order["redirect_url"])).status_code, 409)
        result = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(result.text, "success")

    async def test_config_rotation_preserves_order_signatures_and_titles(self):
        from app.services.epay_config import decode
        old = await self._create_order()
        old_callback = self._callback(old)
        await self._save_merchant(merchant_secret="rotated-test-only", pid="2000")
        new = await self._create_order()
        async with self.Session() as db:
            rows = list((await db.scalars(select(EpayRechargeOrder).order_by(EpayRechargeOrder.id))).all())
            self.assertEqual(decode(rows[0].merchant_config_encrypted)["epay_key"], "local-test-key")
            self.assertEqual(decode(rows[1].merchant_config_encrypted)["epay_key"], "rotated-test-only")
        page = await self.client.get(new["redirect_url"])
        self.assertIn("积分充值 · AG-EPAYTEST", page.text)
        self.assertNotIn("epay-agent@example.test", page.text)
        self.assertNotIn("rotated-test-only", page.text)
        rejected = self._callback(new)
        self.assertEqual((await self.client.get("/pay/epay/notify", params=rejected)).status_code, 400)
        self.assertEqual((await self.client.get("/pay/epay/notify", params=old_callback)).text, "success")
        await self._save_merchant(enabled=False)
        correct = self._callback(new)
        correct.update(pid="2000", trade_no="NEW-TRADE")
        correct["sign"] = build_sign(correct, "rotated-test-only")
        self.assertEqual((await self.client.get("/pay/epay/notify", params=correct)).text, "success")
        self.assertEqual((await self.client.get("/pay/epay/notify", params=correct)).text, "success")
        self.assertEqual((await self._wallet_state())[0], 2468)

    async def test_invalid_merchant_configuration_is_atomic(self):
        from app.services.epay_config import read_config
        for changes in [dict(alipay_enabled=False, wxpay_enabled=False), dict(gateway_url="http://public.example.test/"),
                        dict(gateway_url="https://user:secret@pay.example.test"), dict(pid="")]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self._save_merchant(**changes)
        async with self.Session() as db:
            self.assertEqual((await read_config(db)).epay_key, "local-test-key")

    async def test_legacy_order_snapshot_is_backfilled_before_rotation(self):
        from app.services.epay_config import decode
        order = await self._create_order()
        async with self.Session() as db:
            row = await db.scalar(select(EpayRechargeOrder))
            row.merchant_config_encrypted = None
            await db.commit()
        await self._save_merchant(merchant_secret="new-test-only")
        async with self.Session() as db:
            row = await db.scalar(select(EpayRechargeOrder))
            self.assertEqual(decode(row.merchant_config_encrypted)["epay_key"], "local-test-key")
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).text, "success")

    async def test_http_gateway_requires_opt_in_and_keeps_signed_settlement(self):
        from app.services.epay_config import decode
        output = await self._save_merchant(gateway_url="http://pay.example.test/", allow_http_gateway=True)
        self.assertTrue(output["allow_http_gateway"])
        order = await self._create_order()
        page = await self.client.get(order["redirect_url"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("action='http://pay.example.test/submit.php'", page.text)
        self.assertNotIn("local-test-key", page.text)
        async with self.Session() as db:
            row = await db.scalar(select(EpayRechargeOrder))
            self.assertTrue(decode(row.merchant_config_encrypted)["epay_allow_http_gateway"])
        for changes in ({"sign": "tampered"}, {"money": "999.00"}):
            callback = self._callback(order)
            callback.update(changes)
            if "money" in changes:
                callback["sign"] = gateway_sign(callback)
            self.assertEqual((await self.client.get("/pay/epay/notify", params=callback)).status_code, 400)
            self.assertEqual((await self._wallet_state())[0], 0)
        # A configuration change cannot invalidate already-created signed orders.
        await self._save_merchant(allow_http_gateway=False)
        for _ in range(2):
            self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).text, "success")
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (1234, 1))

    async def test_http_opt_in_does_not_allow_insecure_callbacks_or_credential_urls(self):
        for changes in (
            {"notify_url": "http://shop.example.test/notify"},
            {"return_url": "http://shop.example.test/return"},
            {"gateway_url": "http://user:secret@pay.example.test/"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self._save_merchant(**{
                    "gateway_url": "http://pay.example.test/", "allow_http_gateway": True, **changes})

    async def test_http_reconciliation_never_sends_merchant_key_or_credits_wallet(self):
        await self._save_merchant(gateway_url="http://pay.example.test/", allow_http_gateway=True)
        order = await self._create_order()
        with patch("app.services.epay.urllib.request.build_opener") as client:
            async with self.Session() as db:
                with self.assertRaisesRegex(ValueError, "HTTP 通道不可主动查单"):
                    await epay_service.reconcile_order(db, order["order_no"])
            client.assert_not_called()
        self.assertEqual((await self._wallet_state())[0], 0)

    async def test_flagless_saved_configs_default_to_no_http_permission(self):
        from app.services.epay_config import CONFIG_KEY, decode, encode, public_config, read_config
        await self._save_merchant()
        async with self.Session() as db:
            row = await db.scalar(select(Setting).where(Setting.key == CONFIG_KEY))
            old = decode(row.value)
            old.pop("epay_allow_http_gateway")
            row.value = encode(old)
            await db.commit()
            self.assertFalse(public_config(await read_config(db))["allow_http_gateway"])
        self.assertEqual((await self.client.get((await self._create_order())["redirect_url"])).status_code, 200)

    async def test_signed_success_callback_credits_wallet_once(self):
        async with self.Session() as db:
            db.add_all([AgentLevel(rank=0, name="Base", consumption_threshold=0, recharge_threshold=0),
                AgentLevel(rank=1, name="Silver", consumption_threshold=1, recharge_threshold=1)])
            await db.commit()
        order = await self._create_order()
        callback = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(callback.status_code, 200)
        self.assertEqual(callback.text, "success")

        duplicate = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(duplicate.text, "success")

        balance, ledgers = await self._wallet_state()
        self.assertEqual(balance, 1234)
        self.assertEqual(len(ledgers), 1)
        self.assertEqual(ledgers[0].idempotency_key, "epay:1")

        async with self.Session() as db:
            row = await db.scalar(
                select(EpayRechargeOrder).where(EpayRechargeOrder.order_no == order["order_no"])
            )
            self.assertEqual(row.status, "paid")
            self.assertEqual(row.callback_count, 2)
            self.assertEqual((await db.get(Account, 1)).current_level_rank, 0)
            self.assertIsNone(await db.scalar(select(QualifiedConsumption.id)))

    async def test_amount_tampering_is_rejected_without_credit(self):
        order = await self._create_order("5.00")
        callback = await self.client.get(
            "/pay/epay/notify",
            params=self._callback(order, money="6.00"),
        )
        self.assertEqual(callback.status_code, 400)
        self.assertEqual(callback.text, "fail")
        self.assertEqual((await self._wallet_state())[0], 0)

        valid = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(valid.status_code, 200)
        self.assertEqual((await self._wallet_state())[0], 500)

    async def test_lost_callback_reconciliation_and_later_notify_credit_once(self):
        order = await self._create_order()
        result = {**self._callback(order), "code": 1, "status": 1}
        with patch.object(epay_service, "query_gateway", AsyncMock(return_value=result)):
            async with self.Session() as db:
                self.assertTrue((await epay_service.reconcile_order(db, order["order_no"]))["accepted"])
            async with self.Session() as db:
                self.assertTrue((await epay_service.reconcile_order(db, order["order_no"]))["already_paid"])
        response = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(response.text, "success")
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (1234, 1))

    async def test_reconciliation_rejects_wrong_identity_amount_and_unpaid(self):
        order = await self._create_order()
        base = {**self._callback(order), "code": 1, "status": 1}
        for change in ({"pid": "other"}, {"out_trade_no": "other"}, {"type": "wxpay"},
                       {"money": "12.35"}, {"status": 0}, {"code": -1}, {"trade_no": ""}):
            with self.subTest(change=change):
                with patch.object(epay_service, "query_gateway", AsyncMock(return_value={**base, **change})):
                    async with self.Session() as db:
                        self.assertFalse((await epay_service.reconcile_order(db, order["order_no"]))["accepted"])
                self.assertEqual((await self._wallet_state())[0], 0)

    async def test_fee_is_added_to_payment_but_not_wallet_credit(self):
        await self._set_fee_percent("5.00")
        order = await self._create_order("10.00")
        self.assertEqual(order["credited_amount"], "10.00")
        self.assertEqual(order["fee_amount"], "0.50")
        self.assertEqual(order["payment_amount"], "10.50")

        callback = await self.client.get(
            "/pay/epay/notify",
            params=self._callback(order, money="10.50"),
        )
        self.assertEqual(callback.status_code, 200, callback.text)
        self.assertEqual((await self._wallet_state())[0], 1000)

    async def test_fee_snapshot_survives_setting_change(self):
        await self._set_fee_percent("5.00")
        order = await self._create_order("10.00")
        await self._set_fee_percent("10.00")

        detail = await self.client.get(f"/agent/recharge/online/{order['order_no']}")
        self.assertEqual(detail.status_code, 200, detail.text)
        saved = detail.json()["order"]
        self.assertEqual(saved["fee_rate_percent"], 5.0)
        self.assertEqual(saved["payment_amount"], "10.50")

        callback = await self.client.get(
            "/pay/epay/notify",
            params=self._callback(order, money="10.60"),
        )
        self.assertEqual(callback.status_code, 400)
        self.assertEqual((await self._wallet_state())[0], 0)

        valid = await self.client.get(
            "/pay/epay/notify",
            params=self._callback(order, money="10.50"),
        )
        self.assertEqual(valid.status_code, 200)
        self.assertEqual((await self._wallet_state())[0], 1000)

    async def test_signature_tampering_is_rejected(self):
        order = await self._create_order()
        response = await self.client.get(
            "/pay/epay/notify",
            params=self._callback(order, sign="tampered"),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.text, "fail")
        self.assertEqual((await self._wallet_state())[0], 0)

    async def test_post_callback_is_supported_and_trade_finished_is_not_settled(self):
        order = await self._create_order()
        callback = self._callback(order)
        response = await self.client.post("/pay/epay/notify", data=callback)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "success")
        self.assertEqual((await self._wallet_state())[0], 1234)

        second = await self._create_order("3.00")
        callback = self._callback(second)
        callback["trade_status"] = "TRADE_FINISHED"
        callback["sign"] = gateway_sign(callback)
        response = await self.client.get("/pay/epay/notify", params=callback)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.text, "fail")
        self.assertEqual((await self._wallet_state())[0], 1234)

    async def test_expired_checkout_accepts_late_confirmed_payment(self):
        order = await self._create_order("6.00")
        async with self.Session() as db:
            row = await db.scalar(
                select(EpayRechargeOrder).where(EpayRechargeOrder.order_no == order["order_no"])
            )
            row.created_at = get_now() - timedelta(minutes=31)
            row.expires_at = get_now() - timedelta(minutes=1)
            await db.commit()

        response = await self.client.get("/agent/recharge/online", headers={"X-Test-Role": "agent"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["items"][0]["status"], "expired")
        self.assertEqual((await self._wallet_state())[0], 0)

        callback = await self.client.get("/pay/epay/notify", params=self._callback(order))
        self.assertEqual(callback.status_code, 200)
        self.assertEqual((await self._wallet_state())[0], 600)

    async def test_browser_return_never_credits_wallet(self):
        order = await self._create_order("8.00")
        callback = self._callback(order)
        response = await self.client.get("/pay/epay/return", params=callback)
        self.assertEqual(response.status_code, 303)
        self.assertIn(f"recharge_order={order['order_no']}", response.headers["location"])
        self.assertTrue(response.headers["location"].startswith("/agent-v2/recharge?"))
        self.assertNotIn("return_status=paid", response.headers["location"])
        self.assertEqual((await self._wallet_state())[0], 0)

    async def test_concurrent_callbacks_credit_exactly_once(self):
        order = await self._create_order()
        responses = await asyncio.gather(*(
            self.client.get("/pay/epay/notify", params=self._callback(order)) for _ in range(8)
        ))
        self.assertEqual([r.status_code for r in responses], [200] * 8)
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (1234, 1))
        async with self.Session() as db:
            self.assertEqual((await db.get(Account, 1)).total_recharge_amount, 1234)

    async def test_idempotent_creation_and_parameter_conflict(self):
        payload = {"amount_points": "10.00", "request_key": "checkout-request-0001"}
        responses = await asyncio.gather(*(self.client.post("/agent/recharge/online", json=payload) for _ in range(4)))
        self.assertEqual([r.status_code for r in responses], [200] * 4)
        self.assertEqual(len({r.json()["order"]["order_no"] for r in responses}), 1)
        payload["amount_points"] = "20.00"
        self.assertEqual((await self.client.post("/agent/recharge/online", json=payload)).status_code, 422)

    async def test_trade_identifier_cannot_pay_two_orders(self):
        first, second = await self._create_order(), await self._create_order()
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(first))).status_code, 200)
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(second))).status_code, 400)
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (1234, 1))

    async def test_wrong_method_missing_trade_or_changed_trade_is_rejected(self):
        order = await self._create_order()
        for field, value in (("type", "wxpay"), ("trade_no", ""), ("money", "12.340"), ("sign_type", "RSA")):
            callback = self._callback(order)
            callback[field] = value
            callback["sign"] = gateway_sign(callback)
            with self.subTest(field=field):
                self.assertEqual((await self.client.get("/pay/epay/notify", params=callback)).status_code, 400)
                self.assertEqual((await self._wallet_state())[0], 0)
        await self.client.get("/pay/epay/notify", params=self._callback(order))
        callback = self._callback(order)
        callback["trade_no"] = "OTHER-TRADE"
        callback["sign"] = gateway_sign(callback)
        self.assertEqual((await self.client.get("/pay/epay/notify", params=callback)).status_code, 400)
        self.assertEqual((await self._wallet_state())[0], 1234)

    async def test_duplicate_callback_parameters_are_rejected(self):
        order = await self._create_order()
        values = self._callback(order)
        response = await self.client.get("/pay/epay/notify", params=list(values.items()) + [("money", values["money"])])
        self.assertEqual(response.status_code, 400)
        response = await self.client.post("/pay/epay/notify", params={"pid": "1985"}, data=values)
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await self._wallet_state())[0], 0)

    async def test_disabled_gateway_preserves_history_and_valid_notifications(self):
        order = await self._create_order()
        settings.epay_enabled = False
        response = await self.client.get("/agent/recharge/online")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["enabled"])
        self.assertFalse(response.json()["items"][0]["can_pay"])
        self.assertEqual((await self.client.get(f"/agent/recharge/online/{order['order_no']}")).status_code, 200)
        self.assertEqual((await self.client.post("/agent/recharge/online", json={"amount_points": "10"})).status_code, 503)
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 200)

    async def test_public_http_configuration_disables_new_payments(self):
        settings.epay_notify_url = "http://public.example.test/notify"
        self.assertFalse(epay_service.enabled())
        settings.epay_notify_url = "https://user:secret@public.example.test/notify"
        self.assertFalse(epay_service.enabled())

    async def test_disabled_member_is_reconciling_and_can_recover(self):
        order = await self._create_order()
        async with self.Session() as db:
            (await db.get(Account, 1)).status = "disabled"
            await db.commit()
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 400)
        self.assertEqual((await self._wallet_state())[0], 0)
        async with self.Session() as db:
            row = await db.get(EpayRechargeOrder, order["id"])
            self.assertEqual(row.status, "reconciling")
            self.assertTrue(row.callback_payload_hash)
            (await db.get(Account, 1)).status = "active"
            await db.commit()
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 200)
        self.assertEqual((await self._wallet_state())[0], 1234)

    async def test_stale_expiry_read_cannot_overwrite_settlement(self):
        order = await self._create_order()
        async with self.Session() as db:
            row = await db.get(EpayRechargeOrder, order["id"])
            row.expires_at = get_now() - timedelta(seconds=1)
            await db.commit()
        async with self.Session() as stale:
            row = await stale.get(EpayRechargeOrder, order["id"])
            self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 200)
            await epay_service.expire_pending(stale, row)
            self.assertEqual(row.status, "paid")
        self.assertEqual((await self._wallet_state())[0], 1234)

    async def test_wallet_and_level_failure_roll_back_together(self):
        order = await self._create_order()
        with patch("app.services.epay.agent_commerce_service._recompute_agent_level",
                   new=AsyncMock(side_effect=RuntimeError("synthetic transaction failure"))):
            with self.assertRaises(RuntimeError):
                await self.client.get("/pay/epay/notify", params=self._callback(order))
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (0, 0))
        self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 200)

    async def test_order_details_are_scoped_to_current_member(self):
        order = await self._create_order()
        self.app.dependency_overrides[require_agent] = lambda: {"principal_id": 999, "role": "agent"}
        for suffix in ("", "/redirect"):
            self.assertEqual((await self.client.get(f"/agent/recharge/online/{order['order_no']}{suffix}")).status_code, 404)

    async def test_recharge_debt_offset_is_reported_without_consuming_reserved_cdk_funds(self):
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            wallet.frozen_amount, wallet.cdk_reserved_amount = 350, 150
            await db.commit()
        order = await self._create_order("10.00")
        pending = (await self._admin_orders())[0]
        self.assertEqual((pending["amount_minor"], pending["credited_amount_minor"]), (1000, 0))
        for _ in range(2):
            self.assertEqual((await self.client.get("/pay/epay/notify", params=self._callback(order))).status_code, 200)
        balance, ledgers = await self._wallet_state()
        self.assertEqual((balance, len(ledgers)), (800, 2))
        detail = (await self.client.get(f"/agent/recharge/online/{order['order_no']}")).json()["order"]
        self.assertEqual((detail["amount"], detail["credited_amount"], detail["debt_offset"]), ("10.00", "8.00", "2.00"))
        settled = (await self._admin_orders())[0]
        self.assertEqual(
            (settled["amount_minor"], settled["credited_amount_minor"], settled["debt_offset_minor"]),
            (1000, 800, 200),
        )
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            self.assertEqual((wallet.frozen_amount, wallet.cdk_reserved_amount), (150, 150))


if __name__ == "__main__":
    unittest.main()
