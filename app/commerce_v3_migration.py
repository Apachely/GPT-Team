"""One-time additive opening records; never rewrite legacy financial evidence."""
from datetime import timedelta
import json

from app.utils.time_utils import get_now

TABLES = (
    "commerce_memberships", "qualified_consumption_ledgers", "distribution_grants",
    "commerce_quotes", "commerce_benefits", "commerce_events",
)


def seed_commerce_v3(cursor, migrations):
    if cursor.execute("SELECT 1 FROM settings WHERE key='commerce_v3_seeded'").fetchone():
        return
    now = get_now()
    grace_until = (now + timedelta(days=30)).isoformat(sep=" ")
    now_text = now.isoformat(sep=" ")
    accounts = cursor.execute(
        "SELECT id,distribution_enabled,current_level_rank,total_consumption_amount FROM accounts WHERE role='agent'"
    ).fetchall()
    for account_id, distribution, rank, old_total in accounts:
        qualified, recorded_gross, review = 0, 0, False
        rows = cursor.execute("""SELECT i.id,i.quantity,i.line_total,i.acquisition_price_snapshot,
            i.pricing_snapshot_json,o.total_amount,o.refunded_amount,o.idempotency_key,
            (SELECT COUNT(*) FROM agent_order_items x WHERE x.order_id=o.id)
            FROM agent_order_items i JOIN agent_orders o ON o.id=i.order_id
            WHERE o.agent_id=? AND o.fulfillment_status='fulfilled'
              AND o.status IN ('paid','partially_refunded','refunded')""", (account_id,)).fetchall()
        for item_id, quantity, line_total, base, raw_snapshot, total, refunded, order_key, item_count in rows:
            try:
                snapshot = json.loads(raw_snapshot or "{}")
                if not isinstance(snapshot, dict):
                    snapshot = {}
            except (ValueError, TypeError):
                snapshot = {}
            confirmed = (snapshot.get("version") == 1 and base is not None and quantity > 0
                         and 0 <= base * quantity <= line_total and item_count == 1)
            # Do not invent an opening eligible amount where the old sale has
            # insufficient evidence. Preserve the old level temporarily instead.
            wholesale = str(order_key or "").startswith("external-cdk:")
            amount = int(base) * quantity if confirmed and not wholesale else 0
            review |= not confirmed
            recorded_gross += int(line_total)
            if amount and total:
                reversed_amount = amount * min(int(refunded), int(total)) // int(total)
                net = amount - reversed_amount
                cursor.execute("""INSERT INTO qualified_consumption_ledgers
                    (account_id,order_item_id,amount,event_key,reason,created_at) VALUES (?,?,?,?,?,?)""",
                    (account_id, item_id, amount, f"v3:opening:item:{item_id}", "verified_legacy_sale", now_text))
                if reversed_amount:
                    cursor.execute("""INSERT INTO qualified_consumption_ledgers
                        (account_id,order_item_id,amount,event_key,reason,created_at) VALUES (?,?,?,?,?,?)""",
                        (account_id, item_id, -reversed_amount, f"v3:opening:item:{item_id}:refund",
                         "verified_legacy_refund", now_text))
                qualified += net
        review |= int(old_total or 0) != recorded_gross
        cursor.execute("""INSERT INTO commerce_memberships
            (account_id,qualified_amount,grace_rank,grace_until,manual_until,review_required,version,updated_at)
            VALUES (?,?,?,?,NULL,?,1,?)""",
            (account_id, qualified, rank, grace_until, int(review), now_text))
        if distribution:
            cursor.execute("""INSERT INTO distribution_grants
                (account_id,parent_id,granted_by_id,active,can_delegate,remaining_depth,product_ids,
                 max_markup_bps,expires_at,version,created_at,updated_at)
                VALUES (?,NULL,NULL,1,0,1,NULL,0,NULL,1,?,?)""", (account_id, now_text, now_text))
    cursor.execute("""INSERT INTO settings(key,value,description) VALUES
        ('commerce_v3_enabled','false','3.2.0 commercial policy activation gate') ON CONFLICT(key) DO NOTHING""")
    cursor.execute("""INSERT INTO settings(key,value,description) VALUES
        ('commerce_v3_seeded','true','Additive opening baseline; legacy accounts and wallets preserved')""")
    migrations.append("commerce v3 additive baseline; legacy distributor flags and wallets unchanged")
