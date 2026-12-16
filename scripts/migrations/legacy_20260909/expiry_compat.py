"""Read-only deadline oracle for the 2026-09 legacy migration rehearsal.

This module never imports the application, starts jobs, reads credentials, or
writes a database. Its output uses hashed card/member identifiers. The runtime
compatibility change remains the nullable legacy_usage_period_days model field.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_TIMEZONE = timezone(timedelta(hours=8))


def value(row, key, default=None):
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def moment(raw):
    if raw is None or raw == "":
        return None
    result = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return result.astimezone(APP_TIMEZONE).replace(tzinfo=None) if result.tzinfo else result


def integer(raw, fallback=0):
    try:
        return int(raw)
    except (ValueError, TypeError):
        return fallback


def ordinary_days(code, current_days):
    legacy = value(code, "legacy_usage_period_days")
    return max(1, min(3650, integer(current_days if legacy is None else legacy, 30)))


def total_hours(code, current_days):
    extension = max(integer(value(code, "extension_days")), 0) * 24
    if value(code, "has_warranty", False):
        hours = integer(value(code, "warranty_hours"))
        if hours <= 0:
            hours = max(integer(value(code, "warranty_days") or 30, 30), 1) * 24
    else:
        hours = ordinary_days(code, current_days) * 24
    return hours + extension


def resolve_deadline(code, records=(), allocations=(), *, current_days=30, mode="first_use", reference=None):
    """Match WarrantyService._resolve_auto_kick_expiry_date, including fallbacks.

    Caller supplies records and allocations belonging only to this card. Original
    expires_at is the unused redemption deadline; valid_until_at is a display
    cache. Neither is substituted for the actual post-redemption deadline.
    """
    fixed = moment(value(code, "absolute_expires_at"))
    if fixed:
        return fixed
    used = moment(value(code, "used_at"))
    active = [moment(value(row, "redeemed_at")) for row in records
              if value(row, "status") == "active" and value(row, "redeemed_at")]
    valid_hours = integer(value(code, "valid_hours_after_redeem"))
    reference_at = moment(value(reference, "redeemed_at")) if reference is not None else None
    if valid_hours > 0:
        allocation_at = next((moment(value(row, "redeemed_at")) for row in allocations
            if value(row, "status") in {"redeemed", "expired_redeemed"} and value(row, "redeemed_at")), None)
        start = (max(active) if active else None) or used or allocation_at or reference_at
        return start + timedelta(hours=valid_hours) if start else None
    if mode == "refresh_on_redeem":
        start = (max(active) if active else None) or reference_at or used
    else:
        start = (min(active) if active else None) or used
    if not start:
        history = [moment(value(row, "redeemed_at")) for row in records
                   if value(row, "status") in {"active", "revoked", "expired"} and value(row, "redeemed_at")]
        start = (min(history) if history else None) or used or reference_at
    if not start:
        return moment(value(code, "warranty_expires_at")) if value(code, "has_warranty") else None
    return start + timedelta(hours=total_hours(code, current_days))


def scan_deadline(code, records=(), allocations=(), *, current_days=30, mode="first_use", missing_team=False):
    """Match expired-code candidate eligibility and its independent scan anchor."""
    if value(code, "pool_type", "normal") != "normal" or value(code, "status") == "destroyed" or value(code, "reusable_by_seat", False):
        return None
    active = [moment(value(row, "redeemed_at")) for row in records if value(row, "status") == "active"]
    active_times = [at for at in active if at]
    history_times = [moment(value(row, "redeemed_at")) for row in records if value(row, "redeemed_at")]
    used = moment(value(code, "used_at"))
    allocation = next(iter(allocations), {})
    order_used = value(allocation, "status") in {"redeemed", "expired_redeemed"}
    used_status = value(code, "status") in {"used", "warranty_active", "expired"}
    eligible = bool(active or (records and ((used_status and used) or order_used))
                    or (not records and used_status and used and value(code, "used_by_email")
                        and value(code, "used_team_id") is not None and missing_team))
    if not eligible:
        return None
    fixed = moment(value(code, "absolute_expires_at"))
    if fixed:
        return fixed
    closed_order_start = None
    if not active and records and order_used:
        closed_order_start = moment(value(allocation, "redeemed_at")) or (max(history_times) if history_times else None)
    valid_hours = integer(value(code, "valid_hours_after_redeem"))
    if valid_hours > 0 or mode == "refresh_on_redeem":
        start = (max(active_times) if active_times else None) or closed_order_start or used
    else:
        start = (min(active_times) if active_times else None) or closed_order_start or used
    if start:
        return start + timedelta(hours=valid_hours if valid_hours > 0 else total_hours(code, current_days))
    if valid_hours > 0:
        return None
    return moment(value(code, "warranty_expires_at")) if value(code, "has_warranty") else None


def due(deadline, now):
    # The existing member scanner waits until strictly after the deadline.
    return bool(deadline is not None and deadline < moment(now))


def reservation_due(reservation, now):
    expiry = moment(value(reservation, "expires_at"))
    return value(reservation, "status") == "reserved" and expiry is not None and expiry <= moment(now)


def _hash(text):
    return hashlib.sha256(str(text or "").strip().lower().encode()).hexdigest()


def audit_database(path, *, now, imported_policy_days=None):
    """Return comparison facts, never customer card text or credential fields."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        settings = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('auto_kick_usage_period_days','warranty_expiration_mode')"))
        current_days = max(1, min(3650, integer(settings.get("auto_kick_usage_period_days"), 30)))
        mode = settings.get("warranty_expiration_mode", "first_use")
        code_columns = {row[1] for row in db.execute("PRAGMA table_info(redemption_codes)")}
        required = ["id", "code", "status", "pool_type", "has_warranty", "warranty_days", "warranty_hours",
                    "extension_days", "valid_hours_after_redeem", "absolute_expires_at", "valid_until_at",
                    "warranty_expires_at", "used_at", "used_by_email", "used_team_id", "reusable_by_seat"]
        if "legacy_usage_period_days" in code_columns:
            required.append("legacy_usage_period_days")
        codes = [dict(row) for row in db.execute("SELECT " + ",".join(required) + " FROM redemption_codes ORDER BY id")]
        records = defaultdict(list)
        for row in db.execute("SELECT id,code,email,team_id,status,redeemed_at FROM redemption_records ORDER BY id"):
            records[row["code"]].append(dict(row))
        allocations = defaultdict(list)
        if "agent_code_allocations" in names:
            for row in db.execute("SELECT redemption_code_id,status,redeemed_at FROM agent_code_allocations ORDER BY id"):
                allocations[row["redemption_code_id"]].append(dict(row))
        teams = dict(db.execute("SELECT id,status FROM teams"))
        risks = {
            "welfare_codes": db.execute("SELECT COUNT(*) FROM redemption_codes WHERE pool_type='welfare'").fetchone()[0],
            "pending_renewal_requests": db.execute("SELECT COUNT(*) FROM renewal_requests WHERE status='pending'").fetchone()[0]
                if "renewal_requests" in names else 0,
            "legacy_kick_exemption_settings": db.execute("SELECT COUNT(*) FROM settings WHERE key='warranty_auto_kick_enabled_since'").fetchone()[0],
        }
    facts = []
    active_targets = []
    for code in codes:
        if imported_policy_days is not None:
            code["legacy_usage_period_days"] = imported_policy_days
        history, orders = records[code["code"]], allocations[code["id"]]
        actual = resolve_deadline(code, history, orders, current_days=current_days, mode=mode)
        scan = scan_deadline(code, history, orders, current_days=current_days, mode=mode,
                             missing_team=teams.get(code["used_team_id"]) in {None, "deleted"})
        facts.append({"id": code["id"], "key": _hash(code["code"]), "status": code["status"],
                      "expiry": actual.isoformat() if actual else None, "scan_expiry": scan.isoformat() if scan else None,
                      "scan_due": due(scan, now), "legacy_days": code.get("legacy_usage_period_days")})
        for record in history:
            if record["status"] == "active":
                actual_reference = resolve_deadline(code, history, orders, current_days=current_days, mode=mode, reference=record)
                active_targets.append({"record_id": record["id"], "code_id": code["id"], "team_id": record["team_id"],
                    "member_key": _hash(record["email"]), "expiry": actual_reference.isoformat() if actual_reference else None,
                    "due": due(actual_reference, now), "code_status": code["status"]})
    return {"audit_time": moment(now).isoformat(), "source_days": current_days, "mode": mode, "code_count": len(facts),
            "status_counts": dict(Counter(row["status"] for row in facts)), "startup_risks": risks,
            "scan_due_count": sum(row["scan_due"] for row in facts),
            "active_count": len(active_targets), "active_missing_expiry": sum(row["expiry"] is None for row in active_targets),
            "active_due_count": sum(row["due"] for row in active_targets), "codes": facts, "active": active_targets}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("--now", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    result = audit_database(args.database, now=args.now)
    Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: val for key, val in result.items() if key not in {"codes", "active"}}, ensure_ascii=False))
