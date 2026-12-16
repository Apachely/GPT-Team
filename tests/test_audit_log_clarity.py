"""Action, target and failure evidence remain useful without exposing credentials."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from starlette.requests import Request

from app.middleware.audit import AuditMiddleware
from app.models import OperationLog
from app.routes import agent_auth
from app.routes.operation_logs import _detail, _summary
from app.services.account_auth import AuthenticationError
from app.services.audit import (
    OperationLogRecord, begin_request_context, end_request_context, get_audit_context,
    is_audited_request, mark_auth_denied, resolve_action, resolve_route_template, safe_audit_path,
    safe_audit_details, safe_audit_text,
)
from app.services.mail import VerificationError
from app.services.turnstile import TurnstileConfig, TurnstileVerification


class AuditLogProjectionTests(unittest.TestCase):
    def test_token_and_code_field_variants_are_redacted_without_hiding_reason_codes(self):
        values = {"confirmation_token": "synthetic-short-secret", "operationToken": "synthetic-operation-secret",
                  "turnstile_token": "synthetic-challenge-secret", "recovery_code": "synthetic-recovery-code",
                  "nested": [{"recovery_codes": ["synthetic-array-secret"], "session_token": "synthetic-session-secret"}],
                  "reason_code": "agent_login_challenge_rejected", "error_code": "http_400", "status_code": 400,
                  "denial_error_code": "team_status_scope_required"}
        safe = safe_audit_details(values)
        encoded = json.dumps(safe)
        for secret in ("synthetic-short-secret", "synthetic-operation-secret", "synthetic-challenge-secret",
                       "synthetic-recovery-code", "synthetic-array-secret", "synthetic-session-secret"):
            self.assertNotIn(secret, encoded)
        for key in ("reason_code", "error_code", "status_code", "denial_error_code"):
            self.assertEqual(safe[key], values[key])

    def test_quoted_json_and_object_text_redacts_nested_escaped_secret_values(self):
        values = {"password": 'synthetic-json-password-"quoted"-\\-tail-secret',
                  "nested": [{"access_token": "synthetic-json-token", "confirmation_token": "synthetic-nested-token"}],
                  "reason_code": "agent_login_challenge_rejected"}
        for text in (json.dumps(values), "response=" + json.dumps(values),
                     "payload={'recovery_codes': ['synthetic-first-secret', 'synthetic-second-secret']}",
                     '{"pass\\u0077ord": "synthetic-unicode-secret"}',
                     'payload={"password":"synthetic-nested-secret"}',
                     'upstream {"nested":{"password":"synthetic-nested-secret"}}',
                     'payload=[{"confirmation_token":"synthetic-nested-secret"}]',
                     'request data={"auth":{"password":"synthetic-nested-secret"}}'):
            with self.subTest(format=text[:15]):
                safe = safe_audit_text(text)
                for fragment in ("synthetic-json-password", "tail-secret", "synthetic-json-token", "synthetic-nested-token",
                                 "synthetic-first-secret", "synthetic-second-secret", "synthetic-unicode-secret", "synthetic-nested-secret"):
                    self.assertNotIn(fragment, safe)
        self.assertIn('"reason_code": "agent_login_challenge_rejected"', safe_audit_text(json.dumps(values)))

    def test_authorization_schemes_are_consumed_with_the_entire_credential(self):
        for scheme in ("Bearer", "Basic"):
            for label in ("Authorization: ", "'Authorization': ", '"Authorization": '):
                with self.subTest(scheme=scheme, label=label):
                    self.assertNotIn("synthetic-auth-secret", safe_audit_text(label + scheme + " synthetic-auth-secret"))

    def test_plain_and_email_target_labels_are_sanitized_before_storage(self):
        for label in ("password=synthetic-label-secret", "owner@example.com password=synthetic-label-secret"):
            with self.subTest(email="@" in label):
                values = OperationLogRecord(request_id="safe-label", action="team.update", category="team",
                    result="failure", target_type="team", target_label=label).model_values()
                self.assertNotIn("synthetic-label-secret", json.dumps(values, default=str))
                if "@" in label:
                    self.assertIn("owner@example.com", values["target_label"])

    def test_inventory_denial_preserves_filter_action_and_explains_attempt(self):
        log = OperationLog(action="auth.access.denied", category="authentication", result="denied",
            actor_type="anonymous", path="/agent/seat-inventory", method="GET", http_status=401,
            message="未登录", ip="203.0.113.8", details_json=json.dumps({
                "requested_action": "admin.write.get.agent.seat-inventory", "denial_detail": "未登录",
                "request_path": "/agent/seat-inventory", "response_complete": True,
            }))
        result = _summary(log)
        self.assertEqual(result["action"], "auth.access.denied")
        self.assertEqual(result["effective_action"], "agent.inventory.read")
        self.assertEqual(result["action_label"], "读取会员席位库存")
        self.assertEqual(result["target_display"], "会员可用席位库存")
        self.assertIn("匿名请求", result["actor_display"])
        self.assertIn("未登录", result["message"])
        self.assertFalse(is_audited_request("GET", "/agent/seat-inventory"), "Successful polls must not flood audit logs")

    def test_historical_login_400_does_not_invent_password_failure(self):
        result = _summary(OperationLog(action="agent.login", category="authentication", result="failure",
            actor_type="anonymous", method="POST", path="/agent/auth/login", http_status=400,
            message="操作失败", details_json='{"response_complete":true}'))
        self.assertEqual(result["action_label"], "会员登录")
        self.assertEqual(result["target_display"], "会员登录会话")
        self.assertEqual(result["failure_reason"], "历史日志未记录具体原因（HTTP 400）")
        self.assertFalse(result["reason_recorded"])
        self.assertNotIn("密码错误", result["operation_summary"])

    def test_legacy_strings_and_paths_hide_secrets_but_keep_operational_email(self):
        log = OperationLog(action="auth.access.denied", category="authentication", result="denied",
            actor_type="anonymous", actor_name="password=actor-secret", ip="password=ip-secret",
            user_agent="Bearer ua-secret-token", method="GET", path="/unknown/SHORT-CARD-VALUE",
            target_label="Team #5 · owner@example.com", message="password=message-secret",
            details_json=json.dumps({"password": "nested-secret", "code": "ABCD-EFGH-IJKL",
                "request_path": "/unknown/SHORT-CARD-VALUE?token=query-secret",
                "explanation": "password=free-text-secret Bearer inline-secret-token"}))
        result = _detail(log)
        encoded = json.dumps(result, ensure_ascii=False)
        for secret in ("actor-secret", "ip-secret", "ua-secret-token", "SHORT-CARD-VALUE", "message-secret",
                       "nested-secret", "ABCD-EFGH-IJKL", "query-secret", "free-text-secret", "inline-secret-token"):
            self.assertNotIn(secret, encoded)
        self.assertIn("owner@example.com", result["target_display"])

    def test_dynamic_code_and_operation_paths_are_always_templates(self):
        for method, path, expected in (
            ("POST", "/admin/codes/SHORTCODE/update", "/admin/codes/{code}/update"),
            ("GET", "/redeem/warranty/operations/short-token", "/redeem/warranty/operations/{token}"),
            ("POST", "/redeem/warranty/operations/short-token/cancel", "/redeem/warranty/operations/{token}/cancel"),
        ):
            with self.subTest(path=path):
                self.assertEqual(safe_audit_path(method, path), expected)

    def test_legacy_revoke_message_does_not_invent_destroyed_cards(self):
        for details, expected in (({}, "历史日志未记录关联卡密销毁数量"),
                                  ({"destroyed_count": 0}, "没有需要销毁"),
                                  ({"destroyed_count": 2}, "已同步销毁 2 张")):
            with self.subTest(details=details):
                log = OperationLog(action="team.invite.revoke", category="member", result="success",
                    message="已撤回对 member@example.com 的邀请，绑定卡密已销毁", details_json=json.dumps(details))
                self.assertIn(expected, _summary(log)["message"])


class AuditErrorResponseTests(unittest.IsolatedAsyncioTestCase):
    async def capture(self, status, payload, *, denied=False, path="/agent/auth/login", method="POST",
                      expect_records=1, path_params=None, session=None):
        records = []
        async def app(scope, receive, send):
            if denied:
                mark_auth_denied()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": json.dumps(payload).encode(), "more_body": False})
        async def receive():
            raise AssertionError("Audit middleware must never inspect the request body")
        async def send(_message):
            pass
        scope = {"type": "http", "method": method, "path": path, "headers": [],
                 "client": ("127.0.0.1", 1234), "session": session if session is not None else {},
                 "path_params": path_params or {},
                 "route": SimpleNamespace(path=resolve_route_template(method, path), name="offline")}
        with patch("app.middleware.audit.audit_service", SimpleNamespace(enqueue=records.append)):
            await AuditMiddleware(app)(scope, receive, send)
        self.assertEqual(len(records), expect_records)
        return records[0].model_values() if records else None

    async def test_known_denial_has_reason_and_raw_response_is_not_saved(self):
        # 敏感读取的拒绝必须留痕：reason code 要能解释，且绝不保存原始响应里的凭据。
        values = await self.capture(403, {"detail": "缺少 team.status 权限", "token": "response-secret"},
                                    denied=True, path="/admin/teams/15/info", method="GET",
                                    path_params={"team_id": "15"})
        self.assertEqual(values["error_code"], "team_status_scope_required")
        self.assertEqual(json.loads(values["details_json"])["requested_action"], "team.info.read")
        self.assertNotIn("response-secret", json.dumps(values, default=str))

    async def test_anonymous_repeated_read_denial_is_aggregated_not_logged_per_hit(self):
        """匿名访客反复扫只读地址不再逐条落库（此前单 IP 可刷出数千条）。"""
        await self.capture(401, {"detail": "未登录"}, denied=True,
                           path="/agent/seat-inventory", method="GET", expect_records=0)

    async def test_authenticated_denial_is_still_recorded(self):
        """已登录账号的拒绝仍要记录，用于排查权限配置问题（与匿名降噪区分）。"""
        values = await self.capture(
            403, {"detail": "未授权"}, denied=True, path="/agent/seat-inventory", method="GET",
            session={"user": {"role": "agent", "principal_id": 7, "username": "tester"}},
        )
        self.assertEqual(values["actor_type"], "agent")
        self.assertEqual(json.loads(values["details_json"])["requested_action"], "agent.inventory.read")

    async def test_unknown_400_reason_and_validation_input_never_log_submitted_secrets(self):
        for status, payload in ((400, {"detail": "password=short-password code=ABCD-EFGH-IJKL"}),
                                (422, {"detail": [{"input": "short-password", "loc": ["body", "password"]}]})):
            with self.subTest(status=status):
                values = await self.capture(status, payload)
                encoded = json.dumps(values, default=str)
                self.assertNotIn("short-password", encoded)
                self.assertNotIn("ABCD-EFGH-IJKL", encoded)
                details = json.loads(values["details_json"])
                self.assertEqual(details["reason_recorded"], status == 422)


class AgentLoginAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agent_auth._rate_attempts.clear()

    def tearDown(self):
        agent_auth._rate_attempts.clear()

    async def attempt(self, *, exception=None, challenge=False, token=None, password="test-password-secret", code=None):
        request = Request({"type": "http", "method": "POST", "path": "/agent/auth/login",
                           "headers": [], "client": ("203.0.113.1", 1234), "session": {}})
        data = agent_auth.AgentLoginRequest(identifier="operator@example.com", password=password, code=code, turnstile_token=token)
        context_token = begin_request_context("offline-login")
        try:
            with patch.object(agent_auth.turnstile_service, "get_config", AsyncMock(return_value=TurnstileConfig(challenge, "site", "secret"))), \
                 patch.object(agent_auth.turnstile_service, "verify", AsyncMock(return_value=TurnstileVerification(False, "provider-secret-detail"))), \
                 patch.object(agent_auth.account_service, "authenticate_password", AsyncMock(side_effect=exception)), \
                 patch.object(agent_auth.account_service, "authenticate_email_code", AsyncMock(side_effect=exception)):
                with self.assertRaises(HTTPException):
                    await agent_auth.login(data, request, SimpleNamespace())
            context = get_audit_context()
            self.assertEqual(context.actor.actor_type, "anonymous")
            values = OperationLogRecord(request_id=context.request_id, action="agent.login", category="authentication",
                result=context.result, error_code=context.error_code, message=context.message, details=context.details,
                target_type=context.target_type, target_label=context.target_label).model_values()
            encoded = json.dumps(values, default=str)
            for secret in ("test-password-secret", "provider-secret-detail", "challenge-token-secret", "123456", "operator@example.com"):
                self.assertNotIn(secret, encoded)
            self.assertIn("o***@example.com", encoded)
            return context
        finally:
            end_request_context(context_token)

    async def test_challenge_and_missing_credential_failures_have_specific_safe_reasons(self):
        for kwargs, expected in (
            ({"challenge": True}, "agent_login_challenge_missing"),
            ({"challenge": True, "token": "challenge-token-secret"}, "agent_login_challenge_rejected"),
            ({"password": None}, "agent_login_credentials_missing"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual((await self.attempt(**kwargs)).error_code, expected)

    async def test_authentication_failures_keep_separate_reasons_without_actor_guessing(self):
        for exception, expected in (
            (AuthenticationError("账号正在等待审核"), "agent_login_pending_review"),
            (AuthenticationError("账号不可用"), "agent_login_account_unavailable"),
            (AuthenticationError("账号或凭据错误"), "agent_login_credentials_rejected"),
            (VerificationError("secret-verification-code"), "agent_login_email_code_rejected"),
            (RuntimeError("internal-password-secret"), "agent_login_internal_error"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual((await self.attempt(exception=exception)).error_code, expected)


class InviteRevokeSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_message_only_claims_actual_destroyed_card_count(self):
        from app.services.team import team_service
        from app.services.redemption import redemption_service
        for count in (0, 2, None):
            with self.subTest(count=count):
                team = SimpleNamespace(id=1, status="active", pool_type="normal", account_id="offline-team", email="owner@example.com")
                db = AsyncMock()
                db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: team)
                update = {"success": True, "success_count": count}
                with patch.object(team_service, "ensure_access_token", AsyncMock(return_value="offline-token")), \
                     patch.object(team_service.chatgpt_service, "delete_invite", AsyncMock(return_value={"success": True})), \
                     patch.object(team_service, "mark_team_email_mapping_removed", AsyncMock()), \
                     patch.object(team_service, "sync_team_info", AsyncMock()), \
                     patch.object(team_service, "_reset_error_status", AsyncMock()), \
                     patch.object(redemption_service, "destroy_team_email_codes", AsyncMock(return_value=update)):
                    result = await team_service.revoke_team_invite(1, "member@example.com", db)
                self.assertTrue(result["success"])
                self.assertEqual(result["destroyed_count"], count)
                self.assertNotIn("绑定卡密已销毁", result["message"])
                if count == 2:
                    self.assertIn("已同步销毁 2 张", result["message"])
                else:
                    self.assertNotIn("已同步销毁", result["message"])
