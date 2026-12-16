"""Offline, explicit migration. Dry-run by default; preserve financial history."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from app.utils.time_utils import get_now

MARKER = "commerce_platform_distribution_v1"
PROTECTED = (
    "agent_referrals", "agent_orders", "agent_order_items", "agent_wallets",
    "wallet_ledgers", "agent_commission_ledgers", "commerce_benefits",
    "qualified_consumption_ledgers", "commerce_memberships", "card_products",
)


def plan(db):
    db.row_factory = sqlite3.Row
    if db.execute("SELECT 1 FROM settings WHERE key=?", (MARKER,)).fetchone():
        return {"already_applied": True, "grants": []}
    accounts = {r["id"]: dict(r) for r in db.execute(
        "SELECT id,role,status,distribution_enabled,billing_parent_id,session_version FROM accounts")}
    grants = {r["id"]: dict(r) for r in db.execute("SELECT * FROM distribution_grants")}
    existing_accounts = {r["account_id"] for r in grants.values()}
    if any(a["distribution_enabled"] and a["id"] not in existing_accounts for a in accounts.values()):
        raise ValueError("Missing grant for existing distributor; reconcile before applying")
    changes = []
    for grant in grants.values():
        account = accounts.get(grant["account_id"])
        if not account or account["role"] != "agent":
            raise ValueError("Invalid distributor account")
        chain, seen, current = [], set(), grant
        while current is not None:
            if current["id"] in seen:
                raise ValueError("Distribution cycle; no changes applied")
            seen.add(current["id"])
            chain.append(current)
            if current["parent_id"] is None:
                break
            current = grants.get(current["parent_id"])
            if current is None:
                raise ValueError("Missing parent grant; no changes applied")
        scopes = [set(json.loads(g["product_ids"])) for g in chain
                  if g["product_ids"] not in (None, "null")]
        scope = sorted(set.intersection(*scopes)) if scopes else None
        caps = [int(g["max_markup_bps"]) for g in chain if g["max_markup_bps"]]
        expiries = [g["expires_at"] for g in chain if g["expires_at"]]
        active = all(g["active"] and accounts[g["account_id"]]["distribution_enabled"] for g in chain)
        # Never turn a revoked/suspended upstream's child into an enabled channel.
        if len(chain) > 1 and any(accounts[g["account_id"]]["status"] != "active" for g in chain[1:]):
            active = False
        changes.append({
            "id": grant["id"], "account_id": account["id"],
            "old_parent_id": grant["parent_id"], "old_billing_parent_id": account["billing_parent_id"],
            "old_can_delegate": bool(grant["can_delegate"]), "old_version": grant["version"],
            "active": bool(active), "product_ids": scope,
            "max_markup_bps": min(caps, default=0),
            "expires_at": min(expiries, key=datetime.fromisoformat) if expiries else None,
            "detach": bool(account["distribution_enabled"] and account["billing_parent_id"] is not None),
        })
    old_reward = db.execute("SELECT value FROM settings WHERE key='agent_customer_referral_reward_bps'").fetchone()
    return {"already_applied": False, "grants": changes,
            "old_reward_bps": old_reward[0] if old_reward else None,
            "new_reward_bps": 500, "new_platform_fee_bps": 0}


def migrate(db, *, apply=False):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        result = plan(db)
        if not apply or result["already_applied"]:
            db.rollback()
            return result
        now = get_now().isoformat(sep=" ")
        for g in result["grants"]:
            db.execute("""UPDATE distribution_grants SET parent_id=NULL,can_delegate=0,
                remaining_depth=0,active=?,product_ids=?,max_markup_bps=?,expires_at=?,
                version=version+1,updated_at=? WHERE id=? AND version=?""",
                (int(g["active"]), json.dumps(g["product_ids"]), g["max_markup_bps"],
                 g["expires_at"], now, g["id"], g["old_version"]))
            if g["detach"]:
                db.execute("UPDATE accounts SET billing_parent_id=NULL,session_version=session_version+1 WHERE id=?",
                           (g["account_id"],))
            payload = json.dumps({**g, "effective_at": now}, ensure_ascii=True)
            db.execute("""INSERT INTO commerce_events(account_id,event_key,kind,payload,created_at)
                VALUES (?,?,?,?,?)""",
                (g["account_id"], f"{MARKER}:grant:{g['id']}", "platform_distribution_migrated", payload, now))
            if g["detach"]:
                db.execute("""INSERT INTO commerce_events(account_id,event_key,kind,payload,created_at)
                    VALUES (?,?,?,?,?)""", (g["old_billing_parent_id"], f"{MARKER}:detached:{g['id']}",
                    "commercial_child_detached", json.dumps({"account_id_detached": g["account_id"]}), now))
        db.execute("""INSERT INTO settings(key,value,description) VALUES (?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            ("agent_customer_referral_reward_bps", "500", "Direct referral reward, basis points"))
        db.execute("INSERT INTO settings(key,value,description) VALUES (?,?,?)",
                   (MARKER, "true", json.dumps({"effective_at": now, "old_reward_bps": result["old_reward_bps"]})))
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Foreign key check failed; transaction rolled back")
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = args.db.resolve(strict=True)
    uri = path.as_uri() + ("?mode=rw" if args.apply else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        if not args.apply:
            db.execute("PRAGMA query_only=ON")
        result = migrate(db, apply=args.apply)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
