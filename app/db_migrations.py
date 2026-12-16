"""
数据库自动迁移模块
在应用启动时自动检测并执行必要的数据库迁移
"""
import logging
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta

from app.services.agent_number import generate_agent_no, is_agent_no

logger = logging.getLogger(__name__)


def _ensure_team_rate_limit_retry_schema(cursor, migrations_applied):
    if not table_exists(cursor, "teams"):
        return
    if not column_exists(cursor, "teams", "redemption_retry_at"):
        cursor.execute("ALTER TABLE teams ADD COLUMN redemption_retry_at DATETIME")
        migrations_applied.append("teams.redemption_retry_at")
    cursor.execute("CREATE INDEX IF NOT EXISTS ix_teams_redemption_retry_at ON teams(redemption_retry_at)")


def _ensure_team_warranty_seat_schema(cursor, migrations_applied):
    """Keep legacy routing until an administrator explicitly configures a seat."""
    if not table_exists(cursor, "teams"):
        return
    for name in ("warranty_standard_enabled", "warranty_premium_enabled"):
        if not column_exists(cursor, "teams", name):
            cursor.execute(f"ALTER TABLE teams ADD COLUMN {name} BOOLEAN")
            migrations_applied.append(f"teams.{name}")


def _ensure_team_seat_price_schema(cursor, migrations_applied):
    """Keep billing previews separate from entitlement and redemption expiry."""
    if not table_exists(cursor, "teams"):
        return
    for name, declaration in {
        "seat_price_quote_json": "TEXT",
        "seat_price_checked_at": "DATETIME",
    }.items():
        if not column_exists(cursor, "teams", name):
            cursor.execute(f"ALTER TABLE teams ADD COLUMN {name} {declaration}")
            migrations_applied.append(f"teams.{name}")


def _ensure_legacy_usage_period_schema(cursor, migrations_applied):
    """Keep imported ordinary-card policy separate from current-site defaults."""
    if table_exists(cursor, "redemption_codes") and not column_exists(
        cursor, "redemption_codes", "legacy_usage_period_days"
    ):
        cursor.execute("ALTER TABLE redemption_codes ADD COLUMN legacy_usage_period_days INTEGER")
        migrations_applied.append("redemption_codes.legacy_usage_period_days")


def _ensure_fixed_expiry_schema(cursor, migrations_applied):
    for table in ("card_products", "redemption_codes"):
        if table_exists(cursor, table) and not column_exists(cursor, table, "fixed_expires_at"):
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN fixed_expires_at DATETIME")
            migrations_applied.append(f"{table}.fixed_expires_at")


def _ensure_multi_account_warranty_schema(cursor, migrations_applied):
    if table_exists(cursor, "card_products"):
        for name, declaration in {
            "redemption_policy": "VARCHAR(32) NOT NULL DEFAULT 'standard'",
            "max_redemptions": "INTEGER", "max_bindings": "INTEGER",
            "warranty_start_mode": "VARCHAR(32)", "warranty_duration_hours": "INTEGER",
            "activation_window_hours": "INTEGER",
        }.items():
            if not column_exists(cursor, "card_products", name):
                cursor.execute(f"ALTER TABLE card_products ADD COLUMN {name} {declaration}")
                migrations_applied.append(f"card_products.{name}")
    if not table_exists(cursor, "redemption_codes"):
        return
    declarations = {
        "redemption_policy": "VARCHAR(32) NOT NULL DEFAULT 'standard'",
        "max_redemptions": "INTEGER", "max_bindings": "INTEGER",
        "used_redemptions": "INTEGER DEFAULT 0",
        "reserved_redemptions": "INTEGER NOT NULL DEFAULT 0",
        "warranty_start_mode": "VARCHAR(32)", "warranty_duration_hours": "INTEGER",
        "warranty_started_at": "DATETIME", "warranty_deadline": "DATETIME",
        "activation_deadline": "DATETIME",
        "warranty_state": "VARCHAR(32) NOT NULL DEFAULT 'inactive'",
        "warranty_version": "INTEGER NOT NULL DEFAULT 1",
        "warranty_close_reason": "VARCHAR(255)", "warranty_closed_at": "DATETIME",
    }
    for name, declaration in declarations.items():
        if not column_exists(cursor, "redemption_codes", name):
            cursor.execute(f"ALTER TABLE redemption_codes ADD COLUMN {name} {declaration}")
            migrations_applied.append(f"redemption_codes.{name}")
    # A boolean cannot establish a quota, capacity, duration or historic count.
    # Quarantine only the retired mode; preserve its records and remote grants.
    if column_exists(cursor, "redemption_codes", "reusable_by_seat"):
        cursor.execute("""UPDATE redemption_codes SET redemption_policy='multi_account',
            warranty_state='migration_required', used_redemptions=NULL
            WHERE reusable_by_seat=1 AND redemption_policy='standard'""")
        if cursor.rowcount:
            migrations_applied.append("legacy reusable cards require explicit policy migration")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_multi_warranty_expiry ON redemption_codes(redemption_policy,warranty_state,warranty_deadline,activation_deadline)")
    resend_backfill = table_exists(cursor, "warranty_bindings") and not column_exists(cursor, "warranty_bindings", "manual_resend_count")
    for table, columns in {
        "warranty_bindings": {"last_error": "VARCHAR(1024)", "remove_attempts": "INTEGER NOT NULL DEFAULT 0",
                              "manual_resend_count": "INTEGER NOT NULL DEFAULT 0", "manual_resend_at": "DATETIME",
                              "member_user_id": "VARCHAR(255)",
                              "next_check_at": "DATETIME", "identity_checked_at": "DATETIME"},
        "warranty_operations": {"account_id": "VARCHAR(100)"},
    }.items():
        if table_exists(cursor, table):
            for name, declaration in columns.items():
                if not column_exists(cursor, table, name):
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                    migrations_applied.append(f"{table}.{name}")
    if resend_backfill and table_exists(cursor, "warranty_events"):
        import json
        for card_id, raw, created_at in cursor.execute("""SELECT card_id,detail_json,created_at FROM warranty_events
                WHERE kind IN ('invite_resend','invite_manual_retry')""").fetchall():
            try:
                binding_id = int(json.loads(raw or "{}").get("binding_id"))
            except (ValueError, TypeError, AttributeError):
                continue
            cursor.execute("""UPDATE warranty_bindings SET manual_resend_count=1,
                manual_resend_at=COALESCE(manual_resend_at,?) WHERE id=? AND card_id=?""",
                (created_at, binding_id, card_id))
    if table_exists(cursor, "warranty_bindings"):
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_warranty_binding_reconcile_due "
                       "ON warranty_bindings(state,next_check_at,id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_warranty_binding_card_history "
                       "ON warranty_bindings(card_id,id)")
    if table_exists(cursor, "warranty_operations"):
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_warranty_operation_card_history "
                       "ON warranty_operations(card_id,created_at)")
    if table_exists(cursor, "warranty_events"):
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_warranty_event_operation_id "
                       "ON warranty_events(operation_id,id)")


def _ensure_redemption_identity_schema(cursor, migrations_applied):
    """Add nullable UID evidence; never infer historical ownership during migration."""
    for table, columns in {
        "redemption_records": {
            "member_user_id": "VARCHAR(255)",
            "identity_verified_at": "DATETIME",
            "identity_evidence_type": "VARCHAR(32)",
        },
        "member_identities": {
            "last_removed_at": "DATETIME",
            "provider_email_present": "BOOLEAN NOT NULL DEFAULT 1",
        },
        "standard_seat_reinvites": {
            "last_checked_at": "DATETIME",
            "verification_state": "VARCHAR(32) NOT NULL DEFAULT 'pending'",
        },
    }.items():
        if not table_exists(cursor, table):
            continue
        for name, declaration in columns.items():
            if not column_exists(cursor, table, name):
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                migrations_applied.append(f"{table}.{name}")
        if table == "member_identities" and column_exists(cursor, table, "provider_email_present"):
            cursor.execute(
                "UPDATE member_identities SET provider_email_present = "
                "CASE WHEN email IS NULL THEN 0 ELSE 1 END "
                "WHERE provider_email_present IS NULL OR provider_email_present = 1"
            )
    if table_exists(cursor, "redemption_records"):
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_redemption_record_member "
                       "ON redemption_records(account_id, member_user_id, status)")


def _ensure_account_liveness_schema(cursor, migrations_applied):
    """Add observation fields without guessing the health of historical accounts."""
    if not table_exists(cursor, "registered_accounts"):
        return
    for name, declaration in {
        "liveness_status": "VARCHAR(32) NOT NULL DEFAULT 'unchecked'",
        "liveness_checked_at": "DATETIME",
        "liveness_message": "VARCHAR(512)",
        "join_error": "VARCHAR(512)",
        "archived_at": "DATETIME",
    }.items():
        if not column_exists(cursor, "registered_accounts", name):
            cursor.execute(f"ALTER TABLE registered_accounts ADD COLUMN {name} {declaration}")
            migrations_applied.append(f"registered_accounts.{name}")


def _ensure_credential_asset_archive_schema(cursor, migrations_applied):
    if not table_exists(cursor, "credential_assets"):
        return
    if not column_exists(cursor, "credential_assets", "archived_at"):
        cursor.execute("ALTER TABLE credential_assets ADD COLUMN archived_at DATETIME")
        migrations_applied.append("credential_assets.archived_at")


def _ensure_epay_recharge_fee_schema(cursor, migrations_applied):
    """Add fee snapshots without changing the meaning of historical orders."""
    if not table_exists(cursor, "epay_recharge_orders"):
        return
    for name, declaration in {
        "fee_rate_bps": "INTEGER NOT NULL DEFAULT 0",
        "fee_amount_minor": "INTEGER NOT NULL DEFAULT 0",
        "payment_amount_minor": "INTEGER NOT NULL DEFAULT 0",
        "request_key": "VARCHAR(64)",
        "expires_at": "DATETIME",
        "debt_offset_minor": "INTEGER NOT NULL DEFAULT 0",
        "merchant_config_encrypted": "TEXT",
    }.items():
        if not column_exists(cursor, "epay_recharge_orders", name):
            cursor.execute(
                f"ALTER TABLE epay_recharge_orders ADD COLUMN {name} {declaration}"
            )
            migrations_applied.append(f"epay_recharge_orders.{name}")
    cursor.execute(
        "UPDATE epay_recharge_orders "
        "SET payment_amount_minor = amount_minor "
        "WHERE payment_amount_minor IS NULL OR payment_amount_minor <= 0"
    )
    if cursor.rowcount:
        migrations_applied.append(
            f"backfill {cursor.rowcount} epay payment amounts"
        )
    if table_exists(cursor, "wallet_ledgers"):
        cursor.execute(
            "UPDATE epay_recharge_orders SET debt_offset_minor = COALESCE(("
            "SELECT -SUM(amount) FROM wallet_ledgers WHERE "
            "idempotency_key = 'epay:' || epay_recharge_orders.id || ':debt-repayment'"
            "), 0) WHERE status = 'paid'"
        )


