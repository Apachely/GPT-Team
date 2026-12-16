"""Explicit, atomic soft retirement with full descendant transfer; dry-run by default."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from app.utils.time_utils import get_now

PROTECTED = (
    "agent_orders", "agent_order_items", "agent_wallets", "wallet_ledgers",
    "agent_commission_ledgers", "agent_referrals", "redemption_codes",
    "redemption_records", "commerce_benefits", "qualified_consumption_ledgers",
)


def fingerprints(db):
    result = {}
    for table in PROTECTED:
        rows = db.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
        result[table] = hashlib.sha256(json.dumps(
            [tuple(row) for row in rows], ensure_ascii=True, default=str).encode()).hexdigest()
    return result


def migrate(db, agent_no, *, actor_id, apply=False, preserve_unsettled_funds=False):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        actor = db.execute("SELECT role,status FROM accounts WHERE id=?", (actor_id,)).fetchone()
        if not actor or actor["role"] != "super_admin" or actor["status"] != "active":
            raise ValueError("An active platform administrator is required")
        account = db.execute("SELECT * FROM accounts WHERE agent_no=?", (agent_no,)).fetchone()
        if not account or account["role"] != "agent":
            raise ValueError("Exact member number not found")
        key = f"platform-retirement:v1:{account['id']}"
        existing = db.execute("SELECT payload FROM commerce_events WHERE event_key=?", (key,)).fetchone()
        if existing:
            db.rollback()
            return {"already_applied": True, "account_id": account["id"], "recorded_plan": json.loads(existing[0])}
        rows = list(db.execute("SELECT id,billing_parent_id FROM accounts"))
        children, frontier, seen = [], [account["id"]], {account["id"]}
        while frontier:
            following = [r["id"] for r in rows if r["billing_parent_id"] in frontier]
            if any(child in seen for child in following):
                raise ValueError("Relationship cycle; no mutation allowed")
            seen.update(following)
            children.extend(following)
            frontier = following
        wallet = db.execute("SELECT balance,frozen_amount,funds_review_required FROM agent_wallets WHERE agent_id=?",
                            (account["id"],)).fetchone()
        if wallet and (wallet["frozen_amount"] or wallet["funds_review_required"]) and not preserve_unsettled_funds:
            raise ValueError("Frozen funds require reconciliation before retirement")
        scoped_cards = db.execute("""SELECT count(*) FROM agent_cdks WHERE generated_by_agent_id=?
            AND status='unused' AND recipient_type='agent' AND recipient_account_id='*'""",
            (account["id"],)).fetchone()[0]
        if scoped_cards:
            raise ValueError("Unredeemed hierarchy-scoped cards require explicit entitlement migration first")
        result = {"already_applied": False, "account_id": account["id"], "agent_no": agent_no,
                  "actor_id": actor_id, "descendant_ids": sorted(children),
                  "preserved_balance_minor": wallet["balance"] if wallet else 0,
                  "preserved_frozen_minor": wallet["frozen_amount"] if wallet else 0,
                  "preserved_funds_review_required": bool(wallet["funds_review_required"]) if wallet else False,
                  "preserve_unsettled_funds": preserve_unsettled_funds,
                  "reason": "Requested account retirement; all descendants become platform-direct",
                  "physical_delete": False}
        if not apply:
            db.rollback()
            return result
        before = fingerprints(db)
        now = get_now().isoformat(sep=" ")
        db.execute("""UPDATE accounts SET status='deleted',distribution_enabled=0,cdk_enabled=0,
            billing_parent_id=NULL,session_version=session_version+1,updated_at=? WHERE id=?""",
            (now, account["id"]))
        for child in children:
            db.execute("""UPDATE accounts SET billing_parent_id=NULL,session_version=session_version+1,
                updated_at=? WHERE id=?""", (now, child))
            # Existing distributors retain their qualification as platform grants.
            db.execute("""UPDATE distribution_grants SET parent_id=NULL,can_delegate=0,remaining_depth=0,
                version=version+1,updated_at=? WHERE account_id=?""", (now, child))
            db.execute("""INSERT INTO commerce_events(account_id,event_key,kind,payload,created_at)
                VALUES (?,?,?,?,?)""", (child, f"{key}:child:{child}", "moved_to_platform",
                json.dumps({"old_root": account["id"], "actor_id": actor_id, "effective_at": now}), now))
        db.execute("""UPDATE distribution_grants SET active=0,can_delegate=0,remaining_depth=0,
            version=version+1,updated_at=? WHERE account_id=?""", (now, account["id"]))
        db.execute("""UPDATE agent_invite_codes SET status='disabled',revoked_at=?,updated_at=?
            WHERE agent_id=? AND status='active'""", (now, now, account["id"]))
        db.execute("UPDATE api_keys SET status='revoked',revoked_at=? WHERE owner_account_id=? AND status='active'",
                   (now, account["id"]))
        result["effective_at"] = now
        db.execute("""INSERT INTO commerce_events(account_id,event_key,kind,payload,created_at)
            VALUES (?,?,?,?,?)""", (account["id"], key, "member_retired_to_platform",
            json.dumps(result, ensure_ascii=True), now))
        if fingerprints(db) != before:
            raise ValueError("Protected business history changed; rolling back")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Foreign key validation failed; rolling back")
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--agent-no", required=True)
    parser.add_argument("--actor-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preserve-unsettled-funds", action="store_true",
                        help="Archive login only; retain frozen funds and review flags without settling them")
    args = parser.parse_args()
    uri = args.db.resolve(strict=True).as_uri() + ("?mode=rw" if args.apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        if not args.apply:
            db.execute("PRAGMA query_only=ON")
        result = migrate(db, args.agent_no, actor_id=args.actor_id, apply=args.apply,
                         preserve_unsettled_funds=args.preserve_unsettled_funds)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
