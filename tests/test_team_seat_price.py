import asyncio
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import jwt

from app.db_migrations import _ensure_team_seat_price_schema
from app.models import Team
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services import team_seat_price as prices
from app.utils.time_utils import get_now
from tests import test_console_migration


def preview(**overrides):
    return {
        "current_seat_quantity": 2, "amount_due": {"amount": 1234, "currency": "usd"},
        "currency": "USD", "renewal_date": "2026-10-28T01:30:00Z", **overrides,
    }


def provider_result(seat_type="standard", **overrides):
    return {"success": True, "data": preview(**overrides), "current_seats": 2, "updated_seats": 3,
            "provider_seat_type": prices.SEAT_TYPES[seat_type], "provider_seat_type_verified": True}


def subscription(standard=2, premium=0):
    return {"success": True, "data": {
        "seat_capacity": [{"type": "default", "paid": standard}, {"type": "prolite", "paid": premium}],
        "active_until": "2026-10-03T13:14:38Z",
    }}


def typed_preview(kind, standard=2, premium=0):
    # Sanitized shape observed from the official billing preview, not its legacy GET.
    return {"success": True, "data": {
        "currency": "thb", "change_effective_at": "now",
        "amount_due": {"amount": 13822 if kind == "default" else 69111},
        "current_recurring": {"seat_quantities": [
            {"seat_type": "default", "quantity": standard},
            {"seat_type": "prolite", "quantity": premium},
        ]},
        "proposed_recurring": {
            "seat_quantities": [
                {"seat_type": "default", "quantity": standard + int(kind == "default")},
                {"seat_type": "prolite", "quantity": premium + int(kind == "prolite")},
            ], "amount_due": {"amount": 250380 if kind == "default" else 584220},
        },
    }}


FX = {
    "cny_amount": "87.61", "fx_rate": "7.1", "fx_date": "2026-09-28",
    "fx_source": "Frankfurter", "fx_fetched_at": "2026-09-28T02:00:00+00:00", "fx_error": None,
}


