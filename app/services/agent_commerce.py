"""Agent pricing, wallet, recharge-card, purchase, commission and refund core.

All money values are integer minor units.  Public methods own one short database
transaction and never call services that commit independently.  Plaintext card
codes are accepted only at method boundaries and are never logged.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import string
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.services.product_expiry import require_sale_open, expiry_snapshot, apply_card_deadline, parse_deadline
from app.models import (
    Account,
    AgentCodeAllocation,
    AgentCommissionLedger,
    AgentLevel,
    AgentLevelHistory,
    AgentOrder,
    AgentOrderItem,
    AgentPricePolicy,
    AgentPricePolicyItem,
    AgentWallet,
    CardProduct,
    ManualInventoryItem,
    RechargeCard,
    RedemptionCode,
    RedemptionRecord,
    RedemptionQueueJob,
    Setting,
    Team,
    WalletLedger,
    WarrantyBinding, WarrantyOperation, WarrantySeatHold, WarrantyMemberGuard, WarrantyEvent,
)
from app.utils.redaction import short_redemption_code
from app.utils.time_utils import get_now
from app.services.lifecycle_lock import lock_code_lifecycles
from app.services.seat_inventory import SeatInventoryError, seat_inventory_service
from app.services.json_delivery import JsonDeliveryError, json_delivery_service
from app.services.product_inventory import allowed_team_ids, workspace_policy_from_code, manual_inventory_remaining, product_inventory_mode

BPS_DENOMINATOR = 10_000
DEFAULT_MAX_DEPTH = 8
MAX_PURCHASE_QUANTITY = 1_000


@asynccontextmanager
async def _refund_transaction(session):
    """Serialize refunds with warranty submission before reading card eligibility."""
    async with session.begin():
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(text("BEGIN IMMEDIATE"))
        yield
_CODE_ALPHABET = "".join(
    char for char in string.ascii_uppercase + string.digits if char not in "0OI1"
)


class CommerceError(Exception):
    """Expected business-rule rejection with a stable error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class InsufficientBalanceError(CommerceError):
    def __init__(self, message: str = "钱包余额不足"):
        super().__init__("INSUFFICIENT_BALANCE", message)


class PurchaseCooldownError(CommerceError):
    def __init__(self, retry_after: int):
        super().__init__("PURCHASE_COOLDOWN", f"请在 {retry_after} 秒后再次采购")
        self.retry_after = retry_after


