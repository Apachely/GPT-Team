"""Persist production defaults separately from the existing application proxy."""
from __future__ import annotations

import hashlib
import json
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.models import Setting
from app.services.encryption import encryption_service

CONFIG_KEY = "production_runtime_config"
SECRET_FIELDS = {"proxy_url", "proxy_pool", "dynamic_proxy_url", "proxy_password", "sms_api_key"}


class SmsOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str = Field(min_length=1, max_length=12, pattern=r"^\d+$")
    provider_id: str = Field(default="", max_length=12, pattern=r"^\d*$")
    max_price: float = Field(gt=0, le=1000, allow_inf_nan=False)


class ProductionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executor: Literal["unconfigured", "browser"] = "unconfigured"
    concurrency: int = Field(default=1, ge=1, le=20)
    add_phone_concurrency: int = Field(default=3, ge=1, le=10)
    account_op_concurrency: int = Field(default=3, ge=1, le=10)
    # 独立通道：加入工作区与测活各自成队，不再和补授权/核验共享 account_op_concurrency
    # 的批次名额；这两个值控制同一批账号内同时处理的账号数。
    join_concurrency: int = Field(default=10, ge=1, le=200)
    liveness_concurrency: int = Field(default=30, ge=1, le=500)
    email_timeout: int = Field(default=180, ge=30, le=900)
    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_delay: int = Field(default=30, ge=5, le=3600)
    proxy_mode: Literal["direct", "static", "dynamic"] = "direct"
    proxy_url: str = Field(default="", max_length=2000)
    proxy_pool: str = Field(default="", max_length=20000)
    dynamic_proxy_url: str = Field(default="", max_length=2000)
    proxy_username: str = Field(default="", max_length=255)
    proxy_password: str = Field(default="", max_length=1000)
    proxy_lease_seconds: int = Field(default=300, ge=30, le=86400)
    sms_platform: Literal["disabled", "custom", "smsbower", "herosms"] = "disabled"
    sms_base_url: str = Field(default="", max_length=2000)
    sms_api_key: str = Field(default="", max_length=2000)
    sms_service: str = Field(default="", max_length=128)
    sms_country: str = Field(default="", max_length=128)
    sms_max_price: float = Field(default=0, ge=0, le=1000, allow_inf_nan=False)
    sms_offers: list[SmsOffer] = Field(default_factory=list, max_length=20)
    sms_budget: float = Field(default=0, ge=0, le=100000, allow_inf_nan=False)
    sms_timeout: int = Field(default=180, ge=30, le=900)
    sms_reuse_phone: bool = False
    sms_phone_success_max: int = Field(default=1, ge=1, le=10)

    @field_validator('dynamic_proxy_url', mode='before')
    @classmethod
    def normalize_dynamic_url(cls,value):
        if not value:return ''
        from app.services.runtime_proxy import normalize_extraction_url
        return normalize_extraction_url(value)

    @model_validator(mode="after")
    def validate_channels(self):
        for field in ("proxy_url", "dynamic_proxy_url", "sms_base_url"):
            value = getattr(self, field)
            if value:
                try:
                    url = urlsplit(value)
                    schemes = {"http", "https", "socks5", "socks5h"} if field == "proxy_url" else {"http", "https"}
                    valid = url.scheme in schemes and bool(url.hostname) and not any(c.isspace() for c in value)
                except ValueError:
                    valid = False
                if not valid:
                    raise ValueError(f"{field} 地址格式不正确")
        for line in self.proxy_pool.splitlines():
            if line.strip():
                url = urlsplit(line.strip())
                if url.scheme not in {"http", "https", "socks5", "socks5h"} or not url.hostname:
                    raise ValueError("静态代理池每行须为完整代理地址")
        if self.proxy_mode == "static" and not (self.proxy_url or self.proxy_pool):
            raise ValueError("请填写静态代理地址或代理池")
        if self.proxy_mode == "dynamic" and not self.dynamic_proxy_url:
            raise ValueError("请填写动态代理提取地址")
        if self.sms_platform != "disabled":
            builtin = self.sms_platform in ("smsbower", "herosms")
            required = (self.sms_api_key, self.sms_service, self.sms_country)
            if not builtin:
                required = required + (self.sms_base_url,)
            if not all(required):
                raise ValueError("请完整填写 SMS 密钥、服务和国家" + ("" if builtin else "及通道地址"))
            if self.sms_max_price <= 0 or (self.sms_budget and self.sms_budget < self.sms_max_price):
                raise ValueError("单号最高价须大于零；人工预算须覆盖单号最高价，预算为零时按批次自动计算")
            identities = [(offer.country, offer.provider_id) for offer in self.sms_offers]
            if len(set(identities)) != len(identities):
                raise ValueError("接码报价不能重复选择")
            if self.sms_offers and (self.sms_country != self.sms_offers[0].country or any(offer.max_price > self.sms_max_price for offer in self.sms_offers)):
                raise ValueError("已选报价与首选地区或单号最高价不一致")
            if self.sms_platform != "smsbower" and any(offer.provider_id for offer in self.sms_offers):
                raise ValueError("此平台尚未提供已验证的供应商选择接口")
        return self


def revision(raw: str | None) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()


async def load_config(db: AsyncSession) -> tuple[ProductionConfig, str | None]:
    raw = await db.scalar(select(Setting.value).where(Setting.key == CONFIG_KEY))
    if not raw:
        return ProductionConfig(), raw
    try:
        return ProductionConfig.model_validate_json(encryption_service.decrypt_token(raw)), raw
    except Exception as exc:
        raise ValueError("无法读取已保存的运行配置，请检查加密密钥；原配置未被覆盖") from exc


def public_config(config: ProductionConfig, raw: str | None) -> dict:
    values = config.model_dump()
    configured = sorted(name for name in SECRET_FIELDS if values[name])
    for name in SECRET_FIELDS:
        values.pop(name)
    return {"success": True, "config": values, "configured_secrets": configured, "revision": revision(raw), "executor_ready": (config.executor == "browser")}


async def save_config(db: AsyncSession, data: dict) -> dict:
    current, raw = await load_config(db)
    if data.pop("revision", None) != revision(raw):
        raise ValueError("配置已被其他页面修改，请重新打开配置后再保存")
    values = current.model_dump()
    for name in SECRET_FIELDS:
        if str(data.pop(f"clear_{name}", "")).lower() in {"1", "true", "on"}:
            values[name] = ""
        elif data.get(name):
            values[name] = data[name]
        data.pop(name, None)
    values.update(data)
    config = ProductionConfig.model_validate(values)
    encrypted = encryption_service.encrypt_token(json.dumps(config.model_dump(), ensure_ascii=False))
    if raw is None:
        db.add(Setting(key=CONFIG_KEY, value=encrypted))
        try:
            await db.flush()
        except IntegrityError as exc:
            raise ValueError("配置已被其他页面修改，请重新打开后保存") from exc
    else:
        result = await db.execute(update(Setting).where(Setting.key == CONFIG_KEY, Setting.value == raw).values(value=encrypted))
        if result.rowcount != 1:
            raise ValueError("配置已被其他页面修改，请重新打开后保存")
    await db.commit()
    return public_config(config, encrypted)


async def snapshot_config(db: AsyncSession) -> tuple[str, int]:
    config, _ = await load_config(db)
    return encryption_service.encrypt_token(config.model_dump_json()), config.max_attempts
