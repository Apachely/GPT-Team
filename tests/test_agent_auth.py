"""统一账号/代理认证最小契约测试。

当前分支故意不包含 agent-platform 模型；集成测试在模型合并分支运行。
这里用轻量 fake session/model 覆盖不依赖业务表的安全契约。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import Boolean, Column, DateTime, Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from starlette.requests import Request

from app.config import settings
from app.models import Account
from app.dependencies.auth import require_admin, get_principal, require_super_admin_session
from app.services.account_auth import (
    AuthenticationError,
    ROLE_AGENT,
    ROLE_SUPER_ADMIN,
    STATUS_PENDING,
    account_session_payload,
)
from app.services.mail import EmailVerificationService, VerificationError
from app.services.agent_registration import InviteError
from app.services.turnstile import TurnstileConfig, TurnstileVerification


class FakeDB:
    def __init__(self, account):
        self.account = account

    async def get(self, model, identity):
        return self.account if identity == self.account.id else None

    async def scalar(self, statement):
        return self.account


class AccountMapDB:
    def __init__(self, *accounts):
        self.accounts = {account.id: account for account in accounts}

    async def get(self, model, identity):
        return self.accounts.get(identity)


def request_with_session(user):
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": {"user": user}})


class AuthContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_unversioned_admin_cookie_requires_fresh_login(self):
        account = SimpleNamespace(
            id=12, username="admin", email="admin@example.test", role=ROLE_SUPER_ADMIN,
            status="active", display_name="管理员", session_version=7,
            must_change_password=False,
        )
        request = request_with_session({
            "username": "admin", "is_admin": True, "role": ROLE_SUPER_ADMIN,
            "display_name": "管理员", "auth_method": "password",
        })
        with patch("app.dependencies.auth.get_model", return_value=Account):
            with self.assertRaises(HTTPException) as raised:
                await get_principal(request, FakeDB(account))
        self.assertEqual(raised.exception.status_code, 401)
        self.assertNotIn("principal_id", request.session["user"])

    async def test_current_admin_password_cannot_fall_back_to_legacy_hash(self):
        from app.services.account_auth import AccountService
        service = AccountService()
        current = SimpleNamespace(id=12, password_hash="current-hash")
        legacy = AsyncMock(return_value={"success": True})
        with (
            patch.object(service, "active_super_admins", new=AsyncMock(return_value=[current])),
            patch("app.services.account_auth.auth_service._verify_password_detailed", return_value=None),
            patch("app.services.account_auth.auth_service.verify_admin_login", new=legacy),
        ):
            with self.assertRaises(AuthenticationError):
                await service.authenticate_super_admin_password_only(SimpleNamespace(), "old-password")
        legacy.assert_not_awaited()

    async def test_disabled_admin_cannot_fall_back_to_legacy_hash(self):
        from app.services.account_auth import AccountService
        service = AccountService()
        legacy = AsyncMock(return_value={"success": True})
        with (
            patch.object(service, "active_super_admins", new=AsyncMock(return_value=[])),
            patch("app.services.account_auth.auth_service.verify_admin_login", new=legacy),
        ):
            with self.assertRaises(AuthenticationError):
                await service.authenticate_super_admin_password_only(
                    SimpleNamespace(scalar=AsyncMock(return_value=12)), "old-password")
        legacy.assert_not_awaited()

    async def test_legacy_admin_status_does_not_claim_authentication(self):
        from app.routes import auth
        result = await auth.get_auth_status(
            request_with_session({"username": "admin", "is_admin": True}), SimpleNamespace())
        self.assertFalse(result["authenticated"])

    async def test_legacy_migration_cannot_return_existing_customer(self):
        from app.services.account_auth import AccountBootstrapSettings, AccountService
        service = AccountService(AccountBootstrapSettings(super_admin_email="existing@example.com"))
        existing = SimpleNamespace(id=1, status="active", role=ROLE_AGENT, password_hash="hash")
        with patch.object(service, "find_by_email", new=AsyncMock(return_value=existing)):
            with self.assertRaises(AuthenticationError):
                await service.migrate_legacy_super_admin(SimpleNamespace(), password="old-password")

    async def test_legacy_admin_session_cannot_survive_disabled_account(self):
        account = SimpleNamespace(
            id=13, username="admin", email="admin@example.test", role=ROLE_SUPER_ADMIN,
            status="disabled", display_name="管理员", session_version=1,
            must_change_password=False,
        )
        request = request_with_session({"username": "admin", "is_admin": True})
        with patch("app.dependencies.auth.get_model", return_value=Account):
            with self.assertRaises(HTTPException) as raised:
                await get_principal(request, FakeDB(account))
        self.assertEqual(raised.exception.status_code, 401)
    async def test_agent_cannot_require_admin(self):
        account = SimpleNamespace(id=7, username="agent1", email="agent@example.test", role=ROLE_AGENT,
                                  status="active", display_name="Agent", session_version=2)
        user = account_session_payload(account, "password")
        with patch("app.dependencies.auth.get_model", return_value=SimpleNamespace):
            with self.assertRaises(Exception) as raised:
                await require_admin(request_with_session(user), FakeDB(account))
        self.assertEqual(getattr(raised.exception, "status_code", None), 403)

    async def test_super_admin_session_succeeds(self):
        account = SimpleNamespace(id=8, username="admin", email="admin@example.test", role=ROLE_SUPER_ADMIN,
                                  status="active", display_name="管理员", session_version=4)
        user = account_session_payload(account, "password")
        with patch("app.dependencies.auth.get_model", return_value=SimpleNamespace):
            request = request_with_session(user)
            principal = await get_principal(request, FakeDB(account))
            self.assertEqual(
                (await require_super_admin_session(request, principal))["role"],
                ROLE_SUPER_ADMIN,
            )

    async def test_session_version_invalidates_cookie(self):
        account = SimpleNamespace(id=9, username="agent2", email="agent2@example.test", role=ROLE_AGENT,
                                  status="active", display_name="Agent 2", session_version=3)
        user = account_session_payload(account, "password")
        user["session_version"] = 2
        with patch("app.dependencies.auth.get_model", return_value=SimpleNamespace):
            with self.assertRaises(Exception) as raised:
                await get_principal(request_with_session(user), FakeDB(account))
        self.assertEqual(getattr(raised.exception, "status_code", None), 401)

    def test_pending_status_is_not_login_allowed(self):
        from app.services.account_auth import AccountService
        with self.assertRaises(AuthenticationError):
            AccountService._assert_login_allowed(SimpleNamespace(status=STATUS_PENDING, role=ROLE_AGENT))

    def test_agent_login_rate_limit_uses_peer_ip_not_forwarded_header(self):
        from app.routes import agent_auth
        request = Request({
            "type": "http", "method": "POST", "path": "/agent/auth/login",
            "headers": [(b"x-forwarded-for", b"198.51.100.88")],
            "client": ("203.0.113.44", 12345), "session": {},
        })
        self.assertEqual(agent_auth._client_ip(request), "203.0.113.44")

    def test_invite_is_required(self):
        with self.assertRaises(InviteError):
            asyncio.run(_validate_empty_invite())

    def test_invalid_invite_is_rejected(self):
        with self.assertRaises(InviteError):
            asyncio.run(_validate_invalid_invite())

    async def test_invite_owner_must_be_active(self):
        from app.services.agent_registration import AgentRegistrationService

        owner = SimpleNamespace(
            id=11, role=ROLE_AGENT, status="disabled", billing_parent_id=None
        )
        invite = SimpleNamespace(
            id=21, agent_id=owner.id, invite_type="agent", status="active",
            max_uses=1, reserved_uses=0, consumed_uses=0, depth=2,
            root_agent_id=owner.id, expires_at=None, revoked_at=None,
        )
        with (
            patch.object(AgentRegistrationService, "get_invite", new=AsyncMock(return_value=invite)),
            patch("app.services.agent_registration.get_model", return_value=SimpleNamespace),
            self.assertRaisesRegex(InviteError, "邀请人不可用"),
        ):
            await AgentRegistrationService.validate_invite(AccountMapDB(owner), "INVITE")

    async def test_invite_depth_uses_bounded_setting(self):
        from app.services.agent_registration import AgentRegistrationService

        owner = SimpleNamespace(
            id=12, role=ROLE_AGENT, status="active", billing_parent_id=None
        )
        invite = SimpleNamespace(
            id=22, agent_id=owner.id, invite_type="agent", status="active",
            max_uses=1, reserved_uses=0, consumed_uses=0, depth=2,
            root_agent_id=owner.id, expires_at=None, revoked_at=None,
        )
        with (
            patch.object(AgentRegistrationService, "get_invite", new=AsyncMock(return_value=invite)),
            patch("app.services.agent_registration.get_model", return_value=SimpleNamespace),
            patch.object(settings, "agent_referral_max_depth", 1),
            self.assertRaisesRegex(InviteError, "最大深度"),
        ):
            await AgentRegistrationService.validate_invite(AccountMapDB(owner), "INVITE")

        with patch.object(settings, "agent_referral_max_depth", 999):
            self.assertEqual(AgentRegistrationService.referral_max_depth(), 5)
        with patch.object(settings, "agent_referral_max_depth", -10):
            self.assertEqual(AgentRegistrationService.referral_max_depth(), 1)


async def _validate_empty_invite():
    from app.services.agent_registration import AgentRegistrationService
    await AgentRegistrationService.validate_invite(SimpleNamespace(), "")


async def _validate_invalid_invite():
    from app.services.agent_registration import AgentRegistrationService
    with patch("app.services.agent_registration.AgentRegistrationService.get_invite", return_value=None):
        await AgentRegistrationService.validate_invite(SimpleNamespace(), "NOT-A-REAL-CODE")


class AgentAuthRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.routes import agent_auth

        agent_auth._rate_attempts.clear()
        self.turnstile_patch = patch.object(
            agent_auth.turnstile_service,
            "get_config",
            new=AsyncMock(return_value=TurnstileConfig(False, "", "")),
        )
        self.turnstile_patch.start()
        self.registration_patch = patch.object(
            agent_auth.settings_service, "is_agent_registration_enabled",
            new=AsyncMock(side_effect=lambda db: bool(agent_auth.settings.agent_registration_enabled)),
        )
        self.registration_patch.start()

    def tearDown(self):
        from app.routes import agent_auth

        agent_auth._rate_attempts.clear()
        self.turnstile_patch.stop()
        self.registration_patch.stop()

    @staticmethod
    def _request(ip="203.0.113.10"):
        return Request({
            "type": "http", "method": "POST", "path": "/agent/auth/login",
            "headers": [], "client": (ip, 12345), "session": {}, "query_string": b"",
        })

    async def test_agent_login_uses_ip_and_account_rate_limit(self):
        from app.routes import agent_auth

        data = agent_auth.AgentLoginRequest(identifier="agent@example.test", password="wrong")
        authenticate = AsyncMock(side_effect=AuthenticationError("different internal message"))
        with (
            patch.object(agent_auth.account_service, "authenticate_password", new=authenticate),
            patch.dict(agent_auth._RATE_LIMITS, {"login": 2}),
            patch("app.services.pow_challenge.require_pow"),
        ):
            for _ in range(2):
                with self.assertRaises(HTTPException) as raised:
                    await agent_auth.login(data, self._request(), SimpleNamespace())
                self.assertEqual(raised.exception.status_code, 401)
                self.assertEqual(raised.exception.detail, "账号或凭据错误")

            with self.assertRaises(HTTPException) as raised:
                await agent_auth.login(data, self._request(), SimpleNamespace())
            self.assertEqual(raised.exception.status_code, 429)
            self.assertEqual(authenticate.await_count, 2)

            # 同一 IP 的另一账号使用独立组合键，不被前一个账号连带锁定。
            other = agent_auth.AgentLoginRequest(identifier="other@example.test", password="wrong")
            with self.assertRaises(HTTPException) as raised:
                await agent_auth.login(other, self._request(), SimpleNamespace())
            self.assertEqual(raised.exception.status_code, 401)
            self.assertEqual(authenticate.await_count, 3)

    async def test_successful_login_clears_failure_count(self):
        from app.routes import agent_auth

        account = SimpleNamespace(
            id=33, username="agent33", email="agent33@example.test", role=ROLE_AGENT,
            status="active", display_name="Agent 33", session_version=1,
        )
        request = self._request()
        data = agent_auth.AgentLoginRequest(identifier=account.email, password="correct")
        key = agent_auth._rate_key(request, "login", account.email)
        agent_auth._rate_attempts[key] = (1, agent_auth.time.monotonic())
        with (
            patch.object(agent_auth.account_service, "authenticate_password", new=AsyncMock(return_value=account)),
            patch.object(agent_auth, "audit_business_event"),
            patch("app.services.pow_challenge.require_pow"),
        ):
            result = await agent_auth.login(data, request, SimpleNamespace())
        self.assertTrue(result["success"])
        self.assertNotIn(key, agent_auth._rate_attempts)

    async def test_password_reset_can_clear_all_account_login_throttles(self):
        from app.routes import agent_auth

        now = agent_auth.time.monotonic()
        agent_auth._rate_attempts[("login", "203.0.113.1", "agent33")] = (10, now)
        agent_auth._rate_attempts[("login", "203.0.113.2", "agent33@example.test")] = (10, now)
        agent_auth._rate_attempts[("login", "203.0.113.3", "other-agent")] = (10, now)

        agent_auth.clear_login_attempts_for_account("Agent33", "AGENT33@example.test")

        self.assertNotIn(("login", "203.0.113.1", "agent33"), agent_auth._rate_attempts)
        self.assertNotIn(("login", "203.0.113.2", "agent33@example.test"), agent_auth._rate_attempts)
        self.assertIn(("login", "203.0.113.3", "other-agent"), agent_auth._rate_attempts)

    def test_login_page_only_uses_configured_turnstile(self):
        template = (Path(__file__).parents[1] / "app" / "templates" / "agent" / "login.html").read_text(encoding="utf-8")
        self.assertNotIn("solvePow", template)
        self.assertNotIn("pow_challenge", template)
        self.assertNotIn("登录已限速并启用人机防护", template)
        self.assertNotIn('onsubmit="handleAgentLogin(event)"', template)
        self.assertIn("challenges.cloudflare.com/turnstile/v0/api.js", template)
        self.assertIn('id="agentLoginTurnstile"', template)
        self.assertNotIn('id="agtPowShield"', template)
        self.assertNotIn("正在进行环境监测", template)

    async def test_login_uses_real_turnstile_when_enabled(self):
        from app.routes import agent_auth

        account = SimpleNamespace(
            id=34, username="agent34", email="agent34@example.test", role=ROLE_AGENT,
            status="active", display_name="Agent 34", session_version=1,
        )
        data = agent_auth.AgentLoginRequest(
            identifier=account.email,
            password="correct",
            turnstile_token="verified-token",
        )
        with (
            patch.object(agent_auth.turnstile_service, "get_config", new=AsyncMock(return_value=TurnstileConfig(True, "site", "secret"))),
            patch.object(agent_auth.turnstile_service, "verify", new=AsyncMock(return_value=TurnstileVerification(True))) as verify,
            patch.object(agent_auth.account_service, "authenticate_password", new=AsyncMock(return_value=account)),
            patch.object(agent_auth, "audit_business_event"),
        ):
            result = await agent_auth.login(data, self._request(), SimpleNamespace())
        self.assertTrue(result["success"])
        verify.assert_awaited_once()

    async def test_pending_agent_login_returns_waiting_for_review(self):
        from app.routes import agent_auth

        data = agent_auth.AgentLoginRequest(
            identifier="pending@example.test", password="password123"
        )
        authenticate = AsyncMock(side_effect=AuthenticationError("账号正在等待审核"))
        with (
            patch.object(agent_auth.account_service, "authenticate_password", new=authenticate),
            patch("app.services.pow_challenge.require_pow"),
        ):
            with self.assertRaises(HTTPException) as raised:
                await agent_auth.login(data, self._request(), SimpleNamespace())
        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(raised.exception.detail, "账号正在等待审核")
        self.assertNotIn(
            agent_auth._rate_key(self._request(), "login", data.identifier),
            agent_auth._rate_attempts,
        )

    async def test_pending_agent_cannot_request_login_code(self):
        from app.routes import agent_auth

        account = SimpleNamespace(
            id=44,
            email="pending@example.com",
            role=ROLE_AGENT,
            status=STATUS_PENDING,
        )
        find = AsyncMock(return_value=account)
        send = AsyncMock()
        with (
            patch.object(agent_auth.account_service, "find_by_email", new=find),
            patch.object(agent_auth.email_verification_service, "send", new=send),
        ):
            with self.assertRaises(HTTPException) as raised:
                await agent_auth.send_login_code(
                    agent_auth.LoginCodeRequest(email=account.email),
                    self._request(),
                    SimpleNamespace(),
                )
        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(raised.exception.detail, "账号正在等待审核")
        send.assert_not_awaited()

    async def test_registration_gate_blocks_page_send_and_register(self):
        from app.routes import agent_auth

        request = self._request()
        send_data = agent_auth.SendCodeRequest(
            invite_code="INVITE", email="new-agent@example.com"
        )
        register_data = agent_auth.RegisterRequest(
            invite_code="INVITE", username="new-agent",
            email="new-agent@example.com", code="123456",
            contact_type="qq", contact_value="12345678",
            password="password123", confirm="password123",
        )
        send = AsyncMock()
        verify = AsyncMock()
        with (
            patch.object(agent_auth.settings, "agent_registration_enabled", False),
            patch.object(agent_auth.email_verification_service, "send", new=send),
            patch.object(agent_auth.email_verification_service, "verify", new=verify),
        ):
            for operation in (
                agent_auth.send_register_code(send_data, request, SimpleNamespace()),
                agent_auth.register(register_data, request, None, SimpleNamespace()),
            ):
                with self.assertRaises(HTTPException) as raised:
                    await operation
                self.assertEqual(raised.exception.status_code, 503)
        send.assert_not_awaited()
        verify.assert_not_awaited()

    async def test_registration_closed_page_keeps_503_and_hides_the_form(self):
        from app.routes import agent_auth
        request = self._request()
        with patch.object(agent_auth, "_public_context", new=AsyncMock(return_value={
            "request": request, "agent_registration_enabled": False,
            "turnstile_enabled": False, "turnstile_site_key": "",
        })):
            response = await agent_auth.register_page(request, None, SimpleNamespace())
        self.assertEqual(response.status_code, 503)
        page = response.body.decode()
        self.assertIn("会员注册暂未开放", page)
        self.assertIn("data-auth-light-rays", page)
        self.assertNotIn('action="/agent/auth/register"', page)
        self.assertNotIn('id="agentRegisterInvite"', page)

    async def test_registration_open_page_keeps_invite_and_verification_contract(self):
        from app.routes import agent_auth
        request = self._request()
        with patch.object(agent_auth, "_public_context", new=AsyncMock(return_value={
            "request": request, "agent_registration_enabled": True,
            "turnstile_enabled": True, "turnstile_site_key": "test-public-site-key",
        })):
            response = await agent_auth.register_page(request, "<script>unsafe</script>", SimpleNamespace())
        self.assertEqual(response.status_code, 200)
        page = response.body.decode()
        self.assertIn('action="/agent/auth/register"', page)
        self.assertIn('data-agent-form data-json', page)
        self.assertIn('name="agree"', page)
        self.assertIn('name="invite_code"', page)
        self.assertIn('data-auth-password', page)
        self.assertIn('cf-turnstile', page)
        self.assertNotIn("<script>unsafe</script>", page)

    async def test_registration_gate_can_be_explicitly_enabled(self):
        from app.routes import agent_auth

        data = agent_auth.SendCodeRequest(
            invite_code="INVITE", email="new-agent@example.com"
        )
        validate = AsyncMock(return_value=SimpleNamespace(id=1))
        send = AsyncMock()
        with (
            patch.object(agent_auth.settings, "agent_registration_enabled", True),
            patch.object(agent_auth.agent_registration_service, "validate_invite", new=validate),
            patch.object(agent_auth.email_verification_service, "send", new=send),
        ):
            result = await agent_auth.send_register_code(data, self._request(), SimpleNamespace())
        self.assertTrue(result["success"])
        validate.assert_awaited_once()
        send.assert_awaited_once()

    async def test_registration_auto_review_approves_and_sends_result(self):
        from app.routes import agent_auth

        request = self._request()
        request.scope["scheme"] = "https"
        request.scope["server"] = ("team.example.test", 443)
        request.scope["root_path"] = ""
        request.scope["query_string"] = b""
        data = agent_auth.RegisterRequest(
            invite_code="INVITE", username="auto-agent",
            email="auto-agent@example.com", code="ABC234",
            contact_type="wechat", contact_value="auto-agent-wechat",
            password="password123", confirm="password123",
            display_name="Auto Agent",
        )
        account = SimpleNamespace(
            id=81, username=data.username, email=str(data.email),
            display_name=data.display_name, status="pending",
        )
        application = SimpleNamespace(
            id=91, account_id=account.id, username=data.username,
            email=str(data.email), display_name=data.display_name,
            status="pending", review_note=None,
        )
        approved_account = SimpleNamespace(**{**account.__dict__, "status": "active"})
        db = SimpleNamespace(
            commit=AsyncMock(),
            rollback=AsyncMock(),
            get=AsyncMock(return_value=application),
        )
        with (
            patch.object(agent_auth.settings, "agent_registration_enabled", True),
            patch.object(agent_auth.email_verification_service, "verify", new=AsyncMock()),
            patch.object(agent_auth.agent_registration_service, "reserve_and_create_application", new=AsyncMock(return_value=(account, application))) as reserve,
            patch.object(agent_auth.agent_registration_service, "auto_review_enabled", new=AsyncMock(return_value=True)),
            patch.object(agent_auth.agent_registration_service, "approve_application", new=AsyncMock(return_value=approved_account)) as approve,
            patch.object(agent_auth.mail_service, "send_application_result", new=AsyncMock()) as send_result,
            patch.object(agent_auth.auth_service, "hash_password", return_value="hashed"),
            patch.object(agent_auth, "get_model", return_value=SimpleNamespace),
            patch.object(agent_auth, "audit_business_event"),
        ):
            result = await agent_auth.register(data, request, None, db)

        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["redirect"], "/agent/login")
        self.assertTrue(result["mail_sent"])
        self.assertEqual(application.review_note, "系统自动审核通过")
        reserve.assert_awaited_once()
        self.assertEqual(reserve.await_args.kwargs["contact_type"], "wechat")
        self.assertEqual(reserve.await_args.kwargs["contact_value"], "auto-agent-wechat")
        approve.assert_awaited_once_with(db, application.id)
        send_result.assert_awaited_once()

    async def test_forgot_password_sends_code_without_redirecting(self):
        from app.routes import agent_auth

        send = AsyncMock(return_value="ABC234")
        with (
            patch.object(agent_auth.email_verification_service, "send", new=send),
            patch.object(agent_auth.account_service, "find_by_email", new=AsyncMock(
                return_value=SimpleNamespace(role=ROLE_AGENT, status="active"))),
        ):
            result = await agent_auth.forgot(
                agent_auth.ForgotRequest(email="agent@example.com"),
                self._request(),
                SimpleNamespace(),
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["next_step"], "verify")
        self.assertNotIn("redirect", result)
        send.assert_awaited_once()

    async def test_forgot_code_grants_session_bound_reset(self):
        from app.routes import agent_auth

        request = self._request()
        account = SimpleNamespace(
            id=71,
            username="agent71",
            email="agent71@example.com",
            role=ROLE_AGENT,
            status="active",
            display_name="Agent 71",
            session_version=2,
        )
        verify = AsyncMock()
        with (
            patch.object(agent_auth.account_service, "find_by_email", new=AsyncMock(return_value=account)),
            patch.object(agent_auth.email_verification_service, "verify", new=verify),
        ):
            result = await agent_auth.verify_forgot_code(
                agent_auth.ForgotVerifyRequest(email=account.email, code="ABC234"),
                request,
                SimpleNamespace(),
            )

        self.assertEqual(result["redirect"], "/agent/reset-password")
        self.assertEqual(request.session["agent_password_reset"]["email"], account.email)
        self.assertEqual(request.session["agent_password_reset"]["account_id"], account.id)
        self.assertEqual(request.session["agent_password_reset"]["session_version"], 2)
        verify.assert_awaited_once()

        reset_verified = AsyncMock(return_value=account)
        with patch.object(agent_auth.account_service, "reset_password_verified", new=reset_verified):
            reset_result = await agent_auth.reset(
                agent_auth.ResetRequest(
                    email=account.email,
                    password="new-password-123",
                    confirm="new-password-123",
                ),
                request,
                SimpleNamespace(),
            )
        self.assertTrue(reset_result["success"])
        self.assertNotIn("agent_password_reset", request.session)
        reset_verified.assert_awaited_once()
        self.assertEqual(reset_verified.await_args.kwargs["account_id"], account.id)
        self.assertEqual(reset_verified.await_args.kwargs["session_version"], 2)

    async def test_old_reset_grant_without_account_version_is_rejected(self):
        from app.routes import agent_auth
        request = self._request()
        request.session["agent_password_reset"] = {
            "email": "agent@example.com", "expires_at": agent_auth.time.time() + 600,
        }
        reset_verified = AsyncMock()
        with patch.object(agent_auth.account_service, "reset_password_verified", new=reset_verified):
            with self.assertRaises(HTTPException) as raised:
                await agent_auth.reset(agent_auth.ResetRequest(email="agent@example.com",
                    password="new-password-123", confirm="new-password-123"), request, SimpleNamespace())
        self.assertEqual(raised.exception.status_code, 400)
        reset_verified.assert_not_awaited()

    def test_public_auth_templates_use_compact_turnstile_flows(self):
        root = Path(__file__).parents[1] / "app" / "templates" / "agent"
        register = (root / "register.html").read_text(encoding="utf-8")
        forgot = (root / "forgot_password.html").read_text(encoding="utf-8")
        reset = (root / "reset_password.html").read_text(encoding="utf-8")

        self.assertIn('class="agent-onboarding"', register)
        self.assertIn('action="/agent/auth/register"', register)
        self.assertIn('data-agent-form data-json', register)
        self.assertIn("cf-turnstile", register)
        self.assertNotIn("agent-auth-section", register)
        self.assertNotIn("<ol>", register)
        self.assertIn('action="/agent/auth/forgot/verify"', forgot)
        self.assertIn('data-url="/agent/auth/forgot"', forgot)
        self.assertIn("cf-turnstile", forgot)
        self.assertNotIn("data-auth-continue", forgot)
        self.assertNotIn('name="code"', reset)
        self.assertIn('name="email" type="hidden"', reset)

    async def test_public_application_status_uses_session_application_only(self):
        from app.routes import agent_auth

        request = self._request()
        request.session["agent_application_id"] = 17
        application = SimpleNamespace(
            id=17,
            email="agent@example.test",
            username="agent17",
            status="approved",
            created_at=None,
            reviewed_at=None,
            review_reason=None,
        )
        db = SimpleNamespace(get=AsyncMock(return_value=application))

        result = await agent_auth.public_application_status(request, db)

        self.assertEqual(result["application"]["id"], 17)
        self.assertEqual(result["application"]["status"], "approved")
        db.get.assert_awaited_once()


class PasswordResetGrantTests(unittest.IsolatedAsyncioTestCase):
    async def test_copied_reset_grant_cannot_be_used_twice(self):
        from app.services.account_auth import AccountService
        Base = declarative_base()

        class ResetAccount(Base):
            __tablename__ = "reset_grant_accounts_test"
            id = Column(Integer, primary_key=True)
            email = Column(String(255), nullable=False)
            role = Column(String(32), nullable=False)
            status = Column(String(32), nullable=False)
            password_hash = Column(String(255), nullable=False)
            must_change_password = Column(Boolean, default=False)
            session_version = Column(Integer, nullable=False)
            updated_at = Column(DateTime)

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        try:
            async with sessions() as db:
                db.add(ResetAccount(id=1, email="reset@example.test", role=ROLE_AGENT,
                    status="active", password_hash="old", session_version=2))
                await db.commit()
            with (patch("app.services.account_auth.get_model", return_value=ResetAccount),
                  patch("app.services.account_auth.auth_service.hash_password", side_effect=lambda value: value)):
                service = AccountService()
                async with sessions() as db:
                    result = await service.reset_password_verified(db, email="reset@example.test",
                        new_password="first-password", account_id=1, session_version=2, allowed_roles={ROLE_AGENT})
                    self.assertEqual(result.session_version, 3)
                async with sessions() as db:
                    with self.assertRaises(AuthenticationError):
                        await service.reset_password_verified(db, email="reset@example.test",
                            new_password="replayed-password", account_id=1, session_version=2, allowed_roles={ROLE_AGENT})
                    account = await db.get(ResetAccount, 1)
                    self.assertEqual(account.password_hash, "first-password")
        finally:
            await engine.dispose()


class EmailVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Base = declarative_base()

        class Code(Base):
            __tablename__ = "email_verification_codes_test"
            id = Column(Integer, primary_key=True)
            email = Column(String(255), nullable=False)
            purpose = Column(String(32), nullable=False)
            code_hash = Column(String(128), nullable=False)
            expires_at = Column(DateTime, nullable=False)
            used_at = Column(DateTime)
            attempts = Column(Integer, default=0)
            max_attempts = Column(Integer, default=5)
            created_at = Column(DateTime, nullable=False)
            updated_at = Column(DateTime)

        self.Code = Code
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = EmailVerificationService(
            mail_service=SimpleNamespace(send_verification_code=lambda *args: None),
            ttl_seconds=60,
        )
        # MailService.send_verification_code is awaited by the service.
        async def send(*args):
            return None
        self.service.mail.send_verification_code = send
        self.model_patch = patch("app.services.account_auth.get_model", return_value=Code)
        self.model_patch.start()

    async def asyncTearDown(self):
        self.model_patch.stop()
        await self.engine.dispose()

    async def test_code_is_single_use_and_expiry_is_enforced(self):
        async with self.sessions() as db:
            code = await self.service.send(db, email="person@example.test", purpose="register")
            self.assertRegex(code, r"^[2-9A-HJ-NP-Z]{6}$")
            self.assertTrue(any(char.isdigit() for char in code))
            self.assertTrue(any(char.isalpha() for char in code))
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="person@example.test", purpose="register", code="000000")
            await self.service.verify(db, email="person@example.test", purpose="register", code=code.lower())
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="person@example.test", purpose="register", code=code)

            code2 = await self.service.send(db, email="other@example.test", purpose="register")
            row = (await db.execute(select(self.Code).where(self.Code.email == "other@example.test"))).scalar_one()
            row.expires_at = row.created_at - timedelta(seconds=1)
            await db.commit()
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="other@example.test", purpose="register", code=code2)

    async def test_digest_is_hmac_not_plain_code(self):
        code = "123456"
        digest = self.service._digest("person@example.test", "login", code)
        self.assertEqual(len(digest), 64)
        self.assertNotEqual(digest, code)

    async def test_default_resend_interval_survives_new_sessions_for_all_purposes(self):
        from app.utils.time_utils import get_now
        now = get_now()
        for purpose in ("register", "login", "reset"):
            with self.subTest(purpose=purpose):
                with patch("app.services.mail.get_now", return_value=now):
                    async with self.sessions() as db:
                        await self.service.send(db, email="cooldown@example.test", purpose=purpose)
                with patch("app.services.mail.get_now", return_value=now + timedelta(seconds=59)):
                    async with self.sessions() as db:
                        with self.assertRaisesRegex(VerificationError, "过于频繁"):
                            await self.service.send(db, email="COOLDOWN@example.test", purpose=purpose)
                with patch("app.services.mail.get_now", return_value=now + timedelta(seconds=61)):
                    async with self.sessions() as db:
                        await self.service.send(db, email="cooldown@example.test", purpose=purpose)

    async def test_failed_attempts_survive_caller_rollback(self):
        async with self.sessions() as db:
            code = await self.service.send(db, email="attempts@example.test", purpose="reset")
            wrong = "ABC234" if code != "ABC234" else "BCD345"
            for attempt in range(self.service.max_attempts):
                with self.assertRaises(VerificationError):
                    await self.service.verify(db, email="attempts@example.test", purpose="reset",
                        code=wrong, commit=False)
                await db.rollback()
                row = await db.scalar(select(self.Code).where(self.Code.email == "attempts@example.test"))
                self.assertEqual(row.attempts, attempt + 1)
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="attempts@example.test", purpose="reset", code=code)

    async def test_consumption_can_roll_back_with_failed_registration(self):
        async with self.sessions() as db:
            code = await self.service.send(db, email="rollback@example.test", purpose="register")
            await self.service.verify(db, email="rollback@example.test", purpose="register", code=code, commit=False)
            await db.rollback()
            await self.service.verify(db, email="rollback@example.test", purpose="register", code=code)
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="rollback@example.test", purpose="register", code=code)

    async def test_sent_code_is_usable_when_session_retains_the_inserted_row(self):
        async with self.sessions() as db:
            retained = []
            original_add = db.add

            def keep_row(row):
                retained.append(row)
                original_add(row)

            with patch.object(db, "add", side_effect=keep_row):
                code = await self.service.send(db, email="retained@example.test", purpose="register")
            self.assertIsNone(retained[0].used_at)
            await self.service.verify(db, email="retained@example.test", purpose="register", code=code)
            with self.assertRaises(VerificationError):
                await self.service.verify(db, email="retained@example.test", purpose="register", code=code)

    async def test_stale_session_cannot_reconsume_verified_code(self):
        async with self.sessions() as db:
            code = await self.service.send(db, email="stale@example.test", purpose="login")
        async with self.sessions() as stale, self.sessions() as other:
            cached = await stale.scalar(select(self.Code).where(self.Code.email == "stale@example.test"))
            self.assertIsNone(cached.used_at)
            await self.service.verify(other, email="stale@example.test", purpose="login", code=code)
            with self.assertRaises(VerificationError):
                await self.service.verify(stale, email="stale@example.test", purpose="login", code=code)


if __name__ == "__main__":
    unittest.main()
