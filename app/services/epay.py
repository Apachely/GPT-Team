"""易支付在线充值签名、订单和异步回调结算。"""
from __future__ import annotations

import hashlib
import asyncio
import hmac
import ipaddress
import json
import re
import secrets
from datetime import timedelta
from decimal import Decimal
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit, urljoin
import urllib.request

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Account, EpayRechargeOrder, WalletLedger
from app.services.agent_commerce import CommerceError, agent_commerce_service
from app.services.settings import settings_service
from app.services.epay_config import config, order_config, payment_types, snapshot
from app.utils.time_utils import get_now

# The gateway documents TRADE_SUCCESS as the authoritative paid state.  A
# browser return is never treated as a settlement signal.
EPAY_SUCCESS_STATUSES = frozenset({"TRADE_SUCCESS"})
PAYMENT_TYPES = frozenset({"alipay", "wxpay"})


def money_to_minor(value: Any) -> int:
    """Parse a yuan amount without floating-point rounding."""
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw):
        raise ValueError("金额格式无效，最多保留两位小数")
    amount = Decimal(raw)
    if amount <= 0:
        raise ValueError("充值积分必须大于 0")
    return int(amount * 100)


def format_money(amount_minor: int) -> str:
    return f"{Decimal(int(amount_minor)) / Decimal(100):.2f}"


def calculate_fee_minor(amount_minor: int, fee_rate_bps: int) -> int:
    """Calculate a fee in minor units, rounding up so the configured rate is covered."""
    amount_minor = int(amount_minor)
    fee_rate_bps = max(0, min(10_000, int(fee_rate_bps)))
    if amount_minor <= 0 or fee_rate_bps <= 0:
        return 0
    return (amount_minor * fee_rate_bps + 9_999) // 10_000


def fee_rate_percent(fee_rate_bps: int) -> float:
    return round(max(0, min(10_000, int(fee_rate_bps))) / 100, 2)


def _signing_items(params: Mapping[str, Any]) -> list[tuple[str, str]]:
    return sorted(
        (
            (str(key), str(value))
            for key, value in params.items()
            if str(key) not in {"sign", "sign_type"}
            and value is not None
            and str(value) != ""
        ),
        key=lambda item: item[0],
    )


def build_sign(params: Mapping[str, Any], key: str) -> str:
    if not str(key or "").strip():
        raise ValueError("易支付商户密钥未配置")
    raw = "&".join(f"{name}={value}" for name, value in _signing_items(params))
    # This gateway appends the merchant secret directly, without "&key=".
    raw = f"{raw}{key}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def verify_sign(params: Mapping[str, Any], key: str) -> bool:
    supplied = str(params.get("sign") or "").strip().lower()
    if str(params.get("sign_type", "")).upper() != "MD5" or not re.fullmatch(r"[0-9a-f]{32}", supplied):
        return False
    try:
        expected = build_sign(params, key)
    except ValueError:
        return False
    return hmac.compare_digest(supplied, expected)


