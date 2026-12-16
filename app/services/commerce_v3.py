"""Versioned retail pricing, scoped distribution and transactional financial events."""
from datetime import timedelta
import hashlib
import json
import logging
import uuid

from sqlalchemy import and_, func, or_, select

from app.models import (
    Account, AgentCommissionLedger, AgentLevel, AgentLevelHistory, AgentOrder,
    AgentOrderItem, AgentWallet, CardProduct, CommerceBenefit, CommerceEvent, CommerceMembership,
    CommerceQuote, DistributionGrant, QualifiedConsumption, Setting,
)
from app.utils.time_utils import get_now
from app.services.product_expiry import expiry_snapshot
from app.services.commission_budget import require_budget, require_snapshot_budget

logger = logging.getLogger(__name__)


def rounded(amount, bps):
    return (int(amount) * int(bps) + 5000) // 10000


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def error(code, message):
    from app.services.agent_commerce import CommerceError
    return CommerceError(code, message)


def validate_metadata(metadata):
    if not isinstance(metadata, dict):
        raise ValueError("商品结算规则必须是对象")
    for key, maximum in (("settlement_delay_hours", 2160), ("referral_reward_bps", 10000),
                         ("pickup_discount_bps", 10000)):
        if key in metadata and (type(metadata[key]) is not int or not 0 <= metadata[key] <= maximum):
            raise ValueError(f"{key} 必须是 0 到 {maximum} 的整数")
    for key in ("qualify_consumption", "referral_enabled"):
        if key in metadata and type(metadata[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值")
    return metadata


class CommerceV3:
    async def enabled(self, db):
        return await db.scalar(select(Setting.value).where(Setting.key == "commerce_v3_enabled")) == "true"

    async def uses_rules(self, db):
        return await self.enabled(db) or await db.scalar(select(Setting.value).where(
            Setting.key == "commerce_v3_activated")) == "true"

    async def event(self, db, account_id, key, kind, **payload):
        if not await db.scalar(select(CommerceEvent.id).where(CommerceEvent.event_key == key)):
            db.add(CommerceEvent(account_id=account_id, event_key=key, kind=kind, payload=payload))
            await db.flush()

    async def member(self, db, account, *, create=True):
        member = await db.get(CommerceMembership, account.id)
        if member is None and create:
            member = CommerceMembership(account_id=account.id, qualified_amount=0, version=1)
            db.add(member)
            await db.flush()
        return member

    async def rank(self, db, account):
        member = await self.member(db, account, create=False)
        amount = int(member.qualified_amount or 0) if member else 0
        levels = list((await db.scalars(select(AgentLevel).where(AgentLevel.enabled.is_(True)))).all())
        automatic = max((int(x.rank) for x in levels if amount >= int(x.consumption_threshold or 0)), default=0)
        now = get_now()
        manual_valid = account.manual_level is not None and (member is None or member.manual_until is None or member.manual_until > now)
        effective = int(account.manual_level) if manual_valid else automatic
        return {"rank": effective, "automatic_rank": automatic, "qualified_amount": amount,
                "manual": manual_valid,
                "version": member.version if member else 0,
                "grace_until": member.grace_until.isoformat() if member and member.grace_until else None,
                "review_required": bool(member.review_required) if member else False}

    async def recompute(self, db, account, source, reference_id=None):
        result = await self.rank(db, account)
        previous = int(account.current_level_rank or 0)
        if previous != result["rank"]:
            account.current_level_rank = result["rank"]
            db.add(AgentLevelHistory(agent_id=account.id, previous_rank=previous, new_rank=result["rank"],
                source=source, reference_type="commerce_v3", reference_id=str(reference_id or "")))
        return result["rank"]

    async def grant_path(self, db, account_id, product_id=None):
        grant = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == account_id))
        if grant is None:
            raise error("DISTRIBUTION_NOT_AUTHORIZED", "销售渠道不存在或尚未授权")
        if grant.parent_id is not None:
            raise error("PLATFORM_GRANT_REQUIRED", "历史下级分销须由平台确认归属，不能继续转授权")
        owner = await db.get(Account, grant.account_id)
        if not grant.active or not owner or owner.role != "agent" or owner.status != "active" or not owner.distribution_enabled:
            raise error("DISTRIBUTION_REVOKED", "该销售渠道的分销授权已失效")
        if grant.expires_at and grant.expires_at <= get_now():
            raise error("DISTRIBUTION_EXPIRED", "分销授权已到期")
        if product_id is not None and grant.product_ids is not None and product_id not in grant.product_ids:
            raise error("PRODUCT_NOT_AUTHORIZED", "该渠道未获此商品的销售授权")
        return [grant]

    async def configure_grant(self, db, actor, target, *, active=True, can_delegate=False,
                              product_ids=None, max_markup_bps=0, expires_at=None, expected_version=None):
        if not actor or actor.status != "active":
            raise error("INVALID_ACTOR", "操作账号不可用")
        if actor.role != "super_admin":
            raise error("PLATFORM_ADMIN_REQUIRED", "只有平台管理员可以授予或撤销分销资格")
        if can_delegate:
            raise error("DELEGATION_DISABLED", "分销转授权已取消，分销资格仅由平台授予")
        if not target or target.role != "agent" or (active and target.status != "active"):
            raise error("INVALID_DISTRIBUTOR", "目标会员不存在或未启用")
        existing = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == target.id))
        if expected_version is not None and expected_version != (existing.version if existing else 0):
            raise error("GRANT_CHANGED", "授权已被修改，请刷新后重试")
        previous_parent_id = existing.parent_id if existing else None
        previous_billing_parent_id = target.billing_parent_id
        if type(max_markup_bps) is not int or not 0 <= max_markup_bps <= 1000000:
            raise error("INVALID_MARKUP_CAP", "加价上限无效")
        if product_ids is not None:
            found = set((await db.scalars(select(CardProduct.id).where(CardProduct.id.in_(product_ids)))).all())
            if found != set(product_ids):
                raise error("PRODUCT_NOT_FOUND", "授权商品不存在")
        if expires_at is not None and expires_at <= get_now() and active:
            raise error("INVALID_EXPIRY", "授权有效期必须晚于当前时间")
        if existing is None:
            existing = DistributionGrant(account_id=target.id, version=0)
            db.add(existing)
        existing.parent_id = None
        existing.granted_by_id = actor.id
        existing.active = bool(active)
        existing.can_delegate = False
        existing.remaining_depth = 0
        existing.product_ids = product_ids
        existing.max_markup_bps = int(max_markup_bps)
        existing.expires_at = expires_at
        existing.version = int(existing.version or 0) + 1
        existing.updated_at = get_now()
        target.distribution_enabled = bool(active)
        if active:
            target.billing_parent_id = None
        target.session_version = int(target.session_version or 0) + 1
        if active and not target.agent_no:
            from app.services.agent_number import allocate_agent_no
            target.agent_no = await allocate_agent_no(db)
        await db.flush()
        await self.event(db, target.id, f"grant:{existing.id}:{existing.version}", "distribution_changed",
            grant_id=existing.id, version=existing.version, active=active, actor_id=actor.id,
            parent_id=existing.parent_id, can_delegate=existing.can_delegate,
            product_ids=existing.product_ids, max_markup_bps=existing.max_markup_bps,
            previous_parent_id=previous_parent_id, previous_billing_parent_id=previous_billing_parent_id,
            billing_parent_id=target.billing_parent_id, effective_at=existing.updated_at.isoformat())
        if previous_billing_parent_id and target.billing_parent_id is None:
            await self.event(db, previous_billing_parent_id,
                f"grant:{existing.id}:{existing.version}:detached", "commercial_child_detached",
                account_id_detached=target.id, effective_at=existing.updated_at.isoformat())
        return existing

    async def pickup(self, db, account, product):
        from app.services.agent_commerce import agent_commerce_service
        membership = await self.rank(db, account)
        level = await db.scalar(select(AgentLevel).where(
            AgentLevel.rank == membership["rank"], AgentLevel.enabled.is_(True)))
        return max(1, rounded(agent_commerce_service.pickup_price(product),
                              int(level.discount_bps) if level else 10000))

    async def price(self, db, buyer_id, product, quantity, channel_id=None, *, wholesale=False):
        from app.services.agent_commerce import CommerceError, agent_commerce_service as legacy, effective_markup_cap
        from app.services.cdk_scope import recharge_distributor
        buyer = await db.get(Account, buyer_id)
        if not buyer or buyer.status != "active" or buyer.role != "agent":
            raise error("AGENT_NOT_FOUND", "客户账号不存在或不可用")
        if product is None or product.status != "active" or not 1 <= quantity <= 1000:
            raise error("INVALID_PRODUCT", "商品不可购买或数量无效")
        membership = await self.rank(db, buyer)
        level = await db.scalar(select(AgentLevel).where(AgentLevel.rank == membership["rank"], AgentLevel.enabled.is_(True)))
        base = max(1, rounded(product.standard_price, int(level.discount_bps) if level else 10000))
        own_grant = None
        if buyer.distribution_enabled:
            try:
                own_grant = (await self.grant_path(db, buyer.id, product.id))[0]
            except CommerceError:
                if wholesale:
                    raise
        if own_grant:
            if channel_id is not None:
                raise error("SELF_COMMISSION", "分销商本人采购使用平台提货价，不能选择返佣渠道")
            wholesale = True
        if wholesale:
            if not buyer.distribution_enabled:
                raise error("DISTRIBUTION_NOT_AUTHORIZED", "批发采购需要有效分销授权")
            await self.grant_path(db, buyer.id, product.id)
            base = await self.pickup(db, buyer, product)
        settings = await legacy.effective_pricing_settings(db)
        fee_rate = 0
        referral_rate = await legacy._customer_referral_reward_bps(db)
        edges, grants, policies = [], [], []
        resolved_channel_id = None
        # Pricing and recharge use the same current owner at every customer
        # depth. Ordinary inviters neither break nor add to the seller's markup.
        if not wholesale and not buyer.distribution_enabled:
            distributor = await recharge_distributor(db, buyer)
            if distributor is not None:
                try:
                    await self.grant_path(db, distributor.id, product.id)
                except CommerceError:
                    pass
                else:
                    if channel_id is not None and channel_id != distributor.id:
                        raise error("CHANNEL_MISMATCH", "当前商品须使用所属分销渠道，请重新确认报价")
                    channel_id = distributor.id
                    resolved_channel_id = distributor.id
        if channel_id is not None and channel_id != resolved_channel_id:
            raise error("CHANNEL_MISMATCH", "采购渠道已变化或失效，请按当前账号重新获取报价")
        if channel_id is not None:
            if wholesale:
                raise error("CHANNEL_UNAVAILABLE", "当前不允许渠道加价交易")
            path = await self.grant_path(db, channel_id, product.id)
            if buyer_id in {g.account_id for g in path}:
                raise error("SELF_COMMISSION", "本人采购请使用平台直购，不能给自己返佣")
            for grant in path:
                policy, item = await legacy._active_policy(db, grant.account_id, product.id)
                margin = 0
                if policy and not settings["markup_disabled"]:
                    mode, value, policy_cap = legacy._policy_terms(policy, item)
                    margin = rounded(base, value) if mode == "percent" else (
                        max(0, value - int(product.standard_price)) if mode == "fixed" else value)
                    cap = effective_markup_cap(settings["max_markup_bps"], grant.max_markup_bps,
                                               policy_cap, getattr(product, "max_markup_bps", 0))
                    if cap and margin * 10000 > base * cap:
                        raise error("MARKUP_CAP_EXCEEDED", "本层加价超过授权上限，请联系销售方调整")
                    policies.append({"owner": grant.account_id, "mode": mode, "value": value,
                        "policy_id": policy.id, "item_id": item.id if item else None})
                seller = await db.get(Account, grant.account_id)
                pickup = await self.pickup(db, seller, product)
                spread = max(0, base - pickup)
                gross = (spread + margin) * quantity
                fee = rounded(gross, fee_rate)
                edges.append({"from_agent_id": buyer_id, "to_agent_id": grant.account_id,
                    "unit_markup": margin, "unit_spread": spread, "pickup_unit": pickup,
                    "gross": gross, "fee": fee, "amount": gross - fee})
                grants.append({"id": grant.id, "version": grant.version, "account_id": grant.account_id})
            cap = effective_markup_cap(settings["max_markup_bps"], getattr(product, "max_markup_bps", 0))
            if cap and sum(e["unit_markup"] for e in edges) * 10000 > base * cap:
                raise error("CHANNEL_CAP_EXCEEDED", "渠道总加价超过平台上限")
        try:
            metadata = json.loads(product.metadata_json or "{}")
            validate_metadata(metadata)
            delay = metadata.get("settlement_delay_hours", 0)
            sku_rate = metadata.get("referral_reward_bps", referral_rate)
            if type(delay) is not int or not 0 <= delay <= 24 * 90:
                raise ValueError
            if type(sku_rate) is not int or not 0 <= sku_rate <= 10000:
                raise ValueError
            referral_rate = sku_rate
        except (ValueError, TypeError):
            raise error("INVALID_COMMERCE_POLICY", "商品结算规则无效，请联系管理员") from None
        total = (base + sum(e["unit_markup"] for e in edges)) * quantity
        qualified = total if metadata.get("qualify_consumption", True) is not False else 0
        referral = None
        reason = "CHANNEL_REFERRAL_DISABLED" if channel_id is not None else "NO_REFERRER"
        # Inheriting a distributor price must not erase an ordinary member's
        # direct referral reward; its existing member-price basis is unchanged.
        if not wholesale and buyer.billing_parent_id and buyer.billing_parent_id != buyer.id:
            own_grant = await db.scalar(select(DistributionGrant).where(DistributionGrant.account_id == buyer.id))
            parent = await db.get(Account, buyer.billing_parent_id)
            if buyer.distribution_enabled and own_grant and own_grant.parent_id is None:
                reason = "PLATFORM_DIRECT_DISTRIBUTOR"
            elif parent and parent.role == "agent" and parent.status == "active" and not parent.distribution_enabled:
                reward_base = base * quantity if metadata.get("referral_enabled", True) is not False else 0
                referral = {"to_agent_id": parent.id, "rate_bps": referral_rate,
                            "amount": rounded(reward_base, referral_rate)}
                reason = ("PRODUCT_REFERRAL_DISABLED" if not reward_base else
                          "RATE_ZERO" if referral_rate == 0 else
                          "ROUNDING_BELOW_CENT" if not referral["amount"] else None)
        if any(edge["unit_markup"] < 0 or edge["amount"] < 0 for edge in edges):
            raise error("PRICE_FLOOR_VIOLATION", "渠道成交价不能低于买家的平台会员净价")
        if wholesale:
            reason = "WHOLESALE_NOT_REWARDED"
        require_budget(total, [edge["amount"] for edge in edges] +
                       ([referral["amount"]] if referral else []), [edge["fee"] for edge in edges])
        return {
            "version": 3, "buyer_id": buyer_id, "product_id": product.id, "quantity": quantity,
            **expiry_snapshot(product),
            "rules_revision": "platform-distribution-v1",
            "channel_id": channel_id, "channel": "wholesale" if wholesale else "distributor" if channel_id else "platform",
            "base_unit": base, "unit_price": base + sum(e["unit_markup"] for e in edges),
            "total": total,
            "qualified_amount": qualified, "membership_rank": membership["rank"],
            "edges": edges, "grants": grants, "policies": policies,
            "commission_rate_bps": fee_rate, "referral": referral, "reward_reason": reason,
            "settlement_delay_hours": delay, "rounding": "half_up",
        }

    async def quote(self, db, buyer_id, product_id, quantity, channel_id=None):
        product = await db.get(CardProduct, product_id)
        if not product:
            raise error("PRODUCT_NOT_FOUND", "商品不存在")
        from app.services.product_expiry import require_sale_open
        try:
            require_sale_open(product)
        except ValueError as exc:
            raise error("PRODUCT_EXPIRED", str(exc)) from exc
        snapshot = await self.price(db, buyer_id, product, quantity, channel_id)
        row = CommerceQuote(id=str(uuid.uuid4()), account_id=buyer_id, product_id=product_id,
            quantity=quantity, channel_account_id=snapshot["channel_id"], snapshot=snapshot,
            fingerprint=digest(snapshot), expires_at=get_now() + timedelta(minutes=5))
        db.add(row)
        await db.flush()
        return row

    async def accept_quote(self, db, quote_id, buyer_id, product_id, quantity):
        row = await db.get(CommerceQuote, quote_id)
        if not row or row.account_id != buyer_id:
            raise error("QUOTE_NOT_FOUND", "报价不存在")
        if row.product_id != product_id or row.quantity != quantity:
            raise error("QUOTE_MISMATCH", "报价与商品数量不一致")
        if row.order_id:
            return row
        if row.expires_at <= get_now():
            raise error("QUOTE_EXPIRED", "报价已过期，请重新确认")
        product = await db.get(CardProduct, product_id)
        current = await self.price(db, buyer_id, product, quantity, row.channel_account_id)
        if digest(current) != row.fingerprint:
            raise error("QUOTE_CHANGED", "价格或授权已变化，请重新确认报价")
        return row

    async def consumption(self, db, account_id, item_id, amount, key, reason):
        if await db.scalar(select(QualifiedConsumption.id).where(QualifiedConsumption.event_key == key)):
            return
        account = await db.get(Account, account_id)
        member = await self.member(db, account)
        member.qualified_amount = int(member.qualified_amount or 0) + amount
        member.version += 1
        member.updated_at = get_now()
        db.add(QualifiedConsumption(account_id=account_id, order_item_id=item_id, amount=amount,
            event_key=key, reason=reason))
        await db.flush()
        rank = await self.recompute(db, account, "net_consumption", item_id)
        await self.event(db, account_id, key, "membership_changed",
            qualified_amount=member.qualified_amount, rank=rank, version=member.version)

    async def qualify_topup(self, db, row, *, source):
        """Compatibility hook: all recharge channels are growth-neutral."""
        return

    async def settle_legacy_growth(self, db, order, item):
        if order.fulfillment_status != "fulfilled":
            return
        if await db.scalar(select(QualifiedConsumption.id).where(
            QualifiedConsumption.order_item_id == item.id).limit(1)):
            return
        snapshot = json.loads(item.pricing_snapshot_json or "{}")
        base = item.acquisition_price_snapshot
        confirmed = (snapshot.get("version") == 1 and base is not None and
                     int(item.quantity) > 0 and 0 <= base * item.quantity <= item.line_total)
        if not confirmed:
            member = await self.member(db, await db.get(Account, order.agent_id))
            member.review_required = True
            return
        wholesale = str(order.idempotency_key or "").startswith("external-cdk:")
        amount = 0 if wholesale else int(item.line_total)
        await self.consumption(db, order.agent_id, item.id, amount,
            f"v3:legacy:item:{item.id}:consumption", "legacy_fulfilled_after_activation")

    async def settle(self, db, order, item):
        snapshot = json.loads(item.pricing_snapshot_json)
        if await db.scalar(select(CommerceBenefit.id).where(CommerceBenefit.order_item_id == item.id)):
            return
        require_snapshot_budget(snapshot, item)
        await self.consumption(db, order.agent_id, item.id, snapshot["qualified_amount"],
            f"v3:item:{item.id}:consumption", "fulfilled")
        candidates = [(e["to_agent_id"], "commission", e["amount"], "ZERO_MARKUP" if not e["gross"] else None)
                      for e in snapshot["edges"]]
        if snapshot.get("referral"):
            r = snapshot["referral"]
            candidates.append((r["to_agent_id"], "referral_reward", r["amount"], snapshot["reward_reason"]))
        if not candidates:
            candidates.append((None, "none", 0, snapshot["reward_reason"] or "NO_BENEFIT"))
        for recipient, kind, amount, reason in candidates:
            benefit = CommerceBenefit(order_item_id=item.id, beneficiary_id=recipient,
                benefit_type=kind, amount=amount, reversed_amount=0,
                state="pending" if amount else "none", reason=reason,
                ready_at=get_now() + timedelta(hours=snapshot["settlement_delay_hours"]),
                event_key=f"v3:item:{item.id}:{kind}:{recipient or 0}")
            db.add(benefit)
            await db.flush()
            if amount:
                await self.post_benefit(db, benefit, order, item)
            if recipient:
                await self.event(db, recipient, benefit.event_key + ":recognized", "benefit_recognized",
                    order_id=order.id, amount=amount, state=benefit.state, reason=benefit.reason)
        item.platform_commission_rate_bps = snapshot["commission_rate_bps"]
        item.platform_commission_amount = sum(e["fee"] for e in snapshot["edges"])
        await db.flush()
        order.platform_commission_amount = sum((await db.scalars(
            select(AgentOrderItem.platform_commission_amount).where(AgentOrderItem.order_id == order.id))).all())
        await self.event(db, order.agent_id, f"v3:item:{item.id}:fulfilled", "order_fulfilled", order_id=order.id)

    async def post_benefit(self, db, benefit, order, item):
        from app.services.agent_commerce import agent_commerce_service as legacy
        if benefit.state not in {"pending", "held"} or benefit.ready_at > get_now():
            return
        recipient = await db.get(Account, benefit.beneficiary_id)
        if not recipient or recipient.status != "active":
            benefit.state, benefit.reason = "held", "BENEFICIARY_RESTRICTED"
            benefit.ready_at = get_now() + timedelta(minutes=5)
            return
        wallet = await db.scalar(select(AgentWallet).where(AgentWallet.agent_id == recipient.id))
        if wallet and wallet.funds_review_required:
            benefit.state, benefit.reason = "held", "WALLET_RECONCILIATION_REQUIRED"
            benefit.ready_at = get_now() + timedelta(minutes=5)
            return
        amount = benefit.amount - benefit.reversed_amount
        if amount <= 0:
            benefit.state = "reversed"
            return
        snapshot = json.loads(item.pricing_snapshot_json or "{}")
        require_snapshot_budget(snapshot, item)
        expected = {(edge["to_agent_id"], "commission"): edge["amount"] for edge in snapshot["edges"]}
        if snapshot.get("referral"):
            referral = snapshot["referral"]
            expected[(referral["to_agent_id"], "referral_reward")] = referral["amount"]
        if expected.get((benefit.beneficiary_id, benefit.benefit_type)) != benefit.amount:
            raise error("INVALID_COMMISSION_BUDGET", "待结算收益与原订单快照不一致")
        await legacy._adjust_wallet(db, agent_id=recipient.id, amount=amount,
            ledger_type=benefit.benefit_type, idempotency_key=benefit.event_key,
            reference_type="agent_order", reference_id=order.id,
            description="直接邀请消费返佣（仅限平台消费）" if benefit.benefit_type == "referral_reward" else "分销价差与加价收益（仅限平台消费）")
        entry = AgentCommissionLedger(order_id=order.id, order_item_id=item.id, from_agent_id=order.agent_id,
            to_agent_id=recipient.id, amount=amount, commission_type=benefit.benefit_type,
            idempotency_key=benefit.event_key)
        db.add(entry)
        await db.flush()
        benefit.commission_ledger_id = entry.id
        benefit.state, benefit.reason = "posted", None
        await self.event(db, recipient.id, benefit.event_key, "benefit_posted",
            order_id=order.id, amount=amount, benefit_type=benefit.benefit_type)

    async def reverse(self, db, order, item, *, event_key, position=None):
        from app.services.agent_commerce import agent_commerce_service as legacy
        if await db.scalar(select(CommerceEvent.id).where(CommerceEvent.event_key == event_key)):
            return 0
        quantity = int(item.quantity)
        share = lambda amount: int(amount) if position is None else int(amount) // quantity + (1 if position < int(amount) % quantity else 0)
        debt = 0
        benefits = list((await db.scalars(select(CommerceBenefit).where(CommerceBenefit.order_item_id == item.id))).all())
        for benefit in benefits:
            amount = benefit.amount - benefit.reversed_amount if position is None else share(benefit.amount)
            amount = min(amount, benefit.amount - benefit.reversed_amount)
            if amount and benefit.commission_ledger_id:
                commission = await db.get(AgentCommissionLedger, benefit.commission_ledger_id)
                _, owed = await legacy._reverse_commission_amount(db, commission=commission, amount=amount,
                    reversal_key=f"{event_key}:benefit:{benefit.id}", description="按原订单规则冲回收益")
                debt += owed
            benefit.reversed_amount += amount
            if benefit.reversed_amount == benefit.amount and benefit.amount:
                benefit.state = "reversed"
            if amount and benefit.beneficiary_id:
                await self.event(db, benefit.beneficiary_id, f"{event_key}:recipient:{benefit.id}",
                    "benefit_reversed", order_id=order.id, amount=amount, state=benefit.state)
        positive = int((await db.scalar(select(func.coalesce(func.sum(QualifiedConsumption.amount), 0)).where(
            QualifiedConsumption.order_item_id == item.id, QualifiedConsumption.amount > 0))) or 0)
        outstanding = int((await db.scalar(select(func.coalesce(func.sum(QualifiedConsumption.amount), 0)).where(
            QualifiedConsumption.order_item_id == item.id))) or 0)
        amount = min(max(0, outstanding), share(positive))
        if amount:
            await self.consumption(db, order.agent_id, item.id, -amount, event_key + ":consumption", "refund")
        snapshot = json.loads(item.pricing_snapshot_json or "{}")
        if snapshot.get("version") == 3:
            fee = min(int(item.platform_commission_amount or 0), share(sum(e["fee"] for e in snapshot["edges"])))
            item.platform_commission_amount -= fee
            order.platform_commission_amount = max(0, int(order.platform_commission_amount or 0) - fee)
        await self.event(db, order.agent_id, event_key, "order_refunded", order_id=order.id, debt=debt)
        return debt

    async def release_due(self, db, limit=100):
        from app.services.agent_commerce import _refund_transaction
        ids = list((await db.scalars(select(CommerceBenefit.id).where(
            CommerceBenefit.state.in_(("pending", "held")), CommerceBenefit.ready_at <= get_now(),
        ).order_by(CommerceBenefit.ready_at, CommerceBenefit.id).limit(limit))).all())
        await db.rollback()
        for benefit_id in ids:
            try:
                async with _refund_transaction(db):
                    benefit = await db.get(CommerceBenefit, benefit_id)
                    item = await db.get(AgentOrderItem, benefit.order_item_id)
                    order = await db.get(AgentOrder, item.order_id)
                    await self.post_benefit(db, benefit, order, item)
            except Exception:
                logger.exception("Deferred benefit posting failed: benefit_id=%s", benefit_id)
                # A failed recipient cannot roll back other recipients or
                # monopolize the front of the next scheduled batch.
                async with _refund_transaction(db):
                    benefit = await db.get(CommerceBenefit, benefit_id)
                    if benefit and benefit.state in {"pending", "held"}:
                        benefit.ready_at = get_now() + timedelta(minutes=5)
        return len(ids)

    async def expire_membership_overrides(self, db, limit=100):
        from app.services.agent_commerce import _refund_transaction
        async with _refund_transaction(db):
            rows = (await db.execute(select(CommerceMembership, Account).join(
                Account, Account.id == CommerceMembership.account_id).where(or_(
                    and_(CommerceMembership.grace_rank.is_not(None), CommerceMembership.grace_until <= get_now()),
                    and_(Account.manual_level.is_not(None), CommerceMembership.manual_until <= get_now()),
                )).limit(limit))).all()
            for member, account in rows:
                old = {"grace_rank": member.grace_rank, "manual_level": account.manual_level}
                if member.grace_until and member.grace_until <= get_now():
                    member.grace_rank = None
                if member.manual_until and member.manual_until <= get_now():
                    account.manual_level = None
                member.version += 1
                member.updated_at = get_now()
                rank = await self.recompute(db, account, "membership_override_expired")
                await self.event(db, account.id, f"v3:membership:{account.id}:expired:{member.version}",
                    "membership_override_expired", previous=old, rank=rank, version=member.version)
            return len(rows)


commerce_v3 = CommerceV3()
