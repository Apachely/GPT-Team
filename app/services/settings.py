"""
系统设置服务
管理系统配置的读取、更新和缓存
"""
import time
from typing import Optional, Dict, Tuple
from urllib.parse import urlsplit
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import Setting
import logging

logger = logging.getLogger(__name__)

WARRANTY_EXPIRATION_MODE_FIRST_USE = "first_use"
WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM = "refresh_on_redeem"
DEFAULT_WARRANTY_EXPIRATION_MODE = WARRANTY_EXPIRATION_MODE_FIRST_USE
VALID_WARRANTY_EXPIRATION_MODES = {
    WARRANTY_EXPIRATION_MODE_FIRST_USE,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
}

UI_THEME_OCEAN = "ocean"
UI_THEME_WARM = "warm"
UI_THEME_DARK = "dark"
DEFAULT_UI_THEME = UI_THEME_OCEAN
VALID_UI_THEMES = {
    UI_THEME_OCEAN,
    UI_THEME_WARM,
    UI_THEME_DARK,
}

UI_STYLE_CARTOON = "cartoon"
UI_STYLE_CLASSIC = "classic"
DEFAULT_UI_STYLE = UI_STYLE_CARTOON
VALID_UI_STYLES = {
    UI_STYLE_CARTOON,
    UI_STYLE_CLASSIC,
}

SEAT_TEMPLATE_CLASSIC = "classic"
SEAT_TEMPLATE_FOCUS = "focus"
DEFAULT_SEAT_TEMPLATE = SEAT_TEMPLATE_CLASSIC
VALID_SEAT_TEMPLATES = {
    SEAT_TEMPLATE_CLASSIC,
    SEAT_TEMPLATE_FOCUS,
}

DELIVERY_MODE_INVITE = "invite"
DELIVERY_MODE_JSON = "json"
DELIVERY_MODE_HYBRID = "hybrid"
DEFAULT_DELIVERY_MODE = DELIVERY_MODE_HYBRID
VALID_DELIVERY_MODES = {
    DELIVERY_MODE_INVITE,
    DELIVERY_MODE_JSON,
    DELIVERY_MODE_HYBRID,
}

MAINTENANCE_DEFAULT_TITLE = "系统维护中"
MAINTENANCE_DEFAULT_MESSAGE = "系统正在进行维护升级，请稍后再试。"
MAINTENANCE_SETTING_DEFAULTS = {
    "maintenance_enabled": "false",
    "maintenance_title": MAINTENANCE_DEFAULT_TITLE,
    "maintenance_message": MAINTENANCE_DEFAULT_MESSAGE,
    "maintenance_eta": "",
    "maintenance_contact": "",
}

EPAY_RECHARGE_FEE_SETTING_KEY = "epay_recharge_fee_bps"
DEFAULT_EPAY_RECHARGE_FEE_BPS = 0


class _CacheDict(dict):
    """兼容旧写法的缓存容器。

    `redeem_flow` 等历史代码直接用 `settings_service._cache[key] = value` 的
    形式写缓存；保留 dict 协议的同时记录写入时间，便于 TTL 判定。
    """

    def __init__(self):
        super().__init__()
        self._timestamps: Dict[str, float] = {}

    def __setitem__(self, key: str, value: str) -> None:  # type: ignore[override]
        super().__setitem__(key, value)
        self._timestamps[key] = time.monotonic()

    def __delitem__(self, key: str) -> None:  # type: ignore[override]
        super().__delitem__(key)
        self._timestamps.pop(key, None)

    def update(self, *args, **kwargs):  # type: ignore[override]
        super().update(*args, **kwargs)
        now = time.monotonic()
        for key in dict(*args, **kwargs).keys():
            self._timestamps[key] = now

    def clear(self):  # type: ignore[override]
        super().clear()
        self._timestamps.clear()

    def age(self, key: str) -> Optional[float]:
        ts = self._timestamps.get(key)
        if ts is None:
            return None
        return time.monotonic() - ts


