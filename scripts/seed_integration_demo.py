"""Create a disposable acceptance-test database for the integrated platform.

The script refuses database paths that do not contain ``test`` or ``demo`` and
never reads or modifies the normal application database.  It writes a JSON
manifest containing the test-only credentials and one-time demo codes.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import sys
import jwt
from datetime import timedelta
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))


DEMO_ADMIN_PASSWORD = "IntegrationAdmin!2026"
DEMO_DISTRIBUTOR_PASSWORD = "Distributor!2026"
DEMO_CUSTOMER_PASSWORD = "Customer!2026"
DEMO_PENDING_PASSWORD = "PendingAgent!2026"
DEMO_SESSION_KEY = "integration-test-session-key-2026-09-15-7f8c4e1d"
DEMO_ENCRYPTION_KEY = "integration-test-encryption-key-2026-09-15-2a9d6b3f"
GENERATED_CDK = "CDK-DEMO-WALLET-2026"
IMPORTED_BALANCE_CDK = "EXT-DEMO-BALANCE-2026"
IMPORTED_PRODUCT_CDK = "EXT-DEMO-PRODUCT-2026"
MANUAL_DELIVERY_VALUE = "DEMO-LICENSE-KEY-ONLY-FOR-LOCAL-TEST"
LOCAL_DEMO_SIGNING_KEY = "local-workspace-simulator-test-only-2026"

def local_demo_access_token() -> str:
    return jwt.encode({
        "iss": "local-demo-only", "sub": "demo-workspace-account",
        "email": "workspace@localtest.dev", "exp": 2208988800,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "demo-workspace-account", "user_id": "owner",
        },
    }, LOCAL_DEMO_SIGNING_KEY, algorithm="HS256")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="Disposable SQLite file")
    parser.add_argument("--credentials", type=Path, required=True, help="JSON manifest to create")
    parser.add_argument("--reset", action="store_true", help="Replace an existing disposable database")
    return parser.parse_args()


def configure_environment(database: Path) -> None:
    database = database.resolve()
    lowered = str(database).lower()
    if "test" not in lowered and "demo" not in lowered:
        raise SystemExit("拒绝写入：数据库路径必须包含 test 或 demo")
    database.parent.mkdir(parents=True, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{database.as_posix()}"
    os.environ["SESSION_SECRET_KEY"] = DEMO_SESSION_KEY
    os.environ["ENCRYPTION_KEY"] = DEMO_ENCRYPTION_KEY
    os.environ["SECRET_KEY"] = "integration-test-legacy-key-do-not-use-in-production"
    os.environ["SESSION_COOKIE_SECURE"] = "false"
    os.environ["UPDATE_CHECK_ENABLED"] = "false"
    os.environ["ENABLE_API_DOCS"] = "true"
    os.environ["SUPER_ADMIN_EMAIL"] = "admin@example.test"
    os.environ["SUPER_ADMIN_USERNAME"] = "integration-admin"
    os.environ["SUPER_ADMIN_DISPLAY_NAME"] = "集成测试管理员"
    os.environ["SUPER_ADMIN_INITIAL_PASSWORD"] = DEMO_ADMIN_PASSWORD
    os.environ["ADMIN_PASSWORD"] = DEMO_ADMIN_PASSWORD


def remove_database(database: Path, *, reset: bool) -> None:
    if database.exists() and not reset:
        raise SystemExit("测试数据库已存在；确认要重建时使用 --reset")
    if reset:
        for candidate in (database, Path(str(database) + "-wal"), Path(str(database) + "-shm")):
            if candidate.exists():
                candidate.unlink()


async def seed(database: Path, credentials_path: Path) -> None:
    # Imports intentionally happen after the disposable DATABASE_URL and
    # test-only keys have been injected above.
    import app.models  # noqa: F401
    from sqlalchemy import func, select, text

    from app.database import AsyncSessionLocal, Base, engine
    from app.models import (
        Account,
        AgentCdk,
        AgentCdkLedger,
        AgentChannelProfile,
        AgentLevel,
        AgentReferral,
        AgentWallet,
        Announcement,
        CardProduct,
        CustomerAccount,
        CustomerWallet,
        ImportedCdk,
        ManualInventoryItem,
        RedemptionCode,
        RedemptionRecord,
        Setting,
        Team,
        TeamSeatPool,
        WalletLedger,
    )
    from app.services.agent_commerce import agent_commerce_service
    from app.services.api_keys import api_key_service
    from app.services.auth import auth_service
    from app.services.encryption import encryption_service
    from app.services.imported_cdk import imported_cdk_service
    from app.utils.time_utils import get_now
    from app.utils.redaction import fingerprint

    async with engine.begin() as connection:
        await connection.execute(text("PRAGMA journal_mode=WAL"))
        await connection.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        admin = Account(
            agent_no=None,
            username="integration-admin",
            email="admin@example.test",
            password_hash=auth_service.hash_password(DEMO_ADMIN_PASSWORD),
            role="super_admin",
            status="active",
            display_name="集成测试管理员",
            email_verified_at=get_now(),
        )
        distributor = Account(
            agent_no="AG-DEM23456",
            username="demo-distributor",
            email="distributor@example.test",
            password_hash=auth_service.hash_password(DEMO_DISTRIBUTOR_PASSWORD),
            role="agent",
            status="active",
            display_name="演示分销客户",
            distribution_enabled=True,
            cdk_enabled=True,
            supply_upload_enabled=True,
            email_verified_at=get_now(),
            current_level_rank=1,
        )
        direct = Account(
            agent_no="AG-CUST2345",
            username="demo-direct-customer",
            email="customer@example.test",
            password_hash=auth_service.hash_password(DEMO_CUSTOMER_PASSWORD),
            role="agent",
            status="active",
            display_name="演示直属客户",
            distribution_enabled=False,
            cdk_enabled=False,
            billing_parent=distributor,
            email_verified_at=get_now(),
        )
        pending = Account(
            agent_no="AG-PEND2345",
            username="demo-pending",
            email="pending@example.test",
            password_hash=auth_service.hash_password(DEMO_PENDING_PASSWORD),
            role="agent",
            status="pending",
            display_name="待审核演示账号",
            billing_parent=distributor,
        )
        db.add_all([admin, distributor, direct, pending])
        await db.flush()

        db.add_all([
            AgentLevel(rank=0, name="普通会员", discount_bps=10000, enabled=True),
            AgentLevel(rank=1, name="授权分销会员", discount_bps=9000,
                       recharge_threshold=10_000, consumption_threshold=10_000, enabled=True),
            AgentWallet(agent_id=distributor.id, balance=100_000, frozen_amount=0,
                        cdk_reserved_amount=0, cumulative_recharge=150_000),
            AgentWallet(agent_id=direct.id, balance=60_000, frozen_amount=0,
                        cdk_reserved_amount=0, cumulative_recharge=60_000),
            AgentWallet(agent_id=pending.id, balance=0, frozen_amount=0, cdk_reserved_amount=0),
            AgentReferral(agent_id=distributor.id, billing_parent_id=None,
                          root_agent_id=distributor.id, depth=1,
                          referral_code="DEMO-REF-DISTRIBUTOR", status="active"),
            AgentReferral(agent_id=direct.id, billing_parent_id=distributor.id,
                          root_agent_id=distributor.id, depth=2,
                          referral_code="DEMO-REF-CUSTOMER", status="active"),
            AgentChannelProfile(
                agent_id=distributor.id,
                purchase_url="https://example.test/demo-shop",
                contact_type="微信",
                contact_value="demo-support",
                support_note="仅用于本地集成验收，请勿真实付款。",
                enabled=True,
            ),
        ])

        setting_values = {
            "initialized": "true",
            "site_name": "heimao + team-gpt 集成验收环境",
            "agent_referral_max_depth": "3",
            "agent_invite_creation_enabled": "true",
            "agent_max_markup_bps": "0",
            "agent_markup_disabled": "false",
            "agent_platform_commission_bps": "1000",
            "agent_customer_referral_reward_bps": "2",
            "agent_application_auto_review": "false",
        }
        db.add_all([
            Setting(key=key, value=value, description="集成测试数据")
            for key, value in setting_values.items()
        ])

        instant_product = CardProduct(
            sku="DEMO-TEAM-INSTANT",
            name="演示 Team 即时卡",
            standard_price=9_900,
            pickup_price=8_000,
            product_type="team",
            sale_mode="instant",
            fulfillment_mode="automatic",
            fulfillment_trigger="resource_ready",
            delivery_type="cdk",
            supply_mode="instant",
            seat_allocation_mode="redeem",
            seat_type="standard",
            delivery_mode="invite",
            has_warranty=True,
            warranty_hours=720,
            valid_hours_after_redeem=720,
            status="active",
        )
        reservation_product = CardProduct(
            sku="DEMO-TEAM-RESERVATION",
            name="演示 Team 预约卡",
            standard_price=12_900,
            pickup_price=10_000,
            product_type="team",
            sale_mode="reservation",
            fulfillment_mode="manual",
            fulfillment_trigger="admin_release",
            delivery_type="cdk",
            supply_mode="instant",
            seat_allocation_mode="redeem",
            seat_type="standard",
            delivery_mode="invite",
            status="active",
        )
        manual_product = CardProduct(
            sku="DEMO-MANUAL-INSTANT",
            name="演示人工交付商品",
            standard_price=3_900,
            pickup_price=3_000,
            product_type="manual",
            sale_mode="instant",
            fulfillment_mode="manual",
            fulfillment_trigger="admin_release",
            delivery_type="manual_text",
            supply_mode="inventory",
            seat_allocation_mode="redeem",
            seat_type="standard",
            delivery_mode="invite",
            status="active",
        )
        db.add_all([instant_product, reservation_product, manual_product])
        await db.flush()
        db.add_all([
            ManualInventoryItem(
                product_id=manual_product.id,
                payload_encrypted=encryption_service.encrypt_token(f"{MANUAL_DELIVERY_VALUE}-{index}"),
                payload_kind="text",
                status="in_stock",
                note=f"演示库存 #{index}",
                created_by_admin_id=admin.id,
            )
            for index in range(1, 4)
        ])
        workspace_team = Team(
            email="workspace@localtest.dev",
            access_token_encrypted=encryption_service.encrypt_token(local_demo_access_token()),
            account_id="demo-workspace-account",
            team_name="演示工作区",
            plan_type="team",
            current_members=1,
            reserved_members=0,
            max_members=6,
            status="active",
            seat_source="real",
            remote_maximum_seats=6,
            remote_seats_entitled=6,
            warranty_seat_enabled=True,
            warranty_standard_enabled=True,
            warranty_premium_enabled=True,
        )
        db.add(workspace_team)
        await db.flush()
        db.add(TeamSeatPool(
            team_id=workspace_team.id,
            seat_type="premium",
            provider_seat_type="prolite",
            manual_limit=2,
            remote_member_count=0,
            reserved_count=0,
            enabled=True,
            limit_source="manual",
        ))
        customer_account = CustomerAccount(
            customer_id="demo-customer-wallet-0001",
            email="wallet-customer@example.test",
            display_name="CDK 兑换演示客户",
            password_hash=auth_service.hash_password(DEMO_CUSTOMER_PASSWORD),
            status="active",
            billing_agent_id=distributor.id,
        )
        db.add(customer_account)
        await db.flush()
        db.add(CustomerWallet(customer_id=customer_account.id, balance=1_000))
        db.add_all([
            Announcement(
                title="全体客户验收公告",
                markdown="**集成测试**：公告、分销、订单与 CDK 功能均可在本环境验收。",
                audience="agent",
                target_scope="all",
                enabled=True,
                sort_order=10,
            ),
            Announcement(
                title="分销客户定向公告",
                markdown="此公告只用于验证定向范围。",
                audience="agent",
                target_scope="selected",
                target_account_ids=[distributor.id],
                target_customer_types=["distributor"],
                enabled=True,
                sort_order=20,
            ),
            Announcement(
                title="分销商发布的客户公告",
                markdown="由演示分销客户发布，仅供本地验收。",
                audience="agent",
                owner_agent_id=distributor.id,
                target_scope="selected",
                target_customer_types=["direct"],
                enabled=True,
                sort_order=30,
            ),
        ])
        await db.commit()

        instant = await agent_commerce_service.purchase_and_generate_codes(
            db,
            agent_id=direct.id,
            product_id=instant_product.id,
            quantity=1,
            idempotency_key="demo-instant-order-v1",
        )
        manual = await agent_commerce_service.purchase_and_generate_codes(
            db,
            agent_id=direct.id,
            product_id=manual_product.id,
            quantity=1,
            idempotency_key="demo-manual-order-v1",
        )
        reservation = await agent_commerce_service.purchase_and_generate_codes(
            db,
            agent_id=distributor.id,
            product_id=reservation_product.id,
            quantity=1,
            idempotency_key="demo-reservation-order-v1",
        )
        scoped_redemption = await agent_commerce_service.purchase_and_generate_codes(
            db,
            agent_id=distributor.id,
            product_id=instant_product.id,
            quantity=1,
            idempotency_key="demo-scoped-redemption-order-v1",
        )
        for label, result in (("instant", instant), ("manual", manual), ("reservation", reservation), ("scoped", scoped_redemption)):
            if not result.get("success"):
                raise RuntimeError(f"{label} demo order failed: {result}")

        scoped_code_value = str(scoped_redemption["codes"][0])
        scoped_code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == scoped_code_value))
        workspace = await db.scalar(select(Team).where(Team.account_id == "demo-workspace-account"))
        allocation = await db.scalar(select(app.models.AgentCodeAllocation).where(
            app.models.AgentCodeAllocation.redemption_code_id == scoped_code.id
        ))
        scoped_code.status = "used"
        scoped_code.used_by_email = "scoped-buyer@example.test"
        scoped_code.used_team_id = workspace.id
        scoped_code.used_at = get_now()
        allocation.status = "redeemed"
        allocation.redeemed_at = get_now()
        db.add(RedemptionRecord(
            email="scoped-buyer@example.test",
            code=scoped_code_value,
            team_id=workspace.id,
            account_id=workspace.account_id,
            status="active",
            seat_type="standard",
        ))
        await db.commit()

        imported_balance = await imported_cdk_service.import_codes(
            db,
            owner_agent_id=distributor.id,
            codes=[IMPORTED_BALANCE_CDK],
            purpose="balance",
            balance_amount=2_000,
            sale_price_minor=2_500,
            idempotency_key="demo-import-balance-v1",
            expires_at=get_now() + timedelta(days=30),
        )
        imported_product = await imported_cdk_service.import_codes(
            db,
            owner_agent_id=distributor.id,
            codes=[IMPORTED_PRODUCT_CDK],
            purpose="product",
            product_id=instant_product.id,
            quantity=1,
            sale_price_minor=9_900,
            idempotency_key="demo-import-product-v1",
            expires_at=get_now() + timedelta(days=30),
        )
        if not imported_balance.get("success") or not imported_product.get("success"):
            raise RuntimeError(f"external CDK seed failed: {imported_balance} / {imported_product}")

        async with db.begin():
            wallet = await db.scalar(select(AgentWallet).where(
                AgentWallet.agent_id == distributor.id
            ).with_for_update())
            generated_amount = 2_500
            if wallet is None or wallet.balance < generated_amount:
                raise RuntimeError("demo distributor wallet has insufficient seed balance")
            before = int(wallet.balance)
            wallet.balance -= generated_amount
            wallet.frozen_amount += generated_amount
            wallet.cdk_reserved_amount += generated_amount
            wallet.version += 1
            generated = AgentCdk(
                code_hash=hmac.new(
                    DEMO_ENCRYPTION_KEY.encode(), GENERATED_CDK.encode(), hashlib.sha256
                ).hexdigest(),
                code_encrypted=encryption_service.encrypt_token(GENERATED_CDK),
                generated_by_agent_id=distributor.id,
                recipient_type="bearer",
                recipient_account_id="*",
                face_value=generated_amount,
                debit_amount=generated_amount,
                reserved_amount=generated_amount,
                status="unused",
                expires_at=get_now() + timedelta(days=30),
                idempotency_key="demo-generated-cdk-v1",
            )
            db.add(generated)
            await db.flush()
            db.add_all([
                AgentCdkLedger(cdk_id=generated.id, action="issued",
                               actor_id=distributor.id, amount=generated_amount),
                WalletLedger(
                    wallet_id=wallet.id,
                    agent_id=distributor.id,
                    amount=-generated_amount,
                    balance_before=before,
                    balance_after=int(wallet.balance),
                    ledger_type="cdk_issue",
                    idempotency_key="cdk:demo-generated-cdk-v1",
                    reference_type="agent_cdk",
                    reference_id=str(generated.id),
                    description="集成测试 CDK 发行冻结",
                ),
            ])

        _api_key_row, raw_api_key, _principal = await api_key_service.create(
            db,
            agent_id=distributor.id,
            name="integration acceptance key",
            scopes=["team.read", "team.status", "redemptions.read"],
        )
        _limited_row, limited_api_key, _limited_principal = await api_key_service.create(
            db,
            agent_id=distributor.id,
            name="integration negative-scope key",
            scopes=["team.read"],
        )

        counts = {}
        for model in (
            Account, AgentWallet, CardProduct, ManualInventoryItem, Announcement,
            AgentCdk, ImportedCdk, RedemptionRecord,
        ):
            counts[model.__tablename__] = int(await db.scalar(select(func.count()).select_from(model)) or 0)
        order_ids = {
            "instant": int(instant["order"].id),
            "manual": int(manual["order"].id),
            "reservation": int(reservation["order"].id),
            "scoped_redemption": int(scoped_redemption["order"].id),
        }
        product_ids = {
            "instant_team": int(instant_product.id),
            "reservation_team": int(reservation_product.id),
            "manual": int(manual_product.id),
        }
        await engine.dispose()

    database_bytes = database.read_bytes()
    forbidden_plaintexts = [
        DEMO_ADMIN_PASSWORD,
        DEMO_DISTRIBUTOR_PASSWORD,
        DEMO_CUSTOMER_PASSWORD,
        GENERATED_CDK,
        IMPORTED_BALANCE_CDK,
        IMPORTED_PRODUCT_CDK,
        MANUAL_DELIVERY_VALUE,
        raw_api_key,
        limited_api_key,
        "fake-access-token-for-local-test",
    ]
    plaintext_hits = [value for value in forbidden_plaintexts if value.encode() in database_bytes]
    if plaintext_hits:
        raise RuntimeError("sensitive demo plaintext unexpectedly present in SQLite database")

    def first_code(result: dict) -> str | None:
        values = result.get("codes") or []
        return str(values[0]) if values else None

    instant_code = first_code(instant)
    manual_code = first_code(manual)
    reservation_code = first_code(reservation)

    manifest = {
        "warning": "仅用于本机集成验收；所有账号、密钥、卡密和金额均为测试数据。",
        "database": str(database.resolve()),
        "base_url": os.environ.get("ACCEPTANCE_BASE_URL", "http://127.0.0.1:8008"),
        "accounts": {
            "admin": {"login_url": "/login", "username": "integration-admin", "email": "admin@example.test", "password": DEMO_ADMIN_PASSWORD},
            "distributor": {"login_url": "/agent/login", "username": "demo-distributor", "email": "distributor@example.test", "password": DEMO_DISTRIBUTOR_PASSWORD, "agent_no": "AG-DEM23456"},
            "direct_customer": {"login_url": "/agent/login", "username": "demo-direct-customer", "email": "customer@example.test", "password": DEMO_CUSTOMER_PASSWORD, "agent_no": "AG-CUST2345"},
            "pending": {"login_url": "/agent/login", "username": "demo-pending", "email": "pending@example.test", "password": DEMO_PENDING_PASSWORD, "expected": "HTTP 403，账号正在等待审核"},
            "wallet_customer": {"channel_url": "/channel/AG-DEM23456", "email": "wallet-customer@example.test", "password": DEMO_CUSTOMER_PASSWORD},
        },
        "hierarchy": {
            "root_agent": "demo-distributor",
            "root_agent_no": "AG-DEM23456",
            "direct_child": "demo-direct-customer",
            "direct_child_no": "AG-CUST2345",
            "pending_child": "demo-pending",
            "pending_child_no": "AG-PEND2345",
            "relationship": "demo-distributor -> demo-direct-customer",
            "billing_parent": "demo-distributor",
            "depth": 2,
        },
        "test_codes": {
            "generated_wallet_cdk": GENERATED_CDK,
            "imported_balance_cdk": IMPORTED_BALANCE_CDK,
            "imported_product_cdk": IMPORTED_PRODUCT_CDK,
            "instant_public_redeem_code": instant_code,
            "manual_order_code": manual_code,
            "reservation_order_code": reservation_code,
        },
        "scoped_api": {
            "header": "X-Admin-API-Key",
            "key": raw_api_key,
            "scopes": ["team.read", "team.status", "redemptions.read"],
            "limited_key": limited_api_key,
            "limited_key_scopes": ["team.read"],
            "redemptions_endpoint": "/api/v1/redemptions",
        },
        "ids": {"products": product_ids, "orders": order_ids},
        "row_counts": counts,
        "database_protected_value_scan": "PASS",
        "scoped_redemption_fixture": {
            "source_code": scoped_code_value,
            "expected_fingerprint": fingerprint(scoped_code_value, purpose="redemption-code"),
            "expected_api_total": 1,
            "note": "已兑换的测试卡；用于确认 scoped API 返回指纹且不返回原始卡号。",
        },
        "manual_test_routes": {
            "agent_network": "/agent/network",
            "agent_recharge": "/agent/recharge",
            "agent_cdk_redeem": "/agent/cdks/redeem",
            "public_redeem_page": "/redeem",
            "public_verify": "/redeem/verify",
            "public_confirm": "/redeem/confirm",
            "note": "充值卡/CDK 为一次性测试值；先在页面验证，再提交兑换。",
        },
        "scenarios": {
            "balance_cdk": {
                "account": "demo-distributor",
                "path": "/agent/recharge",
                "code": GENERATED_CDK,
                "expected": "余额增加，CDK 记录脱敏，第二次提交不能重复入账",
            },
            "imported_balance_cdk": {
                "account": "demo-distributor",
                "path": "/agent/recharge",
                "code": IMPORTED_BALANCE_CDK,
                "expected": "导入余额 CDK 兑换成功并生成资金流水",
            },
            "public_product_redeem": {
                "path": "/redeem",
                "code": instant_code,
                "email": "public-redeem@example.test",
                "expected": "先验证卡密，再确认兑换；成功后生成邀请交付",
            },
            "manual_delivery": {
                "account": "demo-direct-customer",
                "order_id": int(manual["order"].id),
                "admin_path": "/admin/agent-orders",
                "expected": "管理员人工发货后显示库存交付内容",
            },
            "reservation_cancel": {
                "account": "demo-distributor",
                "order_id": int(reservation["order"].id),
                "path": "/agent/orders",
                "expected": "取消预约并退回余额；即时订单不显示取消入口",
            },
            "hierarchy": {
                "parent": "demo-distributor",
                "child": "demo-direct-customer",
                "path": "/agent/network",
                "expected": "上级可见直属下级；下级访问分销管理接口返回 403",
            },
        },
    }
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    credentials_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"success": True, "database": str(database), "credentials": str(credentials_path), "counts": counts}, ensure_ascii=False))


def main() -> None:
    args = parse_args()
    database = args.database.resolve()
    credentials = args.credentials.resolve()
    configure_environment(database)
    remove_database(database, reset=args.reset)
    try:
        asyncio.run(seed(database, credentials))
    except Exception as exc:
        print(f"seed failed: {exc}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
