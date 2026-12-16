"""本地 Team 认证文件构造服务。

仅负责把本地 Team 凭据转换为 CLIProxy/Codex 兼容 JSON；不包含任何远程
列表、下载、删除、上传或推送能力。
"""
import logging
import re
from typing import Any, Dict, Optional

import pytz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Team
from app.services.encryption import encryption_service
from app.utils.jwt_parser import JWTParser
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)


class AuthFileExportService:
    """构造可供本地 JSON/ZIP 下载的 Codex 认证文件。"""

    PLACEHOLDER_ACCOUNT_IDS = {"default", "personal", "none", "null", "me", "self"}

    def __init__(self):
        self.jwt_parser = JWTParser()

    @staticmethod
    def _sanitize_email_for_filename(email: str) -> str:
        normalized = str(email or "").strip().lower()
        sanitized = re.sub(r"[^A-Za-z0-9._@-]+", "_", normalized)
        return sanitized.strip("._-") or "team"

    @staticmethod
    def _to_local_iso(dt) -> str:
        if not dt:
            return ""

        local_tz = pytz.timezone(settings.timezone)
        if dt.tzinfo is None:
            localized = local_tz.localize(dt)
        else:
            localized = dt.astimezone(local_tz)
        return localized.isoformat()

    @classmethod
    def _normalize_account_id(cls, value: Optional[str]) -> str:
        normalized = str(value or "").strip()
        if not normalized or normalized.lower() in cls.PLACEHOLDER_ACCOUNT_IDS:
            return ""
        return normalized

    def _resolve_client_id(self, team: Team, access_token: str) -> str:
        client_id = str(team.client_id or "").strip()
        if client_id:
            return client_id
        extracted_client_id = self.jwt_parser.extract_client_id(access_token)
        return str(extracted_client_id or "").strip()

    @staticmethod
    def _build_warning_message(missing_fields: list[str]) -> str:
        if not missing_fields:
            return ""
        return (
            f"当前 Team 缺少 {'、'.join(missing_fields)}，已按空值导出；"
            "导入 CLIProxy/Codex 后自动刷新额度可能失败"
        )

    def _build_payload(
        self,
        team: Team,
        access_token: str,
        id_token: str,
        refresh_token: str,
        client_id: str,
    ) -> Dict[str, Any]:
        # 使用最后同步时间，保证相同 Team 的重复本地导出保持稳定。
        last_refresh_time = team.last_sync or team.created_at or get_now()
        return {
            "access_token": access_token,
            "account_id": self._normalize_account_id(team.account_id),
            "client_id": client_id,
            "email": team.email or "",
            "expired": self._to_local_iso(team.expires_at),
            "id_token": id_token,
            "last_refresh": self._to_local_iso(last_refresh_time),
            "refresh_token": refresh_token,
            "type": "codex",
        }

    def _build_filename(self, team: Team) -> str:
        safe_email = self._sanitize_email_for_filename(team.email or "")
        if team.expires_at:
            return f"{safe_email}__exp-{team.expires_at.strftime('%Y%m%d%H%M%S')}.json"
        return f"{safe_email}__team-{team.id}.json"

    async def build_team_auth_file(self, team_id: int, db_session: AsyncSession) -> Dict[str, Any]:
        """读取本地 Team 并构造下载文件数据，不发起任何网络请求。"""
        result = await db_session.execute(select(Team).where(Team.id == team_id))
        team = result.scalar_one_or_none()
        if not team:
            return {"success": False, "error": "Team 不存在"}
        if team.pool_type != "normal":
            return {"success": False, "error": "福利 Team 已退役，禁止导出认证数据"}

        email = str(team.email or "").strip()
        if not email:
            return {"success": False, "error": "Team 缺少邮箱，无法生成认证文件", "email": ""}

        try:
            access_token = encryption_service.decrypt_token(team.access_token_encrypted)
        except Exception as exc:
            logger.error("解密 Team %s access_token 失败: %s", team_id, exc)
            access_token = ""
        if not access_token:
            return {"success": False, "error": "Team 缺少 Access Token，无法导出认证文件", "email": email}

        refresh_token = ""
        try:
            if team.refresh_token_encrypted:
                refresh_token = encryption_service.decrypt_token(team.refresh_token_encrypted)
        except Exception as exc:
            logger.warning("解密 Team %s refresh_token 失败，将按空值导出: %s", team_id, exc)

        id_token = ""
        try:
            if team.id_token_encrypted:
                id_token = encryption_service.decrypt_token(team.id_token_encrypted)
        except Exception as exc:
            logger.warning("解密 Team %s id_token 失败，将按空值导出: %s", team_id, exc)

        client_id = self._resolve_client_id(team, access_token)
        missing_fields = []
        if not id_token:
            missing_fields.append("id_token")
        if not refresh_token:
            missing_fields.append("refresh_token")
        if not client_id:
            missing_fields.append("client_id")

        return {
            "success": True,
            "team_id": team_id,
            "email": email,
            "filename": self._build_filename(team),
            "payload": self._build_payload(team, access_token, id_token, refresh_token, client_id),
            "warning": self._build_warning_message(missing_fields) or None,
            "warnings": missing_fields,
        }


auth_file_export_service = AuthFileExportService()