class SettingsService:
    """系统设置服务类"""

    # 进程内缓存 TTL（秒）。多 worker / 多实例部署下，该 TTL 决定单个 worker
    # 最多会读到多旧的配置；设为 None 则视为永不过期（只能靠 update_* / clear_cache
    # 显式失效）。
    CACHE_TTL_SECONDS: Optional[float] = 30.0

    def __init__(self):
        self._cache: _CacheDict = _CacheDict()

    @staticmethod
    def normalize_warranty_expiration_mode(mode: Optional[str]) -> str:
        """规范化质保时长计算模式。"""
        normalized = str(mode or "").strip().lower()
        if normalized in VALID_WARRANTY_EXPIRATION_MODES:
            return normalized
        return DEFAULT_WARRANTY_EXPIRATION_MODE

    @staticmethod
    def normalize_ui_theme(theme: Optional[str]) -> str:
        """规范化系统配色主题。"""
        normalized = str(theme or "").strip().lower()
        if normalized in VALID_UI_THEMES:
            return normalized
        return DEFAULT_UI_THEME

    @staticmethod
    def normalize_ui_style(style: Optional[str]) -> str:
        """规范化界面风格（cartoon / classic）。"""
        normalized = str(style or "").strip().lower()
        if normalized in VALID_UI_STYLES:
            return normalized
        return DEFAULT_UI_STYLE

    @staticmethod
    def normalize_seat_template(template: Optional[str]) -> str:
        """规范化前台车位展示模板（classic / focus）。"""
        normalized = str(template or "").strip().lower()
        if normalized in VALID_SEAT_TEMPLATES:
            return normalized
        return DEFAULT_SEAT_TEMPLATE

    @staticmethod
    def normalize_delivery_mode(mode: Optional[str]) -> str:
        normalized = str(mode or "").strip().lower()
        return normalized if normalized in VALID_DELIVERY_MODES else DEFAULT_DELIVERY_MODE

    async def get_delivery_mode(self, session: AsyncSession) -> str:
        return self.normalize_delivery_mode(
            await self.get_setting(session, "delivery_mode", DEFAULT_DELIVERY_MODE)
        )

    @staticmethod
    def normalize_epay_recharge_fee_bps(value: object) -> int:
        try:
            result = int(str(value or "").strip())
        except (TypeError, ValueError):
            result = DEFAULT_EPAY_RECHARGE_FEE_BPS
        return max(0, min(10_000, result))

    async def get_epay_recharge_fee_bps(self, session: AsyncSession) -> int:
        value = await self.get_setting(
            session,
            EPAY_RECHARGE_FEE_SETTING_KEY,
            str(DEFAULT_EPAY_RECHARGE_FEE_BPS),
            use_cache=False,
        )
        return self.normalize_epay_recharge_fee_bps(value)

    async def is_agent_registration_enabled(self, session: AsyncSession) -> bool:
        from app.config import settings

        # This access gate must not wait for another worker's settings cache TTL.
        value = await self.get_setting(session, "agent_registration_enabled", use_cache=False)
        if value is None:
            return bool(settings.agent_registration_enabled)
        return str(value).strip().lower() in {"true", "1", "yes", "on"}

    async def is_agent_invite_creation_enabled(self, session: AsyncSession) -> bool:
        # Read every request so disabling creation takes effect on every worker.
        value = await self.get_setting(session, "agent_invite_creation_enabled", use_cache=False)
        return value is None or str(value).strip().lower() in {"true", "1", "yes", "on"}

    async def is_delivery_mode_allowed(self, session: AsyncSession, mode: str) -> bool:
        current = await self.get_delivery_mode(session)
        normalized = DELIVERY_MODE_JSON if str(mode).strip().lower() == DELIVERY_MODE_JSON else DELIVERY_MODE_INVITE
        return current == DELIVERY_MODE_HYBRID or current == normalized

    @staticmethod
    def normalize_purchase_url(value: Optional[str]) -> str:
        """返回可安全展示的外部购卡地址；无效地址统一视为未配置。"""
        candidate = str(value or "").strip()
        if not candidate or len(candidate) > 2_000 or any(char.isspace() for char in candidate):
            return ""
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            return ""
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            return ""
        return candidate

    async def get_card_purchase_urls(self, session: AsyncSession) -> Dict[str, str]:
        """读取兑换页与会员端购卡地址，并兼容旧版统一配置。"""
        legacy = self.normalize_purchase_url(
            await self.get_setting(session, "card_purchase_url", "")
        )
        redeem_value = await self.get_setting(
            session, "redeem_card_purchase_url", None,
        )
        agent_value = await self.get_setting(
            session, "agent_card_purchase_url", None,
        )
        return {
            "redeem": self.normalize_purchase_url(
                legacy if redeem_value is None else redeem_value
            ),
            "agent": self.normalize_purchase_url(
                legacy if agent_value is None else agent_value
            ),
        }

    async def get_setting(
        self,
        session: AsyncSession,
        key: str,
        default: Optional[str] = None,
        use_cache: bool = True,
    ) -> Optional[str]:
        """
        获取单个配置项

        Args:
            session: 数据库会话
            key: 配置项键名
            default: 默认值
            use_cache: 是否优先使用进程内缓存

        Returns:
            配置项值,如果不存在则返回默认值
        """
        # 先从缓存获取（带 TTL 过滤）
        if use_cache and key in self._cache:
            ttl = self.CACHE_TTL_SECONDS
            age = self._cache.age(key)
            if ttl is None or (age is not None and age < ttl):
                return self._cache[key]

        # 从数据库获取
        result = await session.execute(
            select(Setting).where(Setting.key == key)
        )
        setting = result.scalar_one_or_none()

        if setting:
            self._cache[key] = setting.value
            return setting.value

        return default

    async def get_all_settings(self, session: AsyncSession) -> Dict[str, str]:
        """
        获取所有配置项

        Args:
            session: 数据库会话

        Returns:
            配置项字典
        """
        result = await session.execute(select(Setting))
        settings = result.scalars().all()

        settings_dict = {s.key: s.value for s in settings}
        self._cache.update(settings_dict)

        return settings_dict

    async def update_setting(self, session: AsyncSession, key: str, value: str) -> bool:
        """
        更新单个配置项

        Args:
            session: 数据库会话
            key: 配置项键名
            value: 配置项值

        Returns:
            是否更新成功
        """
        try:
            result = await session.execute(
                select(Setting).where(Setting.key == key)
            )
            setting = result.scalar_one_or_none()

            if setting:
                setting.value = value
            else:
                setting = Setting(key=key, value=value)
                session.add(setting)

            await session.commit()

            # 更新缓存
            self._cache[key] = value

            logger.info(f"配置项 {key} 已更新")
            return True

        except Exception as e:
            logger.error(f"更新配置项 {key} 失败: {e}")
            await session.rollback()
            return False

    async def update_settings(self, session: AsyncSession, settings: Dict[str, str]) -> bool:
        """
        批量更新配置项

        Args:
            session: 数据库会话
            settings: 配置项字典

        Returns:
            是否更新成功
        """
        try:
            for key, value in settings.items():
                result = await session.execute(
                    select(Setting).where(Setting.key == key)
                )
                setting = result.scalar_one_or_none()

                if setting:
                    setting.value = value
                else:
                    setting = Setting(key=key, value=value)
                    session.add(setting)

            await session.commit()

            # 更新缓存
            self._cache.update(settings)

            logger.info(f"批量更新了 {len(settings)} 个配置项")
            return True

        except Exception as e:
            logger.error(f"批量更新配置项失败: {e}")
            await session.rollback()
            return False

    def clear_cache(self):
        """清空缓存"""
        self._cache.clear()
        logger.info("配置缓存已清空")

    async def get_proxy_config(self, session: AsyncSession) -> Dict[str, str]:
        """
        获取代理配置

        Returns:
            代理配置字典
        """
        proxy_enabled = await self.get_setting(session, "proxy_enabled", "false")
        proxy = await self.get_setting(session, "proxy", "")

        return {
            "enabled": str(proxy_enabled).lower() == "true",
            "proxy": proxy
        }

    async def update_proxy_config(
        self,
        session: AsyncSession,
        enabled: bool,
        proxy: str = ""
    ) -> bool:
        """
        更新代理配置

        Args:
            session: 数据库会话
            enabled: 是否启用代理
            proxy: 代理地址 (格式: http://host:port、https://host:port、socks5://host:port 或 socks5h://host:port)

        Returns:
            是否更新成功
        """
        settings = {
            "proxy_enabled": str(enabled).lower(),
            "proxy": proxy
        }

        return await self.update_settings(session, settings)

    async def get_log_level(self, session: AsyncSession) -> str:
        """
        获取日志级别

        Returns:
            日志级别
        """
        return await self.get_setting(session, "log_level", "INFO")

    async def update_log_level(self, session: AsyncSession, level: str) -> bool:
        """
        更新日志级别

        Args:
            session: 数据库会话
            level: 日志级别 (DEBUG/INFO/WARNING/ERROR/CRITICAL)

        Returns:
            是否更新成功
        """
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        if level.upper() not in valid_levels:
            logger.error(f"无效的日志级别: {level}")
            return False

        success = await self.update_setting(session, "log_level", level.upper())

        if success:
            # 动态更新日志级别
            logging.getLogger().setLevel(level.upper())
            logger.info(f"日志级别已更新为: {level.upper()}")

        return success

    async def get_warranty_expiration_mode(self, session: AsyncSession) -> str:
        """获取质保时长计算模式。"""
        raw_value = await self.get_setting(
            session,
            "warranty_expiration_mode",
            DEFAULT_WARRANTY_EXPIRATION_MODE,
        )
        return self.normalize_warranty_expiration_mode(raw_value)

    @staticmethod
    def _setting_bool(value: Optional[str]) -> bool:
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _bounded_text(
        value: Optional[str],
        *,
        fallback: str = "",
        max_length: int,
        preserve_newlines: bool = False,
    ) -> str:
        text = str(value or "").strip()
        if not preserve_newlines:
            text = " ".join(text.split())
        return text[:max_length] or fallback

    async def get_maintenance_config(self, session: AsyncSession) -> Dict[str, object]:
        """读取公开维护模式配置。

        维护开关故意绕过进程内缓存，管理员保存后新请求可立即看到结果；
        这也避免多 worker 在缓存 TTL 内继续放行前台首页。
        """
        values = {
            key: await self.get_setting(
                session,
                key,
                default,
                use_cache=False,
            )
            for key, default in MAINTENANCE_SETTING_DEFAULTS.items()
        }
        return {
            "enabled": self._setting_bool(values["maintenance_enabled"]),
            "title": self._bounded_text(
                values["maintenance_title"],
                fallback=MAINTENANCE_DEFAULT_TITLE,
                max_length=120,
            ),
            "message": self._bounded_text(
                values["maintenance_message"],
                fallback=MAINTENANCE_DEFAULT_MESSAGE,
                max_length=2000,
                preserve_newlines=True,
            ),
            "eta": self._bounded_text(values["maintenance_eta"], max_length=120),
            "contact": self._bounded_text(values["maintenance_contact"], max_length=200),
        }


# 创建全局实例
settings_service = SettingsService()
