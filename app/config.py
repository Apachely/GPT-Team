"""
应用配置模块
使用 Pydantic Settings 管理配置
"""
import secrets as _secrets
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import __version__

_EPHEMERAL_SECRET_KEY = _secrets.token_urlsafe(48)


# 项目根目录
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """应用配置"""

    # 应用配置
    app_name: str = "运营平台"
    app_version: str = __version__
    app_host: str = "0.0.0.0"
    app_port: int = 8008
    debug: bool = False
    # 交互式 API 文档（/docs、/redoc、/openapi.json）默认关闭，避免公网暴露
    # 全部接口结构；仅在明确需要时通过环境变量 ENABLE_API_DOCS=true 打开。
    enable_api_docs: bool = False

    # 数据库配置
    # 建议在 Docker 中使用 data 目录挂载，以避免文件挂载权限或类型问题
    database_url: str = f"sqlite+aiosqlite:///{BASE_DIR}/data/team_manage.db"

    # 安全配置
    # secret_key 仍保留作为向后兼容的统一密钥（未显式配置 session/encryption 时回退）。
    # 但强烈建议在生产环境分别配置 SESSION_SECRET_KEY 与 ENCRYPTION_KEY，
    # 以便在只需要轮换 Session 密钥时不会导致历史 Token 无法解密。
    # 未注入时仅生成本进程临时密钥，开发可运行但重启后 Session/加密数据不会延续；
    # 生产部署必须显式设置 SECRET_KEY 或分离密钥。
    secret_key: str = Field(default_factory=lambda: _EPHEMERAL_SECRET_KEY)
    session_secret_key: str = ""
    encryption_key: str = ""
    # 初始管理员密码只能由 ADMIN_PASSWORD / SUPER_ADMIN_INITIAL_PASSWORD 注入；不提供弱默认值。
    admin_password: str = ""
    # Cookie 是否仅允许 HTTPS (生产环境应设为 True)
    session_cookie_secure: bool = False
    # 仅在应用位于受控反向代理后面时启用；应用直接暴露时不要信任转发头。
    trust_proxy_headers: bool = False
    # HTTPS 在反代终止时显式声明站点源；仅用于原始 Host 精确匹配的 CSRF 校验。
    # 设置后不使用请求中的 X-Forwarded-* 决定 CSRF 来源，保留 IP 直连校验。
    csrf_public_origin: str = ""

    # 日志配置
    log_level: str = "INFO"
    database_echo: bool = False
    audit_retention_days: int = 30
    audit_queue_size: int = 1000
    audit_details_max_length: int = 16_384

    # 代理配置
    proxy: str = ""
    proxy_enabled: bool = False
    # Validate certificates for outbound ChatGPT/Team requests by default.
    # A narrowly scoped override is available for a controlled local proxy with
    # a private CA; production must leave this enabled.
    upstream_tls_verify: bool = True

    # 代理平台全局约束（可由 .env 覆盖）
    agent_referral_max_depth: int = 3
    # 兼容旧配置字段；0 表示固定商品售价不设加价上限。
    agent_max_markup_bps: int = 0
    # 生产灰度完成前保持关闭；开放时仍必须通过有效邀请码注册。
    agent_registration_enabled: bool = False
    # The Vue agent workbench is the only supported browser UI. Keep the
    # legacy API projections for integrations, but never route agent pages to
    # the retired Jinja workspace.
    agent_legacy_ui: bool = False

    # 易支付在线充值。密钥只允许由本地/生产 Secret 注入，不写入代码。
    epay_enabled: bool = False
    epay_gateway_url: str = ""
    epay_pid: str = ""
    epay_key: str = ""
    epay_notify_url: str = ""
    epay_return_url: str = ""
    epay_min_amount_minor: int = 100
    epay_max_amount_minor: int = 1_000_000_00
    epay_order_expire_minutes: int = 30
    # Optional Unix-socket facade to an independently installed host service.
    release_update_socket: str = ""

    # JWT 配置
    jwt_verify_signature: bool = False

    # 时区配置
    timezone: str = "Asia/Shanghai"

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # Deployment files intentionally contain orchestration and retired
        # feature variables (for example APP_IMAGE, APP_BIND_ADDRESS and
        # UPDATE_*).  They are consumed by Compose/systemd, not by the
        # application settings model.  Ignore those keys so upgrading an
        # existing production .env does not prevent the application from
        # starting. Misspelled application keys still have no effect.
        extra="ignore",
    )

    @field_validator("csrf_public_origin")
    @classmethod
    def validate_csrf_public_origin(cls, value: str) -> str:
        value = str(value or "").strip().strip('"\'')
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme.lower() in {"http", "https"}
                and bool(parsed.hostname)
                and parsed.username is None
                and parsed.password is None
                and parsed.path in {"", "/"}
                and not parsed.query
                and not parsed.fragment
                and not any(char.isspace() or char in {"*", ","} for char in parsed.netloc)
                and (parsed.port is None or parsed.port > 0)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("CSRF_PUBLIC_ORIGIN 必须是完整的 http(s) 站点源，不能含路径、凭据或通配符")
        return value.rstrip("/")

    @field_validator("timezone", mode="before")
    @classmethod
    def normalize_timezone(cls, value: str) -> str:
        # Some dotenv writers preserve surrounding quotes in the value.
        return str(value or "Asia/Shanghai").strip().strip('"\'') or "Asia/Shanghai"

    @property
    def effective_session_secret_key(self) -> str:
        return self.session_secret_key or self.secret_key

    @property
    def effective_encryption_key(self) -> str:
        return self.encryption_key or self.secret_key


# 创建全局配置实例
settings = Settings()
