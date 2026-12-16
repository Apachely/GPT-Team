"""Consumption-only membership opening; financial records are never rewritten."""
import json

from app.utils.time_utils import get_now

MARKER = "membership_consumption_only_v1"


def migrate_consumption_membership(cursor, migrations):
    if cursor.execute("SELECT 1 FROM settings WHERE key=?", (MARKER,)).fetchone():
        return
    now = get_now().isoformat(sep=" ")

    def entry(account_id, item_id, amount, key, reason):
        if amount:
            cursor.execute("""INSERT INTO qualified_consumption_ledgers
                (account_id,order_item_id,amount,event_key,reason,created_at)
                VALUES (?,?,?,?,?,?)""", (account_id, item_id, amount, key, reason, now))

    levels = cursor.execute("SELECT rank,consumption_threshold FROM agent_levels WHERE enabled=1").fetchall()
    accounts = cursor.execute("SELECT id,current_level_rank,manual_level FROM accounts WHERE role='agent'").fetchall()
    for account_id, previous, manual in accounts:
        cursor.execute("""INSERT INTO commerce_memberships
            (account_id,qualified_amount,review_required,version,updated_at)
            VALUES (?,0,0,1,?) ON CONFLICT(account_id) DO NOTHING""", (account_id, now))
        # Recharge-derived entries stay visible with a compensating correction.
        topups = cursor.execute("""SELECT id,amount FROM qualified_consumption_ledgers
            WHERE account_id=? AND reason='downline_topup_redeemed' AND amount>0""", (account_id,)).fetchall()
        for ledger_id, amount in topups:
            entry(account_id, None, -amount, f"growth:topup:{ledger_id}:revoke", "recharge_growth_removed")
        review = False
        items = cursor.execute("""SELECT i.id,i.quantity,i.line_total,i.pricing_snapshot_json,
            o.total_amount,o.refunded_amount,o.idempotency_key,
            (SELECT count(*) FROM agent_order_items x WHERE x.order_id=o.id)
            FROM agent_order_items i JOIN agent_orders o ON o.id=i.order_id
            WHERE o.agent_id=? AND o.fulfillment_status='fulfilled'
            AND o.status IN ('paid','partially_refunded','refunded')""", (account_id,)).fetchall()
        for item_id, quantity, line_total, raw, total, refunded, key, count in items:
            try:
                snapshot = json.loads(raw or "{}")
                qualified = snapshot.get("qualified_amount") if snapshot.get("version") == 3 else line_total
                confirmed = (snapshot.get("version") in (1, 3) and quantity > 0 and
                             type(qualified) is int and 0 <= qualified <= line_total <= total and
                             0 <= refunded <= total and (count == 1 or refunded in (0, total)))
            except (ValueError, TypeError, AttributeError):
                confirmed = False
            if not confirmed:
                review = True
                continue
            if str(key or "").startswith("external-cdk:"):
                qualified = 0
            positive, net = cursor.execute("""SELECT COALESCE(SUM(CASE WHEN amount>0 THEN amount ELSE 0 END),0),
                COALESCE(SUM(amount),0) FROM qualified_consumption_ledgers
                WHERE account_id=? AND order_item_id=?""", (account_id, item_id)).fetchone()
            if positive > qualified:
                review = True
                continue
            target = qualified - (qualified * refunded // total if total else 0)
            added = qualified - positive
            entry(account_id, item_id, added, f"growth:opening:{item_id}:sale", "consumption_reconciled")
            correction = target - net - added
            if correction > 0:
                # An over-reversed legacy entry needs review, not invented consumption.
                review = True
            else:
                entry(account_id, item_id, correction, f"growth:opening:{item_id}:refund", "refund_reconciled")
        balance = cursor.execute("SELECT COALESCE(SUM(amount),0) FROM qualified_consumption_ledgers WHERE account_id=?",
                                 (account_id,)).fetchone()[0]
        cursor.execute("""UPDATE commerce_memberships SET qualified_amount=?,grace_rank=NULL,grace_until=NULL,
            review_required=MAX(review_required,?),version=version+1,updated_at=? WHERE account_id=?""",
            (balance, int(review), now, account_id))
        until = cursor.execute("SELECT manual_until FROM commerce_memberships WHERE account_id=?", (account_id,)).fetchone()[0]
        manual_valid = manual is not None and (not until or str(until) > now)
        rank = int(manual) if manual_valid else max((r for r, threshold in levels if balance >= threshold), default=0)
        if rank != int(previous or 0):
            cursor.execute("UPDATE accounts SET current_level_rank=? WHERE id=?", (rank, account_id))
            cursor.execute("""INSERT INTO agent_level_histories
                (agent_id,previous_rank,new_rank,source,reference_type,reference_id,created_at)
                VALUES (?,?,?,'consumption_only_migration','membership_policy',?,?)""",
                (account_id, previous, rank, MARKER, now))
    cursor.execute("INSERT INTO settings(key,value,description) VALUES (?,'true','Consumption-only growth; refunds reverse growth')", (MARKER,))
    migrations.append("consumption-only membership with append-only growth reconciliation")
