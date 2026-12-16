"""Read-only SMS vendor account and catalogue management, separate from job runtime."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import re
from typing import Literal

import httpx
import anyio
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Setting
from app.services.encryption import encryption_service

Provider = Literal["smsbower", "herosms"]
ENDPOINTS = {
    "smsbower": "https://smsbower.page/stubs/handler_api.php",
    "herosms": "https://hero-sms.com/stubs/handler_api.php",
}
READ_ACTIONS = frozenset({"getBalance", "getServicesList", "getCountries", "getPrices", "getPricesV3", "getTopCountriesByService"})
PROVIDER_INFO = {
    "smsbower": {"currency": "USD", "currency_label": "美元 USD", "currency_source": "https://smsbower.app/cn/blog/transition-to-usd", "supplier_quotes": True},
    "herosms": {"currency": None, "currency_label": "平台计价单位（未确认）", "currency_source": None, "supplier_quotes": False},
}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_private_request = ContextVar("sms_catalog_private_request", default=False)


class _PrivateRequestFilter(logging.Filter):
    def filter(self, record):
        return not _private_request.get()


def _protect_vendor_logs():
    # These libraries log complete GET URLs, including the vendor API key.
    for name in list(logging.Logger.manager.loggerDict) + ["httpx"]:
        if name == "httpx" or name.startswith("httpcore"):
            logger = logging.getLogger(name)
            if not any(isinstance(f, _PrivateRequestFilter) for f in logger.filters):
                logger.addFilter(_PrivateRequestFilter())


class CatalogError(ValueError):
    pass


class CatalogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: str = Field(default="", max_length=512)
    service: str = Field(default="", max_length=80, pattern=r"^[A-Za-z0-9_-]*$")
    country: str = Field(default="", max_length=12, pattern=r"^\d*$")
    max_price: float = Field(default=0, ge=0, le=100000, allow_inf_nan=False)
    in_stock_only: bool = True


def config_key(provider: Provider) -> str:
    return f"sms_catalog_{provider}"


def revision(raw: str | None) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()


async def load_config(db: AsyncSession, provider: Provider):
    raw = await db.scalar(select(Setting.value).where(Setting.key == config_key(provider)))
    if raw is None:
        return CatalogConfig(), raw
    try:
        return CatalogConfig.model_validate_json(encryption_service.decrypt_token(raw)), raw
    except Exception:
        raise CatalogError("无法读取平台配置，请检查服务器加密设置；原配置未被覆盖") from None


def public_config(config: CatalogConfig, raw: str | None):
    return {
        "config": config.model_dump(exclude={"api_key"}),
        "has_key": bool(config.api_key), "revision": revision(raw),
    }


async def save_config(db: AsyncSession, provider: Provider, payload: dict):
    current, raw = await load_config(db, provider)
    values = dict(payload)
    if values.pop("revision", None) != revision(raw):
        raise CatalogError("平台配置已被其他页面修改，请重新打开后保存")
    clear = values.pop("clear_api_key", False)
    if not isinstance(clear, bool):
        raise CatalogError("清除密钥选项格式不正确")
    submitted = values.pop("api_key", "")
    if not isinstance(submitted, str):
        raise CatalogError("API Key 格式不正确")
    if clear and submitted.strip():
        raise CatalogError("清除密钥和填写新密钥不能同时选择")
    key = "" if clear else submitted.strip() or current.api_key
    if any(char.isspace() or ord(char) < 32 for char in key):
        raise CatalogError("API Key 不应包含空格或换行")
    try:
        config = CatalogConfig.model_validate({**current.model_dump(), **values, "api_key": key})
    except ValueError:
        raise CatalogError("平台配置格式不正确，请检查项目、国家和价格") from None
    encrypted = encryption_service.encrypt_token(config.model_dump_json())
    if raw is None:
        db.add(Setting(key=config_key(provider), value=encrypted))
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise CatalogError("平台配置已被其他页面修改，请重新打开后保存") from None
    else:
        result = await db.execute(update(Setting).where(
            Setting.key == config_key(provider), Setting.value == raw,
        ).values(value=encrypted))
        if result.rowcount != 1:
            await db.rollback()
            raise CatalogError("平台配置已被其他页面修改，请重新打开后保存")
    await db.commit()
    return public_config(config, encrypted)


async def vendor_request(provider: Provider, api_key: str, action: str, **params):
    if action not in READ_ACTIONS:
        raise CatalogError("不支持的平台查询")
    if not api_key:
        raise CatalogError("请先保存 API Key")
    _protect_vendor_logs()
    token = _private_request.set(True)
    try:
        with anyio.fail_after(12):
            async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
                async with client.stream("GET", ENDPOINTS[provider], params={
                    "api_key": api_key, "action": action, **params,
                }) as response:
                    if response.status_code in (401, 403):
                        raise CatalogError("平台拒绝访问，请检查 API Key、IP 白名单或平台访问限制")
                    if response.status_code == 429:
                        raise CatalogError("平台查询过于频繁，请稍后重试")
                    if response.status_code != 200:
                        raise CatalogError("平台暂时不可用，请稍后重试")
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > MAX_RESPONSE_BYTES:
                            raise CatalogError("平台返回数据过大，请缩小查询范围")
        text = content.decode("utf-8-sig").strip()
        if text in {"BAD_KEY", "ERROR_KEY", "BAD_ACTION", "NO_ACCESS", "WRONG_API_KEY"}:
            raise CatalogError("平台密钥无效或当前账户无此查询权限")
        if action == "getBalance" and text.startswith("ACCESS_BALANCE:"):
            return amount(text.split(":", 1)[1])
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise CatalogError("平台响应格式不受支持") from None
        if isinstance(data, dict) and (
            data.get("status") in (0, False, "error", "failed")
            or data.get("success") is False or "error" in data
        ):
            raise CatalogError("平台未完成查询，请检查密钥权限和平台状态")
        return data
    except (httpx.HTTPError, TimeoutError):
        raise CatalogError("连接平台超时或网络异常，请稍后重试") from None
    except UnicodeError:
        raise CatalogError("平台响应编码不受支持") from None
    finally:
        _private_request.reset(token)


def amount(value) -> str:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0:
            raise InvalidOperation
        return format(result, "f")
    except (InvalidOperation, ValueError):
        raise CatalogError("平台价格或余额格式不正确") from None


def services(data):
    rows = data.get("services") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise CatalogError("平台项目列表格式不受支持")
    result = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("code") or not row.get("name"):
            raise CatalogError("平台项目列表格式不受支持")
        result.append({"id": str(row["code"]), "name": str(row["name"])})
    return result


def countries(data):
    if isinstance(data, dict):
        data = list(data.values())
    if not isinstance(data, list):
        raise CatalogError("平台国家列表格式不受支持")
    result = []
    for row in data:
        if not isinstance(row, dict) or "id" not in row:
            raise CatalogError("平台国家列表格式不受支持")
        if str(row.get("visible", 1)) == "0":
            continue
        result.append({
            "id": str(row["id"]),
            "name": str(row.get("chn") or row.get("eng") or row.get("rus") or row["id"]),
        })
    return result


def prices(data):
    if not isinstance(data, (dict, list)):
        raise CatalogError("平台报价列表格式不受支持")
    result = []
    entries = enumerate(data) if isinstance(data, list) else data.items()
    for country, service_map in entries:
        if service_map is None:
            continue
        if not isinstance(service_map, dict):
            raise CatalogError("平台报价列表格式不受支持")
        for service, quote in service_map.items():
            if not isinstance(quote, dict) or "cost" not in quote or "count" not in quote:
                raise CatalogError("平台报价列表格式不受支持")
            try:
                stock = Decimal(str(quote["count"]))
                if not stock.is_finite() or stock < 0 or stock != stock.to_integral_value():
                    raise ValueError
            except (ValueError, InvalidOperation):
                raise CatalogError("平台库存格式不正确") from None
            result.append({"country": str(country), "service": str(service),
                           "price": amount(quote["cost"]), "stock": int(stock)})
    return result


def supplier_prices(data):
    if not isinstance(data, dict):
        raise CatalogError("平台供应商报价格式不受支持")
    result = []
    for country, service_map in data.items():
        if service_map is None:
            continue
        if not re.fullmatch(r"\d{1,12}", str(country)) or not isinstance(service_map, dict):
            raise CatalogError("平台供应商地区格式不正确")
        for project, suppliers in service_map.items():
            if not isinstance(suppliers, dict):
                raise CatalogError("平台供应商列表格式不正确")
            for supplier, quote in suppliers.items():
                if not isinstance(quote, dict) or not re.fullmatch(r"\d{1,12}", str(supplier)) or str(quote.get("provider_id")) != str(supplier):
                    raise CatalogError("平台供应商编号格式不正确")
                parsed = prices({country: {project: {"cost": quote.get("price"), "count": quote.get("count")}}})[0]
                result.append({**parsed, "provider_id": str(supplier), "tier": "unknown"})
    return result


def gold_ranks(data, country_data):
    if not isinstance(data, dict) or not isinstance(country_data, (dict, list)):
        raise CatalogError("平台黄金档位格式不受支持")
    aliases = {}
    def slug(value):
        return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
    entries = country_data.values() if isinstance(country_data, dict) else country_data
    for item in entries:
        if not isinstance(item, dict) or not str(item.get("id", "")).isdigit():
            continue
        cid = str(item["id"])
        for name in (cid, item.get("eng", ""), item.get("slug", "")):
            if name:
                aliases.setdefault(slug(name), set()).add(cid)
    result = {}
    for country_rank, (country, suppliers) in enumerate(data.items(), 1):
        matches = aliases.get(slug(country), set())
        if len(matches) != 1 or not isinstance(suppliers, dict):
            continue
        cid = next(iter(matches))
        for supplier_rank, (supplier, quote) in enumerate(suppliers.items(), 1):
            if str(supplier).isdigit() and isinstance(quote, dict) and "price" in quote and "count" in quote:
                result[(cid, str(supplier))] = [country_rank, supplier_rank]
    return result


async def quote_catalogue(provider: Provider, key: str, project: str, country="", *, ranking=True):
    params = {"service": project, **({"country": country} if country else {})}
    warnings = []
    if provider == "smsbower":
        try:
            rows = supplier_prices(await vendor_request(provider, key, "getPricesV3", **params))
            source = "getPricesV3"
        except CatalogError:
            rows = [{**row, "provider_id": "", "tier": "unknown"} for row in prices(await vendor_request(provider, key, "getPrices", **params))]
            source = "getPrices"
            warnings.append("供应商明细暂不可用，当前为国家汇总报价，不能指定供应商或档位。")
        if ranking and source == "getPricesV3":
            try:
                tops, country_data = await asyncio.gather(vendor_request(provider, key, "getTopCountriesByService", service=project), vendor_request(provider, key, "getCountries"))
                ranks = gold_ranks(tops, country_data)
                for row in rows:
                    if (row["country"], row["provider_id"]) in ranks:
                        row.update(tier="gold", rank=ranks[(row["country"], row["provider_id"])])
            except CatalogError:
                warnings.append("黄金档位查询失败，未将未知档位推断成白银。")
    else:
        rows = [{**row, "provider_id": "", "tier": "unknown"} for row in prices(await vendor_request(provider, key, "getPrices", **params))]
        source = "getPrices"
    return {"rows": [row for row in rows if row["service"] == project and (not country or row["country"] == country)],
            "source": source, "warnings": warnings, **PROVIDER_INFO[provider],
            "updated_at": datetime.now(timezone.utc).isoformat()}


async def catalogue(provider: Provider, key: str):
    async def part(action, parse, **params):
        try:
            return {"value": parse(await vendor_request(provider, key, action, **params))}
        except CatalogError as exc:
            return {"error": str(exc)}
    balance, project_list, country_list = await asyncio.gather(
        part("getBalance", amount),
        part("getServicesList", services, lang="cn"),
        part("getCountries", countries),
    )
    return {"balance": balance, "services": project_list, "countries": country_list, **PROVIDER_INFO[provider],
            "updated_at": datetime.now(timezone.utc).isoformat()}