def payload_hash(params: Mapping[str, Any]) -> str:
    canonical = urlencode(_signing_items(params), doseq=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _gateway_submit_url(current=None) -> str:
    current = current or config()
    gateway = _configured_url(
        current.epay_gateway_url, "易支付接口地址",
        allow_http=bool(getattr(current, "epay_allow_http_gateway", False)),
    ).rstrip("/")
    return gateway if gateway.lower().endswith(".php") else f"{gateway}/submit.php"


def _configured_url(value: str, name: str, *, allow_http: bool = False) -> str:
    result = str(value or "").strip()
    if not result:
        raise ValueError(f"{name}未配置")
    try:
        parts = urlsplit(result)
        host = parts.hostname
        _ = parts.port
        loopback = host == "localhost"
        if host and not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
        if (not host or parts.username or parts.password or parts.fragment or parts.query
                or parts.scheme not in {"https", "http"}
                or (parts.scheme == "http" and not loopback and not allow_http)):
            raise ValueError()
    except ValueError as exc:
        raise ValueError(f"{name}必须使用有效的 HTTPS 地址（本机测试除外）") from exc
    return result


class EpayService:
    """Owns payment order creation and one-time wallet settlement."""

    def enabled(self) -> bool:
        current = config()
        configured = bool(
            current.epay_enabled and payment_types()
            and str(current.epay_gateway_url or "").strip()
            and str(current.epay_pid or "").strip()
            and str(current.epay_key or "").strip()
        )
        if not configured:
            return False
        try:
            _gateway_submit_url()
            _configured_url(current.epay_notify_url, "易支付异步通知地址")
            _configured_url(current.epay_return_url, "易支付同步返回地址")
        except ValueError:
            return False
        return True

    async def query_gateway(self, order_no: str, current=None) -> dict:
        """The merchant secret stays server-side; redirects and URL logging are forbidden."""
        current = current or config()
        if urlsplit(str(current.epay_gateway_url).strip()).scheme.lower() == "http":
            raise ValueError("HTTP 通道不可主动查单补账，请等待支付签名通知或改用 HTTPS 通道")
        gateway = _configured_url(current.epay_gateway_url, "易支付接口地址")
        endpoint = urljoin(gateway.rstrip("/") + "/", "api.php")
        if gateway.lower().endswith(".php"):
            endpoint = urljoin(gateway, "api.php")

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                raise ValueError("网关查单不能重定向")

        def fetch():
            query = urlencode({"act": "order", "pid": current.epay_pid,
                               "key": current.epay_key, "out_trade_no": order_no})
            with urllib.request.build_opener(NoRedirect()).open(
                urllib.request.Request(endpoint + "?" + query, headers={"Accept": "application/json"}),
                timeout=15,
            ) as response:
                raw = response.read(16385)
            if len(raw) > 16384:
                raise ValueError("网关响应过大")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("网关响应无效")
            return data

        try:
            return await asyncio.to_thread(fetch)
        except Exception:
            # Never propagate urllib exceptions: their URL includes a secret.
            raise ValueError("网关查单失败，请稍后重试") from None

    async def reconcile_order(self, db: AsyncSession, order_no: str) -> dict[str, Any]:
        order = await db.scalar(select(EpayRechargeOrder).where(EpayRechargeOrder.order_no == order_no))
        if order is None:
            raise ValueError("充值订单不存在")
        if order.status == "paid":
            return {"accepted": True, "already_paid": True}
        current = order_config(order)
        await db.rollback()
        result = await self.query_gateway(order_no, current)
        if str(result.get("code")) != "1":
            return {"accepted": False, "reason": "gateway_order_not_found"}
        if str(result.get("status")) != "1":
            return {"accepted": False, "reason": "gateway_unpaid"}
        if str(result.get("out_trade_no")) != order_no:
            return {"accepted": False, "reason": "gateway_order_mismatch"}
        # Only a direct TLS-authenticated merchant query may enter this path.
        values = {key: result.get(key, "") for key in ("pid", "trade_no", "out_trade_no", "type", "money")}
        values.update(trade_status="TRADE_SUCCESS", sign_type="MD5", source="server_query")
        values["sign"] = build_sign(values, current.epay_key)
        return await self.settle_callback(db, values)

    def deadline(self, order: EpayRechargeOrder):
        return order.expires_at or order.created_at + timedelta(minutes=30)

    def is_expired(self, order: EpayRechargeOrder, *, now=None) -> bool:
        if order.status != "pending" or not order.created_at:
            return False
        current = now or get_now()
        return current >= self.deadline(order)

    async def expire_pending(self, db: AsyncSession, order: EpayRechargeOrder) -> bool:
        if not self.is_expired(order):
            return False
        # A stale GET must never overwrite a concurrently committed payment.
        result = await db.execute(
            update(EpayRechargeOrder)
            .where(EpayRechargeOrder.id == order.id, EpayRechargeOrder.status == "pending")
            .values(status="expired", failure_reason="payment_window_expired")
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        await db.refresh(order)
        return bool(result.rowcount)

    def payment_fields(
        self,
        order: EpayRechargeOrder,
        *,
        client_ip: str,
    ) -> dict[str, str]:
        if not self.enabled():
            raise ValueError("在线充值暂未配置")
        if order.payment_type not in payment_types():
            raise ValueError("此支付方式已关闭")
        current = order_config(order)
        values: dict[str, str] = {
            "pid": str(current.epay_pid).strip(),
            "type": str(order.payment_type),
            "out_trade_no": str(order.order_no),
            "notify_url": _configured_url(current.epay_notify_url, "易支付异步通知地址"),
            "return_url": _configured_url(current.epay_return_url, "易支付同步返回地址"),
            "name": getattr(current, "epay_order_title", "") or f"积分充值 · 会员 #{order.agent_id}",
            "money": format_money(
                int(getattr(order, "payment_amount_minor", 0) or order.amount_minor)
            ),
            "clientip": str(client_ip or "127.0.0.1").strip()[:64] or "127.0.0.1",
            "device": "pc",
            "param": str(order.order_no),
            "sign_type": "MD5",
        }
        values["sign"] = build_sign(values, current.epay_key)
        return values

    def payment_url(self, order: EpayRechargeOrder, *, client_ip: str) -> str:
        fields = self.payment_fields(order, client_ip=client_ip)
        return f"{_gateway_submit_url(order_config(order))}?{urlencode(fields)}"

    async def create_order(
        self,
        db: AsyncSession,
        *,
        agent_id: int,
        amount_minor: int,
        payment_type: str,
        client_ip: str,
        request_key: str | None = None,
    ) -> EpayRechargeOrder:
        amount_minor = int(amount_minor)
        payment_type = str(payment_type or "alipay").lower()
        current = config()
        if amount_minor < int(current.epay_min_amount_minor):
            raise ValueError(f"最低充值积分为 {format_money(current.epay_min_amount_minor)} 积分")
        if amount_minor > int(current.epay_max_amount_minor):
            raise ValueError(f"单笔最高充值积分为 {format_money(current.epay_max_amount_minor)} 积分")
        if payment_type not in PAYMENT_TYPES:
            raise ValueError("不支持的支付方式")
        if payment_type not in payment_types():
            raise ValueError("此支付方式已关闭")
        if not self.enabled():
            raise ValueError("在线充值暂未配置")
        if request_key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", request_key):
            raise ValueError("充值请求标识无效")

        async with db.begin():
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            agent = await db.scalar(select(Account).where(Account.id == int(agent_id)).with_for_update())
            if agent is None or agent.role != "agent" or agent.status != "active":
                raise ValueError("会员账号不可用")
            if request_key:
                existing = await db.scalar(select(EpayRechargeOrder).where(
                    EpayRechargeOrder.agent_id == int(agent_id),
                    EpayRechargeOrder.request_key == request_key,
                ))
                if existing:
                    if existing.amount_minor != amount_minor or existing.payment_type != payment_type:
                        raise ValueError("同一充值请求不能修改金额或支付方式")
                    return existing
            fee_rate_bps = await settings_service.get_epay_recharge_fee_bps(db)
            fee_amount_minor = calculate_fee_minor(amount_minor, fee_rate_bps)
            order = EpayRechargeOrder(
                order_no=f"EP{get_now():%Y%m%d%H%M%S}{secrets.token_hex(8).upper()}",
                agent_id=int(agent_id),
                request_key=request_key,
                amount_minor=amount_minor,
                fee_rate_bps=fee_rate_bps,
                fee_amount_minor=fee_amount_minor,
                payment_amount_minor=amount_minor + fee_amount_minor,
                payment_type=payment_type,
                merchant_config_encrypted=snapshot(title=f"积分充值 · {agent.agent_no or f'会员 #{agent.id}'}"),
                status="pending",
                expires_at=get_now() + timedelta(minutes=max(1, int(current.epay_order_expire_minutes or 30))),
            )
            db.add(order)
            await db.flush()
        return order

    async def settle_callback(
        self,
        db: AsyncSession,
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Validate and settle one signed callback; never trust browser return."""
        normalized = {str(key): str(value) for key, value in params.items()}
        order_no = str(normalized.get("out_trade_no") or "").strip()
        trade_status = str(normalized.get("trade_status") or "").strip().upper()
        trade_no = str(normalized.get("trade_no") or "").strip()
        if not order_no or len(order_no) > 64 or trade_status not in EPAY_SUCCESS_STATUSES:
            return {"accepted": False, "reason": "not_success"}
        if not trade_no or len(trade_no) > 128:
            return {"accepted": False, "reason": "invalid_trade_no"}
        try:
            callback_amount = money_to_minor(normalized.get("money"))
        except ValueError:
            return {"accepted": False, "reason": "invalid_amount"}

        try:
            async with db.begin():
                if db.get_bind().dialect.name == "sqlite":
                    await db.execute(text("BEGIN IMMEDIATE"))
                order = (
                    await db.execute(
                        select(EpayRechargeOrder)
                        .where(EpayRechargeOrder.order_no == order_no)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if order is None:
                    return {"accepted": False, "reason": "order_not_found"}
                current = order_config(order)
                if not verify_sign(normalized, current.epay_key):
                    return {"accepted": False, "reason": "invalid_signature"}
                if str(normalized.get("pid") or "").strip() != str(current.epay_pid).strip():
                    return {"accepted": False, "reason": "invalid_pid"}
                now = get_now()
                order.callback_count = int(order.callback_count or 0) + 1
                order.last_callback_status = trade_status
                order.last_callback_at = now
                order.callback_payload_hash = payload_hash(normalized)
                expected_payment_amount = int(
                    getattr(order, "payment_amount_minor", 0) or order.amount_minor
                )
                if callback_amount != expected_payment_amount:
                    if order.status != "paid":
                        order.failure_reason = "callback_amount_mismatch"
                    return {"accepted": False, "reason": "amount_mismatch", "order": order}
                if normalized.get("type") != order.payment_type:
                    return {"accepted": False, "reason": "payment_type_mismatch", "order": order}
                if order.gateway_trade_no and order.gateway_trade_no != trade_no:
                    return {"accepted": False, "reason": "trade_no_mismatch", "order": order}
                if order.status == "paid":
                    return {"accepted": True, "duplicate": True, "order": order}
                if order.status not in {"pending", "expired", "reconciling"} and not (
                    order.status == "failed" and order.failure_reason == "agent_unavailable"
                ):
                    return {"accepted": False, "reason": "order_not_pending", "order": order}
                # Expiry closes checkout, not a gateway-confirmed obligation.
                order.gateway_trade_no = trade_no
                await db.flush()

                agent = await db.get(Account, int(order.agent_id))
                if agent is None or agent.status != "active":
                    order.status = "reconciling"
                    order.failure_reason = "agent_unavailable"
                    return {"accepted": False, "reason": "agent_unavailable", "order": order}

                ledger = await agent_commerce_service._adjust_wallet(
                    db,
                    agent_id=agent.id,
                    amount=int(order.amount_minor),
                    ledger_type="recharge",
                    idempotency_key=f"epay:{order.id}",
                    reference_type="epay_recharge",
                    reference_id=order.id,
                    description="易支付在线充值",
                )
                debt_amount = await db.scalar(select(WalletLedger.amount).where(
                    WalletLedger.idempotency_key == f"epay:{order.id}:debt-repayment"))
                order.debt_offset_minor = -int(debt_amount or 0)
                await agent_commerce_service._increment_account_total(
                    db, agent, "total_recharge_amount", int(order.amount_minor)
                )
                await agent_commerce_service._recompute_agent_level(
                    db,
                    agent,
                    source="recharge",
                    reference_type="epay_recharge",
                    reference_id=order.id,
                )
                order.status = "paid"
                order.gateway_trade_no = trade_no
                order.paid_at = now
                order.failure_reason = None
                await db.flush()
                return {"accepted": True, "duplicate": False, "order": order, "ledger": ledger}
        except (CommerceError, IntegrityError):
            await db.rollback()
            return {"accepted": False, "reason": "settlement_conflict"}


epay_service = EpayService()
