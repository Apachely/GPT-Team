from datetime import datetime, timedelta
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.database import Base
from app.models import Account, AgentOrder, AgentOrderItem, CardProduct
from app.routes.agent_portal import _commerce_period, _commerce_trend, commerce_sales, commerce_stats


class CommerceTrendTests(unittest.TestCase):
    def test_last_seven_days_are_calendar_days_including_today(self):
        with patch("app.routes.agent_portal.get_now", return_value=datetime(2026, 9, 24, 5, 50)):
            begin, finish = _commerce_period("7d", None, None)
        self.assertEqual(begin, datetime(2026, 9, 18))
        self.assertEqual(finish, datetime(2026, 9, 25))
        self.assertEqual(len(_commerce_trend([], begin, finish)), 7)

    def test_hourly_buckets_include_zero_hours_and_preserve_net_totals(self):
        begin = datetime(2026, 9, 24)
        rows = [{"created_at": begin, "net": 1200}, {"created_at": begin + timedelta(hours=23, minutes=59), "net": 0}]
        result = _commerce_trend(rows, begin, begin + timedelta(days=1))
        self.assertEqual(len(result), 24)
        self.assertEqual(result[0]["sales_amount_minor"], 1200)
        self.assertEqual(result[-1]["order_count"], 1)
        self.assertEqual(sum(row["order_count"] for row in result), 2)
        self.assertEqual(sum(row["sales_amount_minor"] for row in result), 1200)
        self.assertTrue(result[0]["time"].endswith("+08:00"))

    def test_long_ranges_are_bounded_without_dropping_orders(self):
        begin = datetime(2020, 1, 1)
        finish = datetime(2026, 9, 24)
        rows = [{"created_at": begin + timedelta(days=day), "net": 100} for day in range((finish - begin).days)]
        result = _commerce_trend(rows, begin, finish)
        self.assertLessEqual(len(result), 61)
        self.assertEqual(sum(row["order_count"] for row in result), len(rows))
        self.assertEqual(sum(row["sales_amount_minor"] for row in result), len(rows) * 100)


class CommerceReportingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.begin = datetime(2026, 9, 24)
        async with self.Session() as db:
            db.add_all([Account(id=aid, username=f"report-{aid}", email=f"report-{aid}@example.test", password_hash="fixture", role="agent",
                                status="active", distribution_enabled=True) for aid in (1, 2)])
            db.add(CardProduct(id=1, sku="REPORT", name="Report fixture", standard_price=1000))
            await db.flush()
            for oid in range(1, 29):
                status = "paid" if oid <= 25 else {26: "refunded", 27: "pending", 28: "paid"}[oid]
                order = AgentOrder(id=oid, agent_id=2 if oid == 28 else 1, idempotency_key=f"report-{oid}",
                                   status=status, total_amount=1200, refunded_amount=1200 if oid == 26 else 0,
                                   platform_commission_amount=20, created_at=self.begin + timedelta(minutes=oid))
                db.add(order)
                await db.flush()
                db.add(AgentOrderItem(order_id=oid, product_id=1, quantity=1, unit_price=1200, line_total=1200,
                                     acquisition_price_snapshot=1000, standard_price_snapshot=1000))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_summary_trend_and_pagination_share_scope_without_mutating_money(self):
        with patch("app.routes.agent_portal._require_distribution_authorized", new=AsyncMock()):
            async with self.Session() as db:
                arguments = {"principal": {"principal_id": 1}, "db": db, "start": "2026-09-24", "end": "2026-09-25"}
                summary = await commerce_stats(**arguments)
                first = await commerce_sales(**arguments, page=1, page_size=20)
                second = await commerce_sales(**arguments, page=2, page_size=20)
                refunded = await commerce_sales(**arguments, status="refunded")
                self.assertEqual(summary["order_count"], 26)
                self.assertEqual(summary["sales_amount_minor"], 30000)
                self.assertEqual(summary["gross_amount_minor"], 31200)
                self.assertEqual(summary["refund_amount_minor"], 1200)
                self.assertEqual(summary["refunded_order_count"], 1)
                self.assertEqual(summary["sales_amount_minor"], summary["platform_sales_amount_minor"] +
                                 summary["agent_markup_amount_minor"] + summary["platform_commission_amount_minor"])
                self.assertEqual(sum(row["sales_amount_minor"] for row in summary["trend"]), 30000)
                self.assertEqual(sum(row["order_count"] for row in summary["trend"]), 26)
                self.assertEqual((len(first["items"]), len(second["items"]), first["total"]), (20, 6, 26))
                self.assertEqual(refunded["total"], 1)
                self.assertEqual(refunded["items"][0]["amount_minor"], 0)
                self.assertTrue(all(row["agent_id"] == 1 for row in first["items"] + second["items"]))
                self.assertEqual((await db.get(AgentOrder, 26)).refunded_amount, 1200)
