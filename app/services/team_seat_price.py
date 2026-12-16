"""Manual, read-only provider quotes. No subscription mutation endpoints."""
import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from types import SimpleNamespace

import httpx
from sqlalchemy import or_, select, update

from app.models import Team
from app.services.chatgpt import chatgpt_service
from app.services.encryption import encryption_service
from app.utils.jwt_parser import JWTParser
from app.utils.time_utils import get_now

ZERO_DECIMAL = frozenset("BIF CLP DJF GNF JPY KMF KRW MGA PYG RWF UGX VND VUV XAF XOF XPF".split())
THREE_DECIMAL = frozenset("BHD IQD JOD KWD LYD OMR TND".split())
FOUR_DECIMAL = frozenset(("CLF", "UYW"))
FX_BASE = "https://api.frankfurter.dev/v2"
QUOTE_TIMEOUT_SECONDS = 95
_active_queries: set[int] = set()
SEAT_TYPES = {
    "standard": "default",
    "premium": "prolite",
}
SEAT_PRICE_FIELDS = (
    "amount", "currency", "currency_decimals", "renewal_at", "renewal_error",
    "current_seats", "updated_seats", "queried_at", "cny_amount", "fx_rate",
    "fx_date", "fx_source", "fx_fetched_at", "fx_error", "last_error",
    "last_attempt_at", "seat_type", "provider_seat_type", "quote_status",
    "provider_seat_type_verified",
)
UNTYPED_WARNING = "上游未确认报价所属席位类型，不能作为标准或高级席位价格"
MONEY_FIELDS = ("amount", "currency", "currency_decimals", "cny_amount", "fx_rate",
                "fx_date", "fx_source", "fx_fetched_at", "fx_error")


