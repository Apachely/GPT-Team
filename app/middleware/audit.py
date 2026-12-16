"""纯 ASGI 操作日志中间件，不读取或缓存请求 body。"""
from __future__ import annotations

import json
import re
import time
import logging
from typing import Any

from app.services.audit import (
    AUDIT_REASON_MESSAGES,
    AuditActor,
    OperationLogRecord,
    audit_service,
    begin_request_context,
    end_request_context,
    get_audit_context,
    is_audited_request,
    is_success_noise,
    new_request_id,
    resolve_action,
    resolve_route_template,
    safe_audit_path,
    set_session_actor,
    should_skip_denial,
)
from app.utils.redaction import fingerprint, short_redemption_code

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
performance_logger = logging.getLogger("app.performance")
_INT_SEGMENT_RE = re.compile(r"(?<=/)(?:[0-9]{1,18})(?=/|$)")
_LONG_SEGMENT_RE = re.compile(r"(?<=/)[A-Za-z0-9_-]{16,}(?=/|$)")
_CODE_PATH_RE = re.compile(
    r"^/admin/codes/(?!export$|invalid(?:/|$)|generate$|bulk-update$|batch-delete$)[^/]+(?P<suffix>/.*)?$"
)
_TEAM_PATH_RE = re.compile(
    r"^/(admin|api)/teams/(?!import$|batch-export-json$|batch-refresh$|batch-delete$|batch-enable-device-auth$)[^/]+(?P<suffix>/.*)?$"
)
_SCOPED_IMPORT_PATH_RE = re.compile(r"^/api/v1/teams/import(?:/[^/]+)?$")


