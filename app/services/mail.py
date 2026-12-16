"""基于标准库 smtplib 的异步邮件与邮箱验证码服务。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import smtplib
import ssl
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BASE_DIR, settings
from app.models import Setting
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)

PURPOSES = {"register", "login", "reset"}
VERIFICATION_CODE_DIGITS = "23456789"
VERIFICATION_CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"
VERIFICATION_CODE_ALPHABET = VERIFICATION_CODE_DIGITS + VERIFICATION_CODE_LETTERS
VERIFICATION_CODE_INPUT_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
CODE_TTL_SECONDS = 10 * 60
MAX_ATTEMPTS = 5
SEND_INTERVAL_SECONDS = 60
SMTP_TIMEOUT_SECONDS = 15
DAILY_LIMIT = 10

_email_templates = Environment(
    loader=FileSystemLoader(str(BASE_DIR / "app" / "templates" / "email")),
    autoescape=select_autoescape(("html", "xml")),
)

# These are intentionally plain Setting keys.  SMTP passwords are only stored in
# the encrypted key below and are never included in any public DTO.
SMTP_SETTING_KEYS = (
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_password_encrypted",
    "smtp_from_email",
    "smtp_from",
    "smtp_from_name",
    "smtp_tls",
    "smtp_starttls",
)
VERIFICATION_SETTING_KEYS = (
    "verification_code_ttl_seconds",
    "verification_send_interval_seconds",
    "verification_daily_limit",
    "verification_max_attempts",
)
MAIL_SETTING_KEYS = SMTP_SETTING_KEYS + VERIFICATION_SETTING_KEYS + ("site_name",)

# Older deployments and integrations used slightly different names for policy
# settings.  Reading them keeps those deployments compatible while all new saves
# use the canonical names above.
_VERIFICATION_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "verification_code_ttl_seconds": (
        "email_verification_ttl_seconds",
        "email_verification_code_ttl_seconds",
        "code_ttl_seconds",
    ),
    "verification_send_interval_seconds": (
        "email_verification_send_interval_seconds",
        "send_interval_seconds",
    ),
    "verification_daily_limit": (
        "email_verification_daily_limit",
        "daily_limit",
    ),
    "verification_max_attempts": (
        "email_verification_max_attempts",
        "max_attempts",
    ),
}


class MailSettings(BaseSettings):
    """SMTP 配置；密码优先读取加密值，解密失败不会回退打印明文。"""

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password_encrypted: str = ""
    # ``smtp_from`` is the existing .env name.  DB-managed settings use the
    # more explicit ``smtp_from_email`` key, while both are accepted here.
    smtp_from: str = ""
    smtp_from_email: str = ""
    smtp_from_name: str = ""
    smtp_tls: bool = True
    smtp_starttls: bool = True

    # Policy fields are included so a single runtime config snapshot can be
    # passed to the mail sender without reading Setting after a code row flush.
    verification_code_ttl_seconds: int = CODE_TTL_SECONDS
    verification_send_interval_seconds: int = SEND_INTERVAL_SECONDS
    verification_daily_limit: int = DAILY_LIMIT
    verification_max_attempts: int = MAX_ATTEMPTS
    brand_name: str = ""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def from_address(self) -> str:
        return (
            self.smtp_from_email or self.smtp_from or self.smtp_username
        ).strip()


@dataclass(frozen=True)
class _MailSettingSnapshot:
    """Runtime SMTP and verification settings resolved for one operation."""

    config: MailSettings
    db_values: dict[str, str]


async def _read_mail_settings(db: AsyncSession | None) -> dict[str, str]:
    """Read mail settings without committing or rolling back the caller's work.

    Authentication and registration flows can already have an active transaction
    on the supplied session.  A SAVEPOINT makes a missing/old settings table
    harmless and ensures a failed compatibility lookup cannot abort that outer
    transaction.  When no transaction exists, the short-lived implicit
    transaction is rolled back only on lookup failure.
    """
    if db is None:
        return {}

    async def query() -> dict[str, str]:
        # Include legacy policy aliases in the same read so an older deployment
        # can be upgraded without losing its effective limits.
        setting_keys = set(MAIL_SETTING_KEYS)
        for aliases in _VERIFICATION_KEY_ALIASES.values():
            setting_keys.update(aliases)
        with db.no_autoflush:
            result = await db.execute(
                select(Setting).where(Setting.key.in_(setting_keys))
            )
        return {
            str(row.key): str(row.value) if row.value is not None else ""
            for row in result.scalars().all()
        }

    try:
        in_transaction = bool(db.in_transaction())
    except Exception:
        in_transaction = False

    if in_transaction:
        try:
            async with db.begin_nested():
                return await query()
        except Exception:
            # The savepoint has already been rolled back.  Do not touch the
            # caller's transaction; environment settings remain the fallback.
            logger.debug("读取数据库邮件配置失败，回退环境配置", exc_info=True)
            return {}

    try:
        return await query()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            logger.debug("回滚邮件配置兼容查询失败", exc_info=True)
        logger.debug("读取数据库邮件配置失败，回退环境配置", exc_info=True)
        return {}


def _setting_value(values: dict[str, str], key: str) -> str | None:
    """Return a canonical setting, checking compatibility aliases as needed."""
    if key in values:
        return values[key]
    for alias in _VERIFICATION_KEY_ALIASES.get(key, ()):
        if alias in values:
            return values[alias]
    return None


def _positive_int(value: Any, default: int, *, minimum: int = 1, maximum: int = 86400) -> int:
    try:
        normalized = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if normalized < minimum or normalized > maximum:
        return default
    return normalized


def _nonnegative_int(value: Any, default: int, *, maximum: int = 86400) -> int:
    try:
        normalized = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if normalized < 0 or normalized > maximum:
        return default
    return normalized


def _runtime_config(base: MailSettings, values: dict[str, str]) -> MailSettings:
    """Overlay DB values on the environment compatibility configuration."""
    updates: dict[str, Any] = {}
    for key in ("smtp_host", "smtp_username", "smtp_password_encrypted", "smtp_from_name"):
        if key in values:
            updates[key] = values[key]
    if "site_name" in values:
        updates["brand_name"] = values["site_name"].strip()

    # Accept both the canonical DB key and the historical ``smtp_from`` key.
    from_value = values.get("smtp_from_email")
    if from_value is None:
        from_value = values.get("smtp_from")
    if from_value is not None:
        updates["smtp_from_email"] = from_value
        updates["smtp_from"] = from_value

    if "smtp_port" in values:
        updates["smtp_port"] = _positive_int(values["smtp_port"], base.smtp_port, maximum=65535)
    for key in ("smtp_tls", "smtp_starttls"):
        if key in values:
            updates[key] = str(values[key]).strip().lower() in {"1", "true", "yes", "on"}

    for key, default, minimum, maximum in (
        (
            "verification_code_ttl_seconds",
            base.verification_code_ttl_seconds,
            1,
            86400,
        ),
        (
            "verification_send_interval_seconds",
            base.verification_send_interval_seconds,
            0,
            86400,
        ),
        ("verification_daily_limit", base.verification_daily_limit, 1, 100000),
        ("verification_max_attempts", base.verification_max_attempts, 1, 1000),
    ):
        raw = _setting_value(values, key)
        if raw is None:
            continue
        if minimum == 0:
            updates[key] = _nonnegative_int(raw, default, maximum=maximum)
        else:
            updates[key] = _positive_int(raw, default, minimum=minimum, maximum=maximum)

    # MailSettings validates types while preserving the environment base.
    return MailSettings(**{**base.model_dump(), **updates})


class MailService:
    def __init__(self, config: MailSettings | None = None):
        self.config = config or MailSettings()

    async def get_runtime_config(self, db: AsyncSession | None = None) -> MailSettings:
        """Resolve DB settings on every send; no process-lifetime DB cache."""
        values = await _read_mail_settings(db)
        return _runtime_config(self.config, values)

    def _password(self, config: MailSettings | None = None) -> str:
        active_config = config or self.config
        encrypted = active_config.smtp_password_encrypted
        if not encrypted:
            return ""
        try:
            return encryption_service.decrypt_token(encrypted)
        except Exception:
            # 明文 SMTP 密码永远不作为兼容回退，也不写入日志。
            logger.error("SMTP 密码解密失败")
            return ""

    def _test_connection_sync(self, config: MailSettings | None = None) -> None:
        """Open an SMTP session, negotiate security, authenticate, then close it.

        This deliberately does not construct or send a message.  It gives the
        admin UI a safe connectivity check that cannot accidentally email anyone.
        """
        active_config = config or self.config
        if not active_config.smtp_host:
            raise RuntimeError("SMTP 未配置")
        context = ssl.create_default_context()
        client = (
            smtplib.SMTP_SSL(active_config.smtp_host, active_config.smtp_port, context=context, timeout=SMTP_TIMEOUT_SECONDS)
            if active_config.smtp_tls and not active_config.smtp_starttls
            else smtplib.SMTP(active_config.smtp_host, active_config.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
        )
        try:
            client.ehlo()
            if active_config.smtp_starttls:
                client.starttls(context=context)
                client.ehlo()
            if active_config.smtp_username:
                client.login(active_config.smtp_username, self._password(active_config))
        finally:
            try:
                client.quit()
            except Exception:
                client.close()

    async def test_connection(
        self,
        *,
        db: AsyncSession | None = None,
        config: MailSettings | None = None,
    ) -> None:
        """Verify the currently saved SMTP host/security/login settings."""
        active_config = config or await self.get_runtime_config(db)
        await asyncio.to_thread(self._test_connection_sync, active_config)

    def _send_sync(
        self,
        recipient: str,
        subject: str,
        body: str,
        config: MailSettings | None = None,
        html_body: str | None = None,
    ) -> None:
        active_config = config or self.config
        message = EmailMessage()
        from_address = active_config.from_address
        message["From"] = (
            formataddr((active_config.smtp_from_name.strip(), from_address))
            if active_config.smtp_from_name.strip()
            else from_address
        )
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(body)
        if html_body:
            message.add_alternative(html_body, subtype="html")
        if not active_config.smtp_host or not from_address:
            raise RuntimeError("SMTP 未配置")
        context = ssl.create_default_context()
        client = (
            smtplib.SMTP_SSL(active_config.smtp_host, active_config.smtp_port, context=context, timeout=SMTP_TIMEOUT_SECONDS)
            if active_config.smtp_tls and not active_config.smtp_starttls
            else smtplib.SMTP(active_config.smtp_host, active_config.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
        )
        try:
            client.ehlo()
            if active_config.smtp_starttls:
                client.starttls(context=context)
                client.ehlo()
            password = self._password(active_config)
            if active_config.smtp_username:
                client.login(active_config.smtp_username, password)
            client.send_message(message)
        finally:
            try:
                client.quit()
            except Exception:
                client.close()

    async def send(
        self,
        recipient: str,
        subject: str,
        body: str,
        *,
        html_body: str | None = None,
        db: AsyncSession | None = None,
        config: MailSettings | None = None,
    ) -> None:
        active_config = config or await self.get_runtime_config(db)
        await asyncio.to_thread(
            self._send_sync,
            recipient,
            subject,
            body,
            active_config,
            html_body,
        )

    @staticmethod
    def _verification_html(
        *,
        app_name: str,
        code: str,
        label: str,
        ttl_minutes: int,
        max_attempts: int,
    ) -> str:
        return _email_templates.get_template("verification_code.html").render(
            app_name=app_name,
            code=code,
            code_chars=tuple(code),
            label=label,
            ttl_minutes=ttl_minutes,
            max_attempts=max_attempts,
        )

    async def send_verification_code(
        self,
        recipient: str,
        code: str,
        purpose: str,
        *,
        db: AsyncSession | None = None,
        config: MailSettings | None = None,
    ) -> None:
        active_config = config or await self.get_runtime_config(db)
        labels = {"register": "注册", "login": "登录", "reset": "重置密码"}
        label = labels.get(purpose, "验证")
        ttl_minutes = max(1, int(active_config.verification_code_ttl_seconds) // 60)
        max_attempts = active_config.verification_max_attempts
        app_name = active_config.brand_name.strip() or settings.app_name
        await self.send(
            recipient,
            f"{app_name}邮箱{label}验证码",
            f"您的{label}验证码为：{code}\n验证码 {ttl_minutes} 分钟内有效，最多尝试 {max_attempts} 次。\n如非本人操作，请忽略此邮件。",
            html_body=self._verification_html(
                app_name=app_name,
                code=code,
                label=label,
                ttl_minutes=ttl_minutes,
                max_attempts=max_attempts,
            ),
            db=db,
            config=active_config,
        )

    async def send_application_result(
        self,
        recipient: str,
        *,
        approved: bool,
        display_name: str,
        reason: str = "",
        login_url: str,
        db: AsyncSession | None = None,
    ) -> None:
        active_config = await self.get_runtime_config(db)
        app_name = active_config.brand_name.strip() or settings.app_name
        result_label = "审核通过" if approved else "申请未通过"
        html_body = _email_templates.get_template("agent_application_result.html").render(
            app_name=app_name,
            approved=approved,
            display_name=display_name or "会员伙伴",
            reason=reason,
            login_url=login_url,
            result_label=result_label,
        )
        body = (
            f"{display_name or '会员伙伴'}，您的 {app_name} 会员申请已通过。\n"
            f"现在可以登录会员中心：{login_url}"
            if approved else
            f"{display_name or '会员伙伴'}，您的 {app_name} 会员申请未通过。\n"
            f"原因：{reason or '请联系管理员了解详情'}"
        )
        await self.send(
            recipient,
            f"{app_name}会员申请{result_label}",
            body,
            html_body=html_body,
            db=db,
            config=active_config,
        )


class VerificationError(ValueError):
    pass


class EmailVerificationService:
    """验证码只保存 HMAC 摘要，单次消费并带发送、每日、失败尝试限制。"""

    def __init__(
        self,
        mail_service: MailService | None = None,
        *,
        ttl_seconds: int = CODE_TTL_SECONDS,
        send_interval_seconds: int = SEND_INTERVAL_SECONDS,
        daily_limit: int = DAILY_LIMIT,
        max_attempts: int = MAX_ATTEMPTS,
    ):
        self.mail = mail_service or MailService()
        self.ttl_seconds = ttl_seconds
        self.send_interval_seconds = send_interval_seconds
        self.daily_limit = daily_limit
        self.max_attempts = max_attempts

    @staticmethod
    def _digest(email: str, purpose: str, code: str) -> str:
        key = settings.effective_session_secret_key.encode("utf-8")
        message = f"{email.strip().lower()}:{purpose}:{code}".encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    @staticmethod
    def _generate_code() -> str:
        chars = [
            secrets.choice(VERIFICATION_CODE_DIGITS),
            secrets.choice(VERIFICATION_CODE_LETTERS),
            *(secrets.choice(VERIFICATION_CODE_ALPHABET) for _ in range(4)),
        ]
        secrets.SystemRandom().shuffle(chars)
        return "".join(chars)

    @staticmethod
    def _column(model: type, *names: str):
        table = getattr(model, "__table__", None)
        columns = set(table.columns.keys()) if table is not None else set()
        for name in names:
            if name in columns:
                return getattr(model, name)
        return None

    @staticmethod
    def _values(model: type, **values: Any) -> dict[str, Any]:
        table = getattr(model, "__table__", None)
        if table is None:
            return values
        names = set(table.columns.keys())
        return {key: value for key, value in values.items() if key in names}

    async def _effective_policy(self, db: AsyncSession) -> tuple[int, int, int, int, MailSettings | None]:
        """Read policy from the same DB snapshot as the send operation."""
        if isinstance(self.mail, MailService):
            config = await self.mail.get_runtime_config(db)
            return (
                config.verification_code_ttl_seconds,
                config.verification_send_interval_seconds,
                config.verification_daily_limit,
                config.verification_max_attempts,
                config,
            )

        # Custom test/delivery adapters still receive DB-backed policy values.
        values = await _read_mail_settings(db)
        defaults = {
            "verification_code_ttl_seconds": self.ttl_seconds,
            "verification_send_interval_seconds": self.send_interval_seconds,
            "verification_daily_limit": self.daily_limit,
            "verification_max_attempts": self.max_attempts,
        }
        result: list[int] = []
        for key in defaults:
            raw = _setting_value(values, key)
            default = defaults[key]
            if raw is None:
                result.append(default)
            elif key == "verification_send_interval_seconds":
                result.append(_nonnegative_int(raw, default))
            elif key == "verification_daily_limit":
                result.append(_positive_int(raw, default, maximum=100000))
            elif key == "verification_max_attempts":
                result.append(_positive_int(raw, default, maximum=1000))
            else:
                result.append(_positive_int(raw, default))
        return (*result, None)  # type: ignore[return-value]

    async def _rate_check(
        self,
        db: AsyncSession,
        email: str,
        purpose: str,
        *,
        send_interval_seconds: int,
        daily_limit: int,
    ) -> None:
        Code = __import__("app.services.account_auth", fromlist=["get_model"]).get_model(
            "EmailVerificationCode"
        )
        now = get_now()
        email_col = self._column(Code, "email")
        purpose_col = self._column(Code, "purpose")
        created_col = self._column(Code, "created_at")
        if email_col is None or created_col is None:
            raise RuntimeError("EmailVerificationCode 缺少 email/created_at 字段")
        recent_stmt = select(func.count()).select_from(Code).where(
            func.lower(email_col) == email.lower(),
            created_col >= now - timedelta(seconds=send_interval_seconds),
        )
        if purpose_col is not None:
            recent_stmt = recent_stmt.where(purpose_col == purpose)
        if int((await db.execute(recent_stmt)).scalar_one()) > 0:
            raise VerificationError("验证码发送过于频繁，请稍后再试")
        day_start = datetime.combine(now.date(), time.min)
        daily_stmt = select(func.count()).select_from(Code).where(
            func.lower(email_col) == email.lower(), created_col >= day_start
        )
        if int((await db.execute(daily_stmt)).scalar_one()) >= daily_limit:
            raise VerificationError("今日验证码发送次数已达上限")
        for seconds, limit in ((60, 30), (3600, 200)):
            total = await db.scalar(select(func.count()).select_from(Code).where(
                created_col >= now - timedelta(seconds=seconds)))
            if int(total or 0) >= limit:
                raise VerificationError("验证码服务繁忙，请稍后再试")

    async def send(self, db: AsyncSession, *, email: str, purpose: str) -> str:
        email = email.strip().lower()
        purpose = purpose.strip().lower()
        if purpose not in PURPOSES:
            raise VerificationError("验证码用途无效")
        ttl_seconds, send_interval_seconds, daily_limit, max_attempts, runtime_config = (
            await self._effective_policy(db)
        )
        await self._rate_check(
            db,
            email,
            purpose,
            send_interval_seconds=send_interval_seconds,
            daily_limit=daily_limit,
        )
        Code = __import__("app.services.account_auth", fromlist=["get_model"]).get_model(
            "EmailVerificationCode"
        )
        code = self._generate_code()
        now = get_now()
        values = self._values(
            Code,
            email=email,
            purpose=purpose,
            code_hash=self._digest(email, purpose, code),
            code_digest=self._digest(email, purpose, code),
            expires_at=now + timedelta(seconds=ttl_seconds),
            used_at=now,
            attempts=0,
            max_attempts=max_attempts,
            created_at=now,
            updated_at=now,
        )
        row = Code(**values)
        db.add(row)
        try:
            # Reserve quota with an inactive code, then release the write
            # transaction before network I/O. A crash leaves no usable code.
            await db.flush()
            row_id = row.id
            await db.commit()
            if isinstance(self.mail, MailService):
                await self.mail.send_verification_code(
                    email,
                    code,
                    purpose,
                    db=db,
                    config=runtime_config,
                )
            else:
                # Preserve the small adapter contract used by existing callers/tests.
                await self.mail.send_verification_code(email, code, purpose)
            await db.execute(update(Code).where(
                Code.id == row_id, Code.used_at == now,
            ).values(used_at=None, updated_at=get_now()).execution_options(synchronize_session="fetch"))
            await db.commit()
        except Exception:
            await db.rollback()
            raise VerificationError("验证码发送失败，请稍后重试")
        return code

    async def verify(
        self,
        db: AsyncSession,
        *,
        email: str,
        purpose: str,
        code: str,
        commit: bool = True,
    ) -> Any:
        normalized_code = code.strip().upper()
        if (
            purpose not in PURPOSES
            or len(normalized_code) != 6
            or any(char not in VERIFICATION_CODE_INPUT_ALPHABET for char in normalized_code)
        ):
            raise VerificationError("验证码错误或已失效")
        Code = __import__("app.services.account_auth", fromlist=["get_model"]).get_model(
            "EmailVerificationCode"
        )
        email_col = self._column(Code, "email")
        purpose_col = self._column(Code, "purpose")
        created_col = self._column(Code, "created_at")
        query = select(Code).where(func.lower(email_col) == email.lower())
        if purpose_col is not None:
            query = query.where(purpose_col == purpose)
        if created_col is not None:
            query = query.order_by(created_col.desc())
        result = await db.execute(query.with_for_update())
        row = result.scalars().first()
        if row is None:
            raise VerificationError("验证码错误或已失效")
        now = get_now()
        if getattr(row, "used_at", None) is not None or getattr(row, "expires_at", now) < now:
            raise VerificationError("验证码错误或已失效")
        attempts = int(getattr(row, "attempts", 0) or 0)
        max_attempts = int(getattr(row, "max_attempts", self.max_attempts) or self.max_attempts)
        if attempts >= max_attempts:
            raise VerificationError("验证码尝试次数过多")
        expected = self._digest(email, purpose, normalized_code)
        stored = getattr(row, "code_hash", None) or getattr(row, "code_digest", None)
        row_id = row.id
        if not stored or not hmac.compare_digest(str(stored), expected):
            # Authentication callers roll back their transaction on failure.
            # Persist the attempt separately without committing their staged work.
            await db.rollback()
            await db.execute(update(Code).where(
                Code.id == row_id, Code.used_at.is_(None), Code.expires_at >= now,
                Code.attempts < Code.max_attempts,
            ).values(attempts=Code.attempts + 1).execution_options(synchronize_session=False))
            await db.commit()
            raise VerificationError("验证码错误或已失效")
        # FOR UPDATE alone does not lock rows on SQLite. Claim the unused code
        # with a conditional write, atomically with the caller's account changes.
        consumed = await db.execute(update(Code).where(
            Code.id == row_id, Code.used_at.is_(None), Code.expires_at >= now,
            Code.attempts < Code.max_attempts,
        ).values(used_at=now, updated_at=now).execution_options(synchronize_session=False))
        if consumed.rowcount != 1:
            raise VerificationError("验证码错误或已失效")
        await db.refresh(row)
        if commit:
            await db.commit()
        return row


mail_service = MailService()
email_verification_service = EmailVerificationService(mail_service)