class QuoteError(ValueError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def public_seat_quote(team):
    try:
        data = json.loads(getattr(team, "seat_price_quote_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not data or not team.account_id or data.get("account_id") != team.account_id:
        return None
    # Explicit projection: no provider payload or credentials reach the browser.
    # Old snapshots used one total-seat quote for both labels. Do not expose
    # that legacy value as if it were independently queried.
    keys = (
        "amount", "currency", "currency_decimals", "current_seats", "updated_seats",
        "renewal_at", "renewal_error", "queried_at", "cny_amount", "fx_rate",
        "fx_date", "fx_source", "fx_fetched_at", "fx_error", "last_error", "last_attempt_at",
        "seat_price_basis", "seat_price_mode",
    )
    projected = {key: data.get(key) for key in keys}
    raw_prices = data.get("seat_prices")
    if not isinstance(raw_prices, dict):
        projected["seat_prices"] = None
        projected.update(seat_price_mode="untyped", seat_price_basis=UNTYPED_WARNING)
        projected["untyped_preview"] = {key: data.get(key) for key in SEAT_PRICE_FIELDS
                                      if key not in ("seat_type", "provider_seat_type",
                                                     "provider_seat_type_verified", "quote_status")}
        return projected
    projected["seat_prices"] = {}
    for seat_type in SEAT_TYPES:
        raw = raw_prices.get(seat_type) if isinstance(raw_prices, dict) else None
        raw = raw if isinstance(raw, dict) else {}
        projected["seat_prices"][seat_type] = {
            key: raw.get(key) for key in SEAT_PRICE_FIELDS
        }
        if (raw.get("provider_seat_type_verified") is not True
                or raw.get("provider_seat_type") != SEAT_TYPES[seat_type]):
            projected["seat_prices"][seat_type].update({
                **{key: None for key in MONEY_FIELDS},
                "provider_seat_type_verified": False,
                "quote_status": "error" if raw.get("quote_status") == "error" else "unverified",
                "last_error": raw.get("last_error") if raw.get("quote_status") == "error" else UNTYPED_WARNING,
            })
    verified = all(item["provider_seat_type_verified"] is True
                   for item in projected["seat_prices"].values())
    independent = data.get("seat_price_mode") == "independent" and any(
        item["provider_seat_type_verified"] is True for item in projected["seat_prices"].values()
    )
    if not verified and not independent:
        # Previous releases labelled an untyped preview twice. Normalize every
        # such snapshot so the client cannot render it as separate products.
        projected.update(
            seat_price_mode="untyped",
            seat_price_basis=(
                data.get("seat_price_basis")
                if data.get("seat_price_mode") == "untyped" and data.get("seat_price_basis")
                else UNTYPED_WARNING
            ),
        )
    if not independent and projected["seat_prices"]["standard"]["provider_seat_type_verified"] is not True:
        generic = data.get("untyped_preview") or data
        projected["untyped_preview"] = {
            key: generic.get(key) for key in SEAT_PRICE_FIELDS
            if key not in ("seat_type", "provider_seat_type", "provider_seat_type_verified", "quote_status")
        } if isinstance(generic, dict) and generic.get("amount") is not None else None
    return projected


def public_billing_period(team):
    from app.services.team_seat_snapshot import decode, timestamp

    metadata = decode(getattr(team, "remote_seat_capacity", None)).get("_billing")
    metadata = metadata if isinstance(metadata, dict) else {}
    quote = public_seat_quote(team) or {}
    checked = timestamp(metadata.get("checked_at"))
    quoted = timestamp(quote.get("queried_at"))
    if timestamp(quote.get("renewal_at")) and (
            not timestamp(metadata.get("period_ends_at")) or not checked
            or (quoted and quoted > checked)):
        return {"billing_period_ends_at": quote["renewal_at"],
                "billing_checked_at": quote.get("queried_at"),
                "billing_source": "preview.renewal_date"}
    return {"billing_period_ends_at": metadata.get("period_ends_at"),
            "billing_checked_at": metadata.get("checked_at"),
            "billing_source": metadata.get("source")}


def parse_preview(data):
    if not isinstance(data, dict):
        raise QuoteError("费用预览响应不完整，请稍后重试")
    due = data.get("amount_due")
    due = due if isinstance(due, dict) else {}
    currency = str(data.get("currency") or due.get("currency") or "").strip().upper()
    nested_currency = str(due.get("currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency) or (nested_currency and nested_currency != currency):
        raise QuoteError("费用预览币种缺失或不一致")
    raw = due.get("amount")
    if raw is None:
        raw = data.get("total_amount")
    try:
        minor_amount = Decimal(str(raw))
    except InvalidOperation:
        raise QuoteError("费用预览金额无效") from None
    if (isinstance(raw, bool) or not minor_amount.is_finite() or minor_amount < 0
            or minor_amount != minor_amount.to_integral_value() or minor_amount > 10**14):
        raise QuoteError("费用预览金额无效")
    precision = 0 if currency in ZERO_DECIMAL else 3 if currency in THREE_DECIMAL else 4 if currency in FOUR_DECIMAL else 2
    amount = minor_amount / (10 ** precision)
    renewal = None
    renewal_error = None
    raw_date = data.get("renewal_date")
    if raw_date:
        try:
            parsed = datetime.fromisoformat(str(raw_date).strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError()
            renewal = parsed.isoformat()
        except (ValueError, TypeError):
            renewal_error = "账单时间缺少时区或格式无法识别"
    return {
        "amount": f"{amount:.{precision}f}", "currency": currency, "currency_decimals": precision,
        "renewal_at": renewal, "renewal_error": renewal_error,
    }


async def cny_conversion(amount, currency):
    fetched_at = datetime.now(timezone.utc)
    if currency == "CNY":
        return {
            "cny_amount": str(Decimal(amount).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)),
            "fx_rate": "1", "fx_date": fetched_at.date().isoformat(),
            "fx_source": "CNY", "fx_fetched_at": fetched_at.isoformat(), "fx_error": None,
        }
    try:
        # This client receives currency codes only, never workspace auth headers.
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = await client.get(f"{FX_BASE}/rate/{currency}/CNY")
            response.raise_for_status()
            data = json.loads(response.text, parse_float=Decimal)
        if data.get("base") != currency or data.get("quote") != "CNY":
            raise ValueError("pair mismatch")
        rate = Decimal(str(data["rate"]))
        rate_date = date.fromisoformat(data["date"])
        if (not rate.is_finite() or rate <= 0 or rate > 10**8
                or not fetched_at.date() - timedelta(days=7) <= rate_date <= fetched_at.date()):
            raise ValueError("invalid or stale rate")
        converted = (Decimal(amount) * rate).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        return {
            "cny_amount": str(converted), "fx_rate": str(rate), "fx_date": rate_date.isoformat(),
            "fx_source": "Frankfurter", "fx_fetched_at": fetched_at.isoformat(), "fx_error": None,
        }
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
        return {
            "cny_amount": None, "fx_rate": None, "fx_date": None,
            "fx_source": "Frankfurter", "fx_fetched_at": fetched_at.isoformat(),
            "fx_error": "人民币汇率暂不可用，已保留原币报价",
        }


def _provider_error(result, seat_type=None):
    status = result.get("status_code")
    code = result.get("error_code")
    label = {"standard": "标准席位", "premium": "高级席位"}.get(str(seat_type or "").lower())
    prefix = f"{label}报价查询失败： " if label else ""
    if status in (401, 403):
        return QuoteError(f"{prefix}当前凭据无法读取工作区账单，请同步或更新所有者凭据后重试")
    if status == 429:
        return QuoteError(f"{prefix}上游查询过于频繁，请稍后重试", 429)
    if code == "seat_quantity_changed":
        return QuoteError(f"{prefix}查询期间席位数量发生变化，请重新查询", 409)
    if code == "invalid_seat_quantity":
        return QuoteError(f"{prefix}费用预览未返回有效的当前席位数量")
    if code == "invalid_seat_type":
        return QuoteError(f"{prefix}上游不接受该席位类型参数，请检查上游接口")
    if code == "seat_type_mismatch":
        return QuoteError(f"{prefix}上游返回的席位类型与请求不一致")
    if code == "seat_type_unverified":
        return QuoteError(f"{prefix}上游未返回可核验的分类型席位报价")
    return QuoteError(f"{prefix}暂时无法读取上游费用预览，请稍后重试")


async def _query_one_seat_price(access_token, account_id, db, seat_type):
    try:
        result = await asyncio.wait_for(
            chatgpt_service.preview_single_seat_cost(
                access_token, account_id, db, seat_type=seat_type
            ),
            timeout=QUOTE_TIMEOUT_SECONDS,
        )
    except (asyncio.TimeoutError, OSError):
        label = {"standard": "标准席位", "premium": "高级席位"}.get(seat_type, "增席")
        raise QuoteError(f"{label}报价查询超时，请稍后重试") from None
    if not isinstance(result, dict):
        raise QuoteError("费用预览响应不完整，请稍后重试")
    if not result.get("success"):
        raise _provider_error(result, seat_type)
    if (result.get("provider_seat_type_verified") is not True
            or result.get("provider_seat_type") != SEAT_TYPES.get(seat_type)):
        raise QuoteError(UNTYPED_WARNING)
    quote = parse_preview(result.get("data"))
    quote.update(
        current_seats=result["current_seats"],
        updated_seats=result["updated_seats"],
        queried_at=get_now().isoformat(),
        seat_type=seat_type,
        provider_seat_type=result.get("provider_seat_type"),
        provider_seat_type_verified=result.get("provider_seat_type_verified") is True,
        quote_status="live" if result.get("provider_seat_type_verified") is True else "untyped",
        last_error=None,
    )
    quote.update(await cny_conversion(quote["amount"], quote["currency"]))
    return quote


async def _save(db, team_id, account_id, token_encrypted, started_at, quote=None, error=None):
    await db.rollback()
    team = (await db.execute(select(Team).where(Team.id == team_id).execution_options(populate_existing=True))).scalar_one_or_none()
    if not team or team.account_id != account_id or team.access_token_encrypted != token_encrypted:
        raise QuoteError("工作区信息已变更，请刷新后重新查询", 409)
    snapshot = quote if quote is not None else (public_seat_quote(team) or {})
    snapshot = {**snapshot, "account_id": account_id,
                "last_attempt_at": started_at.isoformat(), "last_error": error}
    result = await db.execute(
        update(Team).where(
            Team.id == team_id, Team.account_id == account_id,
            Team.access_token_encrypted == token_encrypted, Team.status != "deleted",
            or_(Team.seat_price_checked_at.is_(None), Team.seat_price_checked_at <= started_at),
        ).values(seat_price_quote_json=json.dumps(snapshot, ensure_ascii=False),
                 seat_price_checked_at=started_at).execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await db.rollback()
        raise QuoteError("已有更新的查询结果或工作区信息已变更，请刷新列表", 409)
    await db.commit()
    return public_seat_quote(SimpleNamespace(
        account_id=account_id, seat_price_quote_json=json.dumps(snapshot, ensure_ascii=False)))


async def query_seat_price(team_id, db):
    if team_id in _active_queries:
        raise QuoteError("该工作区正在查询报价，请稍候", 409)
    _active_queries.add(team_id)
    try:
        team = await db.get(Team, team_id)
        if not team or team.status == "deleted" or team.pool_type != "normal":
            raise QuoteError("工作区不存在", 404)
        account_id = team.account_id
        token_encrypted = team.access_token_encrypted
        if not account_id:
            raise QuoteError("工作区缺少 Account ID，请先完善账号信息", 400)
        started_at = get_now()
        previous = public_seat_quote(team) or {}
        await db.commit()
        try:
            try:
                token = encryption_service.decrypt_token(token_encrypted)
            except Exception:
                raise QuoteError("工作区凭据不可用，请更新所有者凭据后重试", 400) from None
            if not token:
                raise QuoteError("工作区缺少可用凭据，请重新授权", 400)
            claims = JWTParser().decode_token(token) or {}
            auth = claims.get("https://api.openai.com/auth")
            auth = auth if isinstance(auth, dict) else {}
            token_account = auth.get("chatgpt_account_id") or auth.get("poid")
            if token_account and token_account != account_id:
                raise QuoteError("凭据与当前工作区不匹配，请更新该工作区的所有者凭据", 400)
            seat_prices, errors = {}, {}

            async def collect_prices():
                for kind in SEAT_TYPES:
                    try:
                        seat_prices[kind] = await _query_one_seat_price(token, account_id, db, kind)
                    except QuoteError as error:
                        errors[kind] = error

            try:
                # Production runs Python 3.10, which has wait_for but not timeout().
                await asyncio.wait_for(collect_prices(), timeout=QUOTE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                for kind in SEAT_TYPES:
                    if kind not in seat_prices and kind not in errors:
                        errors[kind] = QuoteError("报价查询超时，请稍后重试")
            if not seat_prices:
                raise next(iter(errors.values()))
            primary = seat_prices.get("standard") or seat_prices["premium"]
            for kind, error in errors.items():
                old = (previous.get("seat_prices") or {}).get(kind) or {}
                valid_old = (old.get("provider_seat_type_verified") is True
                             and old.get("provider_seat_type") == SEAT_TYPES[kind])
                seat_prices[kind] = {
                    **(old if valid_old else {}),
                    "seat_type": kind, "provider_seat_type": SEAT_TYPES[kind],
                    "provider_seat_type_verified": valid_old,
                    "quote_status": "stale" if valid_old else "error",
                    "last_error": str(error), "last_attempt_at": started_at.isoformat(),
                }
            quote = {
                **primary, "seat_prices": seat_prices,
                "seat_price_mode": "independent",
                "seat_price_basis": "分别预览新增 1 席当期应付费用，非整月单价；未购买席位",
                "last_error": None,
            }
        except QuoteError as error:
            await _save(db, team_id, account_id, token_encrypted, started_at, error=str(error))
            raise
        return await _save(db, team_id, account_id, token_encrypted, started_at, quote=quote)
    finally:
        _active_queries.discard(team_id)
