"""Scoped administrator API keys.

Only an HMAC digest is stored. Plaintext keys exist only at create/verify call
boundaries and must never be logged or persisted.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Deque, Iterable

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Account, ApiKey, Setting
from app.services.audit import enrich_audit_context, mark_auth_denied, set_actor
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now

ALLOWED_SCOPES = frozenset({"team.import", "team.read", "team.status", "redemptions.read"})
DEFAULT_SCOPES = frozenset({"team.import"})
_KEY_PREFIX = "tmk"
SCOPED_API_RATE_LIMIT_MAX_REQUESTS = 60
SCOPED_API_RATE_LIMIT_WINDOW_SECONDS = 60
SCOPED_API_RATE_LIMIT_MAX_BUCKETS = 20_000
MIGRATION_API_KEY_HMAC_SETTING = "migration_api_key_hmac_v1"


@dataclass(frozen=True)
class ApiKeyPrincipal:
    key_id: int
    agent_id: int
    prefix: str
    name: str
    scopes: frozenset[str]

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


class ApiKeyError(ValueError):
    """A safe API-key validation error."""


class ApiKeyIpDeniedError(ApiKeyError):
    """A valid API key was presented from a disallowed source address."""


class ScopedApiRateLimiter:
    """Bounded process-local sliding-window limiter keyed by API key and IP."""

    def __init__(
        self,
        *,
        max_requests: int = SCOPED_API_RATE_LIMIT_MAX_REQUESTS,
        window_seconds: int = SCOPED_API_RATE_LIMIT_WINDOW_SECONDS,
        max_buckets: int = SCOPED_API_RATE_LIMIT_MAX_BUCKETS,
    ):
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1, int(window_seconds))
        self.max_buckets = max(100, int(max_buckets))
        self._buckets: dict[tuple[int, str], Deque[float]] = {}
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def check(self, *, key_id: int, client_ip: str | None) -> int | None:
        identity = (int(key_id), str(client_ip or "unknown")[:128])
        now = time.monotonic()
        window_start = now - self.window_seconds
        with self._lock:
            if len(self._buckets) >= self.max_buckets and identity not in self._buckets:
                stale = [
                    bucket_key
                    for bucket_key, calls in self._buckets.items()
                    if not calls or calls[-1] < window_start
                ]
                for bucket_key in stale:
                    self._buckets.pop(bucket_key, None)
                if len(self._buckets) >= self.max_buckets:
                    oldest = min(
                        self._buckets,
                        key=lambda bucket_key: self._buckets[bucket_key][-1],
                    )
                    self._buckets.pop(oldest, None)

            calls = self._buckets.setdefault(identity, deque())
            while calls and calls[0] <= window_start:
                calls.popleft()
            if len(calls) >= self.max_requests:
                return max(1, int(calls[0] + self.window_seconds - now) + 1)
            calls.append(now)
        return None


class ApiKeyService:
    def __init__(self, secret: str | bytes | None = None):
        value = secret if secret is not None else settings.effective_encryption_key
        self._secret = value.encode("utf-8") if isinstance(value, str) else value

    def digest(self, raw_key: str) -> str:
        if not self._secret:
            raise ApiKeyError("API Key HMAC 密钥未配置")
        normalized = str(raw_key or "").strip()
        if not normalized:
            raise ApiKeyError("API Key 不能为空")
        return hmac.new(self._secret, normalized.encode("utf-8"), hashlib.sha256).hexdigest()

    async def _find_migrated_key(self, db: AsyncSession, raw_key: str) -> ApiKey | None:
        """Match only explicitly bound imported keys under their source HMAC key.

        This setting is encrypted with the current encryption key. It contains
        no plaintext API keys and grants no scopes; all ordinary checks below
        still apply to the matched database row. Do not cache it: removing a
        binding must revoke compatibility immediately.
        """
        stored = (await db.execute(
            select(Setting.value).where(Setting.key == MIGRATION_API_KEY_HMAC_SETTING)
        )).scalar_one_or_none()
        if not stored:
            return None
        try:
            payload = json.loads(encryption_service.decrypt_token(stored))
        except Exception:
            # Broken migration metadata must never expose decryption details or
            # cause acceptance of an unbound key.
            return None
        if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
            return None
        sources = payload.get("sources")
        if not isinstance(sources, list):
            return None
        matched: ApiKey | None = None
        for source in sources:
            if not isinstance(source, dict) or not isinstance(source.get("source"), str) or not source["source"].strip():
                return None
            secret = source.get("secret")
            bindings = source.get("bindings")
            if not isinstance(secret, str) or not secret or not isinstance(bindings, list):
                return None
            candidate_digest = hmac.new(secret.encode("utf-8"), str(raw_key).strip().encode("utf-8"), hashlib.sha256).hexdigest()
            for binding in bindings:
                if not isinstance(binding, dict) or type(binding.get("id")) is not int or binding["id"] <= 0:
                    return None
                bound_digest = binding.get("key_hash")
                if not isinstance(bound_digest, str) or len(bound_digest) != 64 or any(c not in "0123456789abcdef" for c in bound_digest):
                    return None
                if not hmac.compare_digest(bound_digest, candidate_digest):
                    continue
                row = (await db.execute(select(ApiKey).where(
                    ApiKey.id == binding["id"], ApiKey.key_hash == bound_digest,
                ))).scalar_one_or_none()
                if row is None or not hmac.compare_digest(str(row.key_hash), bound_digest):
                    continue
                if matched is not None and matched.id != row.id:
                    return None
                matched = row
        return matched

    @staticmethod
    def normalize_scopes(scopes: Iterable[str] | str | None) -> frozenset[str]:
        if scopes is None:
            values = set(DEFAULT_SCOPES)
        elif isinstance(scopes, str):
            values = {item.strip() for item in scopes.replace(" ", ",").split(",") if item.strip()}
        else:
            values = {str(item).strip() for item in scopes if str(item).strip()}
        if not values:
            values = set(DEFAULT_SCOPES)
        unknown = values - ALLOWED_SCOPES
        if unknown:
            raise ApiKeyError(f"不支持的 scope: {', '.join(sorted(unknown))}")
        return frozenset(values)

    @staticmethod
    def normalize_ip_allowlist(
        values: Iterable[str] | str | None,
    ) -> tuple[str, ...]:
        if values is None:
            raw_values: list[str] = []
        elif isinstance(values, str):
            stripped = values.strip()
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except (TypeError, ValueError) as exc:
                    raise ApiKeyError("IP 白名单 JSON 格式无效") from exc
                if not isinstance(decoded, list):
                    raise ApiKeyError("IP 白名单必须是 IP/CIDR 数组")
                raw_values = [str(item).strip() for item in decoded]
            else:
                raw_values = [item.strip() for item in stripped.replace("\n", ",").split(",")]
        else:
            raw_values = [str(item).strip() for item in values]

        networks: set[str] = set()
        for item in raw_values:
            if not item:
                continue
            try:
                network = ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ApiKeyError(f"无效的 IP 白名单项: {item[:64]}") from exc
            networks.add(str(network))
        if len(networks) > 100:
            raise ApiKeyError("IP 白名单最多允许 100 项")
        return tuple(sorted(networks))

    @staticmethod
    def ip_allowlist(row: ApiKey) -> tuple[str, ...]:
        value = getattr(row, "ip_allowlist_json", None)
        if not value:
            return ()
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            raise ApiKeyError("API Key 的 IP 白名单配置无效")
        if not isinstance(decoded, list):
            raise ApiKeyError("API Key 的 IP 白名单配置无效")
        return ApiKeyService.normalize_ip_allowlist(decoded)

    @staticmethod
    def _client_ip_allowed(client_ip: str | None, allowlist: tuple[str, ...]) -> bool:
        if not allowlist:
            return True
        if not client_ip:
            return False
        try:
            address = ipaddress.ip_address(str(client_ip).strip())
        except ValueError:
            return False
        return any(address in ipaddress.ip_network(network) for network in allowlist)

    @staticmethod
    def _encode_metadata(*, prefix: str, name: str, scopes: frozenset[str]) -> str:
        # ApiKey.name is String(128); keep metadata deliberately compact.
        safe_name = str(name or "Scoped API key").strip().replace("\x00", "")[:24]
        payload = {
            "p": prefix[:12],
            "s": ",".join(sorted(scopes)),
            "n": safe_name,
        }
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
        if len(encoded) > 128:
            raise ApiKeyError("API Key 名称或 scopes 过长")
        return encoded

    @staticmethod
    def metadata(row: ApiKey) -> dict[str, Any]:
        direct_prefix = str(getattr(row, "key_prefix", "") or "")[:12]
        direct_scopes = getattr(row, "scopes_json", None)
        if direct_prefix and direct_scopes:
            try:
                values = json.loads(direct_scopes)
            except (TypeError, ValueError):
                values = []
            direct_name = str(row.name or "Scoped API key")
            try:
                legacy_payload = json.loads(direct_name)
            except (TypeError, ValueError):
                legacy_payload = {}
            if isinstance(legacy_payload, dict) and legacy_payload.get("n"):
                direct_name = str(legacy_payload["n"])
            scopes = frozenset(str(item) for item in values if str(item) in ALLOWED_SCOPES)
            return {"prefix": direct_prefix, "name": direct_name[:128], "scopes": scopes}
        try:
            payload = json.loads(row.name or "{}")
        except (TypeError, ValueError):
            payload = {}
        prefix = str(payload.get("p") or "")[:12]
        name = str(payload.get("n") or row.name or "Scoped API key")[:128]
        scopes = frozenset(item for item in str(payload.get("s") or "").split(",") if item in ALLOWED_SCOPES)
        return {"prefix": prefix, "name": name, "scopes": scopes}

    async def create(
        self,
        db: AsyncSession,
        *,
        agent_id: int,
        name: str = "Scoped API key",
        scopes: Iterable[str] | str | None = None,
        expires_at: datetime | None = None,
        ip_allowlist: Iterable[str] | str | None = None,
        commit: bool = True,
    ) -> tuple[ApiKey, str, ApiKeyPrincipal]:
        owner = await db.get(Account, int(agent_id))
        if owner is None:
            raise ApiKeyError("API Key 所属账号不存在")
        if expires_at is not None and expires_at <= get_now():
            raise ApiKeyError("API Key 过期时间必须晚于当前时间")
        normalized_scopes = self.normalize_scopes(scopes)
        normalized_allowlist = self.normalize_ip_allowlist(ip_allowlist)
        for _ in range(20):
            prefix = secrets.token_hex(5)
            raw_key = f"{_KEY_PREFIX}_{prefix}_{secrets.token_urlsafe(32)}"
            digest = self.digest(raw_key)
            exists = (await db.execute(select(ApiKey.id).where(ApiKey.key_hash == digest))).scalar_one_or_none()
            if exists is None:
                break
        else:
            raise ApiKeyError("生成唯一 API Key 失败")

        metadata_name = self._encode_metadata(prefix=prefix, name=name, scopes=normalized_scopes)
        row = ApiKey(
            owner_account_id=owner.id,
            key_prefix=prefix,
            key_hash=digest,
            name=metadata_name,
            scopes_json=json.dumps(sorted(normalized_scopes), separators=(",", ":")),
            ip_allowlist_json=(
                json.dumps(normalized_allowlist, separators=(",", ":"))
                if normalized_allowlist
                else None
            ),
            status="active",
            expires_at=expires_at,
        )
        db.add(row)
        if commit:
            await db.commit()
        else:
            await db.flush()
        await db.refresh(row)
        principal = ApiKeyPrincipal(
            key_id=row.id,
            agent_id=row.agent_id,
            prefix=prefix,
            name=str(name or "Scoped API key")[:24],
            scopes=normalized_scopes,
        )
        return row, raw_key, principal

    async def verify(
        self,
        db: AsyncSession,
        raw_key: str,
        *,
        client_ip: str | None = None,
        update_last_used: bool = True,
    ) -> ApiKeyPrincipal:
        digest = self.digest(raw_key)
        row = (await db.execute(select(ApiKey).where(ApiKey.key_hash == digest))).scalar_one_or_none()
        if row is None:
            row = await self._find_migrated_key(db, raw_key)
            if row is None:
                raise ApiKeyError("API Key 无效")
        elif not hmac.compare_digest(str(row.key_hash), digest):
            raise ApiKeyError("API Key 无效")
        if row.status != "active" or row.revoked_at is not None:
            raise ApiKeyError("API Key 已撤销")
        now = get_now()
        if row.expires_at is not None and row.expires_at <= now:
            raise ApiKeyError("API Key 已过期")
        owner = await db.get(Account, row.agent_id)
        if owner is None or owner.status != "active":
            raise ApiKeyError("API Key 所属账号不可用")

        metadata = self.metadata(row)
        scopes = metadata["scopes"]
        if not scopes:
            # Legacy/unscoped rows must never gain implicit privileges.
            raise ApiKeyError("API Key 未配置 scope")
        allowlist = self.ip_allowlist(row)
        if not self._client_ip_allowed(client_ip, allowlist):
            raise ApiKeyIpDeniedError("当前 IP 不在 API Key 白名单中")

        principal = ApiKeyPrincipal(
            key_id=row.id,
            agent_id=row.agent_id,
            prefix=metadata["prefix"],
            name=metadata["name"],
            scopes=scopes,
        )
        if update_last_used:
            row.last_used_at = now
            await db.commit()
        return principal

    async def revoke(self, db: AsyncSession, key_id: int) -> ApiKey:
        row = await db.get(ApiKey, int(key_id))
        if row is None:
            raise ApiKeyError("API Key 不存在")
        if row.status != "revoked":
            row.status = "revoked"
            row.revoked_at = get_now()
            await db.commit()
        return row

    async def rotate(
        self,
        db: AsyncSession,
        key_id: int,
        *,
        revoke_old: bool = True,
        name: str | None = None,
        scopes: Iterable[str] | str | None = None,
        expires_at: datetime | None = None,
        ip_allowlist: Iterable[str] | str | None = None,
    ) -> tuple[ApiKey, str, ApiKeyPrincipal, ApiKey]:
        old_row = await db.get(ApiKey, int(key_id))
        if old_row is None:
            raise ApiKeyError("API Key 不存在")
        metadata = self.metadata(old_row)
        inherited_allowlist = self.ip_allowlist(old_row)
        try:
            new_row, raw_key, principal = await self.create(
                db,
                agent_id=old_row.agent_id,
                name=name if name is not None else metadata["name"],
                scopes=scopes if scopes is not None else metadata["scopes"],
                expires_at=(
                    expires_at
                    if expires_at is not None
                    else old_row.expires_at
                    if old_row.expires_at is None or old_row.expires_at > get_now()
                    else None
                ),
                ip_allowlist=(
                    ip_allowlist if ip_allowlist is not None else inherited_allowlist
                ),
                commit=False,
            )
            if revoke_old and old_row.status != "revoked":
                old_row.status = "revoked"
                old_row.revoked_at = get_now()
            await db.commit()
            await db.refresh(new_row)
            await db.refresh(old_row)
            return new_row, raw_key, principal, old_row
        except Exception:
            await db.rollback()
            raise


api_key_service = ApiKeyService()
scoped_api_rate_limiter = ScopedApiRateLimiter()


def get_scoped_client_ip(request: Request) -> str | None:
    """Return the peer address; proxy headers are intentionally not trusted here."""
    if request.client and request.client.host:
        return str(request.client.host).strip()[:128] or None
    return None


async def get_scoped_api_key(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> ApiKeyPrincipal:
    raw_key = request.headers.get("X-Admin-API-Key", "").strip()
    if not raw_key:
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="缺少 X-Admin-API-Key")
    client_ip = get_scoped_client_ip(request)
    try:
        principal = await api_key_service.verify(
            db,
            raw_key,
            client_ip=client_ip,
        )
    except ApiKeyIpDeniedError as exc:
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ApiKeyError as exc:
        mark_auth_denied()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    set_actor(
        actor_type="api_client",
        actor_id=str(principal.key_id),
        actor_name=f"API key {principal.prefix} ({','.join(sorted(principal.scopes))})",
        auth_method="api_key",
    )
    retry_after = scoped_api_rate_limiter.check(
        key_id=principal.key_id,
        client_ip=client_ip,
    )
    if retry_after is not None:
        enrich_audit_context(
            result="denied",
            error_code="api_key_rate_limited",
            details={"api_key_id": principal.key_id, "retry_after": retry_after},
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Scoped API 请求过于频繁",
            headers={"Retry-After": str(retry_after)},
        )
    enrich_audit_context(details={"api_key_id": principal.key_id, "scopes": sorted(principal.scopes)})
    return principal


def require_api_scope(scope: str) -> Callable[..., ApiKeyPrincipal]:
    if scope not in ALLOWED_SCOPES:
        raise ValueError(f"unknown API scope: {scope}")

    async def dependency(
        principal: ApiKeyPrincipal = Depends(get_scoped_api_key),
    ) -> ApiKeyPrincipal:
        if not principal.has_scope(scope):
            mark_auth_denied()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API Key 缺少 scope: {scope}",
            )
        return principal

    return dependency


def require_any_api_scope(*scopes: str) -> Callable[..., ApiKeyPrincipal]:
    required = frozenset(scopes)
    if not required or not required.issubset(ALLOWED_SCOPES):
        raise ValueError("invalid required API scopes")

    async def dependency(
        principal: ApiKeyPrincipal = Depends(get_scoped_api_key),
    ) -> ApiKeyPrincipal:
        if not principal.scopes.intersection(required):
            mark_auth_denied()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API Key 至少需要一个 scope: {', '.join(sorted(required))}",
            )
        return principal

    return dependency
