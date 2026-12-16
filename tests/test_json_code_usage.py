"""JSON code usage is evidenced by delivery history, without synthetic invites."""
import unittest
from datetime import timedelta

from sqlalchemy import func, select

import test_hourly_validity as fixtures
from app.models import (
    CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent,
    RedemptionCode, RedemptionRecord, SeatReservation, Team,
)
from app.services.redemption import RedemptionService
from app.utils.time_utils import get_now


class JsonCodeUsageTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HourlyValidityBehaviorTests.asyncSetUp
    asyncTearDown = fixtures.HourlyValidityBehaviorTests.asyncTearDown

    async def code(self, session, number, *, mode="json", **values):
        defaults = dict(id=number, code=f"OFFLINE-USAGE-{number}", delivery_mode_snapshot=mode,
            pool_type="normal", status="used", used_at=get_now() - timedelta(minutes=5),
            used_by_email="offline-customer@example.com", has_warranty=False)
        defaults.update(values)
        code = RedemptionCode(**defaults)
        session.add(code)
        await session.flush()
        return code

    async def delivery(self, session, code, *, status="delivered", asset_status="delivered", asset_exists=True):
        if asset_exists:
            session.add(CredentialAsset(id=code.id, asset_uuid=f"offline-asset-{code.id}",
                email_normalized=f"offline-asset-{code.id}@example.com", status=asset_status,
                payload_encrypted="DO-NOT-DECRYPT", payload_fingerprint=f"offline-fingerprint-{code.id}"))
            await session.flush()
        record = CredentialDeliveryRecord(id=code.id, redemption_code_id=code.id,
            asset_id=code.id, status=status, delivery_token_hash=f"offline-hash-{code.id}",
            delivery_token_expires_at=get_now() + timedelta(hours=1),
            delivered_at=get_now() if status != "pending" else None)
        session.add(record)
        await session.flush()
        return record

    async def invite(self, session, code):
        if await session.get(Team, 1) is None:
            session.add(Team(id=1, email="offline-owner@example.com", account_id="offline-workspace",
                access_token_encrypted="unused", pool_type="normal", status="active"))
            await session.flush()
        session.add(RedemptionRecord(code=code.code, team_id=1, account_id="offline-workspace",
                                    email=code.used_by_email, status="active", redeemed_at=code.used_at))
        await session.flush()

    async def listing_and_stats(self, session):
        service = RedemptionService()
        listing = await service.get_all_codes(session, per_page=100)
        stats = await service.get_stats(session)
        self.assertTrue(listing["success"], listing)
        rows = {row["id"]: row for row in listing["codes"]}
        self.assertEqual(stats["usage_missing"], sum(row["display_status"] == "usage_missing" for row in rows.values()))
        return rows, stats

    async def test_json_delivery_history_counts_as_usage_and_reads_preserve_all_rows(self):
        async with self.Session() as session:
            for number, (status, asset_status) in enumerate((
                ("pending", "delivered"), ("delivered", "delivered"),
                ("replaced", "quarantined"), ("revoked", "revoked"),
            ), 1):
                code = await self.code(session, number)
                delivery = await self.delivery(session, code, status=status, asset_status=asset_status)
                session.add(CredentialDownloadEvent(delivery_id=delivery.id, asset_id=code.id,
                    source="redemption", outcome="sent", http_status=200, bytes_returned=123))
            await session.commit()
            protected = (RedemptionCode, CredentialAsset, CredentialDeliveryRecord, CredentialDownloadEvent)
            before = {model.__tablename__: (await session.execute(select(model.__table__).order_by(model.id))).all()
                      for model in protected}

            rows, stats = await self.listing_and_stats(session)

            self.assertEqual(stats["usage_missing"], 0)
            for number, row in rows.items():
                self.assertEqual(row["display_status"], "used")
                self.assertEqual(row["display_status_label"], "已使用")
                self.assertEqual(row["usage_record_count"], 1)
                self.assertEqual(row["json_delivery_id"], number)
            self.assertEqual(await session.scalar(select(func.count(RedemptionRecord.id))), 0)
            after = {model.__tablename__: (await session.execute(select(model.__table__).order_by(model.id))).all()
                     for model in protected}
            self.assertEqual(before, after)

    async def test_missing_json_delivery_or_asset_is_still_reported(self):
        async with self.Session() as session:
            await self.code(session, 1)
            dangling = await self.code(session, 2)
            await self.delivery(session, dangling, asset_exists=False)
            wrong_kind = await self.code(session, 3)
            await self.invite(session, wrong_kind)
            await session.commit()

            rows, stats = await self.listing_and_stats(session)

            self.assertEqual(stats["usage_missing"], 3)
            for row in rows.values():
                self.assertEqual(row["display_status"], "usage_missing")
                self.assertEqual(row["usage_record_count"], 0)
                self.assertIsNone(row["json_delivery_id"])

    async def test_invite_codes_require_invite_history_even_if_json_delivery_exists(self):
        async with self.Session() as session:
            complete = await self.code(session, 1, mode="invite")
            await self.invite(session, complete)
            await self.code(session, 2, mode="invite")
            wrong_kind = await self.code(session, 3, mode="invite")
            await self.delivery(session, wrong_kind)
            await session.commit()

            rows, stats = await self.listing_and_stats(session)

            self.assertEqual(stats["usage_missing"], 2)
            self.assertEqual(rows[1]["display_status"], "used")
            self.assertEqual(rows[1]["usage_record_count"], 1)
            for number in (2, 3):
                self.assertEqual(rows[number]["display_status"], "usage_missing")
                self.assertEqual(rows[number]["usage_record_count"], 0)
            self.assertTrue(all(row["json_delivery_id"] is None for row in rows.values()))

    async def test_terminal_code_status_and_history_are_distinct_from_missing_usage(self):
        async with self.Session() as session:
            expired_at = get_now() - timedelta(hours=1)
            for number in (1, 2):
                code = await self.code(session, number, status="expired", used_at=expired_at - timedelta(hours=1),
                    valid_hours_after_redeem=1, valid_until_at=expired_at)
                if number == 1:
                    await self.delivery(session, code, asset_status="expired")
            destroyed = await self.code(session, 3, status="destroyed")
            await self.delivery(session, destroyed, status="revoked", asset_status="revoked")
            await self.code(session, 4, mode="invite", status="destroyed")
            await session.commit()

            rows, stats = await self.listing_and_stats(session)

            self.assertEqual(rows[1]["display_status"], "expired")
            self.assertEqual(rows[3]["display_status"], "destroyed")
            self.assertEqual(rows[2]["display_status"], "usage_missing")
            self.assertEqual(rows[4]["display_status"], "usage_missing")
            self.assertEqual(stats["usage_missing"], 2)

    async def test_reserved_and_unused_cards_keep_existing_display_precedence(self):
        async with self.Session() as session:
            for number, mode in ((1, "invite"), (2, "json")):
                code = await self.code(session, number, mode=mode)
                session.add(SeatReservation(team_id=1, redemption_code_id=code.id,
                    product_id=number, agent_id=number, order_item_id=number,
                    allocation_id=number, status="reserved", expires_at=get_now() + timedelta(hours=1)))
            await self.code(session, 3, mode="json", status="unused", used_at=None, used_by_email=None)
            await session.commit()

            rows, stats = await self.listing_and_stats(session)

            self.assertEqual([rows[n]["display_status"] for n in (1, 2, 3)], ["reserved", "reserved", "unused"])
            self.assertEqual(stats["usage_missing"], 0)

    async def test_normal_pool_listing_and_stats_do_not_count_archived_missing_cards(self):
        async with self.Session() as session:
            complete = await self.code(session, 1)
            await self.delivery(session, complete)
            await self.code(session, 2, mode="invite")
            await self.code(session, 3, pool_type="archived")
            await session.commit()

            rows, stats = await self.listing_and_stats(session)
            searched = await RedemptionService().get_all_codes(session, search=complete.code, per_page=1)

            self.assertEqual(set(rows), {1, 2})
            self.assertEqual(stats["usage_missing"], 1)
            self.assertEqual(searched["codes"][0]["usage_record_count"], 1)
            self.assertEqual(searched["codes"][0]["json_delivery_id"], complete.id)


if __name__ == "__main__":
    unittest.main()
