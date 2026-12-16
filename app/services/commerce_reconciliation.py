"""Read-only reconciliation of v3 contracts, journals and wallet postings."""
from sqlalchemy import text

from app.utils.time_utils import get_now


async def reconcile_commerce(db):
    checks = []
    issues = []

    async def check(name, sql, **params):
        rows = (await db.execute(text(sql), params)).mappings().all()
        checks.append({"check": name, "differences": len(rows), "passed": not rows})
        issues.extend({"check": name, **dict(row)} for row in rows[:200])

    await check("membership_journal", """
        SELECT m.account_id, m.qualified_amount AS actual,
               COALESCE(SUM(q.amount),0) AS expected
        FROM commerce_memberships m LEFT JOIN qualified_consumption_ledgers q ON q.account_id=m.account_id
        GROUP BY m.account_id HAVING actual<>expected OR actual<0
    """)
    await check("fulfilled_contract", """
        SELECT i.id AS order_item_id, o.id AS order_id
        FROM agent_order_items i JOIN agent_orders o ON o.id=i.order_id
        WHERE json_valid(i.pricing_snapshot_json)
          AND json_extract(i.pricing_snapshot_json,'$.version')=3
          AND o.fulfillment_status='fulfilled'
          AND (NOT EXISTS (SELECT 1 FROM commerce_benefits b WHERE b.order_item_id=i.id)
            OR NOT EXISTS (SELECT 1 FROM qualified_consumption_ledgers q
                WHERE q.event_key=:prefix || i.id || :suffix))
    """, prefix="v3:item:", suffix=":consumption")
    await check("benefit_commission", """
        SELECT b.id AS benefit_id, b.order_item_id,
            CASE WHEN b.commission_ledger_id IS NOT NULL THEN b.amount-b.reversed_amount ELSE 0 END AS expected,
            COALESCE((SELECT SUM(c.amount) FROM agent_commission_ledgers c
                WHERE c.order_item_id=b.order_item_id AND c.to_agent_id=b.beneficiary_id
                  AND (c.id=b.commission_ledger_id
                    OR (c.commission_type='commission_reversal'
                        AND c.idempotency_key LIKE '%:benefit:' || b.id))),0) AS actual
        FROM commerce_benefits b
        WHERE expected<>actual OR (b.state='posted' AND b.commission_ledger_id IS NULL)
           OR (b.state IN ('pending','held') AND b.commission_ledger_id IS NOT NULL)
           OR (b.state='reversed' AND b.amount<>b.reversed_amount)
    """)
    await check("commission_wallet", """
        SELECT c.id AS commission_id, c.to_agent_id AS account_id, c.amount AS expected,
               w.amount AS actual, w.id AS wallet_ledger_id
        FROM agent_commission_ledgers c
        LEFT JOIN wallet_ledgers w ON w.idempotency_key=c.idempotency_key
        WHERE c.idempotency_key LIKE 'v3:%'
          AND (w.id IS NULL OR w.agent_id<>c.to_agent_id
            OR (c.amount>=0 AND c.amount<>w.amount)
            OR (c.amount<0 AND (w.amount<c.amount OR w.amount>0
              OR (w.amount<>c.amount AND NOT EXISTS
                  (SELECT 1 FROM wallet_ledgers d
                   WHERE d.idempotency_key=c.idempotency_key || :debt_suffix
                     AND d.ledger_type='commission_debt' AND d.agent_id=c.to_agent_id)))))
    """, debt_suffix=":debt")
    await check("wallet_current_balance", """
        SELECT w.agent_id AS account_id, w.balance AS actual, l.balance_after AS expected
        FROM agent_wallets w JOIN wallet_ledgers l ON l.id=(
            SELECT MAX(x.id) FROM wallet_ledgers x WHERE x.wallet_id=w.id)
        WHERE w.balance<>l.balance_after AND EXISTS(
            SELECT 1 FROM commerce_events e WHERE e.account_id=w.agent_id)
    """)
    await check("wallet_arithmetic", """
        SELECT id AS wallet_ledger_id, agent_id AS account_id,
            balance_after AS actual, balance_before+amount AS expected
        FROM wallet_ledgers WHERE idempotency_key LIKE 'v3:%'
            AND balance_after<>balance_before+amount
    """)
    totals = (await db.execute(text("""
        SELECT COUNT(*) AS benefits, COALESCE(SUM(amount),0) AS recognized_minor,
          COALESCE(SUM(reversed_amount),0) AS reversed_minor,
          COALESCE(SUM(CASE WHEN state='posted' THEN amount-reversed_amount ELSE 0 END),0) AS posted_net_minor,
          COALESCE(SUM(CASE WHEN state IN ('pending','held') THEN amount-reversed_amount ELSE 0 END),0) AS pending_minor
        FROM commerce_benefits
    """))).mappings().one()
    return {"success": True, "passed": all(row["passed"] for row in checks),
        "checked_at": get_now().isoformat(), "checks": checks, "items": issues,
        "issue_count": sum(row["differences"] for row in checks), "totals": dict(totals)}
