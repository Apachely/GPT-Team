from __future__ import annotations

import asyncio
import json
import re
import smtplib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_super_admin_session
from app.models import Account, Setting
from app.routes import admin_smtp
from app.services.account_auth import ROLE_AGENT, ROLE_SUPER_ADMIN, account_session_payload
from app.services.encryption import encryption_service
from app.services.mail import EmailVerificationService, MailService, MailSettings
from app.utils.time_utils import get_now


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, **kwargs):
        self.host = host
        self.port = port
        self.kwargs = kwargs
        self.started_tls = False
        self.logged_in = None
        self.messages = []
        self.closed = False
        self.__class__.instances.append(self)

    def ehlo(self):
        return None

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        self.messages.append(message)

    def quit(self):
        self.closed = True

    def close(self):
        self.closed = True


class AdminSmtpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "smtp.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        asyncio.run(self._create_schema())

        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="smtp-test-secret")

        async def override_db():
            async with self.sessions() as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        app.include_router(admin_smtp.router, prefix="/admin")

        @app.post("/test/login/{account_id}")
        async def login(account_id: int, request: Request):
            async with self.sessions() as db:
                account = await db.get(Account, account_id)
                if account is None:
                    return {"success": False}
                request.session["user"] = account_session_payload(account, "password")
                return {"success": True}

        self.app = app
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        asyncio.run(self.engine.dispose())
        self.tmp.cleanup()
        FakeSMTP.instances.clear()

    async def _create_schema(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.sessions() as db:
            db.add_all([
                Account(
                    id=1,
                    agent_uuid="00000000-0000-0000-0000-000000000001",
                    username="root-admin",
                    email="root@example.test",
                    password_hash="not-used",
                    role=ROLE_SUPER_ADMIN,
                    status="active",
                    display_name="Root Admin",
                    session_version=1,
                ),
                Account(
                    id=2,
                    agent_uuid="00000000-0000-0000-0000-000000000002",
                    username="agent",
                    email="agent@example.test",
                    password_hash="not-used",
                    role=ROLE_AGENT,
                    status="active",
                    display_name="Agent",
                    session_version=1,
                ),
            ])
            await db.commit()

    def _login(self, account_id: int):
        result = self.client.post(f"/test/login/{account_id}")
        self.assertEqual(result.status_code, 200, result.text)

    def test_smtp_endpoints_require_super_admin_session(self):
        self.assertEqual(self.client.get("/admin/smtp/config").status_code, 401)
        self.assertEqual(self.client.post("/admin/smtp/test-connection").status_code, 401)
        self._login(2)
        self.assertEqual(self.client.get("/admin/smtp/config").status_code, 403)
        self.assertEqual(self.client.get("/admin/smtp").status_code, 403)
        self.assertEqual(self.client.post("/admin/smtp/test-connection").status_code, 403)

    def test_save_encrypts_password_and_get_never_discloses_it(self):
        self._login(1)
        plaintext = "smtp-secret-password"
        result = self.client.post(
            "/admin/smtp",
            json={
                "smtp_host": "smtp.example.test",
                "smtp_port": 587,
                "smtp_username": "mailer@example.test",
                "password": plaintext,
                "smtp_from_email": "mailer@example.test",
                "smtp_from_name": "黑猫TEAM",
                "smtp_tls": True,
                "smtp_starttls": True,
                "verification_code_ttl_seconds": 900,
                "verification_send_interval_seconds": 30,
                "verification_daily_limit": 8,
                "verification_max_attempts": 4,
            },
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(plaintext, result.text)
        self.assertNotIn("smtp_password_encrypted", result.text)
        self.assertTrue(result.json()["config"]["password_configured"])

        config = self.client.get("/admin/smtp/config")
        self.assertEqual(config.status_code, 200, config.text)
        self.assertNotIn(plaintext, config.text)
        self.assertNotIn("smtp_password_encrypted", config.text)
        self.assertTrue(config.json()["config"]["password_configured"])

        page = self.client.get("/admin/smtp", headers={"Accept": "text/html"})
        self.assertEqual(page.status_code, 200, page.text)
        self.assertNotIn(plaintext, page.text)
        self.assertNotIn("smtp_password_encrypted", page.text)
        self.assertIn("SMTP 服务器", page.text)
        self.assertIn("测试连通性", page.text)
        self.assertIn("验证码策略", page.text)
        self.assertIn("6 位字母数字组合", page.text)

        async def stored():
            async with self.sessions() as db:
                rows = {
                    row.key: row.value
                    for row in (await db.execute(select(Setting))).scalars().all()
                }
                return rows

        rows = asyncio.run(stored())
        self.assertNotEqual(rows["smtp_password_encrypted"], plaintext)
        self.assertEqual(encryption_service.decrypt_token(rows["smtp_password_encrypted"]), plaintext)
        self.assertEqual(rows["verification_code_ttl_seconds"], "900")
        self.assertEqual(rows["verification_send_interval_seconds"], "30")
        self.assertEqual(rows["verification_daily_limit"], "8")
        self.assertEqual(rows["verification_max_attempts"], "4")

    def test_blank_password_preserves_and_clear_password_erases_encrypted_value(self):
        self._login(1)
        first = {
            "smtp_host": "smtp.example.test",
            "smtp_port": 465,
            "smtp_username": "mailer@example.test",
            "password": "keep-me",
            "smtp_from_email": "mailer@example.test",
            "smtp_tls": True,
            "smtp_starttls": False,
        }
        self.assertEqual(self.client.post("/admin/smtp", json=first).status_code, 200)
        keep = asyncio.run(self._setting("smtp_password_encrypted"))
        unchanged = dict(first, password="")
        self.assertEqual(self.client.post("/admin/smtp", json=unchanged).status_code, 200)
        self.assertEqual(asyncio.run(self._setting("smtp_password_encrypted")), keep)

        cleared = dict(unchanged, clear_password=True)
        response = self.client.post("/admin/smtp", json=cleared)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(asyncio.run(self._setting("smtp_password_encrypted")), "")
        self.assertFalse(response.json()["config"]["password_configured"])

    async def _setting(self, key: str) -> str | None:
        async with self.sessions() as db:
            row = (await db.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
            return row.value if row else None

    def test_test_mail_uses_db_smtp_and_explicit_recipient(self):
        self._login(1)
        password = "database-mail-password"
        saved = self.client.post(
            "/admin/smtp",
            json={
                "smtp_host": "db.smtp.example",
                "smtp_port": 587,
                "smtp_username": "db-user",
                "password": password,
                "smtp_from_email": "from@example.test",
                "smtp_from_name": "Black Cat",
                "smtp_tls": True,
                "smtp_starttls": True,
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        with patch("app.services.mail.smtplib.SMTP", FakeSMTP):
            response = self.client.post(
                "/admin/smtp/test",
                json={"recipient": "recipient@example.test"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        smtp = FakeSMTP.instances[-1]
        self.assertEqual((smtp.host, smtp.port), ("db.smtp.example", 587))
        self.assertTrue(smtp.started_tls)
        self.assertEqual(smtp.logged_in, ("db-user", password))
        self.assertEqual(smtp.messages[0]["To"], "recipient@example.test")
        self.assertEqual(smtp.messages[0]["From"], "Black Cat <from@example.test>")
        self.assertNotIn(password, response.text)

        self.assertEqual(self.client.post("/admin/smtp/test", json={}).status_code, 422)

    def test_connection_check_authenticates_without_sending(self):
        self._login(1)
        password = "connection-password"
        saved = self.client.post(
            "/admin/smtp",
            json={
                "smtp_host": "connect.smtp.example",
                "smtp_port": 587,
                "smtp_username": "connect-user",
                "password": password,
                "smtp_from_email": "from@example.test",
                "smtp_tls": True,
                "smtp_starttls": True,
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        with patch("app.services.mail.smtplib.SMTP", FakeSMTP):
            response = self.client.post("/admin/smtp/test-connection", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["message"], "SMTP 连接正常")
        smtp = FakeSMTP.instances[-1]
        self.assertEqual((smtp.host, smtp.port), ("connect.smtp.example", 587))
        self.assertTrue(smtp.started_tls)
        self.assertEqual(smtp.logged_in, ("connect-user", password))
        self.assertEqual(smtp.messages, [])
        self.assertTrue(smtp.closed)
        self.assertNotIn(password, response.text)

    def test_connection_check_returns_actionable_authentication_error(self):
        self._login(1)
        with patch.object(
            admin_smtp.mail_service,
            "test_connection",
            side_effect=smtplib.SMTPAuthenticationError(535, b"authentication failed"),
        ):
            response = self.client.post("/admin/smtp/test-connection", json={})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(
            response.json()["error"],
            "SMTP 登录失败，请确认用户名和邮箱授权码是否正确",
        )

    def test_verification_mail_contains_plain_text_and_built_in_html_template(self):
        config = MailSettings(
            smtp_host="smtp.example.test",
            smtp_port=25,
            smtp_from_email="mailer@example.test",
            smtp_from_name="Black Cat",
            smtp_tls=False,
            smtp_starttls=False,
            verification_code_ttl_seconds=600,
            verification_max_attempts=5,
            brand_name="Ohlao Portal",
        )
        service = MailService(config)
        with patch("app.services.mail.smtplib.SMTP", FakeSMTP):
            asyncio.run(
                service.send_verification_code(
                    "recipient@example.test",
                    "A7K9Q2",
                    "login",
                    config=config,
                )
            )

        message = FakeSMTP.instances[-1].messages[0]
        self.assertEqual(message["Subject"], "Ohlao Portal邮箱登录验证码")
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        plain = message.get_body(preferencelist=("plain",)).get_content()
        html = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("A7K9Q2", plain)
        self.assertIn("A7K9Q2", html)
        self.assertIn("SECURE EMAIL VERIFICATION", html)
        self.assertIn("登录验证", html)
        self.assertIn("10 分钟", html)
        self.assertIn("Ohlao Portal", html)
        self.assertNotIn("黑猫TEAM", html)
        self.assertNotIn("<script", html.lower())
        self.assertIsNone(re.search(r"https?://", html, re.IGNORECASE))

    def test_mail_runtime_config_uses_saved_site_name(self):
        async def exercise():
            async with self.sessions() as db:
                db.add(Setting(key="site_name", value="Configured System Name"))
                await db.commit()
                return await MailService(MailSettings()).get_runtime_config(db)

        config = asyncio.run(exercise())
        self.assertEqual(config.brand_name, "Configured System Name")

    def test_email_verification_reads_db_policy_and_preserves_existing_transaction(self):
        async def exercise():
            async with self.sessions() as db:
                db.add_all([
                    Setting(key="verification_code_ttl_seconds", value="120"),
                    Setting(key="verification_send_interval_seconds", value="0"),
                    Setting(key="verification_daily_limit", value="2"),
                    Setting(key="verification_max_attempts", value="2"),
                ])
                await db.flush()
                sent = []

                async def send(recipient, code, purpose):
                    sent.append((recipient, code, purpose))

                service = EmailVerificationService(
                    mail_service=SimpleNamespace(send_verification_code=send),
                    ttl_seconds=999,
                    send_interval_seconds=999,
                    daily_limit=999,
                    max_attempts=999,
                )
                # The setting lookup uses a SAVEPOINT and must not commit or
                # roll back the caller's already-pending Setting changes.
                await service.send(db, email="user@example.test", purpose="register")
                row = (await db.execute(select(Setting).where(Setting.key == "verification_code_ttl_seconds"))).scalar_one()
                return row.value, sent

        ttl, sent = asyncio.run(exercise())
        self.assertEqual(ttl, "120")
        self.assertEqual(len(sent), 1)
        code = sent[0][1]
        self.assertRegex(code, r"^[2-9A-HJ-NP-Z]{6}$")
        self.assertTrue(any(char.isdigit() for char in code))
        self.assertTrue(any(char.isalpha() for char in code))


if __name__ == "__main__":
    unittest.main()
