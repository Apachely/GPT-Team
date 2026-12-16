"""Explicit, reference-checked hard deletion. Never cascade business history."""
from datetime import datetime
import hashlib
import json
import secrets
from zoneinfo import ZoneInfo

TARGETS = {"teams", "accounts"}
TEAM_CACHES = {"team_accounts", "team_seat_pools"}
LOGICAL_IDS = {
    "teams": {"team_id", "target_team_id", "used_team_id", "old_team_id", "new_team_id"},
    "accounts": {"agent_id", "billing_parent_id", "root_agent_id", "owner_agent_id",
        "created_by_agent_id", "generated_by_agent_id", "redeemed_by_agent_id",
        "from_agent_id", "to_agent_id", "owner_account_id", "billing_agent_id"},
}


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def schema(db):
    tables = [r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: {
        "columns": {r[1] for r in db.execute(f"PRAGMA table_info({quote(t)})")},
        "foreign": list(db.execute(f"PRAGMA foreign_key_list({quote(t)})")),
    } for t in tables}


def inspect_deleted(db, table, row_id):
    if table not in TARGETS or type(row_id) is not int:
        raise ValueError("Unsupported deletion target")
    metadata = schema(db)
    cursor = db.execute(f"SELECT * FROM {quote(table)} WHERE id=?", (row_id,))
    raw = cursor.fetchone()
    if raw is None:
        return {"table": table, "id": row_id, "exists": False, "eligible": False}
    row = dict(zip((c[0] for c in cursor.description), raw))
    blockers, children = [], []
    if row["status"] != "deleted":
        blockers.append({"reason": "not_deleted"})
    # Without SQLite AUTOINCREMENT the maximum rowid can be reused by new imports.
    maximum = db.execute(f"SELECT max(id) FROM {quote(table)}").fetchone()[0]
    if row_id >= maximum:
        blockers.append({"reason": "highest_id_reuse_risk"})
    if table == "teams" and (row.get("current_members", 0) or row.get("reserved_members", 0)):
        blockers.append({"reason": "member_or_reservation_counter"})
    for source, info in metadata.items():
        references = {fk[3] for fk in info["foreign"] if fk[2] == table and fk[4] in ("id", None)}
        references.update(LOGICAL_IDS[table] & info["columns"])
        for column in sorted(references):
            count = db.execute(f"SELECT count(*) FROM {quote(source)} WHERE {quote(column)}=?",
                               (row_id,)).fetchone()[0]
            if not count:
                continue
            detail = {"table": source, "column": column, "count": count}
            if table == "teams" and source in TEAM_CACHES and column == "team_id":
                blocked_child = False
                if source == "team_seat_pools":
                    counters = {"reserved_count", "remote_member_count"} & info["columns"]
                    blocked_child = any(db.execute(
                        f"SELECT 1 FROM {quote(source)} WHERE team_id=? AND coalesce({quote(c)},0)<>0 LIMIT 1",
                        (row_id,)).fetchone() for c in counters)
                for other, other_info in metadata.items():
                    for fk in other_info["foreign"]:
                        if fk[2] == source:
                            matches = db.execute(
                                f"SELECT 1 FROM {quote(other)} c JOIN {quote(source)} p "
                                f"ON c.{quote(fk[3])}=p.{quote(fk[4] or 'id')} WHERE p.team_id=? LIMIT 1",
                                (row_id,)).fetchone()
                            blocked_child = blocked_child or bool(matches)
                (blockers if blocked_child else children).append(detail)
            else:
                blockers.append(detail)
    # Prevent side-effectful delete triggers, including ones not represented by FKs.
    for target in {table} | {c["table"] for c in children}:
        triggers = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
                              (target,)).fetchall()
        if triggers:
            blockers.append({"reason": "delete_trigger_requires_review", "table": target})
    public = {k: row[k] for k in ("id", "status", "team_name", "agent_no") if k in row}
    fingerprint = hashlib.sha256(json.dumps(
        {"row": row, "blockers": blockers, "children": children}, sort_keys=True, default=str).encode()).hexdigest()
    return {"table": table, "id": row_id, "exists": True, "eligible": not blockers,
            "snapshot": public, "blockers": blockers, "children": children, "fingerprint": fingerprint}


def purge_deleted(db, table, row_id, fingerprint, *, actor):
    if db.in_transaction:
        raise ValueError("Purge requires its own short transaction")
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("Foreign keys must remain enabled")
    db.execute("BEGIN IMMEDIATE")
    try:
        plan = inspect_deleted(db, table, row_id)
        if not plan["eligible"] or plan.get("fingerprint") != fingerprint:
            raise ValueError("Deletion blocked or preview changed")
        before_violations = list(db.execute("PRAGMA foreign_key_check"))
        if before_violations:
            raise ValueError("Existing foreign-key violations require review")
        for child in plan["children"]:
            removed = db.execute(f"DELETE FROM {quote(child['table'])} WHERE team_id=?", (row_id,)).rowcount
            if removed != child["count"]:
                raise ValueError("Child references changed")
        removed = db.execute(f"DELETE FROM {quote(table)} WHERE id=? AND status='deleted'", (row_id,)).rowcount
        if removed != 1 or list(db.execute("PRAGMA foreign_key_check")):
            raise ValueError("Deletion consistency check failed")
        detail = {"snapshot": plan["snapshot"], "deleted_children": plan["children"],
                  "preview_fingerprint": fingerprint, "business_history_deleted": False}
        db.execute(
            "INSERT INTO operation_logs(created_at,request_id,source,actor_type,actor_id,actor_name,auth_method,"
            "action,category,target_type,target_id,result,message,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None).isoformat(sep=" "),
             "retired-purge-" + secrets.token_hex(16), "system", "admin", str(actor), "管理员授权数据清理",
             "system", "system.retired_data.hard_delete", "maintenance", table, str(row_id), "success",
             "硬删除无业务引用的已删除记录及附属缓存，订单和账务不变",
             json.dumps(detail, ensure_ascii=False)),
        )
        db.commit()
        return {"table": table, "id": row_id, "deleted": True, **detail}
    except BaseException:
        db.rollback()
        raise
