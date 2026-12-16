"""Regression coverage for real list queries, IDs, paging and historical links."""
import html
import io
import re
import unittest
import zipfile
import xml.etree.ElementTree as ET
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_admin, require_agent, require_super_admin_session
from app.models import (Account, AgentWallet, AgentOrder, AgentOrderItem, AgentCodeAllocation,
    AgentCdk, CardProduct, RechargeCardBatch, RechargeCard, RedemptionCode, RedemptionRecord, Team)
from app.routes import admin, agent_portal, agent_admin
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.utils.time_utils import get_now


class BusinessListQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_summary_follows_filters_not_pagination_and_is_read_only(self):
        async with self.Session() as db:
            db.add(RedemptionCode(id=9, code="UNUSED-VALID", product_id=1, pool_type="normal",
                status="unused", expires_at=get_now() + timedelta(days=1)))
            await db.commit()
        before = await self.snapshot()
        listing = await self.get_json("/admin/codes", {"per_page": 1, "product_id": 1})
        self.assertEqual(len(listing["codes"]), 1)
        self.assertEqual(listing["list_stats"]["total"], 5)
        self.assertEqual(listing["list_stats"]["used"], 3)
        self.assertEqual(listing["list_stats"]["unused"], 2)
        filtered = await self.get_json("/admin/codes", {"search": "UNUSED-VALID"})
        self.assertEqual(filtered["list_stats"]["total"], 1)
        self.assertEqual(filtered["list_stats"]["used"], 0)
        self.assertEqual(before, await self.snapshot())

    async def test_customer_summary_and_effective_levels_are_batched_and_read_only(self):
        from app.models import AgentLevel, CommerceMembership, DistributionGrant, Setting
        async with self.Session() as db:
            db.add(Setting(key="commerce_v3_enabled", value="true"))
            db.add(AgentLevel(rank=0, name="Base", discount_bps=10000, consumption_threshold=0))
            db.add(AgentLevel(rank=1, name="Gold", discount_bps=9000, consumption_threshold=100))
            db.add(CommerceMembership(account_id=1, qualified_amount=500))
            db.add(DistributionGrant(account_id=1, active=True, expires_at=get_now() - timedelta(days=1)))
            db.add(Account(id=50, username="deleted-member", email="gone@example.test", password_hash="unused",
                           role="agent", status="deleted"))
            db.add(Account(id=51, username="disabled-member", email="off@example.test", password_hash="unused",
                           role="agent", status="disabled", distribution_enabled=True))
            await db.commit()
        listing = await self.get_json("/admin/agents", {"per_page": 1})
        self.assertEqual(listing["account_stats"], {
            "total": 4, "active": 2, "distributors": 0, "disabled": 1, "deleted": 1, "pending": 0,
            "available_balance_minor": 200000, "scope": "keyword_all_statuses", "balance_scope": "all_agents"})
        found = await self.get_json("/admin/agents", {"q": "query-agent-1"})
        row = found["items"][0]
        self.assertEqual((row["level_name"], row["discount_bps"], row["distribution_enabled"]), ("Gold", 9000, False))
        deleted = await self.get_json("/admin/agents", {"status": "deleted"})
        self.assertEqual([row["id"] for row in deleted["items"]], [50])
        async with self.Session() as db:
            self.assertEqual((await db.get(Account, 1)).current_level_rank, 0)

    async def test_expired_multi_cards_never_count_as_unused_before_cleanup(self):
        async with self.Session() as db:
            multi = await db.get(RedemptionCode, 3)
            multi.warranty_deadline = get_now() - timedelta(seconds=1)
            await db.commit()
        listing = await self.get_json("/admin/codes", {"search": "QUERY-MULTI"})
        self.assertEqual(listing["list_stats"]["invalid"], 1)
        self.assertEqual(listing["list_stats"]["unused"], 0)
        async with self.Session() as db:
            multi = await db.get(RedemptionCode, 3)
            multi.used_redemptions = 1
            await db.commit()
        listing = await self.get_json("/admin/codes", {"search": "QUERY-MULTI"})
        self.assertEqual(listing["list_stats"]["used"], 1)

    async def test_wallet_refund_advice_api_is_read_only_and_uses_paid_receipts(self):
        from app.models import EpayRechargeOrder, WalletLedger
        async with self.Session() as db:
            wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == 1))
            db.add(EpayRechargeOrder(id=1, agent_id=1, order_no="SYNTHETIC-ADVICE",
                amount_minor=100000, payment_amount_minor=100000, status="paid"))
            db.add(WalletLedger(wallet_id=wallet.id, agent_id=1, amount=100000,
                balance_before=0, balance_after=100000, ledger_type="recharge",
                reference_type="epay_recharge", reference_id="1", idempotency_key="epay:1"))
            await db.commit()
        before = await self.snapshot()
        result = await self.get_json("/admin/agents/1/refund-advice")
        self.assertEqual(result["suggested_minor"], 100000)
        self.assertEqual(result["status"], "ready")
        detail = await self.get_json("/admin/agents/1")
        self.assertEqual(detail["refund_advice"]["suggested_minor"], 100000)
        self.assertEqual(before, await self.snapshot())
        self.assertEqual((await self.client.get("/admin/agents/99999/refund-advice")).status_code, 404)

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.when = (get_now() - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        self.day = self.when.date().isoformat()
        async with self.Session() as db:
            db.add_all([Account(id=i, username=f"query-agent-{i}", email=f"agent-{i}@example.test",
                password_hash="unused", role="agent", status="active", distribution_enabled=(i == 1)) for i in (1, 2)])
            db.add_all([AgentWallet(agent_id=i, balance=100000, frozen_amount=0) for i in (1, 2)])
            db.add(CardProduct(id=1, sku="QUERY-PRODUCT", name="已下架的测试商品", standard_price=100, status="disabled"))
            db.add_all([Team(id=i, email=f"owner-{i}@example.test", account_id=f"upstream-{i}",
                team_name=f"工作区 {i}", access_token_encrypted="unused", status="active") for i in range(1, 31)])
            for i, code in ((1, "QUERY-CARD"), (2, "QUERY-CARD-LONGER"), (3, "QUERY-MULTI"), (4, "QUERY-MISSING")):
                db.add(RedemptionCode(id=i, code=code, product_id=1, pool_type="normal", status="used" if i != 3 else "unused",
                    used_at=self.when if i != 3 else None, used_by_email="buyer@example.test" if i != 3 else None,
                    created_at=self.when, redemption_policy="multi_account" if i == 3 else "standard",
                    warranty_state="inactive" if i == 3 else None, has_warranty=False))
            for i in range(1, 31):
                db.add(RedemptionRecord(id=i, email=f"buyer-{i}@example.test", code="QUERY-CARD", team_id=i,
                    account_id=f"upstream-{i}", redeemed_at=self.when, seat_type="premium" if i == 30 else "standard"))
            # Legacy history may survive a removed workspace; its internal ID must still be visible.
            db.add(RedemptionRecord(id=31, email="history@example.test", code="QUERY-CARD-LONGER", team_id=999,
                account_id="upstream-history", redeemed_at=self.when, status="revoked", revoked_at=self.when))
            for i in range(1, 46):
                db.add(AgentOrder(id=i, agent_id=2 if i == 45 else 1, idempotency_key=f"query-order-{i}",
                    total_amount=i * 100, created_at=self.when))
                db.add(AgentOrderItem(id=i, order_id=i, product_id=1, quantity=2 if i == 1 else 1,
                    unit_price=100, line_total=200 if i == 1 else 100))
            db.add_all([AgentCodeAllocation(id=i, agent_id=1, order_item_id=1, redemption_code_id=i,
                status="redeemed", redeemed_at=self.when) for i in (1, 2)])
            await db.commit()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="isolated-list-test")
        self.app.include_router(admin.router)
        self.app.include_router(agent_portal.router)
        self.app.include_router(agent_admin.router)
        async def database():
            async with self.Session() as db:
                yield db
        async def agent(request: Request):
            return {"principal_id": int(request.headers.get("X-Test-Agent", "1")), "role": "agent"}
        self.app.dependency_overrides[get_db] = database
        self.app.dependency_overrides[require_admin] = lambda: {"principal_id": 1, "role": "super_admin"}
        self.app.dependency_overrides[require_super_admin_session] = lambda: {"principal_id": 1, "role": "super_admin"}
        self.app.dependency_overrides[require_agent] = agent
        self.context = patch.object(admin, "build_admin_base_context", AsyncMock(return_value={}))
        self.context.start()
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.context.stop()
        await self.engine.dispose()
        settings_service.clear_cache()

    async def get_json(self, url, params=None, headers=None):
        response = await self.client.get(url, params=params, headers={"X-Workspace-Data": "1", **(headers or {})})
        self.assertEqual(response.status_code, 200, response.text[:800])
        return response.json()

    async def snapshot(self):
        async with self.Session() as db:
            return {model.__tablename__: [tuple(r) for r in (await db.execute(select(model.__table__))).all()]
                for model in (Team, RedemptionRecord, RedemptionCode, AgentOrder, AgentCodeAllocation, AgentWallet)}

    async def test_ordinary_usage_is_deduplicated_and_consistent_across_card_and_order_details(self):
        async with self.Session() as db:
            db.add(RedemptionRecord(email=" BUYER-1@EXAMPLE.TEST ", code="QUERY-CARD", team_id=1,
                account_id="upstream-1", status="active", redeemed_at=self.when))
            warranty = await db.get(RedemptionCode, 2)
            warranty.has_warranty = True
            warranty.warranty_expires_at = get_now() + timedelta(days=3)
            await db.commit()
        before = await self.snapshot()
        listing = await self.get_json("/admin/codes", {"search": "QUERY-CARD"})
        cards = {card["id"]: card for card in listing["codes"]}
        # Multiple records for one normalized email count once; genuine overruns stay visible.
        self.assertEqual(cards[1]["binding_summary"], "30/1")
        self.assertEqual(cards[1]["redemption_summary"], "可用 0 次")
        self.assertEqual(cards[2]["binding_summary"], "0/1")
        self.assertEqual(cards[2]["redemption_summary"], "首次已用 · 原邮箱售后")
        admin_order = await self.get_json("/admin/agent-orders/1")
        agent_order = await self.get_json("/agent/orders/1")
        for code_id in (1, 2):
            detail = (await self.get_json(f"/admin/codes/{code_id}/detail"))["card"]
            admin_card = next(card for item in admin_order["order"]["items"] for card in item["allocations"] if card["redemption_code_id"] == code_id)
            agent_card = next(card for card in agent_order["order"]["delivery_items"] if card["redemption_code_id"] == code_id)
            for key in ("binding_summary", "redemption_summary", "binding_count", "redemption_record_count"):
                self.assertEqual([detail[key], admin_card[key], agent_card[key]], [cards[code_id][key]] * 3)
        self.assertEqual(before, await self.snapshot())
        response = await self.client.get("/agent/orders/1", headers={"X-Test-Agent": "2", "X-Workspace-Data": "1"})
        self.assertEqual(response.status_code, 404)

    async def test_ordinary_usage_handles_unused_expired_restored_and_json_without_invented_bindings(self):
        from app.utils.card_usage import ordinary_card_usage
        async with self.Session() as db:
            restored = await db.get(RedemptionCode, 2)
            restored.status, restored.used_at = "unused", None
            samples = [
                RedemptionCode(id=5, code="UNUSED", status="unused", expires_at=get_now() + timedelta(days=1)),
                RedemptionCode(id=6, code="OLD", status="unused", expires_at=get_now() - timedelta(days=1)),
                RedemptionCode(id=7, code="JSON", status="used", used_at=self.when, delivery_mode_snapshot="json"),
            ]
            db.add_all(samples)
            await db.flush()
            summaries = await ordinary_card_usage(db, [restored, *samples])
            self.assertEqual(summaries[2]["redemption_summary"], "可用 1 次")
            self.assertEqual(summaries[5]["binding_summary"], "0/1")
            self.assertEqual(summaries[5]["redemption_summary"], "可用 1 次")
            self.assertEqual(summaries[6]["redemption_summary"], "已失效")
            self.assertIsNone(summaries[7]["binding_count"])
            self.assertEqual(summaries[7]["binding_summary"], "不适用")

    async def test_generated_cards_return_real_ids_and_product_rules_without_reserving_seats(self):
        from app.models import SeatReservation
        async with self.Session() as db:
            product = await db.get(CardProduct, 1)
            product.seat_allocation_mode = "order"
            await db.commit()
        for generation in ("single", "batch"):
            response = await self.client.post("/admin/codes/generate", json={
                "type": generation, "count": 2, "product_id": 1, "delivery_mode": "invite",
                "seat_type": "premium", "expires_days": 5, "valid_hours_after_use": 12,
                "has_warranty": True, "warranty_hours": 24, "validity_start_mode": "generation", "timing_buffer_minutes": 30,
            })
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(len(result["created_cards"]), 1 if generation == "single" else 2)
            for card in result["created_cards"]:
                detail = (await self.get_json(f"/admin/codes/{card['id']}/detail"))["card"]
                self.assertEqual(detail["code"], card["code"])
                self.assertEqual((detail["product_id"], detail["seat_type"], detail["valid_hours_after_redeem"], detail["warranty_hours"]), (1, "premium", 12, 24))
                self.assertEqual(detail["binding_summary"], "0/1")
                self.assertEqual(detail["redemption_summary"], "可用 1 次")
                self.assertEqual(detail["validity_start_mode"], "generation")
        async with self.Session() as db:
            self.assertEqual(list((await db.execute(select(SeatReservation))).scalars()), [])

    async def test_internal_ids_names_historical_team_and_details_are_read_only(self):
        before = await self.snapshot()
        page = await self.get_json("/admin/records", {"team_id": 30})
        self.assertEqual(page["pagination"]["total"], 1)
        row = page["records"][0]
        self.assertEqual((row["id"], row["team_id"], row["team_name"], row["account_id"]), (30, 30, "工作区 30", "upstream-30"))
        self.assertEqual((row["redemption_code_id"], row["order_id"], row["seat_type"]), (1, 1, "premium"))
        exact = await self.get_json("/admin/records", {"record_id": 30})
        detail = await self.get_json("/admin/records/30")
        self.assertEqual(exact["records"], [detail["record"]])
        history = await self.get_json("/admin/records/31")
        self.assertEqual(history["record"]["team_id"], 999)
        self.assertIsNone(history["record"]["team_name"])
        premium = await self.get_json("/admin/records", {"seat_type": "premium"})
        self.assertEqual([r["id"] for r in premium["records"]], [30])
        self.assertEqual((await self.client.get("/admin/records/99999")).status_code, 404)
        self.assertEqual(before, await self.snapshot())

    async def test_record_sort_is_global_stable_and_filters_precede_paging(self):
        ids = []
        for page in (1, 2, 3):
            data = await self.get_json("/admin/records", {"sort": "redeemed_at", "order": "asc", "page": page, "per_page": 11})
            ids += [r["id"] for r in data["records"]]
        self.assertEqual(ids, list(range(1, 32)))
        exact = await self.get_json("/admin/records", {"record_id": 30, "per_page": 1, "start_date": self.day, "end_date": self.day})
        self.assertEqual([r["id"] for r in exact["records"]], [30])
        empty = await self.get_json("/admin/records", {"start_date": "2099-01-01", "end_date": "2099-01-01"})
        self.assertEqual((empty["records"], empty["stats"]["total"]), ([], 0))

    async def test_invalid_dates_ids_and_sort_are_explicit_errors(self):
        for params in ({"team_id": "0"}, {"record_id": "not-an-id"}, {"record_id": "99999999999999999999999"},
                       {"start_date": "2026-99-01"}, {"start_date": "2026-09-02", "end_date": "2026-09-01"},
                       {"sort": "secret"}, {"order": "random"}):
            response = await self.client.get("/admin/records", params=params)
            self.assertEqual(response.status_code, 422, (params, response.text))

    async def test_code_detail_and_export_match_exact_ids_and_business_filters(self):
        detail = await self.get_json("/admin/codes/1/detail")
        self.assertEqual(detail["record_total"], 30)
        self.assertTrue(all(r["code"] == "QUERY-CARD" for r in detail["records"]))
        exact = await self.get_json("/admin/records", {"redemption_code_id": 1})
        self.assertEqual(exact["pagination"]["total"], 30)
        params = {"product_id": 1, "state": "inactive", "redemption_policy": "multi_account", "start_date": self.day, "end_date": self.day}
        listing = await self.get_json("/admin/codes", params)
        self.assertEqual([r["id"] for r in listing["codes"]], [3])
        self.assertEqual(listing["codes"][0]["product_name"], "已下架的测试商品")
        self.assertTrue(any(p["id"] == 1 for p in listing["card_products"]))
        exported = await self.client.get("/admin/codes/export", params=params)
        self.assertEqual(exported.status_code, 200, exported.text[:200] if exported.status_code != 200 else "")
        with zipfile.ZipFile(io.BytesIO(exported.content)) as workbook:
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            rows = ET.fromstring(workbook.read("xl/worksheets/sheet1.xml")).findall("s:sheetData/s:row", ns)
            self.assertEqual(len(rows), 2)
            strings = ET.fromstring(workbook.read("xl/sharedStrings.xml"))
            text = ["".join(t.itertext()) for t in strings.findall("s:si", ns)]
            self.assertIn("QUERY-MULTI", text)
            self.assertNotIn("QUERY-CARD", text)
        missing = await self.get_json("/admin/codes", {"state": "usage_missing"})
        self.assertEqual([r["id"] for r in missing["codes"]], [4])

    async def test_orders_do_not_duplicate_and_sort_before_paging(self):
        match = await self.get_json("/admin/agent-orders", {"q": "QUERY-CARD"})
        self.assertEqual(match["pagination"]["total"], 1)
        largest = await self.get_json("/admin/agent-orders", {"sort": "total_amount", "order": "desc", "per_page": 1})
        self.assertEqual(largest["items"][0]["id"], 45)
        second = await self.get_json("/admin/agent-orders", {"sort": "total_amount", "order": "asc", "page": 2, "per_page": 1})
        self.assertEqual(second["items"][0]["id"], 2)
        future = await self.get_json("/admin/agent-orders", {"start_date": "2099-01-01"})
        self.assertEqual(future["pagination"]["total"], 0)

    async def test_agent_order_dates_ownership_and_html_pager(self):
        params = {"q": "测试商品", "status": "paid", "start_date": self.day, "end_date": self.day, "sort": "id", "order": "asc"}
        data = await self.get_json("/agent/orders", params)
        self.assertEqual(data["pagination"]["total"], 44)
        self.assertEqual(data["orders"][0]["id"], 1)
        other = await self.get_json("/agent/orders", params, {"X-Test-Agent": "2"})
        self.assertEqual([r["id"] for r in other["orders"]], [45])
        future = await self.get_json("/agent/orders", {"start_date": "2099-01-01"})
        self.assertEqual(future["orders"], [])
        response = await self.client.get("/agent/orders", params={**params, "page": 2})
        self.assertEqual(response.status_code, 200, response.text[:500])
        links = re.findall(r'href="([^"]+)"', response.text)
        page_links = [url for url in links if "page=" in url]
        self.assertTrue(page_links)
        for url in page_links:
            query = parse_qs(urlsplit(html.unescape(url)).query)
            for key, value in params.items():
                self.assertEqual(query[key], [value])
        self.assertIn('value="paid" selected', response.text)

    async def test_more_than_200_recharge_batches_and_cdks_are_accessible(self):
        async with self.Session() as db:
            for i in range(1, 206):
                db.add(RechargeCardBatch(id=i, batch_no=f"BATCH-{i:04d}", amount=i, quantity=1, created_at=self.when))
                db.add(RechargeCard(batch_id=i, code_hash=f"recharge-{i}", amount=i, status="unused"))
                db.add(AgentCdk(id=i, generated_by_agent_id=1, code_hash=f"cdk-{i}", recipient_type="agent",
                    recipient_account_id="*", face_value=i, debit_amount=i, idempotency_key=f"cdk-{i}", created_at=self.when))
            db.add(AgentCdk(id=206, generated_by_agent_id=2, code_hash="cdk-other", recipient_type="agent",
                recipient_account_id="*", face_value=1, debit_amount=1, idempotency_key="cdk-other", created_at=self.when))
            await db.commit()
        batches = await self.get_json("/admin/recharge-cards", {"per_page": 100, "page": 3, "sort": "id", "order": "asc"})
        self.assertEqual([r["id"] for r in batches["items"]], list(range(201, 206)))
        self.assertEqual(batches["stats"], {"batches": 205, "cards": 205, "unused": 205, "used": 0})
        oldest = await self.get_json("/admin/recharge-cards", {"q": "BATCH-0001"})
        self.assertEqual(oldest["pagination"]["total"], 1)
        for params in ({"per_page": 100, "page": 3}, {"cdk_id": 206}):
            response = await self.client.get("/agent/cdks", params=params)
            self.assertEqual(response.status_code, 403)
        response = await self.client.get("/agent/cdks/page", params={"status": "unused", "page": 2})
        self.assertEqual(response.status_code, 403, response.text[:500])
        async with self.Session() as db:
            self.assertEqual(await db.scalar(select(func.count(AgentCdk.id))), 206)


if __name__ == "__main__":
    unittest.main()