class SeatPriceParsingTests(unittest.TestCase):
    def test_minor_units_and_zero_are_not_confused_with_missing(self):
        for currency, raw, amount in (("USD", 1234, "12.34"), ("JPY", 1234, "1234"),
                                       ("KWD", 1234, "1.234"), ("CLF", 1234, "0.1234"),
                                       ("UGX", 1234, "1234"), ("CNY", 0, "0.00")):
            with self.subTest(currency=currency):
                value = prices.parse_preview(preview(currency=currency, amount_due={"amount": raw}))
                self.assertEqual(value["amount"], amount)
        fallback = prices.parse_preview(preview(amount_due=None, total_amount=2500))
        self.assertEqual(fallback["amount"], "25.00")

    def test_missing_malformed_and_conflicting_prices_are_rejected(self):
        for raw in (None, True, "", "abc", -1, "NaN", "Infinity", "1.1", 10**15):
            with self.subTest(raw=raw), self.assertRaises(prices.QuoteError):
                prices.parse_preview(preview(amount_due={"amount": raw}))
        with self.assertRaises(prices.QuoteError):
            prices.parse_preview(preview(currency="JPY"))
        with self.assertRaises(prices.QuoteError):
            prices.parse_preview(preview(currency="https://evil.test", amount_due={"amount": 1}))

    def test_renewal_is_separate_and_never_guesses_missing_timezone(self):
        self.assertEqual(prices.parse_preview(preview())["renewal_at"], "2026-10-28T01:30:00+00:00")
        self.assertIsNone(prices.parse_preview(preview(renewal_date=None))["renewal_at"])
        naive = prices.parse_preview(preview(renewal_date="2026-10-28T01:30:00"))
        self.assertIsNone(naive["renewal_at"])
        self.assertIn("时区", naive["renewal_error"])

    def test_snapshot_projection_is_identity_bound_and_drops_secrets(self):
        row = SimpleNamespace(account_id="one", seat_price_quote_json=json.dumps({
            "account_id": "one", "amount": "1.00", "currency": "USD",
            "access_token": "SHOULD-NOT-LEAK", "provider_payload": {"secret": "hidden"},
        }))
        result = prices.public_seat_quote(row)
        self.assertEqual(result["amount"], "1.00")
        self.assertIsNone(result["seat_prices"])
        self.assertEqual(result["seat_price_mode"], "untyped")
        self.assertEqual(result["untyped_preview"]["amount"], "1.00")
        self.assertNotIn("SHOULD-NOT-LEAK", str(result))
        row.account_id = "two"
        self.assertIsNone(prices.public_seat_quote(row))
        row.seat_price_quote_json = "[]"
        self.assertIsNone(prices.public_seat_quote(row))

    def test_migration_is_additive_idempotent_and_preserves_expiry(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE teams (id INTEGER PRIMARY KEY, expires_at DATETIME)")
            db.execute("INSERT INTO teams VALUES (1, '2026-12-01 09:00:00')")
            changes = []
            _ensure_team_seat_price_schema(db.cursor(), changes)
            self.assertEqual(len(changes), 2)
            _ensure_team_seat_price_schema(db.cursor(), changes)
            self.assertEqual(len(changes), 2)
            self.assertEqual(db.execute("SELECT expires_at,seat_price_quote_json FROM teams").fetchone(),
                             ("2026-12-01 09:00:00", None))


class SeatPriceUpstreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_typed_preview_changes_only_selected_type_and_never_purchases(self):
        service = ChatGPTService()
        service._make_request = AsyncMock(side_effect=[
            subscription(17, 0), typed_preview("default", 17, 0),
            subscription(17, 0), typed_preview("prolite", 17, 0),
        ])
        standard = await service.preview_single_seat_cost("secret", "account/id", object(), "standard")
        premium = await service.preview_single_seat_cost("secret", "account/id", object(), "premium")
        self.assertEqual((standard["current_seats"], standard["updated_seats"]), (17, 18))
        self.assertEqual((premium["current_seats"], premium["updated_seats"]), (0, 1))
        targets = []
        for call in service._make_request.await_args_list:
            parsed = urlparse(call.args[1])
            if call.args[0] == "GET":
                self.assertEqual(parsed.path, "/backend-api/subscriptions")
                self.assertEqual(parse_qs(parsed.query)["account_id"], ["account/id"])
            else:
                self.assertEqual(call.args[0], "POST")
                self.assertEqual(parsed.path, "/backend-api/subscriptions/update/preview")
                body = call.kwargs["json_data"]
                self.assertEqual(set(body), {"account_id", "updated_seat_quantities"})
                self.assertEqual(body["account_id"], "account/id")
                targets.append(body["updated_seat_quantities"])
            self.assertEqual(call.args[2]["chatgpt-account-id"], "account/id")
        self.assertEqual(targets, [
            [{"seat_type": "default", "quantity": 18}, {"seat_type": "prolite", "quantity": 0}],
            [{"seat_type": "default", "quantity": 17}, {"seat_type": "prolite", "quantity": 1}],
        ])
        self.assertEqual(standard["provider_seat_type"], "default")
        self.assertEqual(premium["provider_seat_type"], "prolite")
        self.assertTrue(standard["provider_seat_type_verified"])
        self.assertTrue(premium["provider_seat_type_verified"])
        self.assertEqual(prices.parse_preview(standard["data"])["amount"], "138.22")
        self.assertEqual(prices.parse_preview(premium["data"])["amount"], "691.11")
        self.assertEqual(standard["data"]["renewal_date"], "2026-10-03T13:14:38Z")

    async def test_ignored_seat_type_is_never_certified_as_a_product_quote(self):
        service = ChatGPTService()
        for seat_type in ("standard", "premium"):
            service._make_request = AsyncMock(side_effect=[
                subscription(), {"success": True, "data": preview()},
            ])
            result = await service.preview_single_seat_cost("secret", "one", object(), seat_type)
            self.assertFalse(result["success"])
            self.assertEqual(result["error_code"], "seat_type_unverified")

    async def test_wrong_type_or_unrelated_quantity_changes_are_rejected(self):
        service = ChatGPTService()
        service._make_request = AsyncMock(side_effect=[subscription(), typed_preview("default")])
        wrong = await service.preview_single_seat_cost("secret", "one", object(), "premium")
        self.assertEqual(wrong["error_code"], "seat_type_mismatch")
        changed = typed_preview("prolite")
        changed["data"]["proposed_recurring"]["seat_quantities"][0]["quantity"] = 1
        service._make_request = AsyncMock(side_effect=[subscription(), changed])
        self.assertFalse((await service.preview_single_seat_cost("s", "one", object(), "premium"))["success"])

    async def test_typed_counts_must_be_current_complete_and_unambiguous(self):
        for bad in (None, [], [{"type": "default", "paid": 2}],
                    [{"type": "default", "paid": True}, {"type": "prolite", "paid": 0}],
                    [{"type": "default", "paid": 2}, {"type": "prolite", "paid": -1}],
                    [{"type": "default", "paid": 2}, {"type": "prolite", "paid": 0},
                     {"type": "prolite", "paid": 0}]):
            service = ChatGPTService()
            service._make_request = AsyncMock(return_value={"success": True, "data": {"seat_capacity": bad}})
            self.assertFalse((await service.preview_single_seat_cost("s", "one", object(), "premium"))["success"])
            self.assertEqual(service._make_request.await_count, 1)
        service._make_request = AsyncMock(side_effect=[subscription(), typed_preview("prolite", 3, 0)])
        result = await service.preview_single_seat_cost("s", "one", object(), "premium")
        self.assertEqual(result["error_code"], "seat_quantity_changed")

    async def test_changed_counts_stop_after_three_previews(self):
        service = ChatGPTService()
        service._make_request = AsyncMock(side_effect=[
            {"success": True, "data": preview(current_seat_quantity=5)},
            {"success": True, "data": preview(current_seat_quantity=6)},
            {"success": True, "data": preview(current_seat_quantity=7)},
        ])
        result = await service.preview_single_seat_cost("secret", "one", object())
        self.assertEqual(result["error_code"], "seat_quantity_changed")
        self.assertEqual(service._make_request.await_count, 3)

    async def test_invalid_counts_and_http_failure_do_not_loop(self):
        for data in (preview(current_seat_quantity=True), preview(current_seat_quantity=0),
                     preview(current_seat_quantity=2.5), [], None):
            service = ChatGPTService()
            service._make_request = AsyncMock(return_value={"success": True, "data": data})
            self.assertFalse((await service.preview_single_seat_cost("secret", "one", object()))["success"])
            self.assertEqual(service._make_request.await_count, 1)
        service._make_request = AsyncMock(return_value={"success": False, "status_code": 403})
        self.assertEqual((await service.preview_single_seat_cost("secret", "one", object()))["status_code"], 403)
        self.assertEqual(service._make_request.await_count, 1)
        service._make_request.reset_mock()
        self.assertEqual((await service.preview_single_seat_cost(
            "secret", "one", object(), "unknown"))["error_code"], "invalid_seat_type")
        service._make_request.assert_not_awaited()

    async def test_fx_decimal_math_and_request_contains_no_credentials(self):
        day = datetime.now(timezone.utc).date().isoformat()
        response = httpx.Response(200, json={"base": "USD", "quote": "CNY", "rate": 7.1, "date": day},
                                  request=httpx.Request("GET", "https://api.frankfurter.dev/v2/rate/USD/CNY"))
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock()
        client.get = AsyncMock(return_value=response)
        with patch.object(prices.httpx, "AsyncClient", return_value=client):
            result = await prices.cny_conversion("12.34", "USD")
        self.assertEqual(result["cny_amount"], "87.61")
        self.assertEqual(Decimal(result["fx_rate"]), Decimal("7.1"))
        client.get.assert_awaited_once_with("https://api.frankfurter.dev/v2/rate/USD/CNY")

    async def test_fx_failure_or_old_rates_never_invent_a_cny_price(self):
        for payload in (
            {"base": "USD", "quote": "CNY", "rate": 7, "date": "2000-01-01"},
            {"base": "EUR", "quote": "CNY", "rate": 7, "date": "2026-09-28"},
            {"base": "USD", "quote": "CNY", "rate": "NaN", "date": "2026-09-28"},
            {},
        ):
            response = httpx.Response(200, json=payload, request=httpx.Request("GET", "https://example.test"))
            client = MagicMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock()
            client.get = AsyncMock(return_value=response)
            with patch.object(prices.httpx, "AsyncClient", return_value=client):
                result = await prices.cny_conversion("12.34", "USD")
            self.assertIsNone(result["cny_amount"])
            self.assertTrue(result["fx_error"])
        with patch.object(prices.httpx, "AsyncClient") as client:
            value = await prices.cny_conversion("0.00", "CNY")
            client.assert_not_called()
        self.assertEqual(value["cny_amount"], "0.00")


class SeatPriceApiTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_console_migration.ConsoleMigrationTests()
        self.fixture.setUp()
        self.client = self.fixture.client
        self.Session = self.fixture.Session
        self.row = self.fixture.data("/admin/")["teams"][0]
        self.team_id = self.row["id"]
        self.url = f"/admin/teams/{self.team_id}/seat-price-query"

    def tearDown(self):
        self.fixture.tearDown()

    def query(self, result=None, fx=None):
        async def response(*args, **kwargs):
            return result if result is not None else provider_result(kwargs["seat_type"])
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=response)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value=fx or FX)):
            return self.client.post(self.url, json={})

    def test_manual_query_is_persisted_and_never_changes_expiry_or_capacity(self):
        response = self.query()
        self.assertEqual(response.status_code, 200, response.text)
        quote = response.json()["seat_price_quote"]
        self.assertEqual(quote["amount"], "12.34")
        self.assertEqual(quote["cny_amount"], "87.61")
        self.assertEqual(quote["seat_price_mode"], "independent")
        self.assertIn("当期应付费用", quote["seat_price_basis"])
        self.assertNotIn("untyped_preview", quote)
        self.assertEqual(quote["seat_prices"]["standard"]["cny_amount"], "87.61")
        self.assertEqual(quote["seat_prices"]["premium"]["cny_amount"], "87.61")
        self.assertEqual(quote["seat_prices"]["standard"]["provider_seat_type"], "default")
        self.assertEqual(quote["seat_prices"]["premium"]["provider_seat_type"], "prolite")
        self.assertTrue(quote["queried_at"])
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock()) as upstream:
            saved = self.fixture.data("/admin/")["teams"][0]
            upstream.assert_not_awaited()
        self.assertEqual(saved["seat_price_quote"]["seat_price_mode"], quote["seat_price_mode"])
        self.assertEqual(saved["seat_price_quote"]["seat_price_basis"], quote["seat_price_basis"])
        for seat_type in ("standard", "premium"):
            saved_price = saved["seat_price_quote"]["seat_prices"][seat_type]
            returned_price = quote["seat_prices"][seat_type]
            for field in ("amount", "currency", "cny_amount", "fx_rate", "renewal_at",
                          "seat_type", "provider_seat_type", "quote_status"):
                if field in returned_price:
                    self.assertEqual(saved_price.get(field), returned_price[field])
        for field in ("expires_at", "current_members", "max_members", "status"):
            self.assertEqual(saved[field], self.row[field])
        self.assertNotIn("DO-NOT-LEAK", response.text)
        self.assertIn("no-store", response.headers["cache-control"])

    def test_manual_query_requests_both_types_and_saves_their_own_amounts(self):
        requested = []

        async def preview_for(*args, **kwargs):
            requested.append(kwargs["seat_type"])
            amount = 1234 if kwargs["seat_type"] == "standard" else 5678
            return provider_result(kwargs["seat_type"], amount_due={"amount": amount, "currency": "USD"})

        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=preview_for)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value={**FX, "cny_amount": "87.61"})):
            response = self.client.post(self.url, json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(requested, ["standard", "premium"])
        quote = response.json()["seat_price_quote"]
        self.assertEqual(quote["seat_price_mode"], "independent")
        self.assertEqual(quote["seat_prices"]["standard"]["amount"], "12.34")
        self.assertEqual(quote["seat_prices"]["premium"]["amount"], "56.78")

    def test_untyped_preview_cannot_replace_a_verified_typed_quote(self):
        good = self.query().json()["seat_price_quote"]
        response = self.query({**provider_result(), "provider_seat_type_verified": False})
        self.assertEqual(response.status_code, 502, response.text)
        stored = self.fixture.data("/admin/")["teams"][0]["seat_price_quote"]
        self.assertEqual(stored["seat_prices"], good["seat_prices"])
        self.assertTrue(stored["last_error"])

    def test_partial_failure_keeps_success_visible_and_does_not_copy_it_to_other_type(self):
        async def partial(*args, **kwargs):
            if kwargs["seat_type"] == "premium":
                return {"success": False, "status_code": 403, "error": "DO-NOT-LEAK"}
            return provider_result("standard")
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=partial)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value=FX)):
            response = self.client.post(self.url, json={})
        self.assertEqual(response.status_code, 200, response.text)
        quote = response.json()["seat_price_quote"]
        self.assertEqual(quote["seat_price_mode"], "independent")
        self.assertEqual(quote["seat_prices"]["standard"]["amount"], "12.34")
        self.assertIsNone(quote["seat_prices"]["premium"]["amount"])
        self.assertEqual(quote["seat_prices"]["premium"]["quote_status"], "error")
        self.assertIn("凭据", quote["seat_prices"]["premium"]["last_error"])
        self.assertNotIn("DO-NOT-LEAK", response.text)
        good = self.query().json()["seat_price_quote"]["seat_prices"]["premium"]
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=partial)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value=FX)):
            quote = self.client.post(self.url, json={}).json()["seat_price_quote"]
        premium = quote["seat_prices"]["premium"]
        self.assertEqual(premium["amount"], good["amount"])
        self.assertEqual(premium["queried_at"], good["queried_at"])
        self.assertEqual(premium["quote_status"], "stale")

    def test_legacy_independent_cache_does_not_certify_ignored_parameters(self):
        raw = {"account_id": "one", "seat_price_mode": "independent",
               "amount": "140.37", "currency": "THB", "cny_amount": "28.17",
               "renewal_at": "2026-10-03T13:14:38Z",
               "seat_prices": {kind: {"amount": "140.37", "currency": "THB",
                                     "cny_amount": "28.17", "provider_seat_type": provider}
                               for kind, provider in prices.SEAT_TYPES.items()}}
        row = SimpleNamespace(account_id="one", seat_price_quote_json=json.dumps(raw))
        result = prices.public_seat_quote(row)
        for kind in prices.SEAT_TYPES:
            self.assertIsNone(result["seat_prices"][kind]["amount"])
        self.assertEqual(result["untyped_preview"]["amount"], "140.37")
        self.assertEqual(result["renewal_at"], "2026-10-03T13:14:38Z")
        self.assertEqual(result["seat_price_mode"], "untyped")
        self.assertNotIn("SHOULD-NOT-LEAK", json.dumps(result))

    def test_standard_failure_does_not_hide_successful_premium(self):
        async def partial(*args, **kwargs):
            if kwargs["seat_type"] == "standard":
                return {"success": False, "status_code": 429}
            return provider_result("premium", amount_due={"amount": 5678, "currency": "USD"})
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=partial)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value=FX)):
            response = self.client.post(self.url, json={})
        self.assertEqual(response.status_code, 200, response.text)
        quote = response.json()["seat_price_quote"]
        self.assertEqual(quote["seat_price_mode"], "independent")
        self.assertIsNone(quote["seat_prices"]["standard"]["amount"])
        self.assertEqual(quote["seat_prices"]["premium"]["amount"], "56.78")
        self.assertNotIn("untyped_preview", quote)

    def test_total_deadline_keeps_already_completed_type(self):
        async def query_one(token, account, db, kind):
            if kind == "premium":
                await asyncio.sleep(1)
            return {"amount": "12.34", "currency": "USD", "provider_seat_type_verified": True,
                    "provider_seat_type": "default", "queried_at": get_now().isoformat()}
        with patch.object(prices, "_query_one_seat_price", side_effect=query_one), \
             patch.object(prices, "QUOTE_TIMEOUT_SECONDS", .02):
            response = self.client.post(self.url, json={})
        self.assertEqual(response.status_code, 200, response.text)
        quote = response.json()["seat_price_quote"]
        self.assertEqual(quote["seat_price_mode"], "independent")
        self.assertEqual(quote["seat_prices"]["standard"]["amount"], "12.34")
        self.assertIsNone(quote["seat_prices"]["premium"]["amount"])
        self.assertIn("超时", quote["seat_prices"]["premium"]["last_error"])
        self.assertNotIn(self.team_id, prices._active_queries)

    def test_manual_query_only_needs_python310_asyncio_api(self):
        supported = SimpleNamespace(wait_for=asyncio.wait_for, TimeoutError=asyncio.TimeoutError)
        with patch.object(prices, "asyncio", supported):
            response = self.query()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["seat_price_quote"]["seat_price_mode"], "independent")

    def test_total_timeout_preserves_cache_and_releases_query_lock(self):
        good = self.query().json()["seat_price_quote"]
        cancelled = []

        async def slow(*args):
            try:
                await asyncio.sleep(1)
            finally:
                cancelled.append(True)
        with patch.object(prices, "_query_one_seat_price", side_effect=slow), \
             patch.object(prices, "QUOTE_TIMEOUT_SECONDS", .02):
            response = self.client.post(self.url, json={})
        self.assertEqual(response.status_code, 502)
        self.assertIn("超时", response.json()["error"])
        self.assertEqual(cancelled, [True])
        self.assertNotIn(self.team_id, prices._active_queries)
        stored = self.fixture.data("/admin/")["teams"][0]["seat_price_quote"]
        self.assertEqual(stored["seat_prices"], good["seat_prices"])
        self.assertEqual(self.query().status_code, 200)

    def test_billing_projection_uses_fresh_source_and_never_entitlement_expiry(self):
        row = SimpleNamespace(account_id="one", expires_at="2026-10-04 03:14:38",
                              seat_price_quote_json=None, remote_seat_capacity=None)
        self.assertIsNone(prices.public_billing_period(row)["billing_period_ends_at"])
        row.remote_seat_capacity = json.dumps({"_billing": {
            "period_ends_at": "2026-10-03 21:14:38", "source": "subscription.active_until",
            "checked_at": "2026-09-28T12:00:00+00:00"}})
        self.assertEqual(prices.public_billing_period(row)["billing_period_ends_at"],
                         "2026-10-03 21:14:38")
        row.seat_price_quote_json = json.dumps({
            "account_id": "one", "renewal_at": "2026-11-03T13:14:38Z",
            "queried_at": "2026-09-28T21:00:00"})
        self.assertEqual(prices.public_billing_period(row)["billing_period_ends_at"],
                         "2026-11-03T13:14:38Z")
        row.remote_seat_capacity = json.dumps({"_billing": {
            "period_ends_at": None, "error": "BILLING_DATE_MISSING",
            "checked_at": "2026-09-28T22:00:00"}})
        self.assertEqual(prices.public_billing_period(row)["billing_period_ends_at"],
                         "2026-11-03T13:14:38Z")

    def test_failure_preserves_last_success_and_redacts_provider_errors(self):
        good = self.query().json()["seat_price_quote"]
        response = self.query({"success": False, "status_code": 403,
                               "error": "Bearer DO-NOT-LEAK upstream private details"})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("DO-NOT-LEAK", response.text)
        stored = self.fixture.data("/admin/")["teams"][0]["seat_price_quote"]
        self.assertEqual(stored["queried_at"], good["queried_at"])
        self.assertEqual(stored["amount"], good["amount"])
        self.assertTrue(stored["last_error"])
        self.assertGreaterEqual(stored["last_attempt_at"], good["last_attempt_at"])

    def test_conversion_failure_still_saves_original_and_renewal(self):
        failed = {**FX, "cny_amount": None, "fx_rate": None, "fx_date": None, "fx_error": "汇率暂不可用"}
        response = self.query(fx=failed)
        self.assertEqual(response.status_code, 200)
        quote = response.json()["seat_price_quote"]
        self.assertIsNone(quote["cny_amount"])
        self.assertEqual(quote["amount"], "12.34")
        self.assertEqual(quote["renewal_at"], "2026-10-28T01:30:00+00:00")

    def test_session_admin_and_csrf_are_required_and_get_never_queries(self):
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock()) as upstream:
            self.assertEqual(self.client.get(self.url).status_code, 405)
            self.client.headers.pop("X-CSRF-Token")
            self.assertEqual(self.client.post(self.url, json={}, headers={"Origin": "http://testserver"}).status_code, 403)
            self.fixture.login_as(2)
            self.assertEqual(self.client.post(self.url, json={}).status_code, 403)
            upstream.assert_not_awaited()

    def test_token_account_mismatch_is_rejected_without_network(self):
        async def change():
            async with self.Session() as db:
                row = await db.get(Team, self.team_id)
                row.access_token_encrypted = encryption_service.encrypt_token(jwt.encode(
                    {"https://api.openai.com/auth": {"chatgpt_account_id": "other-account"}},
                    "test-only-signing-key-not-a-real-credential", algorithm="HS256"))
                await db.commit()
        asyncio.run(change())
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock()) as upstream:
            self.assertEqual(self.client.post(self.url, json={}).status_code, 400)
            upstream.assert_not_awaited()

    def test_account_changed_during_query_cannot_receive_old_quote(self):
        async def upstream(*args, **kwargs):
            async with self.Session() as db:
                row = await db.get(Team, self.team_id)
                row.account_id = "changed-account"
                await db.commit()
            return provider_result()
        with patch.object(prices.chatgpt_service, "preview_single_seat_cost", AsyncMock(side_effect=upstream)), \
             patch.object(prices, "cny_conversion", AsyncMock(return_value=FX)):
            result = self.client.post(self.url, json={})
        self.assertEqual(result.status_code, 409)
        self.assertIsNone(self.fixture.data("/admin/")["teams"][0]["seat_price_quote"])

    def test_old_result_cannot_overwrite_newer_snapshot(self):
        self.query()
        async def save_old():
            async with self.Session() as db:
                row = await db.get(Team, self.team_id)
                await prices._save(db, self.team_id, row.account_id, row.access_token_encrypted,
                                   get_now() - timedelta(hours=1), quote={"amount": "99999"})
        with self.assertRaises(prices.QuoteError):
            asyncio.run(save_old())
        self.assertEqual(self.fixture.data("/admin/")["teams"][0]["seat_price_quote"]["amount"], "12.34")


if __name__ == "__main__":
    unittest.main()