def _header_map(scope: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in scope.get("headers", []):
        try:
            result[key.decode("latin-1").lower()] = value.decode("latin-1")
        except Exception:
            continue
    return result


def _safe_request_id(value: str | None) -> str | None:
    if value and _REQUEST_ID_RE.fullmatch(value):
        return value
    return None


def _safe_path(path: str) -> str:
    """路由无法解析时归一化动态段，尤其绝不把兑换码写进 path。"""
    if _SCOPED_IMPORT_PATH_RE.match(path):
        return "/api/v1/teams/import/{task_id}" if path.count("/") >= 5 else "/api/v1/teams/import"
    if _CODE_PATH_RE.match(path):
        match = _CODE_PATH_RE.match(path)
        return "/admin/codes/{code}" + ((match.group("suffix") or "") if match else "")
    if _TEAM_PATH_RE.match(path):
        match = _TEAM_PATH_RE.match(path)
        prefix = "/admin" if path.startswith("/admin/") else "/api"
        return f"{prefix}/teams/{{team_id}}" + ((match.group("suffix") or "") if match else "")
    path = _INT_SEGMENT_RE.sub("{id}", path)
    return _LONG_SEGMENT_RE.sub("{value}", path)[:512]


def _extract_target(route_path: str, path_params: dict[str, Any], target_type: str | None):
    target_id = None
    target_label = None
    if "user_id" in path_params:
        team_id = str(path_params.get("team_id", ""))
        user_id = str(path_params["user_id"])
        target_id = f"team:{team_id}/user:{fingerprint(user_id, purpose='user-id')}"
        target_label = f"Team #{team_id} 成员" if team_id else "工作区成员"
    elif "team_id" in path_params:
        target_id = str(path_params["team_id"])
        target_label = f"Team #{target_id}"
    elif "record_id" in path_params:
        target_id = str(path_params["record_id"])
        target_label = f"Record #{target_id}"
    elif "code" in path_params:
        target_id = fingerprint(path_params["code"], purpose="redemption-code")
        target_label = short_redemption_code(path_params["code"])
    elif target_type == "setting":
        target_id = route_path.rsplit("/", 1)[-1][:255]
        target_label = "系统设置"
    else:
        for key, label in (("allocation_id", "订单卡密记录"), ("order_id", "订单"),
                           ("product_id", "商品"), ("agent_id", "代理"),
                           ("application_id", "代理申请"), ("level_id", "代理等级")):
            value = str(path_params.get(key) or "")
            if value.isdigit():
                target_id, target_label = value, f"{label} #{value}"
                break
    return target_id, target_label


def _status_result(status_code: int) -> tuple[str, str | None, str]:
    if 200 <= status_code < 400:
        return "success", None, "操作成功"
    if status_code in {401, 403}:
        return "denied", f"http_{status_code}", "认证或授权被拒绝"
    if status_code == 422:
        return "failure", "validation_error", "请求校验失败"
    if 400 <= status_code < 500:
        return "failure", f"http_{status_code}", "操作失败"
    return "error", f"http_{status_code}", "操作异常"


def _response_denial_detail(body: bytes) -> tuple[str | None, str | None]:
    """Recognize approved error reasons; arbitrary response text is never logged."""
    if not body:
        return None, None
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (TypeError, ValueError, UnicodeError):
        payload = None
    detail = payload.get("detail", payload.get("error", payload.get("message"))) if isinstance(payload, dict) else payload
    if isinstance(detail, dict):
        code = detail.get("code") or detail.get("error_code")
        message = detail.get("message") or detail.get("error") or detail.get("detail")
        if isinstance(code, str) and code in AUDIT_REASON_MESSAGES:
            return code, AUDIT_REASON_MESSAGES[code]
        detail = message
    approved = {
        "未登录": "not_authenticated", "登录已过期": "not_authenticated",
        "登录状态已失效": "not_authenticated", "Not authenticated": "not_authenticated",
        "缺少 X-Admin-API-Key": "api_key_required", "缺少 team.status 权限": "team_status_scope_required",
        "权限不足": "permission_denied", "无权访问": "permission_denied", "Forbidden": "permission_denied",
        "账号正在等待审核": "agent_login_pending_review",
        "账号或凭据错误": "agent_login_credentials_rejected",
        "密码或邮箱验证码必填": "agent_login_credentials_missing",
        "登录失败次数过多，请稍后再试": "agent_login_rate_limited",
    }
    code = approved.get(detail) if isinstance(detail, str) else None
    return (code, AUDIT_REASON_MESSAGES[code]) if code else (None, None)


class AuditMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = _header_map(scope)
        request_id = _safe_request_id(headers.get("x-request-id")) or new_request_id()
        parent_request_id = _safe_request_id(headers.get("x-parent-request-id"))
        session = scope.get("session") or {}
        user = session.get("user") if isinstance(session, dict) else None
        initial_actor = AuditActor()
        if isinstance(user, dict):
            role = str(user.get("role") or "")
            if role == "agent":
                actor_type = "agent"
            elif role == "super_admin" or user.get("is_admin"):
                actor_type = "admin"
            else:
                actor_type = "principal"
            actor_id = str(user.get("principal_id") or user.get("username") or "") or None
            actor_name = str(user.get("display_name") or user.get("username") or actor_type)
            initial_actor = AuditActor(actor_type, actor_id, actor_name, str(user.get("auth_method") or "session"))
        token = begin_request_context(
            request_id,
            parent_request_id=parent_request_id,
            actor=initial_actor,
        )
        if initial_actor.actor_type in {"admin", "agent", "principal"}:
            set_session_actor(user)

        method = str(scope.get("method") or "").upper()
        raw_path = str(scope.get("path") or "/")
        should_audit = is_audited_request(method, raw_path)
        started = time.perf_counter()
        status_code: int | None = None
        response_complete = False
        raised: BaseException | None = None
        raised_error_code: str | None = None
        response_body_preview = bytearray()
        response_is_json = False

        async def audit_send(message):
            nonlocal status_code, response_complete, response_body_preview, response_is_json
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 200))
                response_headers = list(message.get("headers", []))
                response_is_json = any(key.lower() == b"content-type" and b"json" in value.lower()
                                       for key, value in response_headers)
                response_headers = [
                    (key, value)
                    for key, value in response_headers
                    if key.lower() != b"x-request-id"
                ]
                response_headers.append((b"x-request-id", request_id.encode("ascii")))
                elapsed_ms = max(0, (time.perf_counter() - started) * 1000)
                response_headers.append((b"server-timing", f"app;dur={elapsed_ms:.1f}".encode("ascii")))
                if elapsed_ms >= 1000:
                    route_path = getattr(scope.get("route"), "path", "<unmatched>")
                    performance_logger.warning(
                        "slow_http method=%s route=%s status=%s duration_ms=%.1f request_id=%s",
                        method, route_path, status_code, elapsed_ms, request_id)
                message = dict(message)
                message["headers"] = response_headers
            elif message.get("type") == "http.response.body":
                # Only bounded JSON error responses; no requests, successful data or downloads.
                if response_is_json and status_code and status_code >= 400 and len(response_body_preview) < 4096:
                    chunk = message.get("body") or b""
                    if isinstance(chunk, bytes):
                        response_body_preview.extend(chunk[: 4096 - len(response_body_preview)])
                if not message.get("more_body", False):
                    response_complete = True
            await send(message)

        try:
            await self.app(scope, receive, audit_send)
        except Exception as exc:
            raised = exc
            raised_error_code = type(exc).__name__[:128]
            if status_code is None:
                status_code = 500
                # ServerErrorMiddleware sits outside user middleware and therefore
                # cannot add our request ID after an unhandled exception.  Emit a
                # safe response here when no response has started yet.
                try:
                    await audit_send({
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [(b"content-type", b"application/json")],
                    })
                    await audit_send({
                        "type": "http.response.body",
                        "body": b'{"detail":"Internal Server Error"}',
                        "more_body": False,
                    })
                    raised = None
                except Exception:
                    pass
            if raised is not None:
                raise
        finally:
            try:
                context = get_audit_context()
                # Auth dependencies can reject otherwise read-only/dynamic
                # routes. Keep those denials for attribution even when the
                # route was not otherwise in the business audit allowlist.
                if should_audit or (context and context.auth_denied):
                    route = scope.get("route")
                    route_path = getattr(route, "path", None)
                    safe_route_path = str(route_path) if route_path else _safe_path(
                        resolve_route_template(method, raw_path)
                    )
                    # Mounted routers expose shortened templates such as
                    # /v1/teams or /card-products/{product_id}. Prefer the
                    # canonical public path when it maps to a known action.
                    canonical_route_path = resolve_route_template(method, raw_path)
                    if canonical_route_path != raw_path:
                        safe_route_path = canonical_route_path
                    safe_route_path = safe_audit_path(method, safe_route_path)
                    # 初始 raw path 只能做候选判断；解析到模板后重新匹配动作。
                    action, category, target_type = resolve_action(method, safe_route_path)
                    path_params = scope.get("path_params") or {}
                    target_id, target_label = _extract_target(safe_route_path, path_params, target_type)
                    if context:
                        target_type = context.target_type or target_type
                        target_id = context.target_id or target_id
                        target_label = context.target_label or target_label
                    # 保留被拒绝前实际尝试的动作/目标。日志主动作仍使用
                    # auth.access.denied，详情中则能明确回答“哪一个操作被拒绝”。
                    requested_action = action
                    requested_category = category
                    requested_target_type = target_type
                    requested_target_id = target_id
                    requested_target_label = target_label
                    audit_auth_denied = bool(context and context.auth_denied)
                    # 命中降噪规则时只跳过落库，不用 return：这里位于 finally 内，
                    # return 会把仍在传播的异常吞掉。
                    skip_record = False
                    if should_audit or audit_auth_denied:
                        actor = context.actor if context else initial_actor
                        final_status = int(status_code or (500 if raised else 200))
                        result, error_code, message = _status_result(final_status)
                        if context and context.result:
                            result = context.result
                        if context and context.error_code:
                            error_code = context.error_code
                        if context and context.message:
                            message = context.message
                        if audit_auth_denied:
                            # 匿名访客对只读地址的重复拒绝不再逐条落库（见函数注释）。
                            if should_skip_denial(
                                method=method,
                                requested_action=requested_action,
                                actor_type=actor.actor_type,
                            ):
                                skip_record = True
                            action, category, target_type = (
                                "auth.access.denied", "authentication", "protected_resource"
                            )
                            result, error_code, message = "denied", "authentication_rejected", "认证或授权被拒绝"
                        denial_code, denial_detail = _response_denial_detail(bytes(response_body_preview))
                        details = {
                            "response_complete": response_complete,
                            **(context.details if context and context.details else {}),
                        }
                        if final_status >= 400:
                            reason_code = details.get("reason_code") or denial_code
                            if not reason_code and final_status == 422:
                                reason_code = "validation_error"
                            if reason_code in AUDIT_REASON_MESSAGES:
                                details["reason_code"] = reason_code
                                details["reason_recorded"] = True
                                message = AUDIT_REASON_MESSAGES[reason_code]
                                error_code = reason_code
                            else:
                                details["reason_recorded"] = bool(context and context.message)
                        if audit_auth_denied:
                            details.update({
                                "requested_action": requested_action,
                                "requested_category": requested_category,
                                "requested_target_type": requested_target_type,
                                "requested_target_id": requested_target_id,
                                "requested_target_label": requested_target_label,
                                "request_path": safe_route_path[:512],
                            })
                            if denial_code:
                                details["denial_error_code"] = denial_code
                            if denial_detail:
                                details["denial_detail"] = denial_detail
                            # 业务依赖给出的稳定 code 优先于通用的认证错误。
                            if denial_code:
                                error_code = denial_code
                            if denial_detail:
                                message = denial_detail
                        peer = scope.get("client")
                        peer_ip = str(peer[0])[:128] if peer else None
                        forwarded = headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
                        real_ip = headers.get("x-real-ip", "").strip()
                        client_ip = (forwarded or real_ip or peer_ip or "unknown")[:128]
                        cookie = headers.get("cookie")
                        # 成功的轮询读取不落库（越权/失败仍记录，见 is_success_noise）。
                        if not skip_record and not is_success_noise(action, result):
                            audit_service.enqueue(OperationLogRecord(
                            request_id=request_id,
                            parent_request_id=parent_request_id,
                            source="web",
                            actor_type=actor.actor_type,
                            actor_id=actor.actor_id,
                            actor_name=actor.actor_name,
                            auth_method=actor.auth_method,
                            session_fingerprint=fingerprint(cookie, purpose="session-cookie") if cookie else None,
                            ip=client_ip,
                            peer_ip=peer_ip,
                            user_agent=headers.get("user-agent", "")[:512] or None,
                            method=method[:16],
                            path=safe_route_path[:512],
                            route_name=(getattr(route, "name", None) or getattr(scope.get("endpoint"), "__name__", None)),
                            action=action,
                            category=category,
                            target_type=target_type,
                            target_id=target_id,
                            target_label=target_label,
                            result=result,
                            http_status=final_status,
                            duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                            error_code=(raised_error_code or error_code),
                            message=message,
                            details=details,
                            ))
            except Exception:
                # 审计绝不能让正常业务请求失败。
                pass
            finally:
                end_request_context(token)
