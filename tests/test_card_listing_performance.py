"""Read-only, paginated card queries preserve expiry and detail contracts."""
import itertools
import json
from datetime import timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from sqlalchemy import event, select, text

import test_hourly_validity as fixtures
from app.models import RedemptionCode, RedemptionRecord, Team, WarrantyBinding
from app.services.card_listing import effective_status
from app.services.redemption import RedemptionService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class CardListingTests(IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HourlyValidityBehaviorTests.asyncSetUp
    asyncTearDown = fixtures.HourlyValidityBehaviorTests.asyncTearDown

    async def test_sql_status_matches_lifecycle_without_changing_rows(self):
        now = get_now().replace(microsecond=0)
        variants = list(itertools.product(
            ("unused", "used", "expired", "destroyed", "warranty_active"),
            (None, now - timedelta(hours=2)),
            (None, -1, 1, 4),
            (None, now - timedelta(days=1), now + timedelta(days=1)),
        ))
        async with self.Session() as db:
            for i, (status, used_at, hours, expiry) in enumerate(variants, 1):
                db.add(RedemptionCode(id=i, code=f"SYNTHETIC-STATUS-{i}", status=status,
                    used_at=used_at, valid_hours_after_redeem=hours,
                    expires_at=expiry, absolute_expires_at=expiry if i % 3 == 0 else None,
                    warranty_expires_at=expiry, has_warranty=i % 2 == 0,
                    redemption_policy="multi_account" if i % 17 == 0 else "standard",
                    pool_type="welfare" if i % 19 == 0 else "normal"))
            await db.commit()
            projected = dict((await db.execute(select(RedemptionCode.id, effective_status(now)))).all())
            with patch("app.services.redemption.get_now", return_value=now):
                for row in (await db.scalars(select(RedemptionCode))).all():
                    clone = RedemptionCode(**{column.key: getattr(row, column.key)
                                               for column in RedemptionCode.__table__.columns})
                    RedemptionService._sync_code_status_fields(clone)
                    self.assertEqual(projected[row.id], clone.status, row.id)
            self.assertFalse(db.dirty)

    async def test_multi_card_page_is_bounded_and_never_loads_detail_or_writes(self):
        now = get_now()
        async with self.Session() as db:
            for i in range(1, 101):
                db.add(RedemptionCode(id=i, code=f"SYNTHETIC-PAGE-{i}", status="unused",
                    redemption_policy="multi_account", max_bindings=3, max_redemptions=5,
                    used_redemptions=1, warranty_state="active", warranty_start_mode="creation",
                    warranty_started_at=now, warranty_deadline=now + timedelta(days=1)))
                db.add(WarrantyBinding(card_id=i, slot_no=1, email=f"active-{i}@example.test", state="joined", seat_type="premium"))
                db.add(WarrantyBinding(card_id=i, slot_no=2, email=f"removed-{i}@example.test", state="removed", seat_type="premium"))
            await db.commit()
        statements, counts = [], []
        def capture(_conn, _cursor, statement, *_):
            self.assertTrue(statement.lstrip().upper().startswith(("SELECT", "PRAGMA")))
            statements.append(statement)
        event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
        try:
            with patch("app.services.multi_account_warranty.multi_account_warranty_service.snapshot",
                       side_effect=AssertionError("Lists must not fetch full detail")):
                for size in (25, 100):
                    statements.clear()
                    async with self.Session() as db:
                        await db.execute(text("PRAGMA query_only=ON"))
                        result = await RedemptionService().get_all_codes(db, per_page=size, include_warranty_detail=False)
                        self.assertTrue(result["success"], result)
                        self.assertEqual(len(result["codes"]), size)
                        self.assertEqual(result["total"], 100)
                        for row in result["codes"]:
                            self.assertEqual(row["warranty"]["binding_count"], 1)
                            self.assertTrue(row["warranty"]["summary_only"])
                        self.assertFalse(db.dirty)
                    counts.append(len(statements))
            self.assertLessEqual(max(counts), 18)
            self.assertLessEqual(abs(counts[0] - counts[1]), 2)
            print(json.dumps({"metric": "card_list_sql", "rows": [25, 100], "sql_count": counts}))
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", capture)

    async def test_status_filters_and_stats_are_read_only_and_current(self):
        now = get_now()
        async with self.Session() as db:
            db.add_all([
                RedemptionCode(code="SYNTHETIC-EXPIRED", status="unused", expires_at=now-timedelta(days=1)),
                RedemptionCode(code="SYNTHETIC-LIVE", status="expired", expires_at=now+timedelta(days=1)),
                RedemptionCode(code="SYNTHETIC-ARCHIVED", status="unused", pool_type="archived"),
            ])
            await db.commit()
            await db.execute(text("PRAGMA query_only=ON"))
            service = RedemptionService()
            result = await service.get_all_codes(db, status="expired", include_warranty_detail=False)
            self.assertTrue(result["success"])
            self.assertEqual([row["code"] for row in result["codes"]], ["SYNTHETIC-EXPIRED"])
            stats = await service.get_stats(db)
            self.assertEqual((stats["total"], stats["expired"], stats["unused"]), (2, 1, 1))
            stored = dict((await db.execute(select(RedemptionCode.code, RedemptionCode.status))).all())
            self.assertEqual(stored["SYNTHETIC-EXPIRED"], "unused")
            self.assertEqual(stored["SYNTHETIC-LIVE"], "expired")
            self.assertFalse(db.dirty)

    async def test_paged_ordinary_expiry_matches_existing_display_resolver(self):
        now = get_now()
        async with self.Session() as db:
            db.add(Team(id=1, email="owner@example.test", account_id="synthetic", access_token_encrypted="synthetic"))
            for i in range(1, 9):
                db.add(RedemptionCode(id=i, code=f"SYNTHETIC-EXPIRY-{i}", used_at=now-timedelta(days=3),
                    status="used", has_warranty=i % 2 == 0, warranty_hours=96, extension_days=1,
                    legacy_usage_period_days=8 if i % 3 == 0 else None,
                    valid_hours_after_redeem=120 if i % 4 == 0 else None))
            await db.flush()
            for i in range(1, 9):
                for days, status in ((4, "revoked"), (2, "active"), (1, "active")):
                    db.add(RedemptionRecord(code=f"SYNTHETIC-EXPIRY-{i}", email="member@example.test",
                        team_id=1, account_id="synthetic", status=status, redeemed_at=now-timedelta(days=days)))
            await db.commit()
            for mode in ("first_use", "refresh_on_redeem"):
                with patch("app.services.settings.settings_service.get_warranty_expiration_mode", return_value=mode):
                    rows = await RedemptionService().get_all_codes(db, include_warranty_detail=False)
                self.assertTrue(rows["success"])
                for dto in rows["codes"]:
                    card = await db.get(RedemptionCode, dto["id"])
                    clone = RedemptionCode(**{column.key: getattr(card, column.key) for column in RedemptionCode.__table__.columns})
                    RedemptionService._sync_code_status_fields(clone)
                    expected = await WarrantyService()._resolve_display_expiry_date(
                        db, clone, expiration_mode=mode,
                        usage_period_days=await WarrantyService()._get_auto_kick_usage_period_days(db))
                    from app.utils.time_utils import to_app_timezone_iso
                    self.assertEqual(dto["usage_expires_at"], to_app_timezone_iso(expected), (mode, dto["id"]))
