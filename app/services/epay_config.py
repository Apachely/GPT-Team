"""Request-local payment configuration and encrypted order credential snapshots."""
import json
from contextvars import ContextVar
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select, text, update

from app.config import settings
from app.database import get_db
from app.models import EpayRechargeOrder, Setting
from app.services.encryption import encryption_service

CONFIG_KEY = "epay_merchant_config_encrypted"
FIELDS = ("enabled", "gateway_url", "pid", "key", "notify_url", "return_url",
          "min_amount_minor", "max_amount_minor", "order_expire_minutes")
_current = ContextVar("epay_config", default=None)


def config():
    return _current.get() or settings


def defaults():
    return {**{f"epay_{name}": getattr(settings, f"epay_{name}") for name in FIELDS},
            "epay_payment_types": ["alipay", "wxpay"], "epay_allow_http_gateway": False}


def encode(values):
    return encryption_service.encrypt_token(json.dumps(values, sort_keys=True))


def decode(value):
    try:
        return json.loads(encryption_service.decrypt_token(value))
    except Exception:
        raise ValueError("支付配置无法解密，请检查服务器加密密钥") from None


async def read_config(db):
    row = await db.scalar(select(Setting).where(Setting.key == CONFIG_KEY))
    return SimpleNamespace(**(decode(row.value) if row else defaults()))


async def payment_context(db=Depends(get_db)):
    token = _current.set(await read_config(db))
    try:
        yield
    finally:
        _current.reset(token)


def payment_types():
    return list(getattr(config(), "epay_payment_types", ["alipay", "wxpay"]))


def snapshot(*, title=""):
    current = config()
    return encode({**{f"epay_{name}": getattr(current, f"epay_{name}") for name in FIELDS},
                   "epay_payment_types": payment_types(), "epay_order_title": title,
                   "epay_allow_http_gateway": bool(getattr(current, "epay_allow_http_gateway", False))})


def order_config(order):
    value = getattr(order, "merchant_config_encrypted", None)
    return SimpleNamespace(**decode(value)) if value else config()


def public_config(current):
    return {
        "enabled": current.epay_enabled, "gateway_url": current.epay_gateway_url,
        "pid": current.epay_pid, "key_configured": bool(current.epay_key),
        "allow_http_gateway": bool(getattr(current, "epay_allow_http_gateway", False)),
        "notify_url": current.epay_notify_url, "return_url": current.epay_return_url,
        "alipay_enabled": "alipay" in current.epay_payment_types,
        "wxpay_enabled": "wxpay" in current.epay_payment_types,
        "min_amount_points": str(Decimal(current.epay_min_amount_minor) / 100),
        "max_amount_points": str(Decimal(current.epay_max_amount_minor) / 100),
    }


class MerchantSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    gateway_url: str = Field(default="", max_length=1000)
    allow_http_gateway: bool = False
    pid: str = Field(default="", max_length=64, pattern=r"^[0-9]*$")
    merchant_secret: SecretStr = SecretStr("")
    notify_url: str = Field(default="", max_length=1000)
    return_url: str = Field(default="", max_length=1000)
    alipay_enabled: bool = True
    wxpay_enabled: bool = True
    max_amount_points: Decimal | None = Field(default=None, gt=0, le=1_000_000, decimal_places=2)


def callback_urls(request: Request | None = None):
    from app.services.epay import _configured_url

    origin = settings.csrf_public_origin or (str(request.base_url) if request is not None else "")
    if not origin:
        return {}
    # Resolve only during authenticated configuration, then persist. A public
    # checkout or callback's Host header must never change the destination.
    base = urlsplit(_configured_url(origin, "站点地址"))
    origin = urlunsplit((base.scheme, base.netloc, base.path.rstrip("/"), "", ""))
    return {f"epay_{name}_url": f"{origin}/pay/epay/{name}" for name in ("notify", "return")}


async def save_config(db, payload, *, request: Request | None = None):
    from app.services.epay import _configured_url, format_money, money_to_minor

    # Serialize settings updates with order creation, including legacy-order backfill.
    await db.rollback()
    async with db.begin():
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        previous = await read_config(db)
        values = vars(previous).copy()
        if "max_amount_points" in payload.model_fields_set:
            if payload.max_amount_points is None:
                raise ValueError("请填写单笔充值上限")
            maximum = money_to_minor(payload.max_amount_points)
            if maximum < int(previous.epay_min_amount_minor):
                raise ValueError(f"单笔充值上限不能低于最低充值积分 {format_money(previous.epay_min_amount_minor)}")
            values["epay_max_amount_minor"] = maximum
        secret = payload.merchant_secret.get_secret_value().strip()
        if len(secret) > 256 or any(ord(c) < 32 for c in secret):
            raise ValueError("商户密钥格式无效")
        gateway = payload.gateway_url.strip()
        values["epay_gateway_url"] = _configured_url(
            gateway, "支付接口地址", allow_http=payload.allow_http_gateway,
        ) if gateway else ""
        values["epay_allow_http_gateway"] = payload.allow_http_gateway
        try:
            automatic = callback_urls(request) if request is not None or settings.csrf_public_origin else {}
        except ValueError:
            if payload.enabled:
                raise
            automatic = {}
        for name in ("notify_url", "return_url"):
            supplied = getattr(payload, name).strip()
            values[f"epay_{name}"] = (
                _configured_url(supplied, "支付回调地址") if supplied
                else automatic.get(f"epay_{name}", getattr(previous, f"epay_{name}", ""))
            )
        values.update(epay_enabled=payload.enabled, epay_pid=payload.pid.strip(),
                      epay_key=secret or previous.epay_key,
                      epay_payment_types=[name for name in ("alipay", "wxpay") if getattr(payload, name + "_enabled")])
        if payload.enabled and (not all(values[f"epay_{name}"] for name in ("gateway_url", "pid", "key", "notify_url", "return_url"))
                                or not values["epay_payment_types"]):
            raise ValueError("启用在线充值前，请补全商户配置、至少开启一种支付方式，并通过站点域名保存设置")
        await db.execute(update(EpayRechargeOrder).where(
            EpayRechargeOrder.merchant_config_encrypted.is_(None)
        ).values(merchant_config_encrypted=encode(vars(previous))))
        row = await db.scalar(select(Setting).where(Setting.key == CONFIG_KEY).with_for_update())
        if row is None:
            row = Setting(key=CONFIG_KEY)
            db.add(row)
        row.value = encode(values)
    return public_config(SimpleNamespace(**values))