AGENT_COMMERCE_TABLES = (
    "settings",
    "accounts",
    "agent_applications",
    "agent_referrals",
    "agent_invite_codes",
    "agent_invite_uses",
    "agent_levels",
    "agent_level_histories",
    "agent_wallets",
    "wallet_ledgers",
    "epay_recharge_orders",
    "agent_cdks",
    "agent_cdk_ledgers",
    "imported_cdks",
    "recharge_card_batches",
    "recharge_cards",
    "card_products",
    "manual_inventory_items",
    "product_level_prices",
    "agent_price_policies",
    "agent_price_policy_items",
    "agent_channel_profiles",
    "agent_orders",
    "agent_order_items",
    "agent_code_allocations",
    "seat_reservations",
    "team_seat_pools",
    "agent_commission_ledgers",
    "email_verification_codes",
    "api_keys",
    "team_import_tasks",
    "provisioning_mailboxes",
    "provisioning_batches",
    "provisioning_jobs",
    "provisioning_sms_charges",
    "credential_assets",
    "asset_reservations",
    "credential_delivery_records",
    "credential_download_events",
    "customer_action_receipts",
    "admin_notification_reads",
    "warranty_tickets",
    "warranty_ticket_messages",
    "warranty_ticket_attachments",
    "warranty_bindings", "warranty_operations", "warranty_member_guards",
    "warranty_seat_holds", "warranty_events",
    "customer_accounts", "customer_wallets", "customer_wallet_ledgers", "agent_supply_submissions",
)

AGENT_COMMERCE_INDEXES = {
    "idx_accounts_agent_uuid": ("accounts", "agent_uuid", True),
    "idx_accounts_username": ("accounts", "username", True),
    "idx_accounts_email": ("accounts", "email", True),
    "idx_agent_referrals_code": ("agent_referrals", "referral_code", True),
    "idx_agent_invite_codes_hash": ("agent_invite_codes", "code_hash", True),
    "idx_agent_wallets_agent": ("agent_wallets", "agent_id", True),
    "idx_wallet_ledgers_idempotency": ("wallet_ledgers", "idempotency_key", True),
    "idx_epay_recharge_orders_order_no": ("epay_recharge_orders", "order_no", True),
    "idx_epay_recharge_orders_gateway_trade": ("epay_recharge_orders", "gateway_trade_no", True),
    "idx_epay_recharge_orders_agent_request": (
        "epay_recharge_orders", "agent_id, request_key", True,
    ),
    "idx_recharge_cards_code_hash": ("recharge_cards", "code_hash", True),
    "idx_agent_orders_agent_idempotency": (
        "agent_orders", "agent_id, idempotency_key", True,
    ),
    "idx_agent_code_allocations_redemption": (
        "agent_code_allocations", "redemption_code_id", True,
    ),
    "idx_agent_commission_idempotency": (
        "agent_commission_ledgers", "idempotency_key", True,
    ),
    "idx_email_verification_email_purpose_created": (
        "email_verification_codes", "email, purpose, created_at", False,
    ),
    "idx_api_keys_hash": ("api_keys", "key_hash", True),
    "idx_team_import_tasks_owner_idempotency": (
        "team_import_tasks", "owner_key_id, idempotency_key", True,
    ),
    "idx_team_import_tasks_task_id": ("team_import_tasks", "task_id", True),
    "idx_team_import_tasks_agent_created": (
        "team_import_tasks", "agent_id, created_at", False,
    ),
    "idx_agent_levels_rank": ("agent_levels", "rank", True),
    "idx_card_products_sku": ("card_products", "sku", True),
    "idx_agent_channel_profiles_agent": ("agent_channel_profiles", "agent_id", True),
    "idx_agent_cdks_code_hash": ("agent_cdks", "code_hash", True),
    "idx_agent_cdks_idempotency": ("agent_cdks", "idempotency_key", True),
    "idx_customer_accounts_customer_id": ("customer_accounts", "customer_id", True),
    "idx_agent_supply_agent_created": ("agent_supply_submissions", "agent_id, created_at", False),
}

AGENT_LEVEL_PROGRESSION_MARKER = "agent_level_progression_v2_migrated"
AGENT_FIXED_PRICING_MARKER = "agent_fixed_pricing_v3_migrated"
PREMIUM_SEAT_POOL_DEFAULT_MARKER = "premium_seat_pool_default_enabled_v1_migrated"


def get_db_path():
    """获取数据库文件路径"""
    from app.config import settings
    db_file = settings.database_url.split("///")[-1]
    return Path(db_file)


def column_exists(cursor, table_name, column_name):
    """检查表中是否存在指定列"""
    cursor.execute(f"PRAGMA table_info({table_name})")
    columns = [row[1] for row in cursor.fetchall()]
    return column_name in columns


def table_exists(cursor, table_name):
    """检查表是否存在"""
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,)
    )
    return cursor.fetchone() is not None


def _setting_value(cursor, key):
    if not table_exists(cursor, "settings"):
        return None
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    return row[0] if row else None


def _save_migration_marker(cursor, key, description):
    now = datetime.now().isoformat(sep=" ")
    cursor.execute(
        """
        INSERT INTO settings (key, value, description, created_at, updated_at)
        VALUES (?, 'true', ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = 'true', description = excluded.description,
            updated_at = excluded.updated_at
        """,
        (key, description, now, now),
    )


def _ensure_agent_level_progression(cursor, migrations_applied):
    """Normalize legacy inverted ranks and guarantee a no-discount L0."""
    if not table_exists(cursor, "agent_levels") or not table_exists(cursor, "accounts"):
        return
    required_account_columns = {
        "role", "manual_level", "current_level_rank",
        "total_recharge_amount", "total_consumption_amount",
    }
    cursor.execute("PRAGMA table_info(accounts)")
    if not required_account_columns.issubset({row[1] for row in cursor.fetchall()}):
        return
    if str(_setting_value(cursor, AGENT_LEVEL_PROGRESSION_MARKER) or "").lower() == "true":
        return

    cursor.execute(
        "SELECT id, rank, name, discount_bps, recharge_threshold, "
        "consumption_threshold, enabled FROM agent_levels"
    )
    levels = [dict(zip(
        ("id", "rank", "name", "discount_bps", "recharge", "consumption", "enabled"),
        row,
    )) for row in cursor.fetchall()]
    baseline = next((
        level for level in levels
        if int(level["discount_bps"] or 0) == 10000
        and int(level["recharge"] or 0) == 0
        and int(level["consumption"] or 0) == 0
    ), None)
    if baseline is None:
        cursor.execute(
            """
            INSERT INTO agent_levels
                (rank, name, discount_bps, recharge_threshold,
                 consumption_threshold, enabled, created_at, updated_at)
            VALUES (?, '新手代理', 10000, 0, 0, 1, ?, ?)
            """,
            (-1_000_000, datetime.now().isoformat(sep=" "), datetime.now().isoformat(sep=" ")),
        )
        baseline = {
            "id": cursor.lastrowid, "rank": None, "name": "新手代理",
            "discount_bps": 10000, "recharge": 0, "consumption": 0, "enabled": 1,
        }
        levels.append(baseline)

    ordered = [baseline] + sorted(
        (level for level in levels if level["id"] != baseline["id"]),
        key=lambda level: (
            -int(level["discount_bps"] or 10000),
            min(int(level["recharge"] or 0), int(level["consumption"] or 0)),
            max(int(level["recharge"] or 0), int(level["consumption"] or 0)),
            int(level["id"]),
        ),
    )
    old_to_new = {
        int(level["rank"]): new_rank
        for new_rank, level in enumerate(ordered)
        if level["rank"] is not None
    }
    new_rank_by_id = {int(level["id"]): rank for rank, level in enumerate(ordered)}

    # Ranks are unique, so move all rows to a disjoint temporary range first.
    for level in ordered:
        cursor.execute(
            "UPDATE agent_levels SET rank = ? WHERE id = ?",
            (-1_000_000 - int(level["id"]), int(level["id"])),
        )
    for rank, level in enumerate(ordered):
        cursor.execute(
            "UPDATE agent_levels SET rank = ?, updated_at = ? WHERE id = ?",
            (rank, datetime.now().isoformat(sep=" "), int(level["id"])),
        )
    cursor.execute(
        """
        UPDATE agent_levels
        SET name = COALESCE(NULLIF(TRIM(name), ''), '新手代理'),
            discount_bps = 10000, recharge_threshold = 0,
            consumption_threshold = 0, enabled = 1
        WHERE id = ?
        """,
        (int(baseline["id"]),),
    )
    # The in-memory row is reused below for automatic account recomputation.
    # Keep it aligned with the values just persisted even if the legacy row
    # was disabled or contained malformed thresholds.
    baseline["discount_bps"] = 10000
    baseline["recharge"] = 0
    baseline["consumption"] = 0
    baseline["enabled"] = 1

    if table_exists(cursor, "product_level_prices"):
        cursor.execute("SELECT id, level_id, level_rank FROM product_level_prices")
        price_rows = cursor.fetchall()
        for row_id, _level_id, _old_rank in price_rows:
            cursor.execute(
                "UPDATE product_level_prices SET level_rank = ? WHERE id = ?",
                (-2_000_000 - int(row_id), int(row_id)),
            )
        for row_id, level_id, old_rank in price_rows:
            normalized = (
                new_rank_by_id.get(int(level_id)) if level_id is not None
                else old_to_new.get(int(old_rank)) if old_rank is not None else None
            )
            cursor.execute(
                "UPDATE product_level_prices SET level_rank = ? WHERE id = ?",
                (normalized, int(row_id)),
            )

    cursor.execute(
        "SELECT id, manual_level, current_level_rank, total_recharge_amount, "
        "total_consumption_amount FROM accounts WHERE role = 'agent'"
    )
    for account_id, manual_level, current_rank, total_recharge, total_consumption in cursor.fetchall():
        if manual_level is not None:
            new_manual = old_to_new.get(int(manual_level), 0)
            new_rank = new_manual
        else:
            new_manual = None
            new_rank = 0
            for rank, level in enumerate(ordered):
                if not bool(level["enabled"]):
                    continue
                recharge_threshold = max(0, int(level["recharge"] or 0))
                consumption_threshold = max(0, int(level["consumption"] or 0))
                if int(total_recharge or 0) >= recharge_threshold or int(total_consumption or 0) >= consumption_threshold:
                    new_rank = max(new_rank, rank)
        cursor.execute(
            "UPDATE accounts SET manual_level = ?, current_level_rank = ? WHERE id = ?",
            (new_manual, new_rank, int(account_id)),
        )
        if int(current_rank or 0) != new_rank and table_exists(cursor, "agent_level_histories"):
            level_id = next((int(level["id"]) for rank, level in enumerate(ordered) if rank == new_rank), None)
            cursor.execute(
                """
                INSERT INTO agent_level_histories
                    (agent_id, level_id, previous_rank, new_rank, source,
                     reference_type, reference_id, created_at)
                VALUES (?, ?, ?, ?, 'level_config_migration',
                        'system_migration', ?, ?)
                """,
                (int(account_id), level_id, int(current_rank or 0), new_rank,
                 AGENT_LEVEL_PROGRESSION_MARKER, datetime.now().isoformat(sep=" ")),
            )

    _save_migration_marker(
        cursor,
        AGENT_LEVEL_PROGRESSION_MARKER,
        "代理等级顺序、新手等级及历史账号定级已升级",
    )
    migrations_applied.append("normalize agent level progression")


