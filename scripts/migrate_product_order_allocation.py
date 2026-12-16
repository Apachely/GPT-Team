#!/usr/bin/env python3
"""Convert an existing card product and its live cards to order allocation."""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


LIVE_CODE_STATUSES = ("unused", "used", "warranty_active")


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value))


def _format_time(value: datetime | None) -> str | None:
    return value.isoformat(sep=" ") if value is not None else None


def _load_product(connection: sqlite3.Connection, product_id: int) -> sqlite3.Row:
    product = connection.execute(
        "SELECT * FROM card_products WHERE id = ?",
        (product_id,),
    ).fetchone()
    if product is None:
        raise RuntimeError(f"product {product_id} does not exist")
    if not int(product["valid_hours_after_redeem"] or 0):
        raise RuntimeError("order allocation requires valid_hours_after_redeem")
    return product


def _load_available_pools(
    connection: sqlite3.Connection,
    *,
    seat_type: str,
    warranty_required: bool,
    now: datetime,
) -> list[dict[str, int]]:
    if seat_type == "premium":
        rows = connection.execute(
            """
            SELECT t.id AS team_id, p.id AS pool_id,
                   MAX(p.manual_limit - p.remote_member_count - p.reserved_count, 0) AS available
            FROM team_seat_pools p
            JOIN teams t ON t.id = p.team_id
            WHERE t.pool_type = 'normal'
              AND t.status IN ('active', 'full')
              AND (t.expires_at IS NULL OR t.expires_at >= ?)
              AND t.warranty_seat_enabled = ?
              AND p.seat_type = 'premium'
              AND p.enabled = 1
            ORDER BY t.id
            """,
            (_format_time(now), int(warranty_required)),
        ).fetchall()
        return [
            {
                "team_id": int(row["team_id"]),
                "pool_id": int(row["pool_id"]),
                "available": int(row["available"] or 0),
            }
            for row in rows
        ]

    rows = connection.execute(
        """
        SELECT t.id AS team_id,
               MAX(t.max_members - t.current_members - t.reserved_members, 0) AS available
        FROM teams t
        WHERE t.pool_type = 'normal'
          AND t.status IN ('active', 'full')
          AND (t.expires_at IS NULL OR t.expires_at >= ?)
          AND t.warranty_seat_enabled = ?
        ORDER BY t.id
        """,
        (_format_time(now), int(warranty_required)),
    ).fetchall()
    return [
        {
            "team_id": int(row["team_id"]),
            "pool_id": 0,
            "available": int(row["available"] or 0),
        }
        for row in rows
    ]


def _claim_pool(pools: list[dict[str, int]], label: str) -> dict[str, int]:
    for pool in pools:
        if pool["available"] > 0:
            pool["available"] -= 1
            return pool
    raise RuntimeError(f"insufficient {label} inventory for legacy card migration")