def ceil_div(numerator: int, denominator: int) -> int:
    """Integer division rounded toward positive infinity."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return -(-int(numerator) // int(denominator))


def normalize_level(level: Any) -> Optional[int]:
    """Normalize a manual/current level into a non-negative integer rank."""
    if level is None or level == "":
        return None
    value = getattr(level, "rank", level)
    try:
        rank = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("等级必须是整数 rank") from exc
    if rank < 0:
        raise ValueError("等级 rank 不能为负数")
    return rank


def effective_markup_cap(*caps: Any) -> int:
    """Return the strictest configured markup cap.

    A zero cap is the persisted sentinel for "unlimited".  This keeps the
    administrator form simple while still allowing a product or policy to set
    a narrower positive cap.
    """
    limited: list[int] = []
    for cap in caps:
        try:
            value = int(cap or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("加价上限必须是整数") from exc
        if value < 0:
            raise ValueError("加价上限不能为负数")
        if value > 0:
            limited.append(value)
    return min(limited) if limited else 0


def markup_exceeds_cap(value: Any, cap: Any) -> bool:
    """Whether a markup exceeds a positive cap; zero means unlimited."""
    return int(cap or 0) > 0 and int(value or 0) > int(cap)


def compute_level(
    manual_level: Any,
    total_recharge_amount: int,
    total_consumption_amount: int,
    levels: Iterable[AgentLevel],
) -> int:
    """Return the effective rank.

    A manual rank always wins. Recharge never contributes to membership.
    """
    manual_rank = normalize_level(manual_level)
    if manual_rank is not None:
        return manual_rank

    consumption = max(0, int(total_consumption_amount or 0))
    matched_rank = 0
    for level in levels:
        if getattr(level, "enabled", True) is False:
            continue
        rank = normalize_level(level.rank) or 0
        consumption_threshold = max(0, int(level.consumption_threshold or 0))
        if consumption >= consumption_threshold:
            matched_rank = max(matched_rank, rank)
    return matched_rank


class AgentCommerceService:
    """Transactional M1/M2 agent commerce service."""

    def __init__(
        self,
        hmac_secret: Optional[str | bytes] = None,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
    ):
        if isinstance(hmac_secret, str):
            hmac_secret = hmac_secret.encode("utf-8")
        self._hmac_secret = hmac_secret
        self.max_depth = max(1, int(max_depth))

    async def effective_pricing_settings(self, session: AsyncSession) -> dict[str, Any]:
        """Return persisted admin limits, falling back to process configuration."""
        rows = list((await session.execute(
            select(Setting).where(Setting.key.in_({
                "agent_referral_max_depth",
                "agent_max_markup_bps",
                "agent_markup_disabled",
                "agent_platform_commission_bps",
            }))
        )).scalars().all())
        values = {row.key: row.value for row in rows}
        try:
            max_depth = int(values.get("agent_referral_max_depth", self.max_depth))
        except (TypeError, ValueError):
            max_depth = self.max_depth
        try:
            max_markup_bps = int(values.get(
                "agent_max_markup_bps",
                settings.agent_max_markup_bps,
            ))
        except (TypeError, ValueError):
            max_markup_bps = int(settings.agent_max_markup_bps)
        return {
            "max_depth": max(1, min(5, max_depth)),
            "max_markup_bps": max(0, min(1_000_000, max_markup_bps)),
            "markup_disabled": str(values.get("agent_markup_disabled", "false")).strip().lower() in {"1", "true", "yes", "on"},
        }

    async def _platform_commission_bps(self, session: AsyncSession) -> int:
        row = await session.scalar(select(Setting.value).where(Setting.key == "agent_platform_commission_bps"))
        try:
            return max(0, min(BPS_DENOMINATOR, int(row or 0)))
        except (TypeError, ValueError):
            return 0

    async def _customer_referral_reward_bps(self, session: AsyncSession) -> int:
        """Return the cashback rate for non-distributor invitation parents.

        Referral cashback is deliberately separate from distributor markup
        commission.  A normal platform/direct customer may invite another
        customer, but an explicitly authorized distributor must never receive
        this reward through the distributor settlement chain.
        """
        row = await session.scalar(select(Setting.value).where(
            Setting.key == "agent_customer_referral_reward_bps"
        ))
        try:
            # Existing heimao installations did not have cashback enabled;
            # keep that baseline unless an administrator explicitly sets the
            # new policy.  A configured value (including 0) remains honored.
            return max(0, min(BPS_DENOMINATOR, int(row if row is not None else 0)))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def normalize_level(level: Any) -> Optional[int]:
        return normalize_level(level)

    @staticmethod
    def compute_level(
        manual_level: Any,
        total_recharge_amount: int,
        total_consumption_amount: int,
        levels: Iterable[AgentLevel],
    ) -> int:
        return compute_level(
            manual_level,
            total_recharge_amount,
            total_consumption_amount,
            levels,
        )

    def code_hash(
        self,
        plaintext_code: str,
        *,
        hmac_secret: Optional[str | bytes] = None,
    ) -> str:
        """Return a lookup-safe HMAC digest without retaining plaintext."""
        normalized = str(plaintext_code or "").strip()
        if not normalized:
            raise CommerceError("INVALID_CODE", "充值卡不能为空")
        secret = hmac_secret if hmac_secret is not None else self._hmac_secret
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if not secret:
            raise CommerceError("HMAC_KEY_REQUIRED", "充值卡 HMAC 密钥未配置")
        return hmac.new(secret, normalized.encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _success(**values: Any) -> dict[str, Any]:
        return {"success": True, "error": None, **values}

    @staticmethod
    def _failure(exc: CommerceError) -> dict[str, Any]:
        result = {"success": False, "error_code": exc.code, "error": exc.message}
        if isinstance(exc, PurchaseCooldownError):
            result["retry_after"] = exc.retry_after
        return result

    @staticmethod
    async def _levels(session: AsyncSession) -> list[AgentLevel]:
        result = await session.execute(
            select(AgentLevel)
            .where(AgentLevel.enabled.is_(True))
            .order_by(AgentLevel.rank.asc())
        )
        return list(result.scalars().all())

    async def _recompute_agent_level(
        self,
        session: AsyncSession,
        agent: Account,
        *,
        source: str,
        reference_type: Optional[str] = None,
        reference_id: Optional[str | int] = None,
    ) -> int:
        from app.services.commerce_v3 import commerce_v3
        return await commerce_v3.recompute(session, agent, source, reference_id)

    @staticmethod
    async def _wallet_for_agent(
        session: AsyncSession,
        agent_id: int,
    ) -> AgentWallet:
        wallet = (await session.execute(
            select(AgentWallet).where(AgentWallet.agent_id == agent_id)
        )).scalar_one_or_none()
        if wallet is not None:
            if wallet.funds_review_required:
                raise CommerceError("WALLET_RECONCILIATION_REQUIRED", "钱包历史冻结资金需要管理员核对，暂不可变更")
            return wallet

        wallet = AgentWallet(agent_id=agent_id, balance=0, frozen_amount=0)
        session.add(wallet)
        await session.flush()
        return wallet

    async def _adjust_wallet(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        amount: int,
        ledger_type: str,
        idempotency_key: str,
        reference_type: Optional[str] = None,
        reference_id: Optional[str | int] = None,
        description: Optional[str] = None,
    ) -> WalletLedger:
        amount = int(amount)
        key = str(idempotency_key or "").strip()
        if not key:
            raise CommerceError("INVALID_IDEMPOTENCY_KEY", "幂等键不能为空")

        existing = (await session.execute(
            select(WalletLedger).where(WalletLedger.idempotency_key == key)
        )).scalar_one_or_none()
        if existing is not None:
            if (
                existing.agent_id != agent_id
                or existing.amount != amount
                or existing.ledger_type != ledger_type
            ):
                raise CommerceError(
                    "IDEMPOTENCY_CONFLICT",
                    "相同幂等键已用于不同的钱包请求",
                )
            return existing

        if amount > 0 and ledger_type in {"commission", "referral_reward"} and reference_type == "agent_order":
            from app.services.commission_budget import require_posting_budget
            await require_posting_budget(session, reference_id, amount)
        wallet = await self._wallet_for_agent(session, agent_id)
        wallet_values: dict[str, Any] = {
            "balance": AgentWallet.balance + amount,
            "version": AgentWallet.version + 1,
            "updated_at": get_now(),
        }
        if ledger_type == "recharge" and amount > 0:
            wallet_values["cumulative_recharge"] = AgentWallet.cumulative_recharge + amount
        if ledger_type == "purchase" and amount < 0:
            wallet_values["cumulative_spend"] = AgentWallet.cumulative_spend + (-amount)
        result = await session.execute(
            update(AgentWallet)
            .where(
                AgentWallet.id == wallet.id,
                AgentWallet.balance + amount >= 0,
            )
            .values(**wallet_values)
        )
        if result.rowcount != 1:
            raise InsufficientBalanceError()

        await session.refresh(wallet, attribute_names=["balance", "updated_at"])
        # Derive the previous balance from the committed atomic result. Reading
        # it before UPDATE can produce a stale audit value under concurrency.
        balance_before = int(wallet.balance or 0) - amount
        ledger = WalletLedger(
            wallet_id=wallet.id,
            agent_id=agent_id,
            amount=amount,
            balance_before=balance_before,
            balance_after=wallet.balance,
            ledger_type=ledger_type,
            idempotency_key=key,
            reference_type=reference_type,
            reference_id=str(reference_id) if reference_id is not None else None,
            description=description,
        )
        session.add(ledger)
        await session.flush()
        if amount > 0 and (ledger_type in {"recharge", "external_cdk_credit", "cdk_redeem"}
                or (key.startswith("v3:") and ledger_type in {"commission", "referral_reward"})):
            # The wallet UPDATE above holds the database write lock. Repayment
            # and its immutable debit belong to the same funded-credit transaction.
            await session.refresh(wallet, attribute_names=["frozen_amount", "cdk_reserved_amount"])
            repayment = min(amount, max(0, int(wallet.frozen_amount or 0) - int(wallet.cdk_reserved_amount or 0)))
            if repayment:
                reduced = await session.execute(
                    update(AgentWallet).where(
                        AgentWallet.id == wallet.id,
                        AgentWallet.frozen_amount >= repayment,
                    ).values(frozen_amount=AgentWallet.frozen_amount - repayment)
                    .execution_options(synchronize_session="fetch")
                )
                if reduced.rowcount != 1:
                    raise CommerceError("COMMISSION_DEBT_CHANGED", "佣金欠款已变化，请重试充值")
                await self._adjust_wallet(
                    session, agent_id=agent_id, amount=-repayment,
                    ledger_type="commission_debt_repayment", idempotency_key=f"{key}:debt-repayment",
                    reference_type=reference_type, reference_id=reference_id,
                    description=f"{'充值' if ledger_type == 'recharge' else '入账'}优先偿还佣金欠款 {repayment} 分",
                )
        return ledger

    async def _increment_account_total(self, session, agent, field, amount):
        """Preserve imported opening totals and update from the current DB value."""
        if field not in {"total_recharge_amount", "total_consumption_amount"}:
            raise ValueError("Unsupported account total")
        await session.flush()
        column = getattr(Account, field)
        changed = await session.execute(
            update(Account).where(Account.id == agent.id)
            .values({field: func.coalesce(column, 0) + int(amount)})
            .execution_options(synchronize_session="fetch")
        )
        if changed.rowcount != 1:
            raise CommerceError("AGENT_NOT_FOUND", "会员账号不存在")
        await session.refresh(agent, attribute_names=[
            "total_recharge_amount", "total_consumption_amount", "current_level_rank",
        ])

    async def adjust_wallet(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        amount: int,
        ledger_type: str,
        idempotency_key: str,
        reference_type: Optional[str] = None,
        reference_id: Optional[str | int] = None,
        description: Optional[str] = None,
    ) -> dict[str, Any]:
        """Conditionally adjust a wallet and append one immutable ledger row."""
        try:
            async with session.begin():
                if await session.get(Account, agent_id) is None:
                    raise CommerceError("AGENT_NOT_FOUND", "会员账号不存在")
                ledger = await self._adjust_wallet(
                    session,
                    agent_id=agent_id,
                    amount=amount,
                    ledger_type=ledger_type,
                    idempotency_key=idempotency_key,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    description=description,
                )
                wallet = await self._wallet_for_agent(session, agent_id)
                await session.refresh(wallet, attribute_names=["balance"])
                balance = wallet.balance
            return self._success(ledger=ledger, balance=balance)
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError(
                "IDEMPOTENCY_CONFLICT", "钱包幂等键冲突",
            ))

    @staticmethod
    def _policy_terms(
        policy: AgentPricePolicy,
        item: Optional[AgentPricePolicyItem],
    ) -> tuple[str, int, int]:
        source: Any = item if item is not None else policy
        semantics_version = int(getattr(source, "pricing_semantics_version", None) or getattr(policy, "pricing_semantics_version", 1) or 1)
        mode = source.mode or policy.mode
        # A product override owns its mode and value. Falling back to the
        # global percent/fixed columns here would silently replace a fixed
        # per-product price with the global percentage rule.
        percent = source.percent
        fixed = source.fixed
        value = source.value if source.value is not None else policy.value
        max_markup_bps = (
            source.max_markup_bps
            if source.max_markup_bps is not None
            else policy.max_markup_bps
        )

        if percent is not None and fixed is not None:
            raise CommerceError(
                "INVALID_PRICE_POLICY", "百分比与固定加价只能选择一种",
            )
        # v2 stores explicit markup fields; v1 fixed remains an absolute
        # resale-price override for historical policies.
        if semantics_version >= 2:
            if getattr(source, "percent_bps", None) is not None:
                mode, value = "percent", int(source.percent_bps or 0)
            elif getattr(source, "fixed_markup_minor", None) is not None:
                mode, value = "fixed_markup", int(source.fixed_markup_minor or 0)
            elif percent is not None:
                mode, value = "percent", int(percent)
            elif fixed is not None:
                mode, value = "fixed_markup", int(fixed)
            else:
                mode, value = str(mode or "fixed"), int(value or 0)
        elif percent is not None:
            mode, value = "percent", int(percent)
        elif fixed is not None:
            mode, value = "fixed", int(fixed)
        mode = str(mode or "").lower()
        if mode not in {"percent", "fixed", "fixed_markup"}:
            raise CommerceError("INVALID_PRICE_POLICY", "未知定价策略")
        if int(value or 0) < 0 or int(max_markup_bps or 0) < 0:
            raise CommerceError("INVALID_PRICE_POLICY", "加价参数不能为负数")
        return mode, int(value or 0), int(max_markup_bps or 0)

    async def _level_price(
        self,
        session: AsyncSession,
        agent: Account,
        product: CardProduct,
        *,
        base_level_only: bool = False,
    ) -> int:
        if bool(getattr(agent, "distribution_enabled", False)) and not base_level_only:
            return self.pickup_price(product)
        rank = 0 if base_level_only else int(agent.current_level_rank or 0)
        level = (await session.execute(
            select(AgentLevel).where(AgentLevel.rank == rank)
        )).scalar_one_or_none()
        discount_bps = int(level.discount_bps or BPS_DENOMINATOR) if level is not None and level.enabled else BPS_DENOMINATOR
        return max(1, ceil_div(int(product.standard_price) * discount_bps, BPS_DENOMINATOR))

    @staticmethod
    def pickup_price(product: CardProduct) -> int:
        try:
            metadata = json.loads(product.metadata_json or "{}")
        except (ValueError, TypeError):
            metadata = {}
        if isinstance(metadata, dict) and "pickup_discount_bps" in metadata:
            rate = metadata["pickup_discount_bps"]
            if type(rate) is not int or not 0 <= rate <= BPS_DENOMINATOR:
                raise CommerceError("INVALID_COMMERCE_POLICY", "提货折扣配置无效")
            return max(1, (int(product.standard_price) * rate + 5000) // BPS_DENOMINATOR)
        configured = getattr(product, "pickup_price", None)
        return int(configured) if configured is not None else ceil_div(int(product.standard_price) * 9000, BPS_DENOMINATOR)

    async def _active_policy(
        self,
        session: AsyncSession,
        seller_agent_id: int,
        product_id: int,
    ) -> tuple[Optional[AgentPricePolicy], Optional[AgentPricePolicyItem]]:
        policy = (await session.execute(
            select(AgentPricePolicy)
            .where(
                AgentPricePolicy.agent_id == seller_agent_id,
                AgentPricePolicy.enabled.is_(True),
            )
            .order_by(AgentPricePolicy.id.desc())
            .limit(1)
        )).scalar_one_or_none()
        if policy is None:
            return None, None
        item = (await session.execute(
            select(AgentPricePolicyItem).where(
                AgentPricePolicyItem.policy_id == policy.id,
                AgentPricePolicyItem.product_id == product_id,
                AgentPricePolicyItem.enabled.is_(True),
            )
        )).scalar_one_or_none()
        return policy, item

    async def _load_billing_chain(
        self,
        session: AsyncSession,
        agent_id: int,
        *,
        max_depth: Optional[int] = None,
    ) -> list[Account]:
        pricing_settings = await self.effective_pricing_settings(session)
        if max_depth is None:
            depth_limit = pricing_settings["max_depth"]
        else:
            depth_limit = max(1, int(max_depth))
        agent = await session.get(Account, agent_id)
        if agent is None or agent.status != "active":
            raise CommerceError("AGENT_NOT_FOUND", "会员账号不存在或不可用")

        # Uniform platform pricing is also a settlement rule. A leftover parent
        # reference cannot introduce commissions or invalidate a direct purchase.
        if pricing_settings["markup_disabled"]:
            return [agent]

        chain = [agent]
        visited = {agent.id}
        current = agent
        while current.billing_parent_id is not None:
            if len(chain) - 1 >= depth_limit:
                raise CommerceError("BILLING_DEPTH_EXCEEDED", "上级结算链超过最大深度")
            parent = await session.get(Account, current.billing_parent_id)
            if parent is None or parent.status != "active":
                raise CommerceError("BILLING_PARENT_INVALID", "结算上级不存在或不可用")
            if parent.id in visited:
                raise CommerceError("BILLING_CYCLE", "检测到循环或自返结算链")
            visited.add(parent.id)
            chain.append(parent)
            current = parent
        return chain

    async def _quote_for_chain(
        self,
        session: AsyncSession,
        chain: Sequence[Account],
        product: CardProduct,
    ) -> tuple[dict[int, int], list[dict[str, int]]]:
        """Keep personal purchase discounts separate from resale markup.

        Each customer uses their member price or explicitly authorized pickup
        price plus inherited markup. Only configured markup is commissionable;
        a seller's pickup discount is neither passed through nor commissioned.
        """
        pricing_settings = await self.effective_pricing_settings(session)
        prices: dict[int, int] = {}
        edges: list[dict[str, int]] = []
        inherited_markup = 0
        upstream_agent: Optional[Account] = None
        for agent in reversed(chain):
            base_price = await self._level_price(session, agent, product)
            price = base_price + inherited_markup
            if upstream_agent is not None and not pricing_settings["markup_disabled"]:
                upstream_price = prices[upstream_agent.id]
                # Preserve price commitments created before the explicit
                # distribution authorization flag existed. The write routes
                # gate new policies, while an already-active policy remains a
                # durable commercial rule and cannot silently disappear.
                policy, item = await self._active_policy(
                    session, upstream_agent.id, product.id,
                )
                if policy is not None:
                    semantics_version = int(getattr(item or policy, "pricing_semantics_version", None) or getattr(policy, "pricing_semantics_version", 1) or 1)
                    mode, value, policy_cap = self._policy_terms(policy, item)
                    cap_bps = effective_markup_cap(pricing_settings["max_markup_bps"], policy_cap)
                    if mode == "percent":
                        if semantics_version < 2:
                            raise CommerceError("INVALID_PRICE_POLICY", "历史百分比定价策略已停用，请重新保存为新版加价规则")
                        markup = ceil_div(upstream_price * value, BPS_DENOMINATOR)
                    elif mode == "fixed_markup":
                        markup = value
                    else:
                        # Legacy fixed values remain absolute selling prices.
                        markup = max(0, value - max(int(product.standard_price) + inherited_markup, upstream_price))
                    if cap_bps:
                        markup = min(markup, ceil_div(upstream_price * cap_bps, BPS_DENOMINATOR))
                    if markup:
                        edges.append({"from_agent_id": agent.id, "to_agent_id": upstream_agent.id, "unit_markup": markup})
                        inherited_markup += markup
                        price += markup
            prices[agent.id] = int(price)
            upstream_agent = agent
        return prices, edges

    async def _price_snapshot(self, session: AsyncSession, product: CardProduct, quantity: int,
                              edges: list[dict[str, int]], pricing=None) -> dict[str, Any]:
        if pricing is not None:
            return {
                "pickup_price_snapshot": self.pickup_price(product),
                "agent_markup_amount": sum(edge["unit_markup"] for edge in edges) * quantity,
                "pricing_snapshot_json": json.dumps(pricing, separators=(",", ":")),
            }
        return {
            "pickup_price_snapshot": self.pickup_price(product),
            "agent_markup_amount": sum(edge["unit_markup"] for edge in edges) * quantity,
            "pricing_snapshot_json": json.dumps({
                "version": 1, "edges": edges,
                "commission_rate_bps": await self._platform_commission_bps(session),
            }, separators=(",", ":")),
        }

    async def _settle_order_markups(self, session: AsyncSession, order: AgentOrder,
                                    item: AgentOrderItem) -> None:
        snapshot = json.loads(item.pricing_snapshot_json or "{}")
        if snapshot.get("version") == 3:
            from app.services.commerce_v3 import commerce_v3
            await commerce_v3.settle(session, order, item)
            return
        if snapshot.get("version") == 1:
            edges = snapshot["edges"]
            rate = int(snapshot["commission_rate_bps"])
        else:
            # Older queued orders did not store a billing-chain snapshot. Keep
            # their locked direct margin instead of recomputing today's price.
            buyer = await session.get(Account, order.agent_id)
            parent_id = buyer.billing_parent_id if buyer is not None else None
            margin = max(0, int(item.unit_price) - int(item.acquisition_price_snapshot or 0))
            edges = ([{"from_agent_id": order.agent_id, "to_agent_id": parent_id,
                       "unit_markup": margin}] if parent_id is not None and margin else [])
            rate = await self._platform_commission_bps(session)
        from app.services.commission_budget import require_budget
        buyer = await session.get(Account, order.agent_id)
        parent = await session.get(Account, buyer.billing_parent_id) if buyer and buyer.billing_parent_id else None
        reward_rate = await self._customer_referral_reward_bps(session)
        reward = (ceil_div(int(item.line_total) * reward_rate, BPS_DENOMINATOR)
                  if parent and parent.status == "active" and parent.role == "agent"
                  and not parent.distribution_enabled and reward_rate > 0 else 0)
        require_budget(int(item.line_total),
                       [max(0, int(edge["unit_markup"])) * int(item.quantity) for edge in edges] + [reward])
        for edge in edges:
            downstream_id, upstream_id = int(edge["from_agent_id"]), int(edge["to_agent_id"])
            if downstream_id == upstream_id:
                raise CommerceError("BILLING_CYCLE", "禁止自返佣金")
            gross = max(0, int(edge["unit_markup"])) * int(item.quantity)
            fee = ceil_div(gross * rate, BPS_DENOMINATOR) if rate else 0
            amount = gross - fee
            if gross:
                order.platform_commission_rate_bps = rate
                item.platform_commission_rate_bps = rate
            order.platform_commission_amount = int(order.platform_commission_amount or 0) + fee
            item.platform_commission_amount = int(item.platform_commission_amount or 0) + fee
            if amount <= 0:
                continue
            commission_key = f"order:{order.id}:commission:{downstream_id}:{upstream_id}"
            await self._adjust_wallet(session, agent_id=upstream_id, amount=amount,
                ledger_type="commission", idempotency_key=commission_key,
                reference_type="agent_order", reference_id=order.id, description="分销加价收益")
            session.add(AgentCommissionLedger(order_id=order.id, order_item_id=item.id,
                from_agent_id=downstream_id, to_agent_id=upstream_id, amount=amount,
                commission_type="commission", idempotency_key=commission_key))

        # Platform/direct customers can invite customers as well.  Their
        # reward is a configurable cashback on the paid order amount.  Keep it
        # out of distributor commission: an authorized distributor is already
        # settled through the markup edge above and must not receive both.
        buyer = await session.get(Account, order.agent_id)
        parent_id = getattr(buyer, "billing_parent_id", None) if buyer is not None else None
        if parent_id is not None:
            parent = await session.get(Account, int(parent_id))
            reward_rate = await self._customer_referral_reward_bps(session)
            if (
                parent is not None
                and parent.status == "active"
                and parent.role == "agent"
                and not bool(getattr(parent, "distribution_enabled", False))
                and reward_rate > 0
            ):
                reward = ceil_div(
                    max(0, int(item.line_total or order.total_amount or 0)) * reward_rate,
                    BPS_DENOMINATOR,
                )
                if reward > 0:
                    reward_key = f"order:{order.id}:referral:{order.agent_id}:{parent.id}"
                    await self._adjust_wallet(
                        session,
                        agent_id=parent.id,
                        amount=reward,
                        ledger_type="referral_reward",
                        idempotency_key=reward_key,
                        reference_type="agent_order",
                        reference_id=order.id,
                        description="邀请返现",
                    )
                    session.add(AgentCommissionLedger(
                        order_id=order.id,
                        order_item_id=item.id,
                        from_agent_id=order.agent_id,
                        to_agent_id=parent.id,
                        amount=reward,
                        commission_type="referral_reward",
                        idempotency_key=reward_key,
                    ))
        from app.services.commerce_v3 import commerce_v3
        await commerce_v3.settle_legacy_growth(session, order, item)

    async def get_agent_price(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        product_id: int,
        max_depth: Optional[int] = None,
        channel_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Read and compute a server-side unit price without trusting input price."""
        try:
            from app.services.commerce_v3 import commerce_v3
            if await commerce_v3.uses_rules(session):
                product = await session.get(CardProduct, product_id)
                if product is None:
                    raise CommerceError("PRODUCT_NOT_FOUND", "商品不存在")
                snapshot = await commerce_v3.price(session, agent_id, product, 1, channel_id)
                pickup = None
                account = await session.get(Account, agent_id)
                if account and account.distribution_enabled:
                    try:
                        await commerce_v3.grant_path(session, agent_id, product.id)
                        pickup = await commerce_v3.pickup(session, account, product)
                    except CommerceError:
                        pass
                return self._success(unit_price=snapshot["unit_price"], upstream_prices={},
                    standard_price=int(product.standard_price), pickup_price=pickup,
                    price_type="pickup" if snapshot["channel"] == "wholesale" else "member",
                    customer_base_price=snapshot["base_unit"], settlement_version=3, channel_id=snapshot["channel_id"])
            chain = await self._load_billing_chain(
                session, agent_id, max_depth=max_depth,
            )
            product = await session.get(CardProduct, product_id)
            if product is None or product.status != "active":
                raise CommerceError("PRODUCT_NOT_FOUND", "卡产品不存在或不可用")
            prices, markup_edges = await self._quote_for_chain(session, chain, product)
            return self._success(
                unit_price=prices[agent_id], upstream_prices=prices,
                standard_price=int(product.standard_price),
                pickup_price=self.pickup_price(product) if bool(chain[0].distribution_enabled) else None,
                price_type="pickup" if bool(chain[0].distribution_enabled) else "member",
                customer_base_price=int(product.standard_price) + sum(edge["unit_markup"] for edge in markup_edges),
            )
        except CommerceError as exc:
            return self._failure(exc)

    async def redeem_recharge_card(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        plaintext_code: str,
        hmac_secret: Optional[str | bytes] = None,
    ) -> dict[str, Any]:
        """Atomically redeem one HMAC-addressed recharge card exactly once."""
        try:
            digest = self.code_hash(plaintext_code, hmac_secret=hmac_secret)
            async with session.begin():
                agent = await session.get(Account, agent_id)
                if agent is None or agent.status != "active":
                    raise CommerceError("AGENT_NOT_FOUND", "会员账号不存在或不可用")

                now = get_now()
                card = (await session.execute(
                    select(RechargeCard).where(RechargeCard.code_hash == digest)
                )).scalar_one_or_none()
                if card is None:
                    raise CommerceError(
                        "RECHARGE_CARD_NOT_FOUND",
                        "充值卡未匹配，请检查卡号是否完整或输入有误",
                    )

                updated = await session.execute(
                    update(RechargeCard)
                    .where(
                        RechargeCard.id == card.id,
                        RechargeCard.status == "unused",
                        or_(
                            RechargeCard.expires_at.is_(None),
                            RechargeCard.expires_at > now,
                        ),
                    )
                    .values(
                        status="redeemed",
                        redeemed_by_agent_id=agent_id,
                        redeemed_at=now,
                    )
                )
                if updated.rowcount != 1:
                    if card.status != "unused":
                        raise CommerceError(
                            "RECHARGE_CARD_ALREADY_REDEEMED", "充值卡已兑换",
                        )
                    raise CommerceError("RECHARGE_CARD_EXPIRED", "充值卡已过期")

                ledger = await self._adjust_wallet(
                    session,
                    agent_id=agent_id,
                    amount=card.amount,
                    ledger_type="recharge",
                    idempotency_key=f"recharge-card:{card.id}",
                    reference_type="recharge_card",
                    reference_id=card.id,
                    description="充值卡兑换",
                )
                await self._increment_account_total(session, agent, "total_recharge_amount", card.amount)
                new_rank = await self._recompute_agent_level(
                    session,
                    agent,
                    source="recharge",
                    reference_type="recharge_card",
                    reference_id=card.id,
                )
                await session.flush()
                wallet = await self._wallet_for_agent(session, agent_id)
                await session.refresh(wallet, attribute_names=["balance"])
                available_balance = wallet.balance
            return self._success(
                card_id=card.id,
                amount=card.amount,
                balance=available_balance,
                debt_repaid=ledger.balance_after - available_balance,
                level_rank=new_rank,
            )
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError(
                "RECHARGE_CARD_ALREADY_REDEEMED", "充值卡已兑换",
            ))

    @staticmethod
    def _purchase_fingerprint(agent_id: int, product_id: int, quantity: int) -> str:
        payload = json.dumps(
            {"agent_id": agent_id, "product_id": product_id, "quantity": quantity},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _generate_team_code(length: int = 16) -> str:
        raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))
        return "-".join(raw[index:index + 4] for index in range(0, length, 4))

    async def _order_codes(
        self,
        session: AsyncSession,
        order_id: int,
    ) -> list[str]:
        result = await session.execute(
            select(RedemptionCode.code)
            .join(AgentCodeAllocation, AgentCodeAllocation.redemption_code_id == RedemptionCode.id)
            .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
            .where(AgentOrderItem.order_id == order_id)
            .order_by(AgentCodeAllocation.id.asc())
        )
        return list(result.scalars().all())

    async def purchase_cooldown_remaining(
        self, session: AsyncSession, agent_id: int, seconds: int, *, current_read: bool = False,
    ) -> int:
        query = select(AgentOrder.created_at).where(AgentOrder.agent_id == agent_id).order_by(
            AgentOrder.created_at.desc(), AgentOrder.id.desc(),
        ).limit(1)
        if current_read:
            query = query.with_for_update()
        latest = (await session.execute(query)).scalar_one_or_none()
        if latest is None:
            return 0
        return max(0, min(seconds, math.ceil(seconds - (get_now() - latest).total_seconds())))

    async def _reserve_once(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        product: CardProduct,
        quantity: int,
        idempotency_key: str,
        max_depth: Optional[int],
        pricing=None,
        fingerprint=None,
    ) -> dict[str, Any]:
        """Charge a reservation order without issuing delivery artifacts yet."""
        if product.product_type != "manual" and (product.product_type != "team" or product.delivery_mode != "invite" or product.delivery_type != "cdk"):
            raise CommerceError("UNSUPPORTED_RESERVATION", "预约销售目前支持 Team 邀请卡密")
        from app.services.multi_account_warranty import validate_product_policy
        try:
            multi_policy = validate_product_policy(product)
        except ValueError as exc:
            raise CommerceError("INVALID_PRODUCT_POLICY", str(exc)) from exc
        chain, prices, markup_edges = await self._purchase_prices(session, agent_id, product, max_depth, pricing, quantity)
        unit_price = prices[agent_id]
        total_amount = unit_price * quantity
        purchase_ledger = await self._adjust_wallet(
            session, agent_id=agent_id, amount=-total_amount,
            ledger_type="purchase", idempotency_key=f"reservation:{agent_id}:{idempotency_key}",
            reference_type="agent_order", description="会员预约商品",
        )
        order = AgentOrder(
            agent_id=agent_id, idempotency_key=idempotency_key,
            request_fingerprint=fingerprint or self._priced_fingerprint(agent_id, product.id, quantity, pricing),
            status="paid", order_type="reservation", fulfillment_status=("manual_review" if product.fulfillment_mode == "manual" or product.fulfillment_trigger == "admin_release" else "queued"),
            total_amount=total_amount, refunded_amount=0,
        )
        session.add(order)
        await session.flush()
        order.queue_seq = order.id
        purchase_ledger.reference_id = str(order.id)
        acquisition_price = unit_price - sum(edge["unit_markup"] for edge in markup_edges)
        markup_bps = ceil_div(max(0, unit_price - acquisition_price) * BPS_DENOMINATOR,
                              max(1, acquisition_price)) if unit_price > acquisition_price else 0
        item = AgentOrderItem(
            order_id=order.id, product_id=product.id, quantity=quantity,
            standard_price_snapshot=int(product.standard_price),
            **(await self._price_snapshot(session, product, quantity, markup_edges, pricing)),
            acquisition_price_snapshot=int(acquisition_price), unit_price=unit_price,
            line_total=total_amount, markup_bps_snapshot=markup_bps,
            product_snapshot_json=json.dumps({
                "sku": product.sku, "name": product.name, "product_type": product.product_type,
                "seat_type": product.seat_type or "standard",
                "delivery_mode": product.delivery_mode or "invite",
                "workspace_policy_json": product.workspace_policy_json,
                "delivery_type": getattr(product, "delivery_type", "cdk") or "cdk",
                "fulfillment_mode": getattr(product, "fulfillment_mode", "automatic") or "automatic",
                "fulfillment_trigger": getattr(product, "fulfillment_trigger", "resource_ready") or "resource_ready",
                "has_warranty": bool(product.has_warranty), "warranty_hours": product.warranty_hours,
                "valid_hours_after_redeem": product.valid_hours_after_redeem,
                "first_redeem_days": product.first_redeem_days,
                "validity_days": product.validity_days,
                "delivery_delay_minutes": product.delivery_delay_minutes,
                "supply_mode": product.supply_mode,
                **expiry_snapshot(product),
                **(multi_policy or {"redemption_policy": "standard"}),
                "seat_allocation_mode": product.seat_allocation_mode, "price_locked": unit_price,
                "commission_plan": [
                    {"from_agent_id": chain[index].id, "to_agent_id": chain[index + 1].id,
                     "amount": max(0, prices[chain[index].id] - prices[chain[index + 1].id]) * quantity}
                    for index in range(len(chain) - 1)
                ],
            }, ensure_ascii=False, separators=(",", ":")),
        )
        session.add(item)
        await session.flush()
        try:
            require_sale_open(product)
        except ValueError as exc:
            raise CommerceError("PRODUCT_EXPIRED", str(exc)) from exc
        return self._success(order=order, codes=[], idempotent=False)

    async def _purchase_manual_once(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        product: CardProduct,
        quantity: int,
        idempotency_key: str,
        fingerprint: str,
        max_depth: Optional[int],
        cooldown_seconds: int = 0,
        pricing=None,
    ) -> dict[str, Any]:
        """Create a paid order backed by encrypted administrator inventory.

        Manual inventory is reserved in the same transaction as the wallet
        debit and order creation.  The administrator later marks these rows
        delivered; a retry sees the existing idempotency key and cannot reserve
        or debit a second time.
        """
        chain, prices, markup_edges = await self._purchase_prices(session, agent_id, product, max_depth, pricing, quantity)
        unit_price = prices[agent_id]
        total_amount = unit_price * quantity
        inventory = list((await session.execute(
            select(ManualInventoryItem)
            .where(ManualInventoryItem.product_id == product.id, ManualInventoryItem.status == "in_stock")
            .order_by(ManualInventoryItem.id.asc())
            .limit(quantity)
            .with_for_update()
        )).scalars().all())
        if len(inventory) < quantity:
            raise CommerceError("MANUAL_INVENTORY_UNAVAILABLE", "手动商品库存不足，请联系管理员")
        claimed = await session.execute(update(ManualInventoryItem).where(
            ManualInventoryItem.id.in_([row.id for row in inventory]),
            ManualInventoryItem.status == "in_stock",
            ManualInventoryItem.order_item_id.is_(None),
        ).values(status="reserved", reserved_at=get_now()))
        if claimed.rowcount != quantity:
            raise CommerceError("MANUAL_INVENTORY_UNAVAILABLE", "手动商品库存已变化，请重新下单")
        purchase_ledger = await self._adjust_wallet(
            session, agent_id=agent_id, amount=-total_amount,
            ledger_type="purchase", idempotency_key=f"purchase:{agent_id}:{idempotency_key}",
            reference_type="agent_order", description="会员采购手动商品",
        )
        if cooldown_seconds:
            remaining = await self.purchase_cooldown_remaining(session, agent_id, cooldown_seconds, current_read=True)
            if remaining:
                raise PurchaseCooldownError(remaining)
        order = AgentOrder(
            agent_id=agent_id, idempotency_key=idempotency_key,
            request_fingerprint=fingerprint, status="paid", order_type="instant",
            fulfillment_status="manual_review", total_amount=total_amount, refunded_amount=0,
        )
        session.add(order)
        await session.flush()
        purchase_ledger.reference_id = str(order.id)
        acquisition_price = unit_price - sum(edge["unit_markup"] for edge in markup_edges)
        item = AgentOrderItem(
            order_id=order.id, product_id=product.id, quantity=quantity,
            standard_price_snapshot=int(product.standard_price),
            **(await self._price_snapshot(session, product, quantity, markup_edges, pricing)),
            acquisition_price_snapshot=int(acquisition_price),
            unit_price=unit_price, line_total=total_amount,
            markup_bps_snapshot=ceil_div(max(0, unit_price - acquisition_price) * BPS_DENOMINATOR, max(1, acquisition_price)) if unit_price > acquisition_price else 0,
            product_snapshot_json=json.dumps({"sku": product.sku, "name": product.name, "product_type": "manual", "delivery_type": product.delivery_type or "manual_text"}, ensure_ascii=False, separators=(",", ":")),
        )
        session.add(item)
        await session.flush()
        now = get_now()
        for row in inventory:
            row.status = "reserved"
            row.order_item_id = item.id
            row.reserved_at = now
        if pricing is None:
            buyer = chain[0]
            await self._increment_account_total(session, buyer, "total_consumption_amount", total_amount)
            await self._recompute_agent_level(session, buyer, source="purchase", reference_type="agent_order", reference_id=order.id)
            await self._settle_order_markups(session, order, item)
        await session.flush()
        return self._success(order=order, codes=[])

    @classmethod
    def _priced_fingerprint(cls, agent_id, product_id, quantity, pricing):
        base = cls._purchase_fingerprint(agent_id, product_id, quantity)
        if pricing is None:
            return base
        return hashlib.sha256(f"{base}:v3:{pricing['channel']}:{pricing['channel_id']}".encode()).hexdigest()

    async def _purchase_prices(self, session, agent_id, product, max_depth, pricing, quantity=1):
        if pricing is not None:
            from app.services.commission_budget import require_snapshot_budget
            require_snapshot_budget(pricing)
            return [await session.get(Account, agent_id)], {agent_id: pricing["unit_price"]}, pricing["edges"]
        chain = await self._load_billing_chain(session, agent_id, max_depth=max_depth)
        prices, edges = await self._quote_for_chain(session, chain, product)
        from app.services.commission_budget import require_budget
        total = int(prices[agent_id]) * int(quantity)
        parent = await session.get(Account, chain[0].billing_parent_id) if chain[0].billing_parent_id else None
        rate = await self._customer_referral_reward_bps(session)
        reward = (ceil_div(total * rate, BPS_DENOMINATOR) if parent and parent.role == "agent"
                  and parent.status == "active" and not parent.distribution_enabled else 0)
        require_budget(total, [int(edge["unit_markup"]) * int(quantity) for edge in edges] + [reward])
        return chain, prices, edges

    async def _purchase_once(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        product_id: int,
        quantity: int,
        idempotency_key: str,
        max_depth: Optional[int],
        cooldown_seconds: int = 0,
        use_pickup_price: bool = False,
        pricing=None,
    ) -> dict[str, Any]:
        fingerprint = self._priced_fingerprint(agent_id, product_id, quantity, pricing)
        existing = (await session.execute(
            select(AgentOrder).where(
                AgentOrder.agent_id == agent_id,
                AgentOrder.idempotency_key == idempotency_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            if existing.request_fingerprint != fingerprint:
                raise CommerceError(
                    "IDEMPOTENCY_CONFLICT", "相同幂等键对应的采购请求不同",
                )
            return self._success(
                order=existing,
                codes=await self._order_codes(session, existing.id),
                idempotent=True,
            )

        if cooldown_seconds:
            remaining = await self.purchase_cooldown_remaining(session, agent_id, cooldown_seconds)
            if remaining:
                raise PurchaseCooldownError(remaining)

        product = await session.scalar(select(CardProduct).where(
            CardProduct.id == product_id).with_for_update().execution_options(populate_existing=True))
        if product is None or product.status != "active":
            raise CommerceError("PRODUCT_NOT_FOUND", "卡产品不存在或不可用")
        try:
            fixed_expires_at = require_sale_open(product)
        except ValueError as exc:
            raise CommerceError("PRODUCT_EXPIRED", str(exc)) from exc
        if product_inventory_mode(product) == "manual":
            remaining = await manual_inventory_remaining(session, product)
            if quantity > int(remaining or 0):
                raise CommerceError("SELLABLE_INVENTORY_UNAVAILABLE", f"可售库存不足，当前剩余 {int(remaining or 0)} 件")
        from app.services.commerce_v3 import commerce_v3
        if pricing is None and await commerce_v3.uses_rules(session):
            pricing = await commerce_v3.price(session, agent_id, product, quantity, wholesale=use_pickup_price)
        if product.product_type == "manual":
            # Manual products sold instantly reserve administrator inventory
            # atomically with the wallet debit. Keep the legacy reservation
            # path available for explicitly configured reservation products.
            if str(getattr(product, "sale_mode", "instant") or "instant").lower() == "reservation":
                return await self._reserve_once(
                    session, agent_id=agent_id, product=product, quantity=quantity,
                    idempotency_key=idempotency_key, max_depth=max_depth, pricing=pricing, fingerprint=fingerprint,
                )
            return await self._purchase_manual_once(
                session, agent_id=agent_id, product=product, quantity=quantity,
                idempotency_key=idempotency_key, fingerprint=fingerprint,
                max_depth=max_depth, cooldown_seconds=cooldown_seconds, pricing=pricing,
            )
        delivery_mode = "json" if str(getattr(product, "delivery_mode", "invite") or "invite").lower() == "json" else "invite"
        from app.services.settings import settings_service
        if not await settings_service.is_delivery_mode_allowed(session, delivery_mode):
            raise CommerceError("DELIVERY_MODE_DISABLED", "当前系统暂不允许销售该交付方式")
        if product.sale_mode == "reservation":
            return await self._reserve_once(
                session, agent_id=agent_id, product=product, quantity=quantity,
                idempotency_key=idempotency_key, max_depth=max_depth, pricing=pricing, fingerprint=fingerprint,
            )
        if product.supply_mode != "instant":
            raise CommerceError(
                "INVENTORY_DELIVERY_UNAVAILABLE",
                "库存交付商品尚未配置可分配库存，不能即时生成卡密",
            )
        from app.services.multi_account_warranty import validate_product_policy, multi_account_warranty_service
        try:
            multi_policy = validate_product_policy(product)
        except ValueError as exc:
            raise CommerceError("INVALID_PRODUCT_POLICY", str(exc)) from exc
        chain, prices, markup_edges = await self._purchase_prices(session, agent_id, product, max_depth, pricing, quantity)
        unit_price = prices[agent_id]
        if pricing is None and use_pickup_price and getattr(product, "pickup_price", None) is not None:
            unit_price = min(unit_price, int(product.pickup_price))
        total_amount = unit_price * quantity

        purchase_ledger = await self._adjust_wallet(
            session,
            agent_id=agent_id,
            amount=-total_amount,
            ledger_type="purchase",
            idempotency_key=f"purchase:{agent_id}:{idempotency_key}",
            reference_type="agent_order",
            description="会员采购 Team 卡",
        )
        # The atomic wallet UPDATE serializes purchases. Recheck before creating
        # an order; rejection rolls back the debit and ledger in this transaction.
        if cooldown_seconds:
            remaining = await self.purchase_cooldown_remaining(session, agent_id, cooldown_seconds, current_read=True)
            if remaining:
                raise PurchaseCooldownError(remaining)
        order = AgentOrder(
            agent_id=agent_id,
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
            status="paid",
            total_amount=total_amount,
            refunded_amount=0,
        )
        session.add(order)
        await session.flush()
        purchase_ledger.reference_id = str(order.id)

        acquisition_price = unit_price - sum(edge["unit_markup"] for edge in markup_edges)
        markup_bps = ceil_div(max(0, unit_price - acquisition_price) * BPS_DENOMINATOR, max(1, acquisition_price)) if unit_price > acquisition_price else 0
        item = AgentOrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=quantity,
            standard_price_snapshot=int(product.standard_price),
            **(await self._price_snapshot(session, product, quantity, markup_edges, pricing)),
            acquisition_price_snapshot=int(acquisition_price),
            unit_price=unit_price,
            line_total=total_amount,
            markup_bps_snapshot=markup_bps,
            product_snapshot_json=json.dumps({
                "sku": product.sku,
                "name": product.name,
                "seat_type": product.seat_type or "standard",
                "has_warranty": bool(product.has_warranty),
                "warranty_hours": product.warranty_hours,
                "valid_hours_after_redeem": product.valid_hours_after_redeem,
                "seat_allocation_mode": product.seat_allocation_mode,
                **expiry_snapshot(product),
                "delivery_delay_minutes": product.delivery_delay_minutes,
                "delivery_mode": delivery_mode,
                "workspace_policy_json": product.workspace_policy_json,
                "inventory_min": int(product.inventory_min or 0),
                "inventory_target": int(product.inventory_target or 0),
                "inventory_max": int(product.inventory_max or 0),
                **(multi_policy or {"redemption_policy": "standard"}),
            }, ensure_ascii=False, separators=(",", ":")),
        )
        session.add(item)
        await session.flush()

        codes: list[str] = []
        first_redeem_days = product.first_redeem_days if product.first_redeem_days is not None else product.validity_days
        issued_at = get_now()
        try:
            require_sale_open(product, issued_at)
        except ValueError as exc:
            raise CommerceError("PRODUCT_EXPIRED", str(exc)) from exc
        delivery_delay_minutes = max(0, int(product.delivery_delay_minutes or 0))
        order_reserves_seat = str(product.seat_allocation_mode or "redeem") == "order"
        timer_starts_at = (
            issued_at + timedelta(minutes=delivery_delay_minutes)
            if order_reserves_seat else None
        )
        if order_reserves_seat and not (product.valid_hours_after_redeem or fixed_expires_at):
            raise CommerceError("INVALID_PRODUCT_LIFECYCLE", "下单占位商品必须配置卡密有效时长")
        absolute_expires_at = fixed_expires_at or (
            timer_starts_at + timedelta(hours=int(product.valid_hours_after_redeem))
            if order_reserves_seat else None
        )
        expires_at = absolute_expires_at or (
            issued_at + timedelta(days=int(first_redeem_days))
            if first_redeem_days is not None else None
        )
        for _ in range(quantity):
            for _attempt in range(20):
                code_value = self._generate_team_code()
                if code_value not in codes and (await session.execute(
                    select(RedemptionCode.id).where(RedemptionCode.code == code_value)
                )).scalar_one_or_none() is None:
                    break
            else:
                raise CommerceError("CODE_GENERATION_FAILED", "生成唯一 Team 卡失败")

            redemption_code = RedemptionCode(
                code=code_value,
                status="unused",
                expires_at=expires_at,
                # The card is delivered immediately.  This timestamp only
                # controls when the fixed seat-usage timer starts.
                available_at=timer_starts_at,
                absolute_expires_at=absolute_expires_at,
                has_warranty=bool(product.has_warranty),
                warranty_hours=product.warranty_hours,
                warranty_days=(ceil_div(product.warranty_hours, 24) if product.warranty_hours else 0),
                valid_hours_after_redeem=product.valid_hours_after_redeem,
                pool_type="normal",
                reusable_by_seat=False,
                product_id=product.id,
                created_by_agent_id=agent_id,
                seat_type=product.seat_type or "standard",
                delivery_mode_snapshot=delivery_mode,
                workspace_policy_json=product.workspace_policy_json,
            )
            if multi_policy:
                rule = {key: multi_policy[key] for key in (
                    "max_redemptions", "max_bindings", "warranty_start_mode", "warranty_duration_hours")}
                window = multi_policy["activation_window_hours"]
                redemption_code.created_at = issued_at
                multi_account_warranty_service.configure_card(
                    redemption_code, **rule, agent_purchase=True,
                    fixed_expires_at=fixed_expires_at,
                    activation_deadline=issued_at + timedelta(hours=window) if window is not None else None,
                )
                redemption_code.warranty_hours = multi_policy["warranty_duration_hours"]
                redemption_code.warranty_days = ceil_div(multi_policy["warranty_duration_hours"] or 0, 24)
                redemption_code.valid_hours_after_redeem = multi_policy["warranty_duration_hours"]
            apply_card_deadline(redemption_code, fixed_expires_at)
            session.add(redemption_code)
            await session.flush()
            allocation = AgentCodeAllocation(
                agent_id=agent_id,
                order_item_id=item.id,
                redemption_code_id=redemption_code.id,
                status="allocated",
                seat_type=product.seat_type or "standard",
            )
            session.add(allocation)
            await session.flush()
            # JSON products deliver a prebuilt credential asset.  They must
            # reserve JSON inventory only; reserving a Team seat first makes
            # a healthy JSON stock look unavailable when the Team pool is
            # full, producing a misleading "高级席位库存不足" error.
            if order_reserves_seat and delivery_mode != "json":
                try:
                    reservation = await seat_inventory_service.reserve_for_allocation(
                        session,
                        product_id=product.id,
                        agent_id=agent_id,
                        order_item_id=item.id,
                        allocation=allocation,
                        redemption_code=redemption_code,
                        warranty_required=bool(product.has_warranty),
                        seat_type=product.seat_type or "standard",
                        available_at=timer_starts_at,
                        expires_at=absolute_expires_at,
                    )
                    if multi_policy:
                        reserved_team = await session.get(Team, reservation.team_id)
                        if not reserved_team or not reserved_team.account_id:
                            raise SeatInventoryError("预留工作区缺少可靠上游身份")
                        session.add(WarrantyEvent(card_id=redemption_code.id, kind="order_seat_reserved",
                            detail_json=json.dumps({"reservation_id": reservation.id,
                                "team_id": reserved_team.id, "account_id": reserved_team.account_id,
                                "seat_type": redemption_code.seat_type}, separators=(",", ":"))))
                except SeatInventoryError as exc:
                    raise CommerceError("SEAT_INVENTORY_UNAVAILABLE", str(exc)) from exc
            if delivery_mode == "json":
                try:
                    await json_delivery_service.reserve_asset(
                        session,
                        redemption_code,
                        order_id=order.id,
                        product=product,
                        expires_at=expires_at,
                    )
                except JsonDeliveryError as exc:
                    raise CommerceError("JSON_INVENTORY_UNAVAILABLE", str(exc)) from exc
            codes.append(code_value)

        if pricing is None:
            buyer = chain[0]
            await self._increment_account_total(session, buyer, "total_consumption_amount", total_amount)
            await self._recompute_agent_level(session, buyer, source="purchase",
                reference_type="agent_order", reference_id=order.id)

        await self._settle_order_markups(session, order, item)

        await session.flush()
        try:
            require_sale_open(product)
        except ValueError as exc:
            raise CommerceError("PRODUCT_EXPIRED", str(exc)) from exc
        return self._success(order=order, codes=codes, idempotent=False)

    async def _complete_preorder(self, session, order, item, now):
        order.fulfillment_status = "fulfilled"
        order.fulfilled_at = now
        if json.loads(item.pricing_snapshot_json or "{}").get("version") == 3:
            await self._settle_order_markups(session, order, item)
            return
        buyer = await session.get(Account, order.agent_id)
        if buyer is not None:
            await self._increment_account_total(session, buyer, "total_consumption_amount", int(order.total_amount or 0))
            await self._recompute_agent_level(session, buyer, source="purchase", reference_type="agent_order", reference_id=order.id)
        snapshot = json.loads(item.product_snapshot_json or "{}")
        commission_plan = snapshot.get("commission_plan")
        if commission_plan is None:
            # Legacy reservations stored the buyer and acquisition price,
            # but not each edge. Never pay more than their locked margin.
            chain = await self._load_billing_chain(session, order.agent_id, max_depth=self.max_depth)
            commission_plan = ([{
                "from_agent_id": order.agent_id, "to_agent_id": chain[1].id,
                "amount": max(0, int(item.unit_price) - int(item.acquisition_price_snapshot or item.standard_price_snapshot)) * int(item.quantity),
            }] if len(chain) > 1 else [])
        from app.services.commission_budget import require_budget
        require_budget(int(item.line_total), [int(commission["amount"]) for commission in commission_plan])
        for commission in commission_plan:
            downstream_id = int(commission["from_agent_id"])
            upstream_id = int(commission["to_agent_id"])
            amount = int(commission["amount"])
            if amount <= 0:
                continue
            commission_key = f"order:{order.id}:commission:{downstream_id}:{upstream_id}"
            await self._adjust_wallet(
                session,
                agent_id=upstream_id,
                amount=amount,
                ledger_type="commission",
                idempotency_key=commission_key,
                reference_type="agent_order",
                reference_id=order.id,
                description="预约履约差价佣金",
            )
            session.add(AgentCommissionLedger(
                order_id=order.id,
                order_item_id=item.id,
                from_agent_id=downstream_id,
                to_agent_id=upstream_id,
                amount=amount,
                commission_type="commission",
                idempotency_key=commission_key,
            ))
        from app.services.commerce_v3 import commerce_v3
        await commerce_v3.settle_legacy_growth(session, order, item)
        await session.flush()

    async def fulfill_preorder(
        self,
        session: AsyncSession,
        *,
        order_id: int,
        allow_manual: bool = False,
        content: list[str] | None = None,
        admin_id: int | None = None,
    ) -> dict[str, Any]:
        """Fulfill one queued reservation when its resource is available."""
        try:
            async with _refund_transaction(session):
                order = (await session.execute(
                    select(AgentOrder)
                    .options(
                        selectinload(AgentOrder.items).selectinload(AgentOrderItem.product),
                        selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations),
                    )
                    .where(AgentOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()
                if order is None:
                    raise CommerceError("ORDER_NOT_FOUND", "预约订单不存在")
                if order.order_type != "reservation":
                    raise CommerceError("INVALID_PREORDER", "订单类型不是预约订单")
                if order.status != "paid":
                    raise CommerceError("ORDER_NOT_FULFILLABLE", "订单已取消或退款，不能发货")
                if order.fulfillment_status == "fulfilled":
                    return self._success(order=order, codes=await self._order_codes(session, order.id), idempotent=True)
                if order.fulfillment_status not in {"queued", "manual_review"}:
                    raise CommerceError("ORDER_NOT_FULFILLABLE", "订单当前不可发货")
                if str(getattr(order, "order_type", "instant") or "instant").lower() != "reservation":
                    raise CommerceError("INVALID_PREORDER", "订单类型不是预约订单")
                item = (order.items or [None])[0]
                product = getattr(item, "product", None)
                if item is None or product is None or len(order.items) != 1 or int(item.quantity or 0) <= 0:
                    raise CommerceError("INVALID_PREORDER", "预约订单商品明细缺失")
                if any(item.allocations for item in order.items or []):
                    raise CommerceError("FULFILLMENT_CONFLICT", "预约订单已有交付分配，需人工核对")
                snapshot = json.loads(item.product_snapshot_json or "{}")
                # Older orders also retain their saved durations, never a newly configured cutoff.
                product = SimpleNamespace(**{
                    **{column.key: getattr(product, column.key) for column in CardProduct.__table__.columns},
                    **{key: value for key, value in snapshot.items() if key in CardProduct.__table__.columns},
                })
                product.fixed_expires_at = parse_deadline(snapshot.get("fixed_expires_at"))
                if (not product.fixed_expires_at and product.redemption_policy == "multi_account"
                        and product.warranty_start_mode == "fixed"):
                    raise CommerceError("INVALID_PRODUCT_LIFECYCLE",
                        "旧预约订单缺少原始起算规则，不能套用商品的新到期时间，请恢复原商品规则后发货或取消退款")
                try:
                    fixed_expires_at = require_sale_open(product)
                except ValueError as exc:
                    raise CommerceError("PRODUCT_EXPIRED", "预约商品已到统一到期时间，不能发放过期卡密，可取消未发货订单退款") from exc
                if product.product_type == "manual":
                    if not allow_manual and (product.fulfillment_mode != "automatic" or product.fulfillment_trigger != "resource_ready"):
                        raise CommerceError("MANUAL_FULFILLMENT_REQUIRED", "请在订单中人工发货")
                    if content is not None and not allow_manual:
                        raise CommerceError("INVALID_DELIVERY", "自动发货只能分配库存")
                    from app.services.manual_inventory import deliver_inventory
                    await deliver_inventory(session, order, item, content=content, admin_id=admin_id)
                    await self._complete_preorder(session, order, item, get_now())
                    return self._success(order=order, codes=[], idempotent=False)
                if content is not None:
                    raise CommerceError("INVALID_DELIVERY", "Team 订单不接受手工交付内容")
                delivery_mode = str(product.delivery_mode or "invite").lower()
                delivery_type = str(getattr(product, "delivery_type", "cdk") or "cdk").lower()
                fulfillment_mode = str(product.fulfillment_mode or "automatic").lower()
                fulfillment_trigger = str(product.fulfillment_trigger or "resource_ready").lower()
                if product.product_type != "team" or delivery_mode != "invite" or delivery_type != "cdk" or (not allow_manual and (fulfillment_mode != "automatic" or fulfillment_trigger != "resource_ready")):
                    if fulfillment_mode == "manual" or fulfillment_trigger == "admin_release":
                        order.fulfillment_status = "manual_review"
                        await session.flush()
                    return self._failure(CommerceError("MANUAL_FULFILLMENT_REQUIRED", "该预约商品需要管理员人工发货或按计划履约"))

                from app.services.multi_account_warranty import validate_product_policy, multi_account_warranty_service
                try:
                    multi_policy = validate_product_policy(product)
                except ValueError as exc:
                    raise CommerceError("INVALID_PRODUCT_POLICY", str(exc)) from exc
                now = get_now()
                first_redeem_days = product.first_redeem_days if product.first_redeem_days is not None else product.validity_days
                delivery_delay_minutes = max(0, int(product.delivery_delay_minutes or 0))
                order_reserves_seat = str(product.seat_allocation_mode or "redeem") == "order"
                if order_reserves_seat and not (product.valid_hours_after_redeem or fixed_expires_at):
                    raise CommerceError("INVALID_PRODUCT_LIFECYCLE", "下单占位商品必须配置卡密有效时长")
                # Keep the production product policy: redeem-mode cards neither
                # reserve seats nor start their usage timer when issued.
                if not order_reserves_seat and not allow_manual:
                    scope_snapshot = json.loads(item.product_snapshot_json or "{}").get("workspace_policy_json")
                    inventory = await seat_inventory_service.overview(
                        session, team_ids=allowed_team_ids(workspace_policy_from_code(
                            RedemptionCode(workspace_policy_json=scope_snapshot))))
                    key = ("premium_warranty" if product.has_warranty else "premium") if product.seat_type == "premium" else ("warranty" if product.has_warranty else "normal")
                    if int(inventory.get("summary", {}).get(key, {}).get("sellable", 0)) <= 0:
                        raise CommerceError("SEAT_INVENTORY_UNAVAILABLE", "当前没有可兑换席位，预约继续等待补货")
                timer_starts_at = now + timedelta(minutes=delivery_delay_minutes) if order_reserves_seat else None
                absolute_expires_at = fixed_expires_at or (
                    timer_starts_at + timedelta(hours=int(product.valid_hours_after_redeem))
                    if order_reserves_seat else None
                )
                expires_at = absolute_expires_at or (now + timedelta(days=int(first_redeem_days)) if first_redeem_days is not None else None)
                codes: list[str] = []
                for _ in range(int(item.quantity or 0)):
                    for _attempt in range(20):
                        code_value = self._generate_team_code()
                        if code_value not in codes and (await session.execute(
                            select(RedemptionCode.id).where(RedemptionCode.code == code_value)
                        )).scalar_one_or_none() is None:
                            break
                    else:
                        raise CommerceError("CODE_GENERATION_FAILED", "生成唯一 Team 卡失败")
                    code = RedemptionCode(
                        created_at=now,
                        code=code_value,
                        status="unused",
                        expires_at=expires_at,
                        available_at=timer_starts_at,
                        absolute_expires_at=absolute_expires_at,
                        has_warranty=bool(product.has_warranty),
                        warranty_hours=product.warranty_hours,
                        warranty_days=(ceil_div(product.warranty_hours, 24) if product.warranty_hours else 0),
                        valid_hours_after_redeem=product.valid_hours_after_redeem,
                        pool_type="normal",
                        reusable_by_seat=False,
                        product_id=product.id,
                        created_by_agent_id=order.agent_id,
                        seat_type=product.seat_type or "standard",
                        delivery_mode_snapshot=delivery_mode,
                        workspace_policy_json=json.loads(item.product_snapshot_json or "{}").get("workspace_policy_json"),
                    )
                    if multi_policy:
                        rule = {key: multi_policy[key] for key in (
                            "max_redemptions", "max_bindings", "warranty_start_mode", "warranty_duration_hours")}
                        window = multi_policy["activation_window_hours"]
                        multi_account_warranty_service.configure_card(
                            code, **rule, agent_purchase=True,
                            fixed_expires_at=fixed_expires_at,
                            activation_deadline=now + timedelta(hours=window) if window is not None else None,
                        )
                        code.warranty_hours = multi_policy["warranty_duration_hours"]
                        code.warranty_days = ceil_div(multi_policy["warranty_duration_hours"] or 0, 24)
                        code.valid_hours_after_redeem = multi_policy["warranty_duration_hours"]
                    apply_card_deadline(code, fixed_expires_at)
                    session.add(code)
                    await session.flush()
                    allocation = AgentCodeAllocation(
                        agent_id=order.agent_id,
                        order_item_id=item.id,
                        redemption_code_id=code.id,
                        status="allocated",
                        seat_type=product.seat_type or "standard",
                    )
                    session.add(allocation)
                    await session.flush()
                    try:
                        if not order_reserves_seat:
                            codes.append(code_value)
                            continue
                        reservation = await seat_inventory_service.reserve_for_allocation(
                            session,
                            product_id=product.id,
                            agent_id=order.agent_id,
                            order_item_id=item.id,
                            allocation=allocation,
                            redemption_code=code,
                            warranty_required=bool(product.has_warranty),
                            seat_type=product.seat_type or "standard",
                            available_at=timer_starts_at,
                            expires_at=absolute_expires_at,
                        )
                        if multi_policy:
                            reserved_team = await session.get(Team, reservation.team_id)
                            if not reserved_team or not reserved_team.account_id:
                                raise SeatInventoryError("预留工作区缺少可靠上游身份")
                            session.add(WarrantyEvent(card_id=code.id, kind="order_seat_reserved",
                                detail_json=json.dumps({"reservation_id": reservation.id,
                                    "team_id": reserved_team.id, "account_id": reserved_team.account_id,
                                    "seat_type": code.seat_type}, separators=(",", ":"))))
                    except SeatInventoryError as exc:
                        raise CommerceError("SEAT_INVENTORY_UNAVAILABLE", str(exc)) from exc
                    codes.append(code_value)

                try:
                    require_sale_open(product)
                except ValueError as exc:
                    raise CommerceError("PRODUCT_EXPIRED", "预约商品已到统一到期时间，不能发放过期卡密，可取消未发货订单退款") from exc
                order.fulfillment_status = "fulfilled"
                order.fulfilled_at = now
                buyer = await session.get(Account, order.agent_id)
                if buyer is not None and json.loads(item.pricing_snapshot_json or "{}").get("version") != 3:
                    await self._increment_account_total(session, buyer, "total_consumption_amount", int(order.total_amount or 0))
                    await self._recompute_agent_level(session, buyer, source="purchase", reference_type="agent_order", reference_id=order.id)
                await self._settle_order_markups(session, order, item)
                await session.flush()
            return self._success(order=order, codes=codes, idempotent=False)
        except CommerceError as exc:
            await session.rollback()
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError("FULFILLMENT_CONFLICT", "预约履约冲突，请稍后重试"))

    async def fulfill_queued_preorders(self, session: AsyncSession, *, limit: int = 20) -> dict[str, int]:
        # Only the automatic Team/CDK path belongs to this worker. Manual
        # release and non-Team delivery stay visible for the administrator,
        # but must not consume the worker's bounded batch window.
        batch_limit = max(1, min(int(limit), 100))
        rows = (await session.execute(
            select(AgentOrder.id)
            .where(
                AgentOrder.status == "paid",
                AgentOrder.order_type == "reservation",
                AgentOrder.fulfillment_status.in_(("queued", "manual_review")),
                AgentOrder.items.any(AgentOrderItem.product.has(and_(
                    func.lower(func.coalesce(CardProduct.product_type, "team")) == "team",
                    func.lower(func.coalesce(CardProduct.fulfillment_mode, "automatic")) == "automatic",
                    func.lower(func.coalesce(CardProduct.fulfillment_trigger, "resource_ready")) == "resource_ready",
                    func.lower(func.coalesce(CardProduct.delivery_mode, "invite")) == "invite",
                    func.lower(func.coalesce(CardProduct.delivery_type, "cdk")) == "cdk",
                ))),
            )
            # A resource-starved order is retried with a fresh updated_at
            # below, so it moves behind older untouched orders next pass.
            .order_by(AgentOrder.updated_at.asc().nullslast(), AgentOrder.queue_seq.asc().nullslast(), AgentOrder.id.asc())
            .limit(batch_limit)
        )).scalars().all()
        await session.rollback()
        fulfilled = 0
        waiting = 0
        for order_id in rows:
            result = await self.fulfill_preorder(session, order_id=int(order_id))
            if result.get("success") and not result.get("idempotent"):
                fulfilled += 1
            else:
                waiting += 1
                # Do not let a temporarily unavailable seat occupy the head
                # of every future bounded scan. The conditional update avoids
                # touching a concurrent cancellation/fulfillment.
                async with session.begin():
                    await session.execute(
                        update(AgentOrder)
                        .where(
                            AgentOrder.id == int(order_id),
                            AgentOrder.status == "paid",
                            AgentOrder.fulfillment_status.in_(("queued", "manual_review")),
                        )
                        .values(updated_at=get_now())
                    )
        return {"scanned": len(rows), "fulfilled": fulfilled, "waiting": waiting}

    async def purchase_and_generate_codes(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        product_id: int,
        quantity: int,
        idempotency_key: str,
        max_depth: Optional[int] = None,
        cooldown_seconds: int = 0,
        quote_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically debit, generate codes, allocate, and distribute margins."""
        try:
            quantity = int(quantity)
            if quantity <= 0 or quantity > MAX_PURCHASE_QUANTITY:
                raise CommerceError(
                    "INVALID_QUANTITY",
                    f"采购数量必须在 1-{MAX_PURCHASE_QUANTITY} 之间",
                )
            key = str(idempotency_key or "").strip()
            if not key:
                raise CommerceError("INVALID_IDEMPOTENCY_KEY", "幂等键不能为空")
            async with _refund_transaction(session):
                from app.services.commerce_v3 import commerce_v3
                quote = None
                if await commerce_v3.uses_rules(session):
                    if not quote_id:
                        raise CommerceError("QUOTE_REQUIRED", "请先获取并确认最新报价")
                    quote = await commerce_v3.accept_quote(session, quote_id, agent_id, product_id, quantity)
                    if quote.order_id:
                        order = await session.get(AgentOrder, quote.order_id)
                        return self._success(order=order, codes=await self._order_codes(session, order.id), idempotent=True)
                    if not await commerce_v3.enabled(session):
                        raise CommerceError("COMMERCE_PAUSED", "新交易暂时关闭，已付订单仍按原规则处理")
                result = await self._purchase_once(
                    session,
                    agent_id=agent_id,
                    product_id=product_id,
                    quantity=quantity,
                    idempotency_key=key,
                    max_depth=max_depth,
                    cooldown_seconds=cooldown_seconds,
                    pricing=quote.snapshot if quote else None,
                )
                if quote:
                    quote.order_id = result["order"].id
                    await commerce_v3.event(session, agent_id, f"v3:order:{quote.order_id}:paid", "order_paid",
                        order_id=quote.order_id, amount=result["order"].total_amount)
            return result
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            # A concurrent identical request may have won the unique order key.
            try:
                async with session.begin():
                    existing = (await session.execute(
                        select(AgentOrder).where(
                            AgentOrder.agent_id == agent_id,
                            AgentOrder.idempotency_key == str(idempotency_key or "").strip(),
                        )
                    )).scalar_one_or_none()
                    fingerprint = self._purchase_fingerprint(
                        agent_id, product_id, int(quantity),
                    )
                    if existing is not None and existing.request_fingerprint == fingerprint:
                        codes = await self._order_codes(session, existing.id)
                        return self._success(
                            order=existing, codes=codes, idempotent=True,
                        )
            except Exception:
                await session.rollback()
            return self._failure(CommerceError(
                "IDEMPOTENCY_CONFLICT", "采购幂等键或兑换码分配冲突",
            ))

    async def _reverse_commission_amount(
        self,
        session: AsyncSession,
        *,
        commission: AgentCommissionLedger,
        amount: int,
        reversal_key: str,
        description: str,
    ) -> tuple[AgentCommissionLedger, int]:
        """Reverse part or all of one commission without a negative wallet.

        A commission may already have been spent by its recipient.  In that
        case, debit whatever cash is still available and put the remainder in
        ``frozen_amount`` as an explicit debt.  The commission reversal row is
        the durable idempotency marker; a retry cannot create another cash
        movement or add the debt a second time.
        """
        reversal_amount = int(amount or 0)
        if reversal_amount <= 0 or reversal_amount > int(commission.amount or 0):
            raise CommerceError("INVALID_COMMISSION", "佣金金额必须为正数")

        existing = (await session.execute(
            select(AgentCommissionLedger).where(
                AgentCommissionLedger.idempotency_key == reversal_key,
            )
        )).scalar_one_or_none()
        if existing is not None:
            if (
                existing.order_id != commission.order_id
                or existing.to_agent_id != commission.to_agent_id
                or existing.amount != -reversal_amount
                or existing.commission_type != "commission_reversal"
            ):
                raise CommerceError(
                    "IDEMPOTENCY_CONFLICT",
                    "相同幂等键已用于不同的佣金冲销",
                )
            return existing, 0

        wallet = await self._wallet_for_agent(session, commission.to_agent_id)
        available = max(0, int(wallet.balance or 0))
        cash_amount = min(available, reversal_amount)
        await self._adjust_wallet(
            session,
            agent_id=commission.to_agent_id,
            amount=-cash_amount,
            ledger_type="commission_reversal",
            idempotency_key=reversal_key,
            reference_type="agent_order",
            reference_id=commission.order_id,
            description=(
                description
                if cash_amount == reversal_amount
                else f"{description}（不足部分记入冻结债务）"
            ),
        )

        debt_amount = reversal_amount - cash_amount
        if debt_amount:
            updated = await session.execute(
                update(AgentWallet)
                .where(AgentWallet.id == wallet.id)
                .values(
                    frozen_amount=AgentWallet.frozen_amount + debt_amount,
                    version=AgentWallet.version + 1,
                    updated_at=get_now(),
                )
            )
            if updated.rowcount != 1:
                raise CommerceError("WALLET_UPDATE_FAILED", "冻结佣金债务失败")
            await session.refresh(wallet, attribute_names=["balance", "frozen_amount", "updated_at"])
            # Keep the debt visible in the immutable ledger without changing
            # spendable balance or fabricating a negative balance.
            await self._adjust_wallet(
                session,
                agent_id=commission.to_agent_id,
                amount=0,
                ledger_type="commission_debt",
                idempotency_key=f"{reversal_key}:debt",
                reference_type="agent_order",
                reference_id=commission.order_id,
                description=f"待补足佣金债务 {debt_amount} 分",
            )

        reversal = AgentCommissionLedger(
            order_id=commission.order_id,
            order_item_id=commission.order_item_id,
            from_agent_id=commission.from_agent_id,
            to_agent_id=commission.to_agent_id,
            amount=-reversal_amount,
            commission_type="commission_reversal",
            idempotency_key=reversal_key,
        )
        session.add(reversal)
        await session.flush()
        return reversal, debt_amount

    async def _reverse_commission(
        self,
        session: AsyncSession,
        *,
        commission: AgentCommissionLedger,
    ) -> tuple[AgentCommissionLedger, int]:
        return await self._reverse_commission_amount(
            session,
            commission=commission,
            amount=int(commission.amount or 0),
            reversal_key=f"{commission.idempotency_key}:reversal",
            description="订单退款佣金冲销",
        )

    async def admin_refund_order(
        self,
        session: AsyncSession,
        *,
        order_id: int,
    ) -> dict[str, Any]:
        codes = sorted(set((await session.execute(
            select(RedemptionCode.code)
            .join(
                AgentCodeAllocation,
                AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
            )
            .join(
                AgentOrderItem,
                AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            )
            .where(AgentOrderItem.order_id == int(order_id))
        )).scalars().all()))
        if not (session.new or session.dirty or session.deleted):
            await session.rollback()
        codes.append(f"__agent_order_refund__:{int(order_id)}")
        async with lock_code_lifecycles(codes):
            if not (session.new or session.dirty or session.deleted):
                await session.rollback()
            return await self._admin_refund_order_locked(
                session,
                order_id=order_id,
            )

    async def _admin_refund_order_locked(
        self,
        session: AsyncSession,
        *,
        order_id: int,
    ) -> dict[str, Any]:
        """Refund an order only while every allocation remains unredeemed."""
        try:
            async with _refund_transaction(session):
                order = (await session.execute(
                    select(AgentOrder)
                    .options(
                        selectinload(AgentOrder.items)
                        .selectinload(AgentOrderItem.allocations)
                        .selectinload(AgentCodeAllocation.redemption_code),
                        selectinload(AgentOrder.items)
                        .selectinload(AgentOrderItem.allocations)
                        .selectinload(AgentCodeAllocation.seat_reservation),
                    )
                    .where(AgentOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()
                if order is None:
                    raise CommerceError("ORDER_NOT_FOUND", "订单不存在")
                if order.status == "refunded":
                    return self._success(
                        order=order,
                        refunded_amount=order.refunded_amount,
                        debt_amount=0,
                        idempotent=True,
                    )
                v3_order = bool(order.items) and all(
                    json.loads(item.pricing_snapshot_json or "{}").get("version") == 3 for item in order.items)
                if order.status not in {"paid", "partially_refunded"}:
                    raise CommerceError("ORDER_NOT_REFUNDABLE", "订单状态不可退款")

                allocations = [
                    allocation
                    for item in order.items
                    for allocation in item.allocations
                ]
                if order.refunded_amount:
                    remaining = []
                    for allocation in allocations:
                        refunded = await session.scalar(select(WalletLedger.id).where(
                            WalletLedger.idempotency_key == f"order:{order.id}:allocation:{allocation.id}:refund",
                            WalletLedger.agent_id == order.agent_id, WalletLedger.ledger_type == "refund",
                        ))
                        if not refunded:
                            remaining.append(allocation)
                    allocations = remaining
                pending_reservation = (
                    order.order_type == "reservation"
                    and order.fulfillment_status in {"queued", "manual_review", "fulfilling"}
                    and not allocations
                )
                manual_delivered = bool(await session.scalar(select(ManualInventoryItem.id).where(
                    ManualInventoryItem.order_item_id.in_([i.id for i in order.items]),
                    ManualInventoryItem.status == "delivered").limit(1)))
                manual_pending = v3_order and bool(await session.scalar(select(ManualInventoryItem.id).where(
                    ManualInventoryItem.order_item_id.in_([i.id for i in order.items]),
                    ManualInventoryItem.status == "reserved").limit(1)))
                if not allocations and not pending_reservation and not manual_delivered and not manual_pending:
                    raise CommerceError("ORDER_NOT_REFUNDABLE", "订单没有可退款分配")
                for allocation in allocations:
                    code = allocation.redemption_code
                    await self._assert_multi_refund_allowed(session, allocation)
                    if (
                        allocation.status != "allocated"
                        or code is None
                        or code.status != "unused"
                        or code.used_at is not None
                        or code.redeeming_token is not None
                    ):
                        raise CommerceError(
                            "ALLOCATION_ALREADY_REDEEMED",
                            "订单包含已兑换或已失效的分配，不能退款",
                        )

                commissions = list((await session.execute(
                    select(AgentCommissionLedger).where(
                        AgentCommissionLedger.order_id == order.id,
                        AgentCommissionLedger.commission_type.in_(("commission", "referral_reward")),
                    )
                )).scalars().all())

                for allocation in allocations:
                    if allocation.redemption_code and allocation.redemption_code.delivery_mode_snapshot == "json":
                        await json_delivery_service.release_for_code(
                            session,
                            allocation.redemption_code.id,
                            reason="order_refunded",
                        )
                    reservation = allocation.seat_reservation
                    if reservation is not None:
                        released = await seat_inventory_service.release_reservation(
                            session,
                            reservation,
                            status="voided",
                            reason="order_refunded",
                        )
                        if not released:
                            raise CommerceError(
                                "ALLOCATION_REDEMPTION_IN_PROGRESS",
                                "订单卡正在兑换或状态已变化，请稍后重试",
                            )
                        continue

                    now = get_now()
                    allocation_result = await session.execute(
                        update(AgentCodeAllocation)
                        .where(
                            AgentCodeAllocation.id == allocation.id,
                            AgentCodeAllocation.status == "allocated",
                        )
                        .values(status="voided", voided_at=now)
                    )
                    code_result = await session.execute(
                        update(RedemptionCode)
                        .where(
                            RedemptionCode.id == allocation.redemption_code_id,
                            RedemptionCode.status == "unused",
                            RedemptionCode.used_at.is_(None),
                            RedemptionCode.redeeming_token.is_(None),
                        )
                        .values(status="destroyed")
                    )
                    if (
                        (allocation_result.rowcount or 0) != 1
                        or (code_result.rowcount or 0) != 1
                    ):
                        raise CommerceError(
                            "ALLOCATION_REDEMPTION_IN_PROGRESS",
                            "订单卡正在兑换或状态已变化，请稍后重试",
                        )
                    await self._disable_refunded_multi_card(session, allocation.redemption_code, "order_refunded")

                refund_ledger = await self._adjust_wallet(
                    session,
                    agent_id=order.agent_id,
                    amount=int(order.total_amount) - int(order.refunded_amount or 0),
                    ledger_type="refund",
                    idempotency_key=f"order:{order.id}:refund",
                    reference_type="agent_order",
                    reference_id=order.id,
                    description="会员订单退款",
                )

                debt_amount = 0
                for commission in commissions:
                    if commission.idempotency_key.startswith("v3:"):
                        continue
                    # Single-card refunds already reversed their own shares.
                    reversed_amount = int(await session.scalar(select(func.coalesce(
                        func.sum(AgentCommissionLedger.amount), 0)).where(
                        AgentCommissionLedger.order_id == order.id,
                        AgentCommissionLedger.commission_type == "commission_reversal",
                        AgentCommissionLedger.idempotency_key.startswith(
                            commission.idempotency_key + ":", autoescape=True),
                    )) or 0)
                    remaining_amount = int(commission.amount) + reversed_amount
                    if remaining_amount <= 0:
                        continue
                    _, commission_debt = await self._reverse_commission_amount(
                        session, commission=commission, amount=remaining_amount,
                        reversal_key=f"{commission.idempotency_key}:reversal",
                        description="订单剩余佣金冲销")
                    debt_amount += commission_debt
                from app.services.commerce_v3 import commerce_v3
                for item in order.items:
                    debt_amount += await commerce_v3.reverse(session, order, item,
                        event_key=f"v3:item:{item.id}:refund")

                from app.services.manual_inventory import release_manual_inventory
                await release_manual_inventory(session, order, refund=True)
                order.status = "refunded"
                order.refunded_amount = order.total_amount
                order.refunded_at = get_now()
                if pending_reservation or manual_pending:
                    order.fulfillment_status = "cancelled"
                    order.cancelled_at = order.refunded_at
                    order.cancel_reason = "admin_refund_before_fulfillment"
                await session.flush()
            return self._success(
                order=order,
                refunded_amount=refund_ledger.amount,
                debt_amount=debt_amount,
                idempotent=False,
            )
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError(
                "REFUND_CONFLICT", "退款幂等或佣金冲销冲突",
            ))
        except JsonDeliveryError as exc:
            await session.rollback()
            return self._failure(CommerceError("REFUND_CONFLICT", str(exc)))

    async def admin_cancel_order(
        self,
        session: AsyncSession,
        *,
        order_id: int,
        reason: str = "admin_cancelled",
    ) -> dict[str, Any]:
        """Cancel and refund a paid reservation before any delivery allocation."""
        try:
            async with _refund_transaction(session):
                order = (await session.execute(
                    select(AgentOrder)
                    .options(selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations))
                    .where(AgentOrder.id == int(order_id))
                    .with_for_update()
                )).scalar_one_or_none()
                if order is None:
                    raise CommerceError("ORDER_NOT_FOUND", "订单不存在")
                if order.status == "cancelled":
                    return self._success(order=order, refunded_amount=order.refunded_amount, idempotent=True)
                if order.status != "paid":
                    raise CommerceError("ORDER_NOT_CANCELABLE", "订单状态不可取消")
                pending = (
                    str(getattr(order, "order_type", "instant") or "instant").lower() == "reservation"
                    and str(getattr(order, "fulfillment_status", "") or "").lower()
                    in {"queued", "fulfilling", "manual_review"}
                )
                if not pending or any(item.allocations for item in order.items):
                    raise CommerceError("ORDER_NOT_CANCELABLE", "订单已开始发货，不能取消，请使用退款核验流程")

                refund_ledger = await self._adjust_wallet(
                    session,
                    agent_id=order.agent_id,
                    amount=order.total_amount,
                    ledger_type="refund",
                    idempotency_key=f"order:{order.id}:refund",
                    reference_type="agent_order",
                    reference_id=order.id,
                    description="取消未履约预约订单退款",
                )
                from app.services.manual_inventory import release_manual_inventory
                await release_manual_inventory(session, order)
                order.status = "cancelled"
                order.fulfillment_status = "cancelled"
                order.refunded_amount = order.total_amount
                order.refunded_at = get_now()
                order.cancelled_at = order.refunded_at
                order.cancel_reason = str(reason or "admin_cancelled")[:255]
                await session.flush()
            return self._success(
                order=order,
                refunded_amount=refund_ledger.amount,
                idempotent=False,
            )
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError("REFUND_CONFLICT", "取消退款幂等冲突"))

    async def cancel_preorder(
        self,
        session: AsyncSession,
        *,
        agent_id: int,
        order_id: int,
        reason: str = "agent_cancelled",
    ) -> dict[str, Any]:
        """Allow the owning agent to cancel an unfulfilled reservation once."""
        try:
            async with _refund_transaction(session):
                order = (await session.execute(
                    select(AgentOrder)
                    .options(selectinload(AgentOrder.items).selectinload(AgentOrderItem.allocations))
                    .where(AgentOrder.id == int(order_id), AgentOrder.agent_id == int(agent_id))
                    .with_for_update()
                )).scalar_one_or_none()
                if order is None:
                    raise CommerceError("ORDER_NOT_FOUND", "订单不存在")
                if order.status == "cancelled":
                    return self._success(order=order, refunded_amount=order.refunded_amount, idempotent=True)
                if order.status != "paid":
                    raise CommerceError("ORDER_NOT_CANCELLABLE", "订单状态不可取消")
                pending = (
                    str(getattr(order, "order_type", "instant") or "instant").lower() == "reservation"
                    and str(getattr(order, "fulfillment_status", "") or "").lower()
                    in {"queued", "fulfilling", "manual_review"}
                )
                if not pending or any(item.allocations for item in order.items):
                    raise CommerceError("ORDER_NOT_CANCELLABLE", "订单已开始履约，不能取消")
                await self._adjust_wallet(
                    session,
                    agent_id=agent_id,
                    amount=int(order.total_amount or 0),
                    ledger_type="refund",
                    idempotency_key=f"order:{order.id}:refund",
                    reference_type="agent_order",
                    reference_id=order.id,
                    description="会员取消未履约预约订单退款",
                )
                now = get_now()
                from app.services.manual_inventory import release_manual_inventory
                await release_manual_inventory(session, order)
                order.status = "cancelled"
                order.fulfillment_status = "cancelled"
                order.refunded_amount = int(order.total_amount or 0)
                order.refunded_at = now
                order.cancelled_at = now
                order.cancel_reason = str(reason or "agent_cancelled")[:255]
                await session.flush()
            return self._success(order=order, refunded_amount=order.refunded_amount, idempotent=False)
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError("REFUND_CONFLICT", "退款流水冲突，请稍后重试"))

    async def _assert_force_releasable(self, session, allocation):
        """强制退款前的保守校验：只允许"从未真正兑换"的被占用卡。

        存在任何在途质保任务、有效成员绑定、成员守卫、有效使用记录，
        或已产生兑换次数时一律拒绝；这些情况必须走正常销毁/售后流程。
        """
        card = allocation.redemption_code
        if card is None:
            raise CommerceError("ALLOCATION_NOT_FOUND", "订单卡密不存在")
        await session.refresh(card)
        if card.used_at is not None or int(card.used_redemptions or 0) > 0:
            raise CommerceError("ALLOCATION_ALREADY_REDEEMED", "该卡密已兑换或已使用，不能强制退款")
        if card.status not in ("unused",):
            raise CommerceError("ALLOCATION_ALREADY_REDEEMED", "该卡密状态不允许强制退款")
        if card.redeeming_token is not None or int(card.reserved_redemptions or 0) > 0:
            raise CommerceError("ALLOCATION_REDEMPTION_IN_PROGRESS", "该卡密仍在兑换预占中，请先取消在途任务")
        if card.redemption_policy == "multi_account":
            from app.services.multi_account_warranty import LIVE_BINDINGS, OPEN_OPERATIONS
            from app.models import WarrantyMemberGuard, WarrantyOperation, WarrantySeatHold, WarrantyBinding
            operation_ids = select(WarrantyOperation.id).where(WarrantyOperation.card_id == card.id)
            checks = (
                select(WarrantyOperation.id).where(WarrantyOperation.card_id == card.id,
                    WarrantyOperation.status.in_(OPEN_OPERATIONS)),
                select(WarrantyBinding.id).where(WarrantyBinding.card_id == card.id,
                    WarrantyBinding.state.in_(LIVE_BINDINGS)),
                select(WarrantySeatHold.id).where(WarrantySeatHold.operation_id.in_(operation_ids),
                    WarrantySeatHold.state.in_(("reserved", "transfer", "order_reserved"))),
                select(WarrantyMemberGuard.key).where(WarrantyMemberGuard.owner.in_(operation_ids),
                    WarrantyMemberGuard.phase != "idle"),
                select(RedemptionRecord.id).where(RedemptionRecord.code == card.code),
            )
        else:
            checks = (select(RedemptionRecord.id).where(RedemptionRecord.code == card.code),)
        for query in checks:
            if await session.scalar(query.limit(1)):
                raise CommerceError(
                    "ALLOCATION_REDEMPTION_IN_PROGRESS",
                    "多账号卡有在途任务、成员授权或历史权益，不能强制退款",
                )

    async def admin_refund_allocation(
        self,
        session: AsyncSession,
        *,
        order_id: int,
        allocation_id: int,
        force: bool = False,
        requesting_agent_id: int | None = None,
    ) -> dict[str, Any]:
        code = (await session.execute(
            select(RedemptionCode.code)
            .join(
                AgentCodeAllocation,
                AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
            )
            .join(
                AgentOrderItem,
                AgentOrderItem.id == AgentCodeAllocation.order_item_id,
            )
            .where(
                AgentCodeAllocation.id == int(allocation_id),
                AgentOrderItem.order_id == int(order_id),
            )
        )).scalar_one_or_none()
        if not (session.new or session.dirty or session.deleted):
            await session.rollback()
        lock_keys = [f"__agent_order_refund__:{int(order_id)}"]
        if code:
            lock_keys.append(code)
        async with lock_code_lifecycles(lock_keys):
            if not (session.new or session.dirty or session.deleted):
                await session.rollback()
            return await self._admin_refund_allocation_locked(
                session,
                order_id=order_id,
                allocation_id=allocation_id,
                force=force,
                requesting_agent_id=requesting_agent_id,
            )

    async def self_refund_reason(self, session, allocation, order, account):
        """Conservative eligibility, also rechecked inside the refund transaction."""
        if not account or account.role != "agent" or account.status != "active" or not account.distribution_enabled:
            return "仅已授权代理可自助退款"
        if order.agent_id != account.id or allocation.agent_id != account.id:
            return "只能退款本人购买的卡密"
        card = allocation.redemption_code
        if (order.status != "paid" or allocation.status != "allocated" or card is None or card.status != "unused"
                or allocation.redeemed_at is not None or card.used_at is not None or card.used_by_email or card.used_team_id
                or int(card.used_redemptions or 0) or card.redeeming_token or card.redeeming_at
                or int(card.reserved_redemptions or 0) or card.warranty_state not in ("inactive", "active")):
            return "卡密已使用、失效或正在处理，请联系管理员退款"
        now = get_now()
        deadlines = (card.expires_at, card.absolute_expires_at, card.valid_until_at, card.warranty_deadline,
                     card.activation_deadline if card.warranty_started_at is None else None)
        if any(deadline and deadline <= now for deadline in deadlines):
            return "卡密已到期，请联系管理员退款"
        from app.models import CredentialDeliveryRecord
        checks = (
            select(RedemptionRecord.id).where(RedemptionRecord.code == card.code),
            select(WarrantyBinding.id).where(WarrantyBinding.card_id == card.id),
            select(CredentialDeliveryRecord.id).where(CredentialDeliveryRecord.redemption_code_id == card.id),
            select(RedemptionQueueJob.id).where(RedemptionQueueJob.redemption_code_id == card.id,
                RedemptionQueueJob.status.in_(("queued", "processing", "needs_review"))),
        )
        if any([await session.scalar(check.limit(1)) for check in checks]):
            return "卡密存在使用记录或在途任务，请联系管理员退款"
        try:
            await self._assert_multi_refund_allowed(session, allocation)
        except CommerceError:
            return "卡密权益或席位状态需核对，请联系管理员退款"
        reservation = allocation.seat_reservation
        if reservation is not None and reservation.status != "reserved":
            return "席位预留状态异常，请联系管理员退款"
        return None

    async def agent_refund_allocation(self, session, *, agent_id, order_id, allocation_id):
        return await self.admin_refund_allocation(session, order_id=order_id, allocation_id=allocation_id,
                                                  requesting_agent_id=int(agent_id))

    async def _assert_multi_refund_allowed(self, session, allocation, *, allow_closed_unredeemed=False):
        card = allocation.redemption_code
        if card is None or card.redemption_policy != "multi_account":
            return
        await session.refresh(card)
        # Even the legacy safe-destruction override must not refund a consumed
        # multi-account entitlement or erase its original purchase history.
        closed_unused = bool(allow_closed_unredeemed
            and allocation.status == "expired_unredeemed"
            and card.status == card.warranty_state == "destroyed")
        if ((not closed_unused and (allocation.status != "allocated" or card.status != "unused"
                or card.warranty_state not in ("inactive", "active")))
                or card.used_at is not None or card.used_redemptions != 0):
            raise CommerceError("ALLOCATION_ALREADY_REDEEMED", "多账号卡已成功兑换或已终止，不能退款")
        from app.services.multi_account_warranty import OPEN_OPERATIONS, LIVE_BINDINGS
        operation_ids = select(WarrantyOperation.id).where(WarrantyOperation.card_id == card.id)
        queries = (
            select(WarrantyOperation.id).where(WarrantyOperation.card_id == card.id, WarrantyOperation.status.in_(OPEN_OPERATIONS)),
            select(WarrantyBinding.id).where(WarrantyBinding.card_id == card.id, WarrantyBinding.state.in_(LIVE_BINDINGS)),
            select(WarrantySeatHold.id).where(WarrantySeatHold.operation_id.in_(operation_ids), WarrantySeatHold.state.in_(("reserved", "transfer", "order_reserved"))),
            select(WarrantyMemberGuard.key).where(WarrantyMemberGuard.owner.in_(operation_ids), WarrantyMemberGuard.phase != "idle"),
            select(RedemptionRecord.id).where(RedemptionRecord.code == card.code),
            select(RedemptionQueueJob.id).where(RedemptionQueueJob.redemption_code_id == card.id,
                RedemptionQueueJob.status.in_(("queued", "processing", "needs_review"))),
        )
        if allocation.seat_reservation is not None:
            from fastapi import HTTPException
            from app.services.multi_account_warranty import multi_account_warranty_service
            try:
                await multi_account_warranty_service._agent_allocation(session, card, require_active=not closed_unused)
            except HTTPException as exc:
                raise CommerceError("ALLOCATION_REDEMPTION_IN_PROGRESS", "多账号卡的订单预留归属需核对") from exc
            # The warranty closer uses this state for unused order-seat holds.
            allowed_reservation_states = ("expired", "released", "voided", "expired_unredeemed") if closed_unused else ("reserved",)
            if allocation.seat_reservation.status not in allowed_reservation_states:
                raise CommerceError("ALLOCATION_ALREADY_REDEEMED", "多账号卡的订单预留已使用或结束")
        if card.reserved_redemptions or card.redeeming_token:
            raise CommerceError("ALLOCATION_REDEMPTION_IN_PROGRESS", "多账号卡仍有兑换预占，须先取消未执行任务或完成结果核查")
        for query in queries:
            if await session.scalar(query.limit(1)):
                raise CommerceError("ALLOCATION_REDEMPTION_IN_PROGRESS", "多账号卡有在途任务、成员授权或历史权益，不能退款")

    async def _disable_refunded_multi_card(self, session, card, reason):
        if card is None or card.redemption_policy != "multi_account":
            return
        card.status = card.warranty_state = "destroyed"
        card.warranty_version += 1
        card.warranty_closed_at = get_now()
        card.warranty_close_reason = reason
        session.add(WarrantyEvent(card_id=card.id, kind="refunded_without_redemption",
            detail_json=json.dumps({"reason": reason}, separators=(",", ":"))))

    async def _admin_refund_allocation_locked(
        self,
        session: AsyncSession,
        *,
        order_id: int,
        allocation_id: int,
        allow_destroyed_redeemed: bool = False,
        allow_closed_unredeemed: bool = False,
        force: bool = False,
        requesting_agent_id: int | None = None,
    ) -> dict[str, Any]:
        """Refund one allocation; redeemed cards require prior safe destruction."""
        try:
            async with _refund_transaction(session):
                allocation = (await session.execute(
                    select(AgentCodeAllocation)
                    .options(
                        selectinload(AgentCodeAllocation.order_item),
                        selectinload(AgentCodeAllocation.redemption_code),
                        selectinload(AgentCodeAllocation.seat_reservation),
                    )
                    .join(
                        AgentOrderItem,
                        AgentOrderItem.id == AgentCodeAllocation.order_item_id,
                    )
                    .where(
                        AgentCodeAllocation.id == int(allocation_id),
                        AgentOrderItem.order_id == int(order_id),
                    )
                    .with_for_update()
                )).scalar_one_or_none()
                if allocation is None:
                    raise CommerceError("ALLOCATION_NOT_FOUND", "订单卡密不存在")

                item = allocation.order_item
                order = (await session.execute(
                    select(AgentOrder)
                    .where(AgentOrder.id == int(order_id))
                    .with_for_update()
                )).scalar_one_or_none()
                if order is None:
                    raise CommerceError("ORDER_NOT_FOUND", "订单不存在")
                requester = None
                if requesting_agent_id is not None:
                    requester = await session.scalar(select(Account).where(Account.id == requesting_agent_id).with_for_update())
                    if order.agent_id != requesting_agent_id or allocation.agent_id != requesting_agent_id:
                        raise CommerceError("ALLOCATION_NOT_FOUND", "订单卡密不存在")
                    if not requester or requester.role != "agent" or requester.status != "active" or not requester.distribution_enabled:
                        raise CommerceError("SELF_REFUND_FORBIDDEN", "仅已授权代理可自助退款")

                code_row = allocation.redemption_code
                unit_price = int(item.unit_price or 0)
                refund_key = (
                    f"order:{order.id}:allocation:{allocation.id}:refund"
                )
                existing_refund = (await session.execute(
                    select(WalletLedger).where(
                        WalletLedger.idempotency_key == refund_key,
                    )
                )).scalar_one_or_none()
                if existing_refund is not None:
                    if (
                        existing_refund.agent_id != order.agent_id
                        or existing_refund.amount != unit_price
                        or existing_refund.ledger_type != "refund"
                        or allocation.status != "voided"
                        or code_row is None
                        or code_row.status != "destroyed"
                    ):
                        raise CommerceError(
                            "REFUND_CONFLICT",
                            "单卡退款流水与卡密状态不一致",
                        )
                    return self._success(
                        order=order,
                        allocation_id=allocation.id,
                        code=code_row.code,
                        refunded_amount=existing_refund.amount,
                        total_refunded_amount=int(order.refunded_amount or 0),
                        debt_amount=0,
                        idempotent=True,
                    )

                if order.status != "paid":
                    raise CommerceError("ORDER_NOT_REFUNDABLE", "订单状态不可退款")
                if requesting_agent_id is not None:
                    reason = await self.self_refund_reason(session, allocation, order, requester)
                    if reason:
                        raise CommerceError("SELF_REFUND_NOT_ALLOWED", reason)
                if not force:
                    if not allow_destroyed_redeemed:
                        await self._assert_multi_refund_allowed(
                            session, allocation, allow_closed_unredeemed=allow_closed_unredeemed)
                    unredeemed_allocation = bool(
                        allocation.status == "allocated"
                        and code_row is not None
                        and code_row.status == "unused"
                        and code_row.used_at is None
                        and code_row.redeeming_token is None
                    )
                else:
                    # 强制退款：仅允许用于"被订单预留锁定、但从未真正兑换"的卡。
                    # 已兑换/已使用/有有效使用记录的卡绝不因 force 放行。
                    await self._assert_force_releasable(session, allocation)
                    unredeemed_allocation = bool(
                        allocation.status == "allocated"
                        and code_row is not None
                        and code_row.status == "unused"
                        and code_row.used_at is None
                        and code_row.used_redemptions == 0
                        and code_row.redeeming_token is None
                    )
                    if not unredeemed_allocation:
                        raise CommerceError(
                            "ALLOCATION_ALREADY_REDEEMED",
                            "该卡密已兑换或已使用，不能强制退款",
                        )
                active_record_exists = False
                if code_row is not None:
                    active_record_exists = bool(await session.scalar(
                        select(RedemptionRecord.id).where(
                            RedemptionRecord.code == code_row.code,
                            RedemptionRecord.status == "active",
                        ).limit(1)
                    ))
                safely_destroyed_redeemed = bool(
                    allow_destroyed_redeemed
                    and allocation.status in {"redeemed", "expired_redeemed"}
                    and code_row is not None
                    and code_row.status == "destroyed"
                    and code_row.redeeming_token is None
                    and not active_record_exists
                )
                safely_closed_unredeemed = bool(
                    allow_closed_unredeemed and not force and not allow_destroyed_redeemed
                    and code_row is not None and code_row.redemption_policy == "multi_account"
                    and allocation.status == "expired_unredeemed"
                    and code_row.status == code_row.warranty_state == "destroyed"
                    and not active_record_exists
                )
                if not unredeemed_allocation and not safely_destroyed_redeemed and not safely_closed_unredeemed:
                    raise CommerceError(
                        "ALLOCATION_ALREADY_REDEEMED",
                        "该卡密已兑换、已失效或正在兑换，必须先安全销毁后才能单独退款",
                    )

                reservation = allocation.seat_reservation
                if code_row is not None and code_row.delivery_mode_snapshot == "json":
                    await json_delivery_service.release_for_code(
                        session,
                        code_row.id,
                        reason="allocation_refunded",
                    )
                if safely_destroyed_redeemed or safely_closed_unredeemed:
                    now = get_now()
                    allocation.status = "voided"
                    allocation.voided_at = now
                    if reservation is not None:
                        reservation.status = "voided"
                        reservation.released_at = now
                        reservation.release_reason = "redeemed_allocation_refunded"
                elif reservation is not None:
                    released = await seat_inventory_service.release_reservation(
                        session,
                        reservation,
                        status="voided",
                        reason="allocation_refunded",
                        force=force,
                    )
                    if not released:
                        raise CommerceError(
                            "ALLOCATION_REDEMPTION_IN_PROGRESS",
                            "该卡密正在兑换或状态已变化，请稍后重试",
                        )
                else:
                    now = get_now()
                    allocation_result = await session.execute(
                        update(AgentCodeAllocation)
                        .where(
                            AgentCodeAllocation.id == allocation.id,
                            AgentCodeAllocation.status == "allocated",
                        )
                        .values(status="voided", voided_at=now)
                    )
                    code_result = await session.execute(
                        update(RedemptionCode)
                        .where(
                            RedemptionCode.id == allocation.redemption_code_id,
                            RedemptionCode.status == "unused",
                            RedemptionCode.used_at.is_(None),
                            RedemptionCode.redeeming_token.is_(None),
                        )
                        .values(status="destroyed")
                    )
                    if (
                        (allocation_result.rowcount or 0) != 1
                        or (code_result.rowcount or 0) != 1
                    ):
                        raise CommerceError(
                            "ALLOCATION_REDEMPTION_IN_PROGRESS",
                            "该卡密正在兑换或状态已变化，请稍后重试",
                        )

                await self._disable_refunded_multi_card(session, code_row, "allocation_refunded")

                refund_ledger = await self._adjust_wallet(
                    session,
                    agent_id=order.agent_id,
                    amount=unit_price,
                    ledger_type="refund",
                    idempotency_key=refund_key,
                    reference_type="agent_order",
                    reference_id=order.id,
                    description=f"会员订单单卡退款：{short_redemption_code(code_row.code)}",
                )

                debt_amount = 0
                commissions = list((await session.execute(
                    select(AgentCommissionLedger).where(
                        AgentCommissionLedger.order_id == order.id,
                        AgentCommissionLedger.order_item_id == item.id,
                        AgentCommissionLedger.commission_type.in_(("commission", "referral_reward")),
                    )
                )).scalars().all())
                quantity = int(item.quantity or 0)
                if quantity <= 0:
                    raise CommerceError("INVALID_ORDER_ITEM", "订单商品数量异常")
                allocation_ids = list((await session.scalars(select(AgentCodeAllocation.id).where(
                    AgentCodeAllocation.order_item_id == item.id,
                ).order_by(AgentCodeAllocation.id))).all())
                allocation_position = allocation_ids.index(allocation.id)
                for commission in commissions:
                    if commission.idempotency_key.startswith("v3:"):
                        continue
                    commission_amount = int(commission.amount or 0)
                    # Split integer-cent remainders deterministically, so each
                    # card can refund independently and the full order still
                    # reverses exactly the original commission.
                    per_card, remainder = divmod(commission_amount, quantity)
                    reversal_amount = per_card + (1 if allocation_position < remainder else 0)
                    if not reversal_amount:
                        continue
                    _, commission_debt = await self._reverse_commission_amount(
                        session,
                        commission=commission,
                        amount=reversal_amount,
                        reversal_key=(
                            f"{commission.idempotency_key}:allocation:"
                            f"{allocation.id}:reversal"
                        ),
                        description="单卡退款佣金冲销",
                    )
                    debt_amount += commission_debt

                from app.services.commerce_v3 import commerce_v3
                debt_amount += await commerce_v3.reverse(session, order, item,
                    event_key=f"v3:allocation:{allocation.id}:refund", position=allocation_position)
                new_refunded_amount = int(order.refunded_amount or 0) + unit_price
                if new_refunded_amount > int(order.total_amount or 0):
                    raise CommerceError("REFUND_CONFLICT", "订单累计退款金额异常")
                order.refunded_amount = new_refunded_amount
                order.refunded_at = get_now()
                if new_refunded_amount == int(order.total_amount or 0):
                    order.status = "refunded"
                await session.flush()

            return self._success(
                order=order,
                allocation_id=allocation.id,
                code=code_row.code,
                refunded_amount=refund_ledger.amount,
                total_refunded_amount=int(order.refunded_amount or 0),
                debt_amount=debt_amount,
                idempotent=False,
            )
        except CommerceError as exc:
            return self._failure(exc)
        except IntegrityError:
            await session.rollback()
            return self._failure(CommerceError(
                "REFUND_CONFLICT", "单卡退款幂等或佣金冲销冲突",
            ))
        except JsonDeliveryError as exc:
            await session.rollback()
            return self._failure(CommerceError("REFUND_CONFLICT", str(exc)))


agent_commerce_service = AgentCommerceService(
    settings.effective_encryption_key,
    max_depth=settings.agent_referral_max_depth,
)
