"""操作日志服务：请求上下文、动作映射、异步单写者和查询/保留策略。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, AsyncIterator

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import OperationLog
from app.utils.redaction import fingerprint, mask, redact, serialize_details, short_redemption_code
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)

# Stable reasons contain no request values, credentials or upstream response text.
AUDIT_REASON_MESSAGES = {
    "not_authenticated": "未登录或登录会话已失效",
    "permission_denied": "当前账号没有执行此操作的权限",
    "api_key_required": "缺少接口访问密钥",
    "team_status_scope_required": "缺少 team.status 权限",
    "validation_error": "请求参数校验失败",
    "agent_login_challenge_missing": "未提交人机验证凭证",
    "agent_login_challenge_rejected": "人机验证未通过",
    "agent_login_credentials_missing": "未填写密码或邮箱验证码",
    "agent_login_rate_limited": "登录失败次数过多，请稍后再试",
    "agent_login_pending_review": "账号正在等待审核",
    "agent_login_account_unavailable": "账号当前不可用",
    "agent_login_credentials_rejected": "账号或登录凭据未通过验证",
    "agent_login_email_code_rejected": "邮箱验证码未通过验证",
    "agent_login_internal_error": "登录服务处理异常，请稍后重试",
}

_AUDIT_SEMANTIC_CODE_KEYS = frozenset({"reasoncode", "errorcode", "statuscode", "httpstatuscode", "denialerrorcode"})
_AUDIT_SECRET_ASSIGNMENT = re.compile(
    r"(?P<key>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[A-Za-z_][A-Za-z0-9_-]*|密码|密钥|令牌|验证码|卡密)"
    r"(?P<separator>\s*[:=：]\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[\[{]|[^\s,;，；}\]{}\"']+)"
)
_AUDIT_INLINE_TOKEN = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*)?")
_AUDIT_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_AUDIT_NAMED_CODE = re.compile(r"(?:兑换码|卡密)\s+[A-Za-z0-9_-]{6,}")
_AUDIT_INLINE_BEARER = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/-]+=*")
_AUDIT_CODE_LIKE = re.compile(r"\b[A-Z0-9]{4,}(?:-[A-Z0-9]{4,}){2,}\b")


def _audit_secret_key(key: Any) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", str(key).lower())
    if compact in _AUDIT_SEMANTIC_CODE_KEYS:
        return False
    return (str(key) in {"密码", "密钥", "令牌", "验证码", "卡密"}
            or compact.endswith(("token", "tokens", "code", "codes"))
            or compact in {"pwd", "secret", "auth", "bearer", "otp"}
            or any(part in compact for part in ("password", "passwd", "cookie", "authorization", "apikey", "credential", "clientsecret")))


def safe_audit_text(value: Any, *, preserve_email: bool = False) -> str | None:
    """Sanitize display text as well as structured fields, including old log rows."""
    if value is None:
        return None
    text = str(value)
    # Decode complete serialized JSON first, so nested containers, quoted keys
    # and escaped secret values receive the same key-aware treatment as objects.
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        text = json.dumps(safe_audit_details(parsed), ensure_ascii=False)
    # Consume the scheme and credential before assignment matching can remove
    # only the scheme and leave its credential behind.
    text = _AUDIT_INLINE_BEARER.sub("[凭据已隐藏]", text)

    def assignment_is_secret(match):
        key = match.group("key")
        if key.startswith('"'):
            try:
                key = json.loads(key)
            except (ValueError, TypeError):
                key = key.strip('"')
        else:
            key = key.strip("'")
        return _audit_secret_key(key)

    # A prefixed/object-literal log is not necessarily valid JSON. If a secret
    # assignment contains a container, hide its remaining text conservatively.
    for match in _AUDIT_SECRET_ASSIGNMENT.finditer(text):
        raw = match.group("value")
        if (assignment_is_secret(match) and raw.startswith(("{", "["))
                and raw not in {"[凭据已隐藏]", "[敏感值已隐藏]", "[卡密已隐藏]"}):
            text = text[:match.start("value")] + '"[敏感值已隐藏]"'
            break

    def hide_assignment(match):
        if not assignment_is_secret(match):
            return match.group(0)
        return match.group("key") + match.group("separator") + '"[敏感值已隐藏]"'

    text = _AUDIT_SECRET_ASSIGNMENT.sub(hide_assignment, text)
    text = _AUDIT_INLINE_TOKEN.sub("[凭据已隐藏]", text)
    text = _AUDIT_INLINE_BEARER.sub("[凭据已隐藏]", text)
    text = _AUDIT_CODE_LIKE.sub("[卡密已隐藏]", text)
    text = _AUDIT_NAMED_CODE.sub("兑换码 [已隐藏]", text)
    emails = []
    if preserve_email:
        def keep_email(match):
            emails.append(match.group(0))
            return f"__AUDIT_EMAIL_{len(emails) - 1}__"
        text = _AUDIT_EMAIL.sub(keep_email, text)
    text = str(redact(text, key="message"))
    for index, email in enumerate(emails):
        text = text.replace(f"__AUDIT_EMAIL_{index}__", email)
    return text[:2000]


def safe_audit_details(value: Any) -> Any:
    """Apply structured redaction and text redaction to every nested legacy value."""
    safe = redact(value)
    def clean(item):
        if isinstance(item, dict):
            return {str(key): mask(child, purpose="audit-credential") if _audit_secret_key(key) else clean(child)
                    for key, child in item.items()}
        if isinstance(item, list):
            return [clean(child) for child in item]
        return safe_audit_text(item) if isinstance(item, str) else item
    return clean(safe)

# 兼容旧导入方：默认时间线不再依赖这份白名单过滤，而按 system.* 前缀排除
# 调度事件，避免新增业务 action 因漏维护常量而从日志中消失。
BUSINESS_TIMELINE_ACTIONS = frozenset({
    "team.import", "team.delete", "team.update", "team.warranty_seat.update",
    "team.member.invite", "team.member.seat_type.update", "team.member.joined", "team.member.remove", "team.member.left",
    "team.invite.revoke", "team.device_auth.enable", "team.device_auth.batch_enable",
    "team.refresh", "team.refresh.batch", "team.info.read", "team.export", "team.export.batch",
    "code.generate", "code.delete", "code.update", "code.bulk_update", "code.batch_delete",
    "code.invalid.cleanup", "code.expired.auto", "code.restored.after_leave",
    "code.destroyed.after_leave", "code.destroyed.anonymous_member", "code.export",
    "redemption.completed", "record.withdraw",
    "auth.login", "auth.logout", "auth.password.change", "auth.access.denied",
    "agent.login", "agent.logout", "agent.application.submit", "agent.password.change",
})


@dataclass(frozen=True)
class AuditActor:
    actor_type: str = "anonymous"
    actor_id: str | None = None
    actor_name: str | None = None
    auth_method: str = "anonymous"


@dataclass(frozen=True)
class AuditRequestContext:
    request_id: str
    parent_request_id: str | None = None
    actor: AuditActor = field(default_factory=AuditActor)
    auth_denied: bool = False
    target_type: str | None = None
    target_id: str | None = None
    target_label: str | None = None
    message: str | None = None
    result: str | None = None
    error_code: str | None = None
    details: dict[str, Any] | None = None


@dataclass
class OperationLogRecord:
    request_id: str
    action: str
    category: str
    result: str
    created_at: datetime = field(default_factory=get_now)
    parent_request_id: str | None = None
    source: str = "web"
    actor_type: str = "anonymous"
    actor_id: str | None = None
    actor_name: str | None = None
    auth_method: str | None = "anonymous"
    session_fingerprint: str | None = None
    ip: str | None = None
    peer_ip: str | None = None
    user_agent: str | None = None
    method: str | None = None
    path: str | None = None
    route_name: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    target_label: str | None = None
    http_status: int | None = None
    duration_ms: int | None = None
    error_code: str | None = None
    message: str | None = None
    details: Any = None

    def model_values(self) -> dict[str, Any]:
        values = asdict(self)
        details = values.pop("details", None)
        target_label = values.get("target_label")
        message = values.get("message")
        target_type = str(values.get("target_type") or "")
        if target_type.startswith("redemption_code") or values.get("category") == "code":
            # 兑换码是凭证；目标摘要只保留不可逆短摘要，不保存完整原码。
            # 目标里可能同时带兑换邮箱（便于按邮箱溯源），邮箱保持原样、只短化卡密段。
            if target_label:
                kept = []
                for token in re.split(r"\s*·\s*", str(target_label)):
                    if not token:
                        continue
                    if "@" in token:
                        kept.append(safe_audit_text(token, preserve_email=True) or token)
                    else:
                        kept.append(short_redemption_code(token))
                values["target_label"] = " · ".join(kept)[:255] or None
            else:
                values["target_label"] = None
            reason = details.get("reason_code") if isinstance(details, dict) else None
            values["message"] = AUDIT_REASON_MESSAGES.get(reason) or {
                "success": "兑换码操作已完成", "failure": "兑换码操作失败",
                "denied": "兑换码操作被拒绝", "error": "兑换码操作异常",
            }.get(values.get("result"), "兑换码操作已记录") if message else None
        elif target_label and "@" in str(target_label):
            # 成员/邀请类任务需要清楚记录邮箱，供管理员运营排查；凭据类仍走脱敏。
            values["target_label"] = safe_audit_text(target_label, preserve_email=True)[:255]
            values["message"] = safe_audit_text(message)
        else:
            values["target_label"] = safe_audit_text(target_label) if target_label else None
            values["message"] = safe_audit_text(message)
        if values.get("target_type") == "team_member" and not target_label:
            values["target_label"] = "工作区成员"
        values["details_json"] = serialize_details(safe_audit_details(details))
        return values


_audit_context: ContextVar[AuditRequestContext | None] = ContextVar(
    "audit_request_context", default=None
)


def new_request_id() -> str:
    return uuid.uuid4().hex


def begin_request_context(
    request_id: str,
    *,
    parent_request_id: str | None = None,
    actor: AuditActor | None = None,
) -> Token:
    return _audit_context.set(
        AuditRequestContext(
            request_id=request_id,
            parent_request_id=parent_request_id,
            actor=actor or AuditActor(),
        )
    )


def end_request_context(token: Token) -> None:
    _audit_context.reset(token)


def get_audit_context() -> AuditRequestContext | None:
    return _audit_context.get()


def set_actor(
    *,
    actor_type: str,
    actor_id: str | None = None,
    actor_name: str | None = None,
    auth_method: str,
) -> AuditActor:
    """更新当前请求操作者；API key 的调用方必须传入指纹而不是原值。"""
    actor = AuditActor(
        actor_type=actor_type[:32],
        actor_id=(str(actor_id)[:255] if actor_id is not None else None),
        actor_name=(str(actor_name)[:255] if actor_name is not None else None),
        auth_method=auth_method[:32],
    )
    current = _audit_context.get()
    if current is not None:
        _audit_context.set(
            AuditRequestContext(
                request_id=current.request_id,
                parent_request_id=current.parent_request_id,
                actor=actor,
                auth_denied=current.auth_denied,
                target_type=current.target_type,
                target_id=current.target_id,
                target_label=current.target_label,
                message=current.message,
                result=current.result,
                error_code=current.error_code,
                details=current.details,
            )
        )
    return actor


def mark_auth_denied() -> None:
    current = _audit_context.get()
    if current is not None:
        _audit_context.set(
            AuditRequestContext(
                request_id=current.request_id,
                parent_request_id=current.parent_request_id,
                actor=current.actor,
                auth_denied=True,
                target_type=current.target_type,
                target_id=current.target_id,
                target_label=current.target_label,
                message=current.message,
                result=current.result,
                error_code=current.error_code,
                details=current.details,
            )
        )


def set_session_actor(user: dict[str, Any] | None) -> AuditActor:
    """从统一 Session 身份设置审计 actor；会员不能被记录为 anonymous。"""
    if not user:
        return set_actor(actor_type="anonymous", auth_method="anonymous")
    role = str(user.get("role") or "")
    actor_type = "agent" if role == "agent" else "admin" if (
        role == "super_admin" or user.get("is_admin")
    ) else "principal"
    actor_id = user.get("principal_id") or user.get("username")
    actor_name = user.get("display_name") or user.get("username") or actor_type
    return set_actor(
        actor_type=actor_type,
        actor_id=str(actor_id) if actor_id is not None else None,
        actor_name=str(actor_name),
        auth_method=str(user.get("auth_method") or "session"),
    )


def set_api_key_actor(api_key: str) -> AuditActor:
    key_fingerprint = fingerprint(api_key, purpose="api-key")
    return set_actor(
        actor_type="api_client",
        actor_id=key_fingerprint,
        actor_name="API client",
        auth_method="api_key",
    )


def enrich_audit_context(
    *,
    target_type: str | None = None,
    target_id: Any = None,
    target_label: str | None = None,
    message: str | None = None,
    result: str | None = None,
    error_code: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """补充业务语义；值会在最终落库前统一脱敏和截断。"""
    current = _audit_context.get()
    if current is None:
        return
    merged_details = dict(current.details or {})
    if details:
        merged_details.update(details)
    _audit_context.set(AuditRequestContext(
        request_id=current.request_id,
        parent_request_id=current.parent_request_id,
        actor=current.actor,
        auth_denied=current.auth_denied,
        target_type=target_type or current.target_type,
        target_id=(str(target_id)[:255] if target_id is not None else current.target_id),
        target_label=(str(target_label)[:255] if target_label else current.target_label),
        message=(str(message)[:2000] if message else current.message),
        result=(str(result)[:32] if result else current.result),
        error_code=(str(error_code)[:128] if error_code else current.error_code),
        details=merged_details or None,
    ))


# 所有管理员写路由都有显式稳定 action；其余未来写路由使用安全 fallback。
ADMIN_WRITE_ACTIONS: dict[tuple[str, str], tuple[str, str, str | None]] = {
    ("POST", "/admin/epay-recharge-orders/{order_no}/reconcile"): ("system.payment.reconcile", "wallet", "epay_recharge_order"),
    ("POST", "/admin/system-update/check"): ("system.release.check", "system", "release"),
    ("POST", "/admin/system-update/apply"): ("system.release.apply", "system", "release"),
    ("POST", "/admin/teams/{team_id}/delete"): ("team.delete", "team", "team"),
    ("POST", "/admin/teams/{team_id}/update"): ("team.update", "team", "team"),
    ("POST", "/admin/teams/{team_id}/warranty-seat"): ("team.warranty_seat.update", "team", "team"),
    ("POST", "/admin/teams/import"): ("team.import", "team", "team_collection"),
    ("POST", "/admin/oauth/openai/authorize"): ("oauth.authorize", "authentication", "oauth"),
    ("POST", "/admin/oauth/openai/parse-callback"): ("oauth.callback.parse", "authentication", "oauth"),
    ("POST", "/admin/teams/{team_id}/members/add"): ("team.member.invite", "member", "team"),
    ("POST", "/admin/teams/{team_id}/members/{user_id}/seat-type"): ("team.member.seat_type.update", "member", "team_member"),
    ("POST", "/admin/teams/{team_id}/members/{user_id}/delete"): ("team.member.remove", "member", "team_member"),
    ("POST", "/admin/teams/{team_id}/invites/revoke"): ("team.invite.revoke", "member", "team"),
    ("POST", "/admin/teams/{team_id}/enable-device-auth"): ("team.device_auth.enable", "team", "team"),
    ("POST", "/admin/teams/batch-export-json"): ("team.export.batch", "sensitive_read", "team_collection"),
    ("POST", "/admin/teams/batch-refresh"): ("team.refresh.batch", "team", "team_collection"),
    ("POST", "/admin/teams/batch-delete"): ("team.delete.batch", "team", "team_collection"),
    ("POST", "/admin/teams/batch-enable-device-auth"): ("team.device_auth.batch_enable", "team", "team_collection"),
    ("POST", "/admin/codes/generate"): ("code.generate", "code", "redemption_code"),
    ("POST", "/admin/codes/{code}/delete"): ("code.delete", "code", "redemption_code"),
    ("POST", "/admin/codes/{code}/destroy"): ("code.destroy", "code", "redemption_code"),
    ("POST", "/admin/codes/{code}/repair-usage-record"): ("redemption.record.recovered", "redemption", "redemption_record"),
    ("POST", "/admin/codes/{code}/restore-revoked-record"): ("redemption.record.restored", "redemption", "redemption_record"),
    ("POST", "/admin/codes/invalid/cleanup"): ("code.invalid.cleanup", "code", "redemption_code_collection"),
    ("POST", "/admin/codes/{code}/update"): ("code.update", "code", "redemption_code"),
    ("POST", "/admin/codes/bulk-update"): ("code.bulk_update", "code", "redemption_code_collection"),
    ("POST", "/admin/codes/batch-delete"): ("code.batch_delete", "code", "redemption_code_collection"),
    ("POST", "/admin/codes/batch-destroy"): ("code.batch_destroy", "code", "redemption_code_collection"),
    ("POST", "/admin/records/{record_id}/withdraw"): ("record.withdraw", "redemption", "redemption_record"),
    ("POST", "/admin/settings/ui-theme"): ("settings.ui_theme.update", "settings", "setting"),
    ("POST", "/admin/settings/ui-style"): ("settings.ui_style.update", "settings", "setting"),
    ("POST", "/admin/settings/profile"): ("settings.profile.update", "settings", "setting"),
    ("POST", "/admin/announcement"): ("announcement.update", "settings", "announcement"),
    ("POST", "/admin/settings/site-identity"): ("settings.site_identity.update", "settings", "setting"),
    ("POST", "/admin/settings/card-purchase"): ("settings.card_purchase.update", "settings", "setting"),
    ("POST", "/admin/settings/proxy"): ("settings.proxy.update", "settings", "setting"),
    ("POST", "/admin/settings/log-level"): ("settings.log_level.update", "settings", "setting"),
    ("POST", "/admin/settings/webhook"): ("settings.webhook.update", "settings", "setting"),
    ("POST", "/admin/settings/token-refresh"): ("settings.token_refresh.update", "settings", "setting"),
    ("POST", "/admin/settings/team-auto-refresh"): ("settings.team_auto_refresh.update", "settings", "setting"),
    ("POST", "/admin/settings/warranty"): ("settings.warranty.update", "settings", "setting"),
    ("POST", "/admin/settings/warranty-auto-kick"): ("settings.warranty_auto_kick.update", "settings", "setting"),
    ("POST", "/admin/settings/team-import"): ("settings.team_import.update", "settings", "setting"),
    ("POST", "/admin/settings/seat-safety"): ("settings.seat_safety.update", "settings", "setting"),
    ("POST", "/admin/agents"): ("agent.create", "agent", "agent"),
    ("POST", "/admin/agents/applications/{application_id}/approve"): ("agent.application.approve", "agent", "agent_application"),
    ("POST", "/admin/agents/applications/{application_id}/reject"): ("agent.application.reject", "agent", "agent_application"),
    ("POST", "/admin/agents/{agent_id}/disable"): ("agent.disable", "agent", "agent"),
    ("POST", "/admin/agents/{agent_id}/enable"): ("agent.enable", "agent", "agent"),
    ("POST", "/admin/agents/{agent_id}/delete"): ("agent.delete", "agent", "agent"),
    ("POST", "/admin/agents/{agent_id}/reset-password"): ("agent.password.reset.admin", "agent", "agent"),
    ("POST", "/admin/agents/{agent_id}/session-version"): ("agent.session.invalidate", "agent", "agent"),
    ("POST", "/admin/agents/{agent_id}/balance"): ("agent.wallet.admin_adjust", "wallet", "agent_wallet"),
    ("POST", "/admin/agents/{agent_id}/manual-level"): ("agent.level.manual", "agent", "agent"),
    ("POST", "/admin/agent-levels"): ("agent_level.create", "agent_level", "agent_level"),
    ("PUT", "/admin/agent-levels/{level_id}"): ("agent_level.update", "agent_level", "agent_level"),
    ("PATCH", "/admin/agent-levels/{level_id}"): ("agent_level.update", "agent_level", "agent_level"),
    ("POST", "/admin/agent-levels/{level_id}"): ("agent_level.update", "agent_level", "agent_level"),
    ("DELETE", "/admin/agent-levels/{level_id}"): ("agent_level.delete", "agent_level", "agent_level"),
    ("POST", "/admin/agent-levels/{level_id}/delete"): ("agent_level.delete", "agent_level", "agent_level"),
    ("POST", "/admin/card-products"): ("card_product.create", "product", "card_product"),
    ("PUT", "/admin/card-products/{product_id}"): ("card_product.update", "product", "card_product"),
    ("PATCH", "/admin/card-products/{product_id}"): ("card_product.update", "product", "card_product"),
    ("POST", "/admin/card-products/{product_id}"): ("card_product.update", "product", "card_product"),
    ("DELETE", "/admin/card-products/{product_id}"): ("card_product.delete", "product", "card_product"),
    ("POST", "/admin/card-products/{product_id}/toggle"): ("card_product.toggle", "product", "card_product"),
    ("POST", "/admin/recharge-cards"): ("recharge_card.batch.generate", "recharge", "recharge_card_batch"),
    ("POST", "/admin/recharge-cards/batches"): ("recharge_card.batch.generate", "recharge", "recharge_card_batch"),
    ("POST", "/admin/agent-orders/{order_id}/refund"): ("agent_order.refund", "order", "agent_order"),
    ("POST", "/admin/agent-orders/{order_id}/allocations/{allocation_id}/refund"): ("agent_order.allocation.refund", "order", "agent_order_allocation"),
    ("POST", "/admin/agent-invite-codes"): ("agent_invite.create.admin", "agent", "agent_invite_code"),
    ("POST", "/admin/agent-invite-codes/{invite_id}/disable"): ("agent_invite.disable.admin", "agent", "agent_invite_code"),
    ("POST", "/admin/api-keys"): ("api_key.create", "api_key", "api_key"),
    ("POST", "/admin/api-keys/{key_id}/rotate"): ("api_key.rotate", "api_key", "api_key"),
    ("POST", "/admin/api-keys/{key_id}/revoke"): ("api_key.revoke", "api_key", "api_key"),
    ("POST", "/api/v1/teams/import"): ("team.import.api", "team", "team_collection"),
}

SENSITIVE_ACTIONS: dict[tuple[str, str], tuple[str, str, str | None]] = {
    ("POST", "/redeem/verify"): ("customer.code.verify", "redemption", "redemption_code"),
    ("POST", "/redeem/warranty/status"): ("customer.warranty.status", "redemption", "warranty_card"),
    ("POST", "/redeem/warranty/confirmation"): ("customer.warranty.preview", "redemption", "warranty_card"),
    ("POST", "/redeem/warranty/confirm"): ("customer.warranty.confirm", "redemption", "warranty_card"),
    ("POST", "/redeem/warranty/operations/{token}/cancel"): ("customer.warranty.cancel", "redemption", "warranty_operation"),
    ("POST","/refresh/card/verify"):("customer.repair.card.verify","credential","credential_delivery"),
    ("POST","/refresh/card/confirm"):("customer.repair.card.confirm","credential","credential_delivery"),
    ("POST","/redeem/confirm"):("customer.redeem","redemption","redemption_code"),
    ("POST","/redeem/delivery/{token}"):("customer.download","sensitive_read","credential_delivery"),
    ("POST","/refresh/download/{token}"):("customer.repair.download","sensitive_read","refresh_job"),
    ("POST","/console-api/sms/{provider}/config"):("sms.profile.update","settings","setting"),
    ("POST","/console-api/sms/{provider}/apply"):("sms.runtime.apply","settings","setting"),
    ("POST","/console-api/sms/disable"):("sms.runtime.disable","settings","setting"),
    ("GET", "/api/v1/teams"): ("team.status.list", "sensitive_read", "team_collection"),
    ("GET", "/api/v1/teams/{team_id}/status"): ("team.status.read", "sensitive_read", "team"),
    ("GET", "/api/v1/teams/import/{task_id}"): ("team.import.status", "sensitive_read", "team_import_task"),
    ("GET", "/admin/teams/{team_id}/info"): ("team.info.read", "sensitive_read", "team"),
    ("GET", "/admin/teams/{team_id}/export-json"): ("team.export", "sensitive_read", "team"),
    ("GET", "/admin/card-products/{product_id}"): ("card_product.read", "sensitive_read", "card_product"),
    ("GET", "/admin/codes/export"): ("code.export", "sensitive_read", "redemption_code_collection"),
    ("GET", "/api/teams/{team_id}/refresh"): ("team.refresh", "sensitive_read", "team"),
    ("POST", "/auth/login"): ("auth.login", "authentication", "admin_session"),
    ("POST", "/auth/logout"): ("auth.logout", "authentication", "admin_session"),
    ("POST", "/auth/change-password"): ("auth.password.change", "authentication", "admin_account"),
    ("POST", "/warranty/enable-device-auth"): ("team.device_auth.enable", "team", "team"),
    ("POST", "/agent/auth/send-code"): ("agent.verification.send", "authentication", "email_verification"),
    ("POST", "/agent/auth/register"): ("agent.application.submit", "authentication", "agent_application"),
    ("POST", "/agent/auth/login"): ("agent.login", "authentication", "agent_session"),
    ("POST", "/agent/auth/logout"): ("agent.logout", "authentication", "agent_session"),
    ("POST", "/agent/auth/forgot"): ("agent.password.reset.request", "authentication", "email_verification"),
    ("POST", "/agent/auth/password/change"): ("agent.password.change", "authentication", "agent_account"),
    ("POST", "/agent/auth/reset"): ("agent.password.reset", "authentication", "agent_account"),
    ("POST", "/agent/auth/login-code"): ("agent.login_code.send", "authentication", "agent_session"),
    ("POST", "/agent/orders"): ("agent.order.create", "order", "agent_order"),
    ("POST", "/agent/recharge/cards"): ("agent.recharge.redeem", "wallet", "agent_wallet"),
    ("POST", "/agent/recharge/online"): ("agent.recharge.online.create", "wallet", "epay_recharge_order"),
    ("GET", "/agent/recharge/online/{order_no}"): ("agent.recharge.online.read", "wallet", "epay_recharge_order"),
    ("GET", "/pay/epay/notify"): ("agent.recharge.online.notify", "wallet", "epay_recharge_order"),
    ("POST", "/pay/epay/notify"): ("agent.recharge.online.notify", "wallet", "epay_recharge_order"),
    ("POST", "/agent/profile"): ("agent.profile.update", "agent", "agent_account"),
    ("POST", "/agent/profile/password"): ("agent.password.change", "authentication", "agent_account"),
    ("POST", "/agent/pricing"): ("agent.pricing.update", "product", "card_product"),
    ("POST", "/agent/pricing/{product_id}/inherit"): ("agent.pricing.inherit", "product", "card_product"),
}

# These reads get a meaningful label when denied without logging every successful poll.
READ_ACTIONS = {
    ("GET", "/agent/seat-inventory"): ("agent.inventory.read", "agent", "seat_inventory"),
    ("GET", "/agent"): ("agent.dashboard.read", "agent", "agent_dashboard"),
    ("GET", "/agent/"): ("agent.dashboard.read", "agent", "agent_dashboard"),
    ("GET", "/agent/auth/status"): ("agent.session.read", "authentication", "agent_session"),
    ("GET", "/agent/orders"): ("agent.orders.read", "order", "agent_order"),
    ("GET", "/agent/orders/{order_id}"): ("agent.order.read", "order", "agent_order"),
    ("GET", "/redeem/warranty/operations/{token}"): ("customer.warranty.operation", "redemption", "warranty_operation"),
}

# 纯读取类动作只在失败（越权/拒绝/报错）时留痕。成功的轮询读取每分钟都会重复，
# 逐条记录会把日志变成噪音；被拒绝的访问仍需可归因，所以按结果而非按路由过滤。
SUCCESS_NOISE_ACTIONS = frozenset({
    "team.status.list",
    "team.import.status",
    "team.status.read",
    "team.info.read",
    "card_product.read",
    "team.refresh",
})

_SENSITIVE_ACTION_NAMES = frozenset(value[0] for value in SENSITIVE_ACTIONS.values())


def is_success_noise(action: str | None, result: str | None) -> bool:
    """成功且无业务含义的读取事件：跳过落库。"""
    if result != "success":
        return False
    return str(action or "") in SUCCESS_NOISE_ACTIONS


def should_skip_denial(
    *, method: str | None, requested_action: str | None, actor_type: str | None
) -> bool:
    """匿名请求命中普通页面/接口的拒绝不落库。

    未登录爬虫和过期会话会反复命中同一批只读地址（生产上单个 IP 可重复数千次），
    逐条记录只会淹没真实事件，聚合计数已足够回答"被拒了多少次"。
    敏感读取（SENSITIVE_ACTIONS）与写操作的拒绝仍然记录，保留可归因的探测证据；
    已登录账号的拒绝也一律保留，用于排查权限配置问题。
    """
    if str(actor_type or "") != "anonymous":
        return False
    if str(method or "").upper() not in {"GET", "HEAD"}:
        return False
    return str(requested_action or "") not in _SENSITIVE_ACTION_NAMES


def is_audited_request(method: str, path: str) -> bool:
    method = method.upper()
    if method=="POST" and path.startswith(("/redeem/","/refresh/","/console-api/sms/")):
        return True
    if path.startswith("/api/v1/teams/import/") and method == "GET":
        return True
    if path.startswith("/api/v1") and method not in {"GET", "HEAD", "OPTIONS"}:
        return True
    if path.startswith("/admin") and method not in {"GET", "HEAD", "OPTIONS"}:
        return True
    if (method, path) in ADMIN_WRITE_ACTIONS or (method, path) in SENSITIVE_ACTIONS:
        return True
    if path.startswith("/agent/") and method not in {"GET", "HEAD", "OPTIONS"}:
        return True
    if path == "/pay/epay/notify":
        return True
    # 路由模板尚未解析时也覆盖动态敏感路径。
    if method == "GET" and path.startswith("/admin/teams/") and (
        path.endswith("/info") or path.endswith("/export-json")
    ):
        return True
    if method == "GET" and path.startswith("/admin/card-products/"):
        return True
    if method == "GET" and path.startswith("/api/v1/teams/") and path.endswith("/status"):
        return True
    if method == "GET" and path.startswith("/api/teams/") and path.endswith("/refresh"):
        return True
    return False


def resolve_route_template(method: str, raw_path: str) -> str:
    """解析 Starlette 尚未填充 scope['route'] 时的已知路由模板。"""
    method = method.upper()
    candidates = [
        route_path
        for candidate_method, route_path in (*ADMIN_WRITE_ACTIONS.keys(), *SENSITIVE_ACTIONS.keys(), *READ_ACTIONS.keys())
        if candidate_method == method
    ]
    # 先匹配静态段更多的模板，避免动态 code/team 段吞掉固定路径。
    candidates.sort(key=lambda path: (path.count("{"), -len(path)), reverse=False)
    for template in candidates:
        pattern = "^" + __import__("re").sub(
            r"\{[^}]+\}", r"[^/]+", template
        ) + "$"
        if __import__("re").fullmatch(pattern[1:-1], raw_path):
            return template
    return raw_path


def resolve_action(method: str, route_path: str) -> tuple[str, str, str | None]:
    method = method.upper()
    # Routers mounted under /admin or /api expose a shortened route template
    # in Starlette (for example /v1/teams). Try the public path first, then
    # the mounted prefixes so audit labels stay tied to stable actions.
    candidates = [route_path]
    for prefix in ("/admin", "/api", "/agent", "/warranty", "/auth"):
        if not route_path.startswith(prefix + "/"):
            candidates.append(prefix + route_path)
    for candidate in candidates:
        key = (method, candidate)
        if key in ADMIN_WRITE_ACTIONS:
            return ADMIN_WRITE_ACTIONS[key]
        if key in SENSITIVE_ACTIONS:
            return SENSITIVE_ACTIONS[key]
        if key in READ_ACTIONS:
            return READ_ACTIONS[key]
    safe_slug = route_path.strip("/").replace("/", ".").replace("{", "").replace("}", "")
    return f"admin.write.{method.lower()}.{safe_slug or 'root'}", "admin", None


def safe_audit_path(method: str | None, path: Any) -> str:
    """Keep known route words and placeholders, never an unknown credential segment."""
    path = str(path or "").split("?", 1)[0].split("#", 1)[0]
    if not path:
        return ""
    template = resolve_route_template(method or "GET", path)
    known = {part for _method, route in (*ADMIN_WRITE_ACTIONS, *SENSITIVE_ACTIONS, *READ_ACTIONS)
             for part in route.split("/") if part and "{" not in part}
    known.update({"api", "v1", "admin", "agent", "console-api", "json-assets", "jobs", "logs",
                  "events", "operation-logs", "tasks", "announcements", "products", "ledger", "profile"})
    return "/" + "/".join(part if part in known or re.fullmatch(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", part)
                            else "{value}" for part in template.split("/") if part)


class AuditService:
    """有界队列 + 单 writer；任何日志异常只报告，不向业务请求传播。"""

    def __init__(self, queue_size: int | None = None):
        self.queue_size = max(1, int(queue_size or settings.audit_queue_size))
        self._queue: asyncio.Queue[OperationLogRecord | None] | None = None
        self._writer_task: asyncio.Task | None = None
        self._accepting = False
        self.dropped_count = 0

    @property
    def running(self) -> bool:
        return bool(self._writer_task and not self._writer_task.done())

    async def start_writer(self) -> None:
        if self.running:
            return
        self._queue = asyncio.Queue(maxsize=self.queue_size)
        self._accepting = True
        self._writer_task = asyncio.create_task(self._writer_loop(), name="operation-log-writer")

    def enqueue(self, record: OperationLogRecord) -> bool:
        queue = self._queue
        if not self._accepting or queue is None or not self.running:
            self.dropped_count += 1
            return False
        try:
            queue.put_nowait(record)
            return True
        except asyncio.QueueFull:
            self.dropped_count += 1
            logger.warning("操作日志队列已满，丢弃日志 request_id=%s action=%s", record.request_id, record.action)
            return False
        except Exception:
            self.dropped_count += 1
            logger.exception("操作日志入队失败")
            return False

    async def _writer_loop(self) -> None:
        assert self._queue is not None
        queue = self._queue
        while True:
            item = await queue.get()
            try:
                if item is None:
                    return
                await self._write_one(item)
            except Exception:
                logger.exception("操作日志写入失败（业务不受影响）")
            finally:
                queue.task_done()

    async def _write_one(self, record: OperationLogRecord) -> None:
        async with AsyncSessionLocal() as session:
            session.add(OperationLog(**record.model_values()))
            await session.commit()

    async def flush(self, timeout: float = 10.0) -> bool:
        if self._queue is None:
            return True
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            logger.warning("操作日志 flush 超时，剩余 %s 条", self._queue.qsize())
            return False

    async def shutdown(self, timeout: float = 10.0) -> None:
        self._accepting = False
        queue, task = self._queue, self._writer_task
        if queue is None or task is None:
            return
        await self.flush(timeout=timeout)
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            await queue.put(None)
        try:
            await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._writer_task = None
        self._queue = None

    async def query_logs(
        self,
        session: AsyncSession,
        *,
        page: int = 1,
        per_page: int = 50,
        action: str | None = None,
        category: str | None = None,
        result: str | None = None,
        source: str | None = None,
        actor_type: str | None = None,
        actor_id: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        request_id: str | None = None,
        http_status: int | None = None,
        ip: str | None = None,
        method: str | None = None,
        path: str | None = None,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        search: str | None = None,
        include_system: bool = True,
        business_only: bool = False,
    ) -> dict[str, Any]:
        page = max(1, int(page))
        per_page = max(1, min(200, int(per_page)))
        filters = []
        if business_only or not include_system:
            filters.append(~OperationLog.action.startswith("system."))
        if not include_system and not business_only:
            # API import execution is a business event even though its worker
            # runs in the system process; keep it visible in the default log
            # timeline so imported Team references are not hidden behind a
            # checkbox for routine operations.
            filters.extend((
                or_(OperationLog.source != "system", OperationLog.action == "team.import.api.execute"),
                or_(OperationLog.actor_type != "system", OperationLog.action == "team.import.api.execute"),
            ))
        exact_filters = {
            OperationLog.action: action,
            OperationLog.category: category,
            OperationLog.result: result,
            OperationLog.source: source,
            OperationLog.actor_type: actor_type,
            OperationLog.actor_id: actor_id,
            OperationLog.target_type: target_type,
            OperationLog.target_id: target_id,
            OperationLog.request_id: request_id,
        }
        for column, value in exact_filters.items():
            if value not in (None, ""):
                filters.append(column == value)
        if http_status is not None:
            filters.append(OperationLog.http_status == int(http_status))
        if ip:
            filters.append(OperationLog.ip.ilike(f"%{ip.strip()}%"))
        if method:
            filters.append(OperationLog.method == method.strip().upper())
        if path:
            filters.append(OperationLog.path.ilike(f"%{path.strip()}%"))
        if started_at is not None:
            filters.append(OperationLog.created_at >= started_at)
        if ended_at is not None:
            filters.append(OperationLog.created_at <= ended_at)
        if search:
            pattern = f"%{search.strip()}%"
            filters.append(or_(
                OperationLog.action.ilike(pattern),
                OperationLog.request_id.ilike(pattern),
                OperationLog.actor_name.ilike(pattern),
                OperationLog.target_label.ilike(pattern),
                OperationLog.path.ilike(pattern),
                OperationLog.message.ilike(pattern),
            ))

        total_stmt = select(func.count(OperationLog.id)).where(*filters)
        total = int((await session.execute(total_stmt)).scalar_one())
        stmt = (
            select(OperationLog)
            .where(*filters)
            .order_by(OperationLog.created_at.desc(), OperationLog.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        items = list((await session.execute(stmt)).scalars().all())
        return {
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": max(1, (total + per_page - 1) // per_page),
        }

    async def get_log(self, session: AsyncSession, log_id: int) -> OperationLog | None:
        return await session.get(OperationLog, log_id)

    async def cleanup_retention(
        self,
        session: AsyncSession | None = None,
        *,
        retention_days: int = 30,
        batch_size: int = 1000,
    ) -> int:
        retention_days = max(1, int(retention_days))
        batch_size = max(1, min(10_000, int(batch_size)))
        cutoff = get_now() - timedelta(days=retention_days)
        owns_session = session is None
        active_session = session or AsyncSessionLocal()
        deleted_total = 0
        try:
            while True:
                ids_stmt = (
                    select(OperationLog.id)
                    .where(OperationLog.created_at < cutoff)
                    .order_by(OperationLog.id)
                    .limit(batch_size)
                )
                ids = list((await active_session.execute(ids_stmt)).scalars().all())
                if not ids:
                    break
                await active_session.execute(delete(OperationLog).where(OperationLog.id.in_(ids)))
                await active_session.commit()
                deleted_total += len(ids)
                if len(ids) < batch_size:
                    break
            return deleted_total
        except Exception:
            await active_session.rollback()
            raise
        finally:
            if owns_session:
                await active_session.close()


audit_service = AuditService()


def audit_business_event(
    action: str,
    category: str,
    *,
    target_type: str | None = None,
    target_id: Any = None,
    target_label: str | None = None,
    result: str = "success",
    message: str = "操作已完成",
    source: str = "business",
    actor_type: str = "system",
    actor_name: str = "系统",
    details: dict[str, Any] | None = None,
) -> bool:
    """写入一条业务时间线事件，字段仍经过统一脱敏。"""
    context = get_audit_context()
    actor = context.actor if context else AuditActor(
        actor_type=actor_type,
        actor_name=actor_name,
        auth_method="system" if actor_type == "system" else "session",
    )
    return audit_service.enqueue(OperationLogRecord(
        request_id=(context.request_id if context else new_request_id()),
        parent_request_id=(context.parent_request_id if context else None),
        source=source,
        actor_type=actor.actor_type,
        actor_id=actor.actor_id,
        actor_name=actor.actor_name or actor_name,
        auth_method=actor.auth_method,
        action=action,
        category=category,
        target_type=target_type,
        target_id=str(target_id)[:255] if target_id is not None else None,
        target_label=target_label,
        result=result,
        message=message,
        details=details,
    ))


@asynccontextmanager
async def audit_system_task(
    action: str,
    category: str,
    *,
    target_type: str | None = None,
    target_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """为调度任务生成独立日志；yield 的字典可由调用方补充安全统计数据。

    调用方可以设置 ``_audit_skip = True`` 表示这一轮 CPU 轮询没有产生任何实际
    动作（例如"没有成员需要清退"）。这类空跑每分钟都会发生，写进日志只会把
    真正的业务事件淹没；只有失败或确有动作时才留痕。
    """
    started = asyncio.get_running_loop().time()
    context = get_audit_context()
    task_details = dict(details or {})
    result = "success"
    error_code = None
    message = "系统任务完成"
    try:
        yield task_details
    except Exception as exc:
        result = "error"
        error_code = type(exc).__name__[:128]
        message = "系统任务执行失败"
        raise
    finally:
        explicit_result = str(task_details.pop("_audit_result", result))
        explicit_error = task_details.pop("_audit_error_code", error_code)
        explicit_message = str(task_details.pop("_audit_message", message))
        idle = bool(task_details.pop("_audit_skip", False))
        # 空跑且无异常：不落库（失败必须留下证据）。
        if idle and explicit_result == "success" and not explicit_error:
            return
        audit_service.enqueue(OperationLogRecord(
            request_id=new_request_id(),
            parent_request_id=context.request_id if context else None,
            source="system",
            actor_type="system",
            actor_id="scheduler",
            actor_name="System scheduler",
            auth_method="system",
            action=action,
            category=category,
            target_type=target_type,
            target_id=target_id,
            result=explicit_result,
            duration_ms=max(0, int((asyncio.get_running_loop().time() - started) * 1000)),
            error_code=(str(explicit_error)[:128] if explicit_error else None),
            message=explicit_message[:2000],
            details=task_details,
        ))