def migrate_product(
    connection: sqlite3.Connection,
    product_id: int,
    *,
    apply: bool,
    now: datetime | None = None,
) -> dict[str, Any]:
    connection.row_factory = sqlite3.Row
    now = now or datetime.now()
    connection.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        product = _load_product(connection, product_id)
        duration_hours = int(product["valid_hours_after_redeem"])
        delay_minutes = max(0, int(product["delivery_delay_minutes"] or 0))
        rows = connection.execute(
            """
            SELECT c.*, a.id AS allocation_id, a.agent_id AS allocation_agent_id,
                   a.order_item_id, a.status AS allocation_status,
                   a.allocated_at, o.created_at AS order_created_at
            FROM redemption_codes c
            JOIN agent_code_allocations a ON a.redemption_code_id = c.id
            JOIN agent_order_items oi ON oi.id = a.order_item_id
            JOIN agent_orders o ON o.id = oi.order_id
            LEFT JOIN seat_reservations r ON r.redemption_code_id = c.id
            WHERE c.product_id = ?
              AND c.status IN (?, ?, ?)
              AND r.id IS NULL
            ORDER BY a.allocated_at, c.id
            """,
            (product_id, *LIVE_CODE_STATUSES),
        ).fetchall()

        pools_by_kind: dict[tuple[str, bool], list[dict[str, int]]] = {}
        counter_deltas: dict[tuple[str, int], int] = {}
        summary = {
            "product_id": product_id,
            "product_name": str(product["name"]),
            "migrated_reserved": 0,
            "migrated_redeemed": 0,
            "expired_before_migration": 0,
            "existing_reservations": int(connection.execute(
                "SELECT COUNT(*) FROM seat_reservations WHERE product_id = ?",
                (product_id,),
            ).fetchone()[0]),
            "apply": bool(apply),
        }

        for row in rows:
            allocated_at = (
                _parse_time(row["allocated_at"])
                or _parse_time(row["order_created_at"])
                or _parse_time(row["created_at"])
            )
            if allocated_at is None:
                raise RuntimeError(f"card {row['id']} has no allocation timestamp")
            available_at = allocated_at + timedelta(minutes=delay_minutes)
            absolute_expires_at = available_at + timedelta(hours=duration_hours)
            seat_type = str(row["seat_type"] or product["seat_type"] or "standard").lower()
            warranty_required = bool(row["has_warranty"])
            code_status = str(row["status"])

            reservation_status = "redeemed" if code_status in {"used", "warranty_active"} else "reserved"
            team_id = int(row["used_team_id"] or 0)
            released_at = None
            release_reason = None
            redeemed_at = _parse_time(row["used_at"])

            if reservation_status == "reserved" and absolute_expires_at <= now:
                reservation_status = "expired_unredeemed"
                released_at = now
                release_reason = "migration_expired"
                connection.execute(
                    "UPDATE redemption_codes SET status = 'destroyed' WHERE id = ?",
                    (int(row["id"]),),
                )
                connection.execute(
                    "UPDATE agent_code_allocations SET status = 'expired_unredeemed' WHERE id = ?",
                    (int(row["allocation_id"]),),
                )
                summary["expired_before_migration"] += 1
            elif reservation_status == "reserved":
                kind = (seat_type, warranty_required)
                if kind not in pools_by_kind:
                    pools_by_kind[kind] = _load_available_pools(
                        connection,
                        seat_type=seat_type,
                        warranty_required=warranty_required,
                        now=now,
                    )
                pool = _claim_pool(
                    pools_by_kind[kind],
                    f"{seat_type}{' warranty' if warranty_required else ''}",
                )
                team_id = pool["team_id"]
                counter_key = (seat_type, pool["pool_id"] or team_id)
                counter_deltas[counter_key] = counter_deltas.get(counter_key, 0) + 1
                summary["migrated_reserved"] += 1
            else:
                if not team_id:
                    raise RuntimeError(f"redeemed card {row['id']} has no used_team_id")
                summary["migrated_redeemed"] += 1

            connection.execute(
                """
                UPDATE redemption_codes
                SET available_at = ?, absolute_expires_at = ?, expires_at = ?,
                    valid_until_at = CASE WHEN status IN ('used', 'warranty_active') THEN ? ELSE valid_until_at END
                WHERE id = ?
                """,
                (
                    _format_time(available_at),
                    _format_time(absolute_expires_at),
                    _format_time(absolute_expires_at),
                    _format_time(absolute_expires_at),
                    int(row["id"]),
                ),
            )
            connection.execute(
                """
                INSERT INTO seat_reservations (
                    team_id, product_id, agent_id, order_item_id, allocation_id,
                    redemption_code_id, status, reserved_at, available_at, expires_at,
                    redeemed_at, released_at, release_reason, seat_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    team_id,
                    product_id,
                    int(row["allocation_agent_id"]),
                    int(row["order_item_id"]),
                    int(row["allocation_id"]),
                    int(row["id"]),
                    reservation_status,
                    _format_time(allocated_at),
                    _format_time(available_at),
                    _format_time(absolute_expires_at),
                    _format_time(redeemed_at),
                    _format_time(released_at),
                    release_reason,
                    seat_type,
                ),
            )

        for (seat_type, target_id), count in counter_deltas.items():
            if seat_type == "premium":
                connection.execute(
                    "UPDATE team_seat_pools SET reserved_count = reserved_count + ? WHERE id = ?",
                    (count, target_id),
                )
            else:
                connection.execute(
                    "UPDATE teams SET reserved_members = reserved_members + ? WHERE id = ?",
                    (count, target_id),
                )

        connection.execute(
            "UPDATE card_products SET seat_allocation_mode = 'order', updated_at = ? WHERE id = ?",
            (_format_time(now), product_id),
        )
        snapshots = connection.execute(
            "SELECT id, product_snapshot_json FROM agent_order_items WHERE product_id = ?",
            (product_id,),
        ).fetchall()
        for item in snapshots:
            try:
                snapshot = json.loads(item["product_snapshot_json"] or "{}")
            except json.JSONDecodeError:
                snapshot = {}
            snapshot["seat_allocation_mode"] = "order"
            snapshot["delivery_delay_minutes"] = delay_minutes
            connection.execute(
                "UPDATE agent_order_items SET product_snapshot_json = ? WHERE id = ?",
                (json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), int(item["id"])),
            )

        if apply:
            connection.commit()
        else:
            connection.rollback()
        return summary
    except Exception:
        connection.rollback()
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("product_id", type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    connection = sqlite3.connect(str(args.database), timeout=30)
    try:
        summary = migrate_product(connection, args.product_id, apply=args.apply)
    finally:
        connection.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