def _migrate_agent_fixed_pricing(cursor, migrations_applied):
    """Mark the fixed-pricing migration without rewriting existing prices.

    Older deployments may still contain percentage policies and per-level
    prices that are referenced by existing agents and orders.  The commerce
    service continues to understand those modes, so deleting or normalizing
    them during an unrelated startup migration would be data loss.  New
    fixed-price records can coexist with the legacy rows and be migrated by
    an explicit, business-reviewed operation later.
    """
    if str(_setting_value(cursor, AGENT_FIXED_PRICING_MARKER) or "").lower() == "true":
        return
    if table_exists(cursor, "settings"):
        now = datetime.now().isoformat(sep=" ")
        cursor.execute(
            """
            INSERT INTO settings (key, value, description, created_at, updated_at)
            VALUES ('agent_referral_max_depth', '3',
                    '代理注册与结算链允许的最大层级', ?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (now, now),
        )
        cursor.execute(
            """
            INSERT INTO settings (key, value, description, created_at, updated_at)
            VALUES ('agent_max_markup_bps', '0', '固定商品售价不设加价上限', ?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (now, now),
        )
    _save_migration_marker(
        cursor,
        AGENT_FIXED_PRICING_MARKER,
        "支持逐商品固定售价，保留现有历史定价策略",
    )
    migrations_applied.append("enable fixed pricing while preserving existing policies")


def _ensure_pickup_price_schema(cursor):
    """Add pickup prices and order snapshots without rewriting history."""
    if table_exists(cursor, "card_products") and not column_exists(cursor, "card_products", "pickup_price"):
        cursor.execute("ALTER TABLE card_products ADD COLUMN pickup_price INTEGER")
        cursor.execute("UPDATE card_products SET pickup_price = (standard_price * 90 + 99) / 100")
    if table_exists(cursor, "agent_order_items"):
        for field, declaration in (
            ("pickup_price_snapshot", "INTEGER"),
            ("agent_markup_amount", "INTEGER"),
            ("pricing_snapshot_json", "TEXT"),
        ):
            if not column_exists(cursor, "agent_order_items", field):
                cursor.execute(f"ALTER TABLE agent_order_items ADD COLUMN {field} {declaration}")


def _ensure_distributor_columns(cursor):
    """Add distributor fields while preserving existing orders and balances."""
    additions = {
        "accounts": [("distribution_enabled", "BOOLEAN NOT NULL DEFAULT 0")],
        "customer_accounts": [("billing_agent_id", "INTEGER")],
        "agent_orders": [
            ("platform_commission_amount", "INTEGER NOT NULL DEFAULT 0"),
            ("platform_commission_rate_bps", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "agent_order_items": [
            ("platform_commission_amount", "INTEGER NOT NULL DEFAULT 0"),
            ("platform_commission_rate_bps", "INTEGER NOT NULL DEFAULT 0"),
        ],
    }
    for table, fields in additions.items():
        if not table_exists(cursor, table):
            continue
        for name, declaration in fields:
            if not column_exists(cursor, table, name):
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    _ensure_pickup_price_schema(cursor)
    # Seed the pricing knobs once; ON CONFLICT keeps administrator overrides
    # intact on every subsequent startup.
    if table_exists(cursor, "settings"):
        now = datetime.now().isoformat(sep=" ")
        cursor.execute(
            """
            INSERT INTO settings (key, value, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (
                "agent_platform_commission_bps", "0",
                "平台从代理加价部分抽取的佣金比例，单位为基点", now, now,
            ),
        )
        cursor.execute(
            """
            INSERT INTO settings (key, value, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (
                "agent_customer_referral_reward_bps", "2",
                "平台客户与直属客户邀请返现比例，单位为基点；不发放给授权分销客户",
                now, now,
            ),
        )
    if table_exists(cursor, "customer_accounts"):
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_customer_accounts_billing_agent "
            "ON customer_accounts (billing_agent_id)"
        )


def _ensure_wallet_cdk_reserves(cursor):
    """Separate funded CDK holds from debt without rewriting available money."""
    # The normal caller has just run ``Base.metadata.create_all``.  Keep this
    # helper safe for direct migration/unit-test calls against a partial legacy
    # database, however: add what is possible and defer CDK reconciliation
    # until both source tables are present.
    if not table_exists(cursor, "agent_wallets"):
        return
    is_upgrade = not column_exists(cursor, "agent_wallets", "cdk_reserved_amount")
    for name, declaration in {
        "cdk_reserved_amount": "INTEGER NOT NULL DEFAULT 0",
        "funds_review_required": "BOOLEAN NOT NULL DEFAULT 0",
    }.items():
        if not column_exists(cursor, "agent_wallets", name):
            cursor.execute(f"ALTER TABLE agent_wallets ADD COLUMN {name} {declaration}")
    if not table_exists(cursor, "agent_cdks"):
        return
    if not column_exists(cursor, "agent_cdks", "reserved_amount"):
        cursor.execute("ALTER TABLE agent_cdks ADD COLUMN reserved_amount INTEGER NOT NULL DEFAULT 0")
    if not column_exists(cursor, "agent_cdks", "redeemed_kind"):
        cursor.execute("ALTER TABLE agent_cdks ADD COLUMN redeemed_kind VARCHAR(16)")
        cursor.execute("UPDATE agent_cdks SET redeemed_kind=recipient_type WHERE status='redeemed'")
    if not is_upgrade:
        return

    # Both historical issuers wrote cdk_issue, but only the funded-hold version
    # wrote this exact description. Unknown issue records require review.
    holds = {}
    uncertain = set()
    for cdk_id, agent_id, amount, description, debit in cursor.execute("""
        SELECT c.id, c.generated_by_agent_id, c.debit_amount, l.description, l.amount
        FROM agent_cdks c LEFT JOIN wallet_ledgers l
          ON l.idempotency_key = 'cdk:' || c.idempotency_key
         AND l.agent_id = c.generated_by_agent_id AND l.ledger_type = 'cdk_issue'
        WHERE c.status IN ('unused', 'disabled')
    """).fetchall():
        if debit != -amount or description not in {"发行 CDK，面值已冻结", "发行代理 CDK"}:
            uncertain.add(agent_id)
            continue
        if description == "发行 CDK，面值已冻结":
            cursor.execute("UPDATE agent_cdks SET reserved_amount=? WHERE id=?", (amount, cdk_id))
            holds[agent_id] = holds.get(agent_id, 0) + amount

    have_commission_ledgers = table_exists(cursor, "agent_commission_ledgers")
    have_wallet_ledgers = table_exists(cursor, "wallet_ledgers")
    for wallet_id, agent_id, frozen in cursor.execute("SELECT id, agent_id, frozen_amount FROM agent_wallets").fetchall():
        reversed_total = 0
        if have_commission_ledgers:
            reversed_total = int(cursor.execute("""SELECT COALESCE(SUM(-amount), 0)
                FROM agent_commission_ledgers WHERE to_agent_id=? AND commission_type='commission_reversal'""", (agent_id,)).fetchone()[0])
        recovered = 0
        if have_wallet_ledgers:
            recovered = int(cursor.execute("""SELECT COALESCE(SUM(-amount), 0)
                FROM wallet_ledgers WHERE agent_id=? AND ledger_type IN ('commission_reversal','commission_debt_repayment')""", (agent_id,)).fetchone()[0])
        expected_debt = max(0, reversed_total - recovered)
        reserved = holds.get(agent_id, 0)
        review = agent_id in uncertain or frozen != reserved + expected_debt or recovered > reversed_total
        cursor.execute("UPDATE agent_wallets SET cdk_reserved_amount=?, funds_review_required=? WHERE id=?",
                       (min(reserved, max(0, frozen)), int(review), wallet_id))
        if review:
            logger.warning("Wallet %s requires frozen-fund reconciliation; available balance preserved", wallet_id)


def _ensure_agent_commerce_schema(conn, db_path):
    """Idempotently create the M1/M2 commerce schema and its critical indexes.

    ``init_db`` normally calls ``Base.metadata.create_all`` first.  The startup
    migration still performs this check so an upgrade from an older database,
    or a direct migration invocation, receives the same schema without relying
    on application request code.
    """
    from sqlalchemy import create_engine
    from app.commerce_v3_migration import TABLES as COMMERCE_V3_TABLES
    from app.database import Base
    import app.models  # noqa: F401 - register all mapped tables
    import app.register.models  # noqa: F401 - receipt/refresh foreign keys

    conn.commit()
    sync_engine = create_engine(f"sqlite:///{db_path}")
    try:
        tables = [Base.metadata.tables[name] for name in (*AGENT_COMMERCE_TABLES, *COMMERCE_V3_TABLES,
                  "member_identities", "member_identity_challenges")]
        Base.metadata.create_all(sync_engine, tables=tables, checkfirst=True)
    finally:
        sync_engine.dispose()

    # create_all uses its own connection after the commit above. Acquire the
    # migration write lock before any check-then-ALTER or data backfill, and
    # leave this transaction open for the caller's remaining migrations.
    conn.execute("BEGIN IMMEDIATE")
    cursor = conn.cursor()
    _ensure_distributor_columns(cursor)
    _ensure_wallet_cdk_reserves(cursor)
    _ensure_epay_recharge_fee_schema(cursor, [])
    from app.services.support_tickets import migrate_legacy_messages
    migrate_legacy_messages(cursor)
    for index_name, (table_name, columns, unique) in AGENT_COMMERCE_INDEXES.items():
        if not table_exists(cursor, table_name):
            continue
        unique_sql = "UNIQUE " if unique else ""
        cursor.execute(
            f"CREATE {unique_sql}INDEX IF NOT EXISTS {index_name} "
            f"ON {table_name} ({columns})"
        )


def _ensure_asset_reservation_history(cursor, migrations_applied):
    """Replace lifetime asset uniqueness with exclusive live/consumed ownership."""
    if not table_exists(cursor, "asset_reservations"):
        return
    indexes = cursor.execute('PRAGMA index_list("asset_reservations")').fetchall()
    lifetime_indexes = set()
    for index in indexes:
        quoted = '"' + index[1].replace('"', '""') + '"'
        columns = [row[2] for row in cursor.execute(f"PRAGMA index_info({quoted})").fetchall()]
        if index[2] and not index[4] and columns == ["asset_id"]:
            lifetime_indexes.add(index[1])

    cursor.execute("SAVEPOINT json_reservation_history")
    try:
        if lifetime_indexes:
            columns = (
                "id", "asset_id", "redemption_code_id", "order_id", "status",
                "reserved_at", "expires_at", "released_at", "consumed_at", "release_reason",
            )
            existing = {row[1] for row in cursor.execute('PRAGMA table_info("asset_reservations")')}
            if existing != set(columns):
                raise RuntimeError("Unexpected asset_reservations columns; refusing a lossy migration")
            tables = cursor.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for (table,) in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                references = cursor.execute(f"PRAGMA foreign_key_list({quoted})").fetchall()
                if any(row[2] == "asset_reservations" for row in references):
                    raise RuntimeError("Unexpected foreign key to asset_reservations; migration needs review")
            schema_objects = cursor.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE tbl_name='asset_reservations' AND type IN ('index', 'trigger') AND sql IS NOT NULL"
            ).fetchall()
            # This is a leaf table. Rebuild it transactionally with FK enforcement
            # still enabled; preserve every ID, code, order, timestamp and reason.
            cursor.execute("""
                CREATE TABLE asset_reservations_history_new (
                    id INTEGER NOT NULL PRIMARY KEY,
                    asset_id INTEGER NOT NULL REFERENCES credential_assets(id) ON DELETE RESTRICT,
                    redemption_code_id INTEGER NOT NULL UNIQUE REFERENCES redemption_codes(id) ON DELETE RESTRICT,
                    order_id INTEGER REFERENCES agent_orders(id) ON DELETE SET NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'reserved',
                    reserved_at DATETIME NOT NULL,
                    expires_at DATETIME,
                    released_at DATETIME,
                    consumed_at DATETIME,
                    release_reason VARCHAR(128),
                    CONSTRAINT ck_asset_reservations_status CHECK (status IN ('reserved', 'released', 'consumed'))
                )
            """)
            names = ", ".join(columns)
            # ``columns`` comes exclusively from PRAGMA table metadata and is
            # never populated from request data; identifiers cannot be
            # attacker-controlled here.  The values are copied separately by
            # SQLite, so no user value is interpolated.  # nosec B608
            cursor.execute(f"INSERT INTO asset_reservations_history_new ({names}) SELECT {names} FROM asset_reservations")  # nosec B608
            cursor.execute("DROP TABLE asset_reservations")
            cursor.execute("ALTER TABLE asset_reservations_history_new RENAME TO asset_reservations")
            for name, sql in schema_objects:
                if name not in lifetime_indexes:
                    cursor.execute(sql)
            migrations_applied.append("asset reservation history retains released rows")
        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_asset_reservations_active_asset
            ON asset_reservations (asset_id) WHERE status IN ('reserved', 'consumed')
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_asset_reservations_asset ON asset_reservations (asset_id)")
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_asset_reservations_status_expires
            ON asset_reservations (status, expires_at)
        """)
        if cursor.execute("PRAGMA foreign_key_check(asset_reservations)").fetchone() is not None:
            raise RuntimeError("Asset reservation foreign key validation failed")
        cursor.execute("RELEASE SAVEPOINT json_reservation_history")
    except Exception:
        cursor.execute("ROLLBACK TO SAVEPOINT json_reservation_history")
        cursor.execute("RELEASE SAVEPOINT json_reservation_history")
        raise


def _ensure_agent_pricing_channel_schema(cursor, migrations_applied):
    """Add v2 markup semantics and per-agent channel profiles idempotently."""
    for table in ("agent_price_policies", "agent_price_policy_items"):
        if not table_exists(cursor, table):
            continue
        declarations = {
            "pricing_semantics_version": "INTEGER NOT NULL DEFAULT 1" if table == "agent_price_policies" else "INTEGER",
            "fixed_markup_minor": "INTEGER",
            "percent_bps": "INTEGER",
        }
        for name, declaration in declarations.items():
            if not column_exists(cursor, table, name):
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
                migrations_applied.append(f"{table}.{name}")
    if table_exists(cursor, "agent_channel_profiles"):
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_channel_profiles_agent ON agent_channel_profiles(agent_id)")
        for name, declaration in {
            "contact_confirmed_at": "DATETIME",
            "contact_policy_version": "INTEGER NOT NULL DEFAULT 0",
        }.items():
            if not column_exists(cursor, "agent_channel_profiles", name):
                cursor.execute(f"ALTER TABLE agent_channel_profiles ADD COLUMN {name} {declaration}")
                migrations_applied.append(f"agent_channel_profiles.{name}")
    if table_exists(cursor, "customer_accounts") and not column_exists(cursor, "customer_accounts", "password_hash"):
        cursor.execute("ALTER TABLE customer_accounts ADD COLUMN password_hash VARCHAR(255)")
        migrations_applied.append("customer_accounts.password_hash")


def _ensure_agent_referral_parent_consistency(cursor, migrations_applied):
    """Backfill the account-side parent used by direct-customer queries.

    Older databases may contain an active ``agent_referrals`` row while the
    denormalized ``accounts.billing_parent_id`` was never written.  Channel
    visibility and settlement read the account column, so fill it only when it
    is missing and leave existing non-null relationships untouched.
    """
    if table_exists(cursor, "settings") and cursor.execute(
        "SELECT 1 FROM settings WHERE key='commerce_platform_distribution_v1'"
    ).fetchone():
        # After migration, NULL can mean an intentional platform-direct account.
        return
    if not all(table_exists(cursor, name) for name in ("accounts", "agent_referrals")):
        return
    if not column_exists(cursor, "accounts", "billing_parent_id") or not column_exists(
        cursor, "agent_referrals", "billing_parent_id"
    ):
        return
    now = datetime.now().isoformat(sep=" ")
    cursor.execute(
        """
        UPDATE accounts
        SET billing_parent_id = (
                SELECT r.billing_parent_id
                FROM agent_referrals AS r
                WHERE r.agent_id = accounts.id
                  AND r.status = 'active'
                  AND r.billing_parent_id IS NOT NULL
        ),
            updated_at = ?
        WHERE accounts.billing_parent_id IS NULL
          AND accounts.role = 'agent'
          AND EXISTS (
                SELECT 1
                FROM agent_referrals AS r
                WHERE r.agent_id = accounts.id
                  AND r.status = 'active'
                  AND r.billing_parent_id IS NOT NULL
          )
        """,
        (now,),
    )
    if cursor.rowcount:
        migrations_applied.append(f"backfill {cursor.rowcount} account referral parents")


def _ensure_customer_billing_agent_consistency(cursor, migrations_applied):
    """Backfill the stable seller link for customers redeemed through a CDK."""
    if table_exists(cursor, "settings") and cursor.execute(
        "SELECT 1 FROM settings WHERE key='commerce_platform_distribution_v1'"
    ).fetchone():
        # Current NULL ownership is intentional; historical CDKs cannot reattach it.
        return
    required = ("customer_accounts", "agent_cdks")
    if not all(table_exists(cursor, name) for name in required):
        return
    customer_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(customer_accounts)").fetchall()
    }
    cdk_columns = {
        row[1] for row in cursor.execute("PRAGMA table_info(agent_cdks)").fetchall()
    }
    if not {"billing_agent_id", "customer_id"}.issubset(customer_columns):
        return
    if not {
        "generated_by_agent_id", "recipient_type", "recipient_account_id", "status",
        "redeemed_account_id", "redeemed_at",
    }.issubset(cdk_columns):
        return
    cursor.execute(
        """
        UPDATE customer_accounts
        SET billing_agent_id = (
                SELECT c.generated_by_agent_id
                FROM agent_cdks AS c
                WHERE c.recipient_type = 'customer'
                  AND c.status = 'redeemed'
                  AND c.redeemed_account_id = customer_accounts.customer_id
                  AND c.generated_by_agent_id IS NOT NULL
                ORDER BY c.redeemed_at ASC, c.id ASC
                LIMIT 1
        )
        WHERE customer_accounts.billing_agent_id IS NULL
          AND EXISTS (
                SELECT 1
                FROM agent_cdks AS c
                WHERE c.recipient_type = 'customer'
                  AND c.status = 'redeemed'
                  AND c.redeemed_account_id = customer_accounts.customer_id
                  AND c.generated_by_agent_id IS NOT NULL
          )
        """
    )
    if cursor.rowcount:
        migrations_applied.append(f"backfill {cursor.rowcount} customer billing agents")


def run_auto_migration():
    """
    自动运行数据库迁移
    检测缺失的列并自动添加
    """
    db_path = get_db_path()
    
    if not db_path.exists():
        logger.info("数据库文件不存在，跳过迁移")
        return
    
    logger.info("开始检查数据库迁移...")
    conn = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=60)
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA foreign_keys=ON")

        migrations_applied = []

        # M1/M2 核心表由 metadata.create_all 与此处共同守护；即使旧库
        # 没有经过 init_db，也会在迁移中补齐。这里不触碰现有业务表数据。
        _ensure_agent_commerce_schema(conn, db_path)
        migrations_applied.append("agent commerce schema checked")
        # The schema helper already owns the write transaction; all following
        # migrations share its commit/rollback boundary.
        cursor = conn.cursor()

        _ensure_agent_referral_parent_consistency(cursor, migrations_applied)
        _ensure_customer_billing_agent_consistency(cursor, migrations_applied)
        _ensure_asset_reservation_history(cursor, migrations_applied)
        _ensure_account_liveness_schema(cursor, migrations_applied)
        _ensure_credential_asset_archive_schema(cursor, migrations_applied)
        _ensure_epay_recharge_fee_schema(cursor, migrations_applied)
        if table_exists(cursor, "manual_inventory_items"):
            for field, declaration in {"order_item_id": "INTEGER REFERENCES agent_order_items(id) ON DELETE SET NULL", "reserved_at": "DATETIME"}.items():
                if not column_exists(cursor, "manual_inventory_items", field):
                    cursor.execute(f"ALTER TABLE manual_inventory_items ADD COLUMN {field} {declaration}")
                    migrations_applied.append(f"manual_inventory_items.{field}")
        _ensure_agent_pricing_channel_schema(cursor, migrations_applied)
        _ensure_legacy_usage_period_schema(cursor, migrations_applied)
        _ensure_multi_account_warranty_schema(cursor, migrations_applied)
        if table_exists(cursor, "accounts") and not column_exists(cursor, "accounts", "cdk_enabled"):
            cursor.execute("ALTER TABLE accounts ADD COLUMN cdk_enabled BOOLEAN NOT NULL DEFAULT 1")
            migrations_applied.append("accounts.cdk_enabled")
        if table_exists(cursor, "accounts") and not column_exists(cursor, "accounts", "supply_upload_enabled"):
            cursor.execute("ALTER TABLE accounts ADD COLUMN supply_upload_enabled BOOLEAN NOT NULL DEFAULT 0")
            migrations_applied.append("accounts.supply_upload_enabled")
        new_oauth_state = table_exists(cursor, "registered_accounts") and not column_exists(cursor, "registered_accounts", "oauth_status")

        # Preserve the encryption key and convert legacy cleartext exactly once.
        if table_exists(cursor, "registered_accounts"):
            from app.services.encryption import encryption_service
            from app.utils.encrypted_type import PREFIX
            for name in ("chatgpt_password", "chatgpt_totp_secret", "access_token", "session_token", "refresh_token", "id_token"):
                if not column_exists(cursor, "registered_accounts", name):
                    continue
                # ``name`` is selected from the fixed tuple immediately above,
                # not from SQL/request input.  # nosec B608
                rows = cursor.execute(f"SELECT id, {name} FROM registered_accounts WHERE {name} IS NOT NULL AND {name} <> ''").fetchall()  # nosec B608
                for account_id, value in rows:
                    if not str(value).startswith(PREFIX):
                        encrypted = PREFIX + encryption_service.encrypt_token(str(value))
                        cursor.execute(f"UPDATE registered_accounts SET {name}=? WHERE id=?", (encrypted, account_id))  # nosec B608
            migrations_applied.append("registered account credentials encrypted")

        for table, additions in {
            "card_products": {
                "sale_mode": "VARCHAR(16) NOT NULL DEFAULT 'instant'",
                "product_type": "VARCHAR(16) NOT NULL DEFAULT 'team'",
                "fulfillment_mode": "VARCHAR(16) NOT NULL DEFAULT 'automatic'",
                "fulfillment_trigger": "VARCHAR(32) NOT NULL DEFAULT 'resource_ready'",
                "delivery_type": "VARCHAR(32) NOT NULL DEFAULT 'cdk'",
            },
            "agent_orders": {
                "order_type": "VARCHAR(16) NOT NULL DEFAULT 'instant'",
                "fulfillment_status": "VARCHAR(32) NOT NULL DEFAULT 'fulfilled'",
                "queue_seq": "INTEGER",
                "fulfilled_at": "DATETIME",
                "cancelled_at": "DATETIME",
                "cancel_reason": "VARCHAR(255)",
            },
            "refresh_jobs": {"download_token_consumed_at": "DATETIME", "run_token": "VARCHAR(64)", "lease_expires_at": "DATETIME", "events_json": "TEXT NOT NULL DEFAULT '[]'", "delivery_id":"INTEGER REFERENCES credential_delivery_records(id)"},
            "customer_action_receipts": {"repair_job_id":"INTEGER REFERENCES refresh_jobs(id)"},
            "workspace_pools": {"reserved_seats": "INTEGER NOT NULL DEFAULT 0"},
            "credential_assets": {"seat_type": "VARCHAR(32)", "validation_error": "VARCHAR(512)", "validation_run_token":"VARCHAR(64)", "validation_lease_expires_at":"DATETIME"},
            "account_quota_snapshots": {"plan_type": "VARCHAR(64)", "plan_checked_at": "DATETIME"},
            "provisioning_jobs": {"email_otp_encrypted": "TEXT", "email_otp_received_at": "DATETIME", "email_otp_expires_at": "DATETIME", "execution_batch_id": "INTEGER REFERENCES provisioning_batches(id)"},
            "credential_delivery_records": {"issued_ip": "VARCHAR(64)", "issued_user_agent": "VARCHAR(512)"},
            "credential_download_events": {"source":"VARCHAR(24) NOT NULL DEFAULT 'redemption'", "receipt_id":"INTEGER REFERENCES customer_action_receipts(id)"},
            "registered_accounts": {"oauth_access_token": "TEXT", "oauth_account_id": "VARCHAR(255)",
                "oauth_status": "VARCHAR(32) NOT NULL DEFAULT 'pending'", "oauth_error": "VARCHAR(512)",
                "oauth_checked_at": "DATETIME", "oauth_run_token": "VARCHAR(64)", "oauth_lease_expires_at": "DATETIME"},
            "account_operations": {"events_json": "TEXT NOT NULL DEFAULT '[]'", "started_at": "DATETIME"},
        }.items():
            if table_exists(cursor, table):
                for name, sql in additions.items():
                    if not column_exists(cursor, table, name):
                        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql}")
            migrations_applied.append(f"{table}.{name}")


        if table_exists(cursor,"customer_action_receipts"):
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_customer_action_receipts_repair_job_id ON customer_action_receipts(repair_job_id)")
        if new_oauth_state:
            cursor.execute("UPDATE registered_accounts SET oauth_status='unverified' WHERE refresh_token IS NOT NULL AND refresh_token<>''")
            cursor.execute("""UPDATE provisioning_jobs SET status='manual_required', stage='oauth',
                error_code='OAUTH_PENDING', error_message='账号已注册，历史记录缺 RT；请在账号库补授权',
                action='账号已注册，待补授权', lease_owner=NULL, lease_expires_at=NULL, next_retry_at=NULL
                WHERE status='completed' AND id IN (SELECT source_job_id FROM registered_accounts
                WHERE oauth_status='pending' AND source_job_id IS NOT NULL)""")
        if table_exists(cursor,"provisioning_jobs"):
            cursor.execute("CREATE INDEX IF NOT EXISTS ix_provisioning_jobs_execution_batch_id ON provisioning_jobs(execution_batch_id)")
        if table_exists(cursor, "credential_assets"):
            from app.services.json_delivery import decrypt_payload, asset_seat_type
            for asset_id, encrypted, state in cursor.execute("SELECT id,payload_encrypted,status FROM credential_assets WHERE seat_type IS NULL").fetchall():
                try:
                    seat_type = asset_seat_type(decrypt_payload(encrypted))
                except Exception:
                    seat_type = None
                cursor.execute("UPDATE credential_assets SET seat_type=?,status=? WHERE id=?", (seat_type, "quarantined" if state == "ready" and not seat_type else state, asset_id))
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_credential_assets_type_status ON credential_assets(seat_type,status)")
        if table_exists(cursor, "refresh_jobs"):
            cursor.execute("""UPDATE refresh_jobs SET status='failed', error_code='DUPLICATE_LEGACY_JOB',
                error_message='旧版重复任务已终止，请重新核对后提交'
                WHERE status IN ('pending','running') AND id NOT IN (
                    SELECT MIN(id) FROM refresh_jobs WHERE status IN ('pending','running') GROUP BY asset_id)""")
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_refresh_jobs_active_asset ON refresh_jobs(asset_id) WHERE status IN ('pending','running')")

        # 代理等级历史版本曾按“越小越高级”保存 rank，与自动晋升算法相反。
        # 这里一次性规范为 L0 新手、rank 越大等级越高，并停用旧百分比转售规则。
        _ensure_agent_level_progression(cursor, migrations_applied)
        _migrate_agent_fixed_pricing(cursor, migrations_applied)

        # Card delivery mode and JSON inventory fields. Existing invite codes
        # are backfilled to invite and keep their historical behavior.
        card_product_columns = {
            "delivery_mode": "VARCHAR(16) NOT NULL DEFAULT 'invite'",
            "workspace_policy_json": "TEXT",
            "inventory_min": "INTEGER NOT NULL DEFAULT 0",
            "inventory_target": "INTEGER NOT NULL DEFAULT 0",
            "inventory_max": "INTEGER NOT NULL DEFAULT 0",
            "sellable_inventory_mode": "VARCHAR(16) NOT NULL DEFAULT 'auto'",
            "sellable_inventory_limit": "INTEGER",
        }
        if table_exists(cursor, "provisioning_jobs") and not column_exists(cursor, "provisioning_jobs", "runtime_config_encrypted"):
            cursor.execute("ALTER TABLE provisioning_jobs ADD COLUMN runtime_config_encrypted TEXT")
            migrations_applied.append("provisioning_jobs.runtime_config_encrypted")
        for column_name, column_sql in card_product_columns.items():
            if table_exists(cursor, "card_products") and not column_exists(cursor, "card_products", column_name):
                cursor.execute(f"ALTER TABLE card_products ADD COLUMN {column_name} {column_sql}")
                migrations_applied.append(f"card_products.{column_name}")

        if table_exists(cursor, "agent_orders"):
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_agent_orders_fulfillment_queue ON agent_orders(fulfillment_status, queue_seq, created_at)")

        if table_exists(cursor, "redemption_codes") and not column_exists(cursor, "redemption_codes", "delivery_mode_snapshot"):
            cursor.execute(
                "ALTER TABLE redemption_codes ADD COLUMN delivery_mode_snapshot VARCHAR(16) NOT NULL DEFAULT 'invite'"
            )
            migrations_applied.append("redemption_codes.delivery_mode_snapshot")

        if table_exists(cursor, "redemption_codes") and not column_exists(cursor, "redemption_codes", "workspace_policy_json"):
            cursor.execute("ALTER TABLE redemption_codes ADD COLUMN workspace_policy_json TEXT")
            migrations_applied.append("redemption_codes.workspace_policy_json")

        # Historical rows created before delivery modes existed are invite
        # codes. New rows are assigned from their product at creation time.
        if table_exists(cursor, "redemption_codes") and table_exists(cursor, "card_products"):
            cursor.execute(
                """
                UPDATE redemption_codes
                SET delivery_mode_snapshot = COALESCE(
                    (SELECT delivery_mode FROM card_products WHERE card_products.id = redemption_codes.product_id),
                    'invite'
                )
                WHERE delivery_mode_snapshot IS NULL OR TRIM(delivery_mode_snapshot) = ''
                """
            )

        if table_exists(cursor, "settings"):
            now = datetime.now().isoformat(sep=" ")
            cursor.execute(
                """
                INSERT INTO settings (key, value, description, created_at, updated_at)
                VALUES ('delivery_mode', 'hybrid', '系统允许的新商品交付模式: invite/json/hybrid', ?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (now, now),
            )

        # 旧版统一账号表可能早于首次改密字段。SQLite 的 create_all 不会为
        # 已存在表补列，因此在自动迁移中显式守护；NOT NULL DEFAULT 0 同时
        # 将历史账号安全地回填为 False，重复执行不会再次 ALTER TABLE。
        if table_exists(cursor, "accounts") and not column_exists(
            cursor, "accounts", "must_change_password"
        ):
            logger.info("添加 accounts.must_change_password 字段")
            cursor.execute("""
                ALTER TABLE accounts
                ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0
            """)
            migrations_applied.append("accounts.must_change_password")

        # agent_uuid 继续作为内部不可变标识；agent_no 是独立的短随机对外编号。
        if table_exists(cursor, "accounts") and not column_exists(cursor, "accounts", "agent_no"):
            logger.info("添加 accounts.agent_no 字段")
            cursor.execute("ALTER TABLE accounts ADD COLUMN agent_no VARCHAR(36)")
            migrations_applied.append("accounts.agent_no")
        if table_exists(cursor, "accounts") and column_exists(cursor, "accounts", "agent_no"):
            cursor.execute("SELECT agent_no FROM accounts WHERE agent_no IS NOT NULL AND trim(agent_no) <> ''")
            used_agent_numbers = {str(row[0]).strip() for row in cursor.fetchall()}
            cursor.execute("SELECT id, agent_no FROM accounts WHERE role = 'agent'")
            migrated_agent_numbers = 0
            for account_id, current_agent_no in cursor.fetchall():
                if is_agent_no(current_agent_no):
                    continue
                candidate = generate_agent_no()
                while candidate in used_agent_numbers:
                    candidate = generate_agent_no()
                cursor.execute(
                    "UPDATE accounts SET agent_no = ? WHERE id = ?",
                    (candidate, account_id),
                )
                used_agent_numbers.add(candidate)
                migrated_agent_numbers += 1
            if migrated_agent_numbers:
                migrations_applied.append(
                    f"accounts.agent_no short backfill ({migrated_agent_numbers})"
                )
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_agent_no ON accounts(agent_no)")

        if table_exists(cursor, "agent_applications"):
            if not column_exists(cursor, "agent_applications", "contact_type"):
                logger.info("添加 agent_applications.contact_type 字段")
                cursor.execute("ALTER TABLE agent_applications ADD COLUMN contact_type VARCHAR(16)")
                migrations_applied.append("agent_applications.contact_type")
            if not column_exists(cursor, "agent_applications", "contact_value"):
                logger.info("添加 agent_applications.contact_value 字段")
                cursor.execute("ALTER TABLE agent_applications ADD COLUMN contact_value VARCHAR(128)")
                migrations_applied.append("agent_applications.contact_value")

        if table_exists(cursor, "teams"):
            if not column_exists(cursor, "teams", "reserved_members"):
                logger.info("添加 teams.reserved_members 字段")
                cursor.execute(
                    "ALTER TABLE teams ADD COLUMN reserved_members INTEGER NOT NULL DEFAULT 0"
                )
                migrations_applied.append("teams.reserved_members")
            for name, declaration in {
                "redemption_enabled": "BOOLEAN NOT NULL DEFAULT 1",
                "redemption_disabled_reason": "VARCHAR(255)",
                "standard_seat_limit": "INTEGER",
                "standard_seat_limit_source": "VARCHAR(16) NOT NULL DEFAULT 'official'",
            }.items():
                if not column_exists(cursor, "teams", name):
                    logger.info("添加 teams.%s 字段", name)
                    cursor.execute(f"ALTER TABLE teams ADD COLUMN {name} {declaration}")
                    migrations_applied.append(f"teams.{name}")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_teams_redemption_status "
                "ON teams(pool_type, redemption_enabled, status)"
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_teams_account_pool_status ON teams(account_id, pool_type, status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_teams_email ON teams(email)")
            for column_name, ddl in (
                ("remote_maximum_seats", "INTEGER"),
                ("remote_seats_entitled", "INTEGER"),
                ("remote_seat_type_counts", "TEXT"),
                ("remote_seat_capacity", "TEXT"),
                ("remote_usage_limits", "TEXT"),
                ("remote_seat_synced_at", "DATETIME"),
                ("identity_status", "VARCHAR(20) NOT NULL DEFAULT 'valid'"),
                ("identity_error", "VARCHAR(128)"),
                ("identity_checked_at", "DATETIME"),
            ):
                if not column_exists(cursor, "teams", column_name):
                    logger.info("添加 teams.%s 字段", column_name)
                    cursor.execute(f"ALTER TABLE teams ADD COLUMN {column_name} {ddl}")
                    migrations_applied.append(f"teams.{column_name}")
            cursor.execute(
                "UPDATE teams SET identity_status='valid' "
                "WHERE identity_status IS NULL OR trim(identity_status)=''"
            )
            cursor.execute("""UPDATE teams SET identity_status='invalid',
                identity_error='invalid_workspace_identity'
                WHERE lower(trim(coalesce(account_id,''))) IN ('','default','personal','none','null','me','self')
                AND status <> 'deleted'""")
            cursor.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_teams_active_account_pool
                ON teams(account_id, pool_type)
                WHERE status <> 'deleted' AND account_id IS NOT NULL AND trim(account_id) <> ''
            """)

        _ensure_fixed_expiry_schema(cursor, migrations_applied)

        if table_exists(cursor, "card_products"):
            if not column_exists(cursor, "card_products", "seat_allocation_mode"):
                logger.info("添加 card_products.seat_allocation_mode 字段")
                cursor.execute(
                    "ALTER TABLE card_products ADD COLUMN seat_allocation_mode VARCHAR(16) NOT NULL DEFAULT 'redeem'"
                )
                migrations_applied.append("card_products.seat_allocation_mode")
            if not column_exists(cursor, "card_products", "delivery_delay_minutes"):
                logger.info("添加 card_products.delivery_delay_minutes 字段")
                cursor.execute(
                    "ALTER TABLE card_products ADD COLUMN delivery_delay_minutes INTEGER NOT NULL DEFAULT 0"
                )
                migrations_applied.append("card_products.delivery_delay_minutes")

        if table_exists(cursor, "redemption_codes"):
            if not column_exists(cursor, "redemption_codes", "available_at"):
                logger.info("添加 redemption_codes.available_at 字段")
                cursor.execute("ALTER TABLE redemption_codes ADD COLUMN available_at DATETIME")
                migrations_applied.append("redemption_codes.available_at")
            if not column_exists(cursor, "redemption_codes", "absolute_expires_at"):
                logger.info("添加 redemption_codes.absolute_expires_at 字段")
                cursor.execute("ALTER TABLE redemption_codes ADD COLUMN absolute_expires_at DATETIME")
                migrations_applied.append("redemption_codes.absolute_expires_at")
            if not column_exists(cursor, "redemption_codes", "redeeming_at"):
                logger.info("添加 redemption_codes.redeeming_at 字段")
                cursor.execute("ALTER TABLE redemption_codes ADD COLUMN redeeming_at DATETIME")
                migrations_applied.append("redemption_codes.redeeming_at")
            if not column_exists(cursor, "redemption_codes", "redeeming_token"):
                logger.info("添加 redemption_codes.redeeming_token 字段")
                cursor.execute("ALTER TABLE redemption_codes ADD COLUMN redeeming_token VARCHAR(64)")
                migrations_applied.append("redemption_codes.redeeming_token")

        if table_exists(cursor, "seat_reservations"):
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_seat_reservations_status_expires "
                "ON seat_reservations(status, expires_at)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_seat_reservations_team_status "
                "ON seat_reservations(team_id, status)"
            )
            if not column_exists(cursor, "seat_reservations", "seat_type"):
                cursor.execute("ALTER TABLE seat_reservations ADD COLUMN seat_type VARCHAR(32) NOT NULL DEFAULT 'standard'")
                migrations_applied.append("seat_reservations.seat_type")

        for table_name, column_name in (
            ("team_email_mappings", "seat_type"),
            ("redemption_codes", "seat_type"),
            ("redemption_records", "seat_type"),
            ("card_products", "seat_type"),
            ("agent_code_allocations", "seat_type"),
        ):
            if table_exists(cursor, table_name) and not column_exists(cursor, table_name, column_name):
                cursor.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {column_name} VARCHAR(32) NOT NULL DEFAULT 'standard'"
                )
                migrations_applied.append(f"{table_name}.{column_name}")

        pool_existed = table_exists(cursor, "team_seat_pools")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS team_seat_pools (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id INTEGER NOT NULL,
                seat_type VARCHAR(32) NOT NULL DEFAULT 'premium',
                provider_seat_type VARCHAR(64) NOT NULL DEFAULT 'prolite',
                manual_limit INTEGER NOT NULL DEFAULT 0,
                remote_member_count INTEGER NOT NULL DEFAULT 0,
                reserved_count INTEGER NOT NULL DEFAULT 0,
                enabled BOOLEAN NOT NULL DEFAULT 1,
                limit_source VARCHAR(32) NOT NULL DEFAULT 'official',
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE,
                CONSTRAINT ck_team_seat_pools_type CHECK (seat_type = 'premium'),
                CONSTRAINT ck_team_seat_pools_manual_limit CHECK (manual_limit >= 0),
                CONSTRAINT ck_team_seat_pools_remote_count CHECK (remote_member_count >= 0),
                CONSTRAINT ck_team_seat_pools_reserved_count CHECK (reserved_count >= 0),
                UNIQUE(team_id, seat_type)
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_seat_pools_enabled "
            "ON team_seat_pools(enabled, manual_limit, reserved_count)"
        )
        if not pool_existed:
            migrations_applied.append("team_seat_pools")
        if table_exists(cursor, "teams"):
            now = datetime.now().isoformat(sep=" ")
            cursor.execute(
                """
                INSERT OR IGNORE INTO team_seat_pools
                    (team_id, seat_type, provider_seat_type, manual_limit,
                     remote_member_count, reserved_count, enabled, limit_source,
                     created_at, updated_at)
                SELECT id, 'premium', 'prolite', 0, 0, 0, 1, 'official', ?, ?
                FROM teams
                WHERE pool_type = 'normal'
                """,
                (now, now),
            )
        if str(_setting_value(cursor, PREMIUM_SEAT_POOL_DEFAULT_MARKER) or "").lower() != "true":
            # Pools were introduced with an explicit opt-in switch. Enable the
            # initial zero-capacity pools once, then preserve later admin choices.
            cursor.execute(
                "UPDATE team_seat_pools SET enabled = 1 "
                "WHERE enabled = 0 AND manual_limit = 0 "
                "AND remote_member_count = 0 AND reserved_count = 0"
            )
            _save_migration_marker(
                cursor,
                PREMIUM_SEAT_POOL_DEFAULT_MARKER,
                "高级席位池默认启用（上限支持官方自动读取或管理员手动设置）",
            )
            migrations_applied.append("enable premium seat pools by default")
        if table_exists(cursor, "api_keys") and not column_exists(
            cursor, "api_keys", "ip_allowlist_json"
        ):
            logger.info("添加 api_keys.ip_allowlist_json 字段")
            cursor.execute("ALTER TABLE api_keys ADD COLUMN ip_allowlist_json TEXT")
            migrations_applied.append("api_keys.ip_allowlist_json")

        # 邀请码现在长期有效、可重复使用，并以可解密密文支持后台再次复制。
        # 历史邀请码没有保存完整明文，无法回填 code_encrypted；保留其前缀，
        # 后续新建的邀请码会写入密文。仅首次加列时统一放宽历史有效码，避免
        # 每次启动覆盖管理员以后主动禁用的状态。
        if table_exists(cursor, "agent_invite_codes") and not column_exists(
            cursor, "agent_invite_codes", "code_encrypted"
        ):
            logger.info("添加 agent_invite_codes.code_encrypted 字段并升级为长期邀请码")
            cursor.execute("ALTER TABLE agent_invite_codes ADD COLUMN code_encrypted TEXT")
            cursor.execute(
                "UPDATE agent_invite_codes "
                "SET max_uses = 2147483647, expires_at = NULL, "
                "status = CASE "
                "WHEN status IN ('consumed', 'expired') AND revoked_at IS NULL THEN 'active' "
                "ELSE status END"
            )
            migrations_applied.append("agent_invite_codes reusable encrypted code")

        # 新生成的充值卡保存可解密密文，便于超级管理员再次查看和复制。
        # 历史卡片只存了 HMAC，无法回填明文，因此允许该列为 NULL。
        if table_exists(cursor, "recharge_cards") and not column_exists(
            cursor, "recharge_cards", "code_encrypted"
        ):
            logger.info("添加 recharge_cards.code_encrypted 字段")
            cursor.execute("ALTER TABLE recharge_cards ADD COLUMN code_encrypted TEXT")
            migrations_applied.append("recharge_cards.code_encrypted")

        # create_all 不会给既有任务表补列。载荷列只存 Fernet 密文，允许
        # 历史已完成任务为 NULL；重复启动时先查列再 ALTER，保持显式幂等。
        if table_exists(cursor, "team_import_tasks") and not column_exists(
            cursor, "team_import_tasks", "request_payload_encrypted"
        ):
            logger.info("添加 team_import_tasks.request_payload_encrypted 字段")
            cursor.execute(
                "ALTER TABLE team_import_tasks "
                "ADD COLUMN request_payload_encrypted TEXT"
            )
            migrations_applied.append(
                "team_import_tasks.request_payload_encrypted"
            )

        # 检查并添加质保相关字段
        if not column_exists(cursor, "redemption_codes", "has_warranty"):
            logger.info("添加 redemption_codes.has_warranty 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes 
                ADD COLUMN has_warranty BOOLEAN DEFAULT 0
            """)
            migrations_applied.append("redemption_codes.has_warranty")
        
        if not column_exists(cursor, "redemption_codes", "warranty_expires_at"):
            logger.info("添加 redemption_codes.warranty_expires_at 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes 
                ADD COLUMN warranty_expires_at DATETIME
            """)
            migrations_applied.append("redemption_codes.warranty_expires_at")
        
        if not column_exists(cursor, "redemption_codes", "warranty_days"):
            logger.info("添加 redemption_codes.warranty_days 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN warranty_days INTEGER DEFAULT 30
            """)
            migrations_applied.append("redemption_codes.warranty_days")

        # 新质保时长使用精确小时；NULL 明确表示旧数据继续按 warranty_days 计算。
        if not column_exists(cursor, "redemption_codes", "warranty_hours"):
            logger.info("添加 redemption_codes.warranty_hours 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN warranty_hours INTEGER
            """)
            migrations_applied.append("redemption_codes.warranty_hours")

        if not column_exists(cursor, "redemption_records", "is_warranty_redemption"):
            logger.info("添加 redemption_records.is_warranty_redemption 字段")
            cursor.execute("""
                ALTER TABLE redemption_records 
                ADD COLUMN is_warranty_redemption BOOLEAN DEFAULT 0
            """)
            migrations_applied.append("redemption_records.is_warranty_redemption")

        # 使用记录生命周期：旧记录全部迁移为 active，撤回/到期后保留历史行。
        if not column_exists(cursor, "redemption_records", "status"):
            logger.info("添加 redemption_records.status 字段")
            cursor.execute("""
                ALTER TABLE redemption_records
                ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active'
            """)
            migrations_applied.append("redemption_records.status")

        if not column_exists(cursor, "redemption_records", "revoked_at"):
            logger.info("添加 redemption_records.revoked_at 字段")
            cursor.execute("""
                ALTER TABLE redemption_records
                ADD COLUMN revoked_at DATETIME
            """)
            migrations_applied.append("redemption_records.revoked_at")

        if not column_exists(cursor, "redemption_records", "revoke_reason"):
            logger.info("添加 redemption_records.revoke_reason 字段")
            cursor.execute("""
                ALTER TABLE redemption_records
                ADD COLUMN revoke_reason VARCHAR(100)
            """)
            migrations_applied.append("redemption_records.revoke_reason")

        cursor.execute("""
            UPDATE redemption_records
            SET status = 'active'
            WHERE status IS NULL OR status NOT IN ('active', 'revoked', 'expired')
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_redemption_record_code_status
            ON redemption_records (code, status)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_code_pool_created
            ON redemption_codes (pool_type, created_at, id)
        """)
        _ensure_redemption_identity_schema(cursor, migrations_applied)

        # 检查并添加 Token 刷新相关字段
        if not column_exists(cursor, "teams", "refresh_token_encrypted"):
            logger.info("添加 teams.refresh_token_encrypted 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN refresh_token_encrypted TEXT")
            migrations_applied.append("teams.refresh_token_encrypted")

        if not column_exists(cursor, "teams", "id_token_encrypted"):
            logger.info("添加 teams.id_token_encrypted 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN id_token_encrypted TEXT")
            migrations_applied.append("teams.id_token_encrypted")

        if not column_exists(cursor, "teams", "session_token_encrypted"):
            logger.info("添加 teams.session_token_encrypted 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN session_token_encrypted TEXT")
            migrations_applied.append("teams.session_token_encrypted")

        if not column_exists(cursor, "teams", "client_id"):
            logger.info("添加 teams.client_id 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN client_id VARCHAR(100)")
            migrations_applied.append("teams.client_id")

        if not column_exists(cursor, "teams", "error_count"):
            logger.info("添加 teams.error_count 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN error_count INTEGER DEFAULT 0")
            migrations_applied.append("teams.error_count")

        if not column_exists(cursor, "teams", "account_role"):
            logger.info("添加 teams.account_role 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN account_role VARCHAR(50)")
            migrations_applied.append("teams.account_role")

        if not column_exists(cursor, "teams", "device_code_auth_enabled"):
            logger.info("添加 teams.device_code_auth_enabled 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN device_code_auth_enabled BOOLEAN DEFAULT 0")
            migrations_applied.append("teams.device_code_auth_enabled")
        

        if not column_exists(cursor, "teams", "pool_type"):
            logger.info("添加 teams.pool_type 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN pool_type VARCHAR(20) DEFAULT 'normal'")
            migrations_applied.append("teams.pool_type")

        if not column_exists(cursor, "teams", "warranty_seat_enabled"):
            logger.info("添加 teams.warranty_seat_enabled 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN warranty_seat_enabled BOOLEAN DEFAULT 0")
            migrations_applied.append("teams.warranty_seat_enabled")

        _ensure_team_rate_limit_retry_schema(cursor, migrations_applied)
        _ensure_team_warranty_seat_schema(cursor, migrations_applied)
        _ensure_team_seat_price_schema(cursor, migrations_applied)

        if not column_exists(cursor, "teams", "seat_source"):
            logger.info("添加 teams.seat_source 字段")
            cursor.execute("ALTER TABLE teams ADD COLUMN seat_source VARCHAR(20) DEFAULT 'default'")
            migrations_applied.append("teams.seat_source")

        if not column_exists(cursor, "redemption_codes", "pool_type"):
            logger.info("添加 redemption_codes.pool_type 字段")
            cursor.execute("ALTER TABLE redemption_codes ADD COLUMN pool_type VARCHAR(20) DEFAULT 'normal'")
            migrations_applied.append("redemption_codes.pool_type")

        if not column_exists(cursor, "redemption_codes", "reusable_by_seat"):
            logger.info("添加 redemption_codes.reusable_by_seat 字段")
            cursor.execute("ALTER TABLE redemption_codes ADD COLUMN reusable_by_seat BOOLEAN DEFAULT 0")
            migrations_applied.append("redemption_codes.reusable_by_seat")

        if not column_exists(cursor, "redemption_codes", "extension_days"):
            logger.info("添加 redemption_codes.extension_days 字段")
            cursor.execute("ALTER TABLE redemption_codes ADD COLUMN extension_days INTEGER DEFAULT 0")
            migrations_applied.append("redemption_codes.extension_days")

        # 时效卡密：兑换后按小时倒计时，到期自动失效并踢人恢复席位。
        # NULL 语义 = 不启用时效，完全保留传统按天 (expires_at / warranty_expires_at) 判定。
        if not column_exists(cursor, "redemption_codes", "valid_hours_after_redeem"):
            logger.info("添加 redemption_codes.valid_hours_after_redeem 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN valid_hours_after_redeem INTEGER
            """)
            migrations_applied.append("redemption_codes.valid_hours_after_redeem")

        if not column_exists(cursor, "redemption_codes", "valid_until_at"):
            logger.info("添加 redemption_codes.valid_until_at 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN valid_until_at DATETIME
            """)
            migrations_applied.append("redemption_codes.valid_until_at")

        # 代理平台：商品套餐归属与即时生成代理归属，均为可空外键。
        if not column_exists(cursor, "redemption_codes", "product_id"):
            logger.info("添加 redemption_codes.product_id 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN product_id INTEGER REFERENCES card_products(id) ON DELETE SET NULL
            """)
            migrations_applied.append("redemption_codes.product_id")

        if not column_exists(cursor, "redemption_codes", "created_by_agent_id"):
            logger.info("添加 redemption_codes.created_by_agent_id 字段")
            cursor.execute("""
                ALTER TABLE redemption_codes
                ADD COLUMN created_by_agent_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL
            """)
            migrations_applied.append("redemption_codes.created_by_agent_id")

        # 多公告：建表后将旧 announcement_* Setting 一次性迁移为默认公告。
        # 迁移标记保存在 settings 中，避免旧 Setting 保留兼容期间重复生成公告。
        announcement_table_existed = table_exists(cursor, "announcements")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title VARCHAR(255) NOT NULL,
                markdown TEXT NOT NULL DEFAULT '',
                enabled BOOLEAN NOT NULL DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0,
                starts_at DATETIME,
                ends_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
        """)
        if not announcement_table_existed:
            migrations_applied.append("announcements")
        if not column_exists(cursor, "announcements", "audience"):
            cursor.execute("""
                ALTER TABLE announcements ADD COLUMN audience VARCHAR(16)
                NOT NULL DEFAULT 'user' CHECK (audience IN ('user', 'agent', 'all'))
            """)
            migrations_applied.append("announcements.audience")
        announcement_columns = {
            "is_pinned": "BOOLEAN NOT NULL DEFAULT 0",
            "display_mode": "VARCHAR(16) NOT NULL DEFAULT 'scroll' CHECK (display_mode IN ('scroll', 'modal', 'both'))",
            "template": "VARCHAR(16) NOT NULL DEFAULT 'notice' CHECK (template IN ('notice', 'promo', 'maintenance', 'urgent', 'policy'))",
            "owner_agent_id": "INTEGER REFERENCES accounts(id) ON DELETE RESTRICT",
            "target_scope": "VARCHAR(16) NOT NULL DEFAULT 'all' CHECK (target_scope IN ('all', 'selected'))",
            "target_level_ranks": "JSON NOT NULL DEFAULT '[]'",
            "target_account_ids": "JSON NOT NULL DEFAULT '[]'",
            "target_customer_types": "JSON NOT NULL DEFAULT '[]'",
        }
        for column_name, definition in announcement_columns.items():
            if not column_exists(cursor, "announcements", column_name):
                cursor.execute(f"ALTER TABLE announcements ADD COLUMN {column_name} {definition}")
                migrations_applied.append(f"announcements.{column_name}")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_announcements_owner ON announcements (owner_agent_id, enabled)")
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_announcements_enabled_sort
            ON announcements (enabled, sort_order, id)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_announcements_window
            ON announcements (starts_at, ends_at)
        """)

        if table_exists(cursor, "settings"):
            cursor.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("announcements_v1_migrated",),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    "SELECT key, value FROM settings WHERE key IN (?, ?)",
                    ("announcement_enabled", "announcement_markdown"),
                )
                legacy_announcement = {
                    key: value or "" for key, value in cursor.fetchall()
                }
                if legacy_announcement:
                    enabled_value = str(
                        legacy_announcement.get("announcement_enabled", "false")
                    ).strip().lower()
                    now_value = datetime.now().isoformat(sep=" ")
                    cursor.execute(
                        """
                        INSERT INTO announcements
                        (title, markdown, enabled, sort_order, starts_at, ends_at, created_at, updated_at)
                        VALUES (?, ?, ?, ?, NULL, NULL, ?, ?)
                        """,
                        (
                            "系统公告",
                            legacy_announcement.get("announcement_markdown", ""),
                            1 if enabled_value in {"1", "true", "yes", "on"} else 0,
                            0,
                            now_value,
                            now_value,
                        ),
                    )
                    migrations_applied.append("migrate legacy announcement")
                cursor.execute(
                    """
                    INSERT INTO settings (key, value, description)
                    VALUES (?, ?, ?)
                    """,
                    ("announcements_v1_migrated", "true", "多公告迁移标记"),
                )

            turnstile_defaults = {
                "turnstile_enabled": ("false", "Cloudflare Turnstile 防护开关"),
                "turnstile_site_key": ("", "Cloudflare Turnstile Site Key"),
                "turnstile_secret_key": ("", "Cloudflare Turnstile Secret Key"),
            }
            for key, (default_value, description) in turnstile_defaults.items():
                cursor.execute("SELECT 1 FROM settings WHERE key = ?", (key,))
                if cursor.fetchone() is None:
                    cursor.execute(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (key, default_value, description),
                    )
                    migrations_applied.append(key)

        # 福利兑换安全退役：保留兼容列、历史记录与旧福利 Team，仅清空入口配置并
        # 永久失效明确标记为福利来源的旧码。normal reusable_by_seat 码不在迁移范围内。
        if table_exists(cursor, "settings"):
            retired_settings = {
                "welfare_common_code": "",
                "welfare_common_code_limit": "0",
                "welfare_common_code_used_count": "0",
                "welfare_common_code_generated_at": "",
                "welfare_common_code_team_id": "0",
            }
            settings_changed = False
            for key, retired_value in retired_settings.items():
                cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
                existing = cursor.fetchone()
                if existing is None:
                    cursor.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        (key, retired_value),
                    )
                    settings_changed = True
                elif existing[0] != retired_value:
                    cursor.execute(
                        "UPDATE settings SET value = ? WHERE key = ?",
                        (retired_value, key),
                    )
                    settings_changed = True
            if settings_changed:
                migrations_applied.append("retire welfare settings")

        if table_exists(cursor, "redemption_codes"):
            retired_at = (datetime.now() - timedelta(days=1)).isoformat(sep=" ")
            cursor.execute(
                """
                UPDATE redemption_codes
                SET status = 'expired',
                    expires_at = CASE
                        WHEN expires_at IS NULL OR expires_at >= ? THEN ?
                        ELSE expires_at
                    END
                WHERE pool_type = 'welfare'
                  AND legacy_usage_period_days IS NULL
                  AND (
                      status IS NULL OR status <> 'expired'
                      OR expires_at IS NULL OR expires_at >= ?
                  )
                """,
                (retired_at, retired_at, retired_at),
            )
            if cursor.rowcount:
                migrations_applied.append("expire legacy welfare codes")

        if not table_exists(cursor, "team_email_mappings"):
            logger.info("创建 team_email_mappings 表")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS team_email_mappings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    team_id INTEGER NOT NULL,
                    email VARCHAR(255) NOT NULL,
                    seat_type VARCHAR(32) NOT NULL DEFAULT 'standard',
                    status VARCHAR(20) NOT NULL DEFAULT 'invited',
                    source VARCHAR(20) NOT NULL DEFAULT 'sync',
                    last_seen_at DATETIME,
                    missing_sync_count INTEGER NOT NULL DEFAULT 0,
                    is_admin_invited BOOLEAN NOT NULL DEFAULT 0,
                    created_at DATETIME,
                    updated_at DATETIME,
                    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
                )
            """)
            migrations_applied.append("team_email_mappings")

        if table_exists(cursor, "team_email_mappings") and not column_exists(cursor, "team_email_mappings", "missing_sync_count"):
            logger.info("添加 team_email_mappings.missing_sync_count 字段")
            cursor.execute("""
                ALTER TABLE team_email_mappings
                ADD COLUMN missing_sync_count INTEGER NOT NULL DEFAULT 0
            """)
            migrations_applied.append("team_email_mappings.missing_sync_count")

        if table_exists(cursor, "team_email_mappings") and not column_exists(cursor, "team_email_mappings", "is_admin_invited"):
            logger.info("添加 team_email_mappings.is_admin_invited 字段")
            cursor.execute("""
                ALTER TABLE team_email_mappings
                ADD COLUMN is_admin_invited BOOLEAN NOT NULL DEFAULT 0
            """)
            migrations_applied.append("team_email_mappings.is_admin_invited")

        if table_exists(cursor, "team_email_mappings") and not column_exists(cursor, "team_email_mappings", "seat_type"):
            cursor.execute("ALTER TABLE team_email_mappings ADD COLUMN seat_type VARCHAR(32) NOT NULL DEFAULT 'standard'")
            migrations_applied.append("team_email_mappings.seat_type")

        # 标准席位有界补发计数表：新库由 create_all 建出，旧库在此补齐。
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS standard_seat_reinvites (
                record_id INTEGER PRIMARY KEY,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt_at DATETIME,
                exhausted_notified BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME,
                updated_at DATETIME,
                FOREIGN KEY(record_id) REFERENCES redemption_records(id) ON DELETE CASCADE
            )
        """)
        if table_exists(cursor, "standard_seat_reinvites") and not column_exists(cursor, "standard_seat_reinvites", "exhausted_notified"):
            cursor.execute("ALTER TABLE standard_seat_reinvites ADD COLUMN exhausted_notified BOOLEAN NOT NULL DEFAULT 0")
            migrations_applied.append("standard_seat_reinvites.exhausted_notified")

        cursor.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_team_email_unique
            ON team_email_mappings (team_id, email)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_team_email_email
            ON team_email_mappings (email)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_team_email_status
            ON team_email_mappings (team_id, status)
        """)

        # 主自动踢人不再按启用时间豁免历史兑换；清理旧边界键，迁移幂等。
        if table_exists(cursor, "settings"):
            cursor.execute(
                "DELETE FROM settings WHERE key = 'warranty_auto_kick_enabled_since'"
            )
            if cursor.rowcount:
                migrations_applied.append("remove warranty auto-kick historical exemption")

        # 品牌默认值迁移：清理历史默认品牌文案，自定义站点名保持不变。
        if table_exists(cursor, "settings"):
            cursor.execute("SELECT value FROM settings WHERE key = 'site_name'")
            site_row = cursor.fetchone()
            if site_row is None:
                cursor.execute("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", ("site_name", "运营平台", "站点名称"))
                migrations_applied.append("default site name")
            elif not str(site_row[0] or "").strip() or str(site_row[0]).strip() in {"GPT Team 管理系统", "Team 管理系统", "黑猫TEAM"}:
                cursor.execute("UPDATE settings SET value = ? WHERE key = 'site_name'", ("运营平台",))
                migrations_applied.append("normalize site name")
            cursor.execute("SELECT value FROM settings WHERE key = 'site_logo'")
            logo_row = cursor.fetchone()
            if logo_row is None or not str(logo_row[0] or "").strip():
                if logo_row is None:
                    cursor.execute("INSERT INTO settings (key, value, description) VALUES (?, ?, ?)", ("site_logo", "/static/brand/black-cat-logo.png", "站点 Logo"))
                else:
                    cursor.execute("UPDATE settings SET value = ? WHERE key = 'site_logo'", ("/static/brand/black-cat-logo.png",))
                migrations_applied.append("default site logo")

            maintenance_defaults = {
                "maintenance_enabled": ("false", "是否开启前台维护模式"),
                "maintenance_title": ("系统维护中", "前台维护页标题"),
                "maintenance_message": ("系统正在进行维护升级，请稍后再试。", "前台维护页说明"),
                "maintenance_eta": ("", "前台维护页预计恢复时间"),
                "maintenance_contact": ("", "前台维护页联系信息"),
            }
            for key, (value, description) in maintenance_defaults.items():
                cursor.execute("SELECT 1 FROM settings WHERE key = ?", (key,))
                if cursor.fetchone() is None:
                    cursor.execute(
                        "INSERT INTO settings (key, value, description) VALUES (?, ?, ?)",
                        (key, value, description),
                    )
                    migrations_applied.append(f"default {key}")

        # 操作日志不建立业务外键：Team、兑换码等业务记录删除后仍保留审计历史。
        operation_log_existed = table_exists(cursor, "operation_logs")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS operation_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at DATETIME NOT NULL,
                request_id VARCHAR(128) NOT NULL,
                parent_request_id VARCHAR(128),
                source VARCHAR(32) NOT NULL DEFAULT 'web',
                actor_type VARCHAR(32) NOT NULL DEFAULT 'anonymous',
                actor_id VARCHAR(255),
                actor_name VARCHAR(255),
                auth_method VARCHAR(32),
                session_fingerprint VARCHAR(128),
                ip VARCHAR(128),
                peer_ip VARCHAR(128),
                user_agent VARCHAR(512),
                method VARCHAR(16),
                path VARCHAR(512),
                route_name VARCHAR(255),
                action VARCHAR(128) NOT NULL,
                category VARCHAR(64) NOT NULL,
                target_type VARCHAR(64),
                target_id VARCHAR(255),
                target_label VARCHAR(255),
                result VARCHAR(32) NOT NULL,
                http_status INTEGER,
                duration_ms INTEGER,
                error_code VARCHAR(128),
                message TEXT,
                details_json TEXT
            )
        """)
        if not operation_log_existed:
            migrations_applied.append("operation_logs")

        operation_log_indexes = {
            "idx_operation_logs_created_at": "created_at",
            "idx_operation_logs_request_id": "request_id",
            "idx_operation_logs_parent_request_id": "parent_request_id",
            "idx_operation_logs_actor_created_at": "actor_type, actor_id, created_at",
            "idx_operation_logs_action_created_at": "action, created_at",
            "idx_operation_logs_category_created_at": "category, created_at",
            "idx_operation_logs_result_created_at": "result, created_at",
            "idx_operation_logs_target_created_at": "target_type, target_id, created_at",
            "idx_operation_logs_source_created_at": "source, created_at",
        }
        for index_name, columns in operation_log_indexes.items():
            cursor.execute(
                f"CREATE INDEX IF NOT EXISTS {index_name} ON operation_logs ({columns})"
            )

        if table_exists(cursor, "settings"):
            cursor.execute(
                "SELECT value FROM settings WHERE key = ?",
                ("audit_retention_days",),
            )
            if cursor.fetchone() is None:
                cursor.execute(
                    """
                    INSERT INTO settings (key, value, description)
                    VALUES (?, ?, ?)
                    """,
                    ("audit_retention_days", "30", "操作日志保留天数"),
                )
                migrations_applied.append("audit_retention_days")

        # 续期申请功能已退役。新库不再创建 renewal_requests；旧库仅保留历史审计数据。
        # 去掉外键后，后续删除兑换码或 Team 不会再被已退役数据阻塞。
        if table_exists(cursor, "renewal_requests"):
            cursor.execute("PRAGMA table_info(renewal_requests)")
            renewal_columns = {row[1]: row for row in cursor.fetchall()}
            cursor.execute("PRAGMA foreign_key_list(renewal_requests)")
            renewal_foreign_keys = cursor.fetchall()
            code_is_not_null = bool(
                renewal_columns.get("code") and renewal_columns["code"][3] == 1
            )

            if renewal_foreign_keys or code_is_not_null:
                logger.info("将 renewal_requests 重建为无外键审计表")
                cursor.execute("DROP TABLE IF EXISTS renewal_requests_audit_new")
                cursor.execute("""
                    CREATE TABLE renewal_requests_audit_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email VARCHAR(255) NOT NULL,
                        code VARCHAR(32),
                        team_id INTEGER,
                        status VARCHAR(20) NOT NULL,
                        requested_at DATETIME,
                        handled_at DATETIME,
                        extension_days INTEGER,
                        admin_note TEXT
                    )
                """)
                cursor.execute("""
                    INSERT INTO renewal_requests_audit_new
                    (id, email, code, team_id, status, requested_at, handled_at, extension_days, admin_note)
                    SELECT id, email, code, team_id, status, requested_at, handled_at, extension_days, admin_note
                    FROM renewal_requests
                """)
                cursor.execute("DROP TABLE renewal_requests")
                cursor.execute(
                    "ALTER TABLE renewal_requests_audit_new RENAME TO renewal_requests"
                )
                migrations_applied.append("retire renewal_requests foreign keys")

            retired_at = datetime.now().isoformat(sep=" ")
            retired_note = "续期申请功能已退役，原待处理申请已自动关闭"
            cursor.execute(
                """
                UPDATE renewal_requests
                SET status = 'retired',
                    handled_at = COALESCE(handled_at, ?),
                    admin_note = CASE
                        WHEN admin_note IS NULL OR TRIM(admin_note) = '' THEN ?
                        WHEN INSTR(admin_note, ?) > 0 THEN admin_note
                        ELSE admin_note || CHAR(10) || ?
                    END
                WHERE status = 'pending'
                """,
                (retired_at, retired_note, retired_note, retired_note),
            )
            if cursor.rowcount:
                migrations_applied.append("retire pending renewal requests")

            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_renewal_request_status
                ON renewal_requests (status)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_renewal_request_email
                ON renewal_requests (email)
            """)
            cursor.execute("""
                CREATE INDEX IF NOT EXISTS idx_renewal_request_code
                ON renewal_requests (code)
            """)

        if table_exists(cursor, "settings"):
            cursor.execute(
                "DELETE FROM settings WHERE key = ?",
                ("warranty_renewal_reminder_days",),
            )
            if cursor.rowcount:
                migrations_applied.append("remove renewal reminder setting")

            cursor.execute(
                "DELETE FROM settings WHERE key IN (?, ?)",
                ("cliproxyapi_base_url", "cliproxyapi_api_key"),
            )
            if cursor.rowcount:
                migrations_applied.append("remove CliproxyAPI settings")

        from app.commerce_v3_migration import seed_commerce_v3
        seed_commerce_v3(cursor, migrations_applied)
        from app.membership_migration import migrate_consumption_membership
        migrate_consumption_membership(cursor, migrations_applied)
        from app.services.redemption_email_policy import ensure_history_indexes
        ensure_history_indexes(cursor)

        # 提交更改
        conn.commit()

        # 自动迁移直接通过 sqlite3 写库，必须同步失效进程内 Settings 缓存。
        try:
            from app.services.settings import settings_service
            settings_service.clear_cache()
        except Exception:
            logger.exception("数据库退役迁移后刷新 Settings 缓存失败")
            raise
        
        if migrations_applied:
            logger.info(f"数据库迁移完成，应用了 {len(migrations_applied)} 个迁移: {', '.join(migrations_applied)}")
        else:
            logger.info("数据库已是最新版本，无需迁移")
    except Exception as e:
        if conn is not None:
            conn.rollback()
        logger.error(f"数据库迁移失败: {e}")
        raise
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    # 允许直接运行此脚本进行迁移
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    run_auto_migration()
    print("迁移完成")
