"""
管理员路由
处理管理员面板的所有页面和操作
"""
import asyncio
import json
import logging
import re
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from typing import Any, Optional, List, Dict, Literal
from fastapi import APIRouter, Depends, HTTPException, Query, status, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel, Field, StrictInt, model_validator

from app.database import AsyncSessionLocal, get_db
from app.dependencies.auth import require_admin, require_session_admin
from app.services.team import TeamService
from app.services.redemption import RedemptionService
from app.services.chatgpt import chatgpt_service
from app.services.settings import (
    settings_service,
    DEFAULT_WARRANTY_EXPIRATION_MODE,
    DEFAULT_UI_THEME,
    DEFAULT_UI_STYLE,
    EPAY_RECHARGE_FEE_SETTING_KEY,
)
from app.services.auth_file_export import auth_file_export_service
from app.services.announcements import announcement_service
from app.services.audit import enrich_audit_context
from app.services.turnstile import turnstile_service
from app.services.json_delivery import JsonDeliveryError, json_delivery_service
from app import __version__
from app.models import CardProduct, CredentialAsset, RedemptionCode, Team
from app.utils.time_utils import get_now, to_app_timezone
from app.utils.proxy import mask_proxy_url, normalize_proxy_url
from app.routes.agent_admin import build_settings_tool_context, router as agent_admin_router
from app.routes.agent_portal import commerce_admin_stats, commerce_admin_sales, commerce_admin_cdks, refund_agent_cdk
from app.routes.admin_smtp import build_smtp_settings_context, router as admin_smtp_router
from app.routes.admin_json_assets import router as admin_json_assets_router
from app.routes.admin_transactions import router as admin_transactions_router

logger = logging.getLogger(__name__)

NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
    "Expires": "0",
}

# 创建路由器
router = APIRouter(
    prefix="/admin",
    tags=["admin"]
)
router.include_router(agent_admin_router)
router.include_router(admin_smtp_router)
router.include_router(admin_json_assets_router)
router.include_router(admin_transactions_router)
from app.routes.admin_asset_history import router as asset_history_router
from app.routes.admin_task_history import router as task_history_router
from app.routes.admin_asset_downloads import router as admin_asset_downloads_router
router.include_router(asset_history_router)
router.include_router(task_history_router)
router.include_router(admin_asset_downloads_router)

# Commerce admin endpoints are also exposed under the canonical /admin prefix.
router.add_api_route("/commerce/stats", commerce_admin_stats, methods=["GET"], tags=["commerce-admin"])
router.add_api_route("/commerce/sales", commerce_admin_sales, methods=["GET"], tags=["commerce-admin"])
router.add_api_route("/commerce/cdks", commerce_admin_cdks, methods=["GET"], tags=["commerce-admin"])
router.add_api_route("/agent-cdks/{cdk_id}/refund", refund_agent_cdk, methods=["POST"], tags=["commerce-admin"])

_REFRESH_TOKEN_RE = re.compile(
    r"(?i)(?:bearer\s+)?eyJ[A-Za-z0-9_\-.]+"
)
_REFRESH_SECRET_FIELD_RE = re.compile(
    r"(?i)(access_token|refresh_token|id_token|session_token|authorization)"
    r"(\s*[=:]\s*)([^,;\s}]+)"
)


def _record_local_datetime(value: Any) -> Optional[datetime]:
    """Normalize record timestamps to the app timezone as naive datetimes."""
    if value in (None, ""):
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return None
    localized = to_app_timezone(parsed)
    return localized.replace(tzinfo=None) if localized else None


def _record_usage_stats(
    records: List[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, int]:
    current = _record_local_datetime(now or get_now()) or get_now()
    today_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())
    month_start = today_start.replace(day=1)
    stats = {
        "total": len(records),
        "today": 0,
        "this_week": 0,
        "this_month": 0,
    }

    for record in records:
        record_time = _record_local_datetime(record.get("redeemed_at"))
        if record_time is None or record_time > current:
            continue
        if record_time >= today_start:
            stats["today"] += 1
        if record_time >= week_start:
            stats["this_week"] += 1
        if record_time >= month_start:
            stats["this_month"] += 1
    return stats


def _safe_refresh_error(value: Any) -> str:
    """批量刷新进度中仅输出可读的短错误，避免原始 Token/响应泄露。"""
    text = str(value or "同步失败，请稍后重试")
    text = _REFRESH_TOKEN_RE.sub("<redacted>", text)
    text = _REFRESH_SECRET_FIELD_RE.sub(r"\1\2<redacted>", text)
    return text[:500]


def _safe_refresh_team_summary(value: Any) -> Dict[str, Any]:
    """只允许同步摘要中的非敏感 Team 字段进入 NDJSON。"""
    source = value if isinstance(value, dict) else {}
    allowed = (
        "id", "email", "account_id", "team_name", "subscription_plan",
        "account_role", "seat_source", "max_members", "official_maximum_seats",
        "official_seats_entitled", "official_seat_type_counts", "official_seat_type_summary",
        "official_standard_seats", "official_premium_seats", "official_usage_limits",
        "official_usage_limit_summary", "status", "last_sync",
    )
    return {key: source.get(key) for key in allowed if key in source}


def _safe_refresh_stats(value: Any) -> Dict[str, Any]:
    """保留 observed/effective 统计，但过滤掉意外的凭证字段。"""
    source = value if isinstance(value, dict) else {}
    safe: Dict[str, Any] = {}
    for group in ("observed", "effective"):
        data = source.get(group)
        if isinstance(data, dict):
            safe[group] = {
                key: item for key, item in data.items()
                if key not in {"access_token", "refresh_token", "id_token", "session_token", "token"}
            }
    return safe

# 服务实例
team_service = TeamService()
redemption_service = RedemptionService()


async def resolve_ui_theme(db: AsyncSession) -> str:
    """获取当前系统 UI 主题。"""
    return settings_service.normalize_ui_theme(
        await settings_service.get_setting(db, "ui_theme", DEFAULT_UI_THEME)
    )


async def resolve_ui_style(db: AsyncSession) -> str:
    """获取当前界面风格（cartoon / classic）。"""
    return settings_service.normalize_ui_style(
        await settings_service.get_setting(db, "ui_style", DEFAULT_UI_STYLE)
    )


async def resolve_admin_profile(db: AsyncSession) -> Dict[str, str]:
    """读取管理员个人资料（昵称 + 头像 data URL）。"""
    nickname = (await settings_service.get_setting(db, "admin_nickname", "") or "").strip()
    avatar = await settings_service.get_setting(db, "admin_avatar", "") or ""
    return {
        "nickname": nickname,
        "avatar": avatar,
    }


async def build_admin_base_context(
    request: Request,
    db: AsyncSession,
    current_user: dict,
    active_page: str,
) -> Dict[str, Any]:
    """构建后台页面通用模板上下文。"""
    try:
        # 页面壳只需要少量配置，一次查询全部设置，避免冷缓存时连续发起多次相同的 SQLite 查询。
        all_settings = await settings_service.get_all_settings(db)
        site_name = all_settings.get("site_name", "运营平台")
        site_logo = all_settings.get("site_logo", "/static/brand/black-cat-logo.png")
        legacy_url = settings_service.normalize_purchase_url(all_settings.get("card_purchase_url", ""))
        redeem_value = all_settings.get("redeem_card_purchase_url")
        agent_value = all_settings.get("agent_card_purchase_url")
        purchase_urls = {
            "redeem": settings_service.normalize_purchase_url(legacy_url if redeem_value is None else redeem_value),
            "agent": settings_service.normalize_purchase_url(legacy_url if agent_value is None else agent_value),
        }
    except Exception:
        site_name, site_logo = "运营平台", "/static/brand/black-cat-logo.png"
        purchase_urls = {"redeem": "", "agent": ""}
        all_settings = {}
    ui_theme = settings_service.normalize_ui_theme(all_settings.get("ui_theme", DEFAULT_UI_THEME))
    ui_style = settings_service.normalize_ui_style(all_settings.get("ui_style", DEFAULT_UI_STYLE))
    seat_template = settings_service.normalize_seat_template(all_settings.get("seat_display_template", "classic"))
    admin_profile = {
        "nickname": str(all_settings.get("admin_nickname", "") or "").strip(),
        "avatar": all_settings.get("admin_avatar", "") or "",
    }
    return {
        "request": request,
        "user": current_user,
        "active_page": active_page,
        "site_name": site_name,
        "site_logo": site_logo,
        "card_purchase_url": purchase_urls["agent"],
        "redeem_card_purchase_url": purchase_urls["redeem"],
        "agent_card_purchase_url": purchase_urls["agent"],
        "app_version": __version__,
        "ui_theme": ui_theme,
        "ui_style": ui_style,
        "seat_template": seat_template,
        "admin_profile": admin_profile,
    }


# 请求模型
def _reject_retired_pool_type_fields(value: Any, path: str = "payload") -> None:
    """Reject pool markers anywhere in a Team import payload.

    CLIProxyAPI's normal JSON files do not contain ``pool_type``.  We must not
    silently discard that field when it is present in a top-level item or in
    nested metadata/token/teams objects, because doing so would turn a legacy
    welfare import into a normal import.
    """
    if isinstance(value, dict):
        if "pool_type" in value:
            raw_pool_type = value.get("pool_type")
            pool_type = str(raw_pool_type or "").strip().lower()
            if pool_type == "welfare":
                raise ValueError(f"福利 Team 池已退役：{path}.pool_type 不允许为 welfare")
            if pool_type != "normal":
                raise ValueError(f"非法 pool_type：{path}.pool_type")
        for key, nested in value.items():
            _reject_retired_pool_type_fields(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_retired_pool_type_fields(nested, f"{path}[{index}]")


class TeamImportRequest(BaseModel):
    """Team 导入请求；pool_type 仅用于拒绝旧福利客户端，不进入 OpenAPI。"""
    import_type: str = Field(..., description="导入类型: single 或 batch")
    access_token: Optional[str] = Field(None, description="AT Token (单个导入)")
    id_token: Optional[str] = Field(None, description="ID Token (单个导入)")
    refresh_token: Optional[str] = Field(None, description="Refresh Token (单个导入)")
    session_token: Optional[str] = Field(None, description="Session Token (单个导入)")
    client_id: Optional[str] = Field(None, description="Client ID (单个导入)")
    email: Optional[str] = Field(None, description="邮箱 (单个导入)")
    account_id: Optional[str] = Field(None, description="Account ID (单个导入)")
    content: Optional[str] = Field(None, description="批量导入内容")

    @model_validator(mode="before")
    @classmethod
    def reject_retired_pool_type(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            _reject_retired_pool_type_fields(value)
            content = value.get("content")
            if isinstance(content, str) and content.strip():
                # JSON import content is a string in the HTTP request.  Parse it
                # here so nested metadata/token/teams pool markers cannot be
                # silently discarded by TeamService normalization.
                try:
                    parsed_content = json.loads(content)
                except (TypeError, ValueError):
                    parsed_content = None
                if parsed_content is not None:
                    _reject_retired_pool_type_fields(parsed_content, "payload.content")
            elif isinstance(content, (dict, list)):
                _reject_retired_pool_type_fields(content, "payload.content")
            value.pop("pool_type", None)
        return value


class OAuthAuthorizeRequest(BaseModel):
    """生成 OAuth 授权链接请求"""
    client_id: str = Field("app_EMoamEEZ73f0CkXaXp7hrann", description="OAuth Client ID")
    redirect_uri: str = Field("http://localhost:1455/auth/callback", description="回调地址")
    scope: str = Field("openid email profile offline_access", description="OAuth scope")
    audience: Optional[str] = Field(None, description="audience（可选）")
    codex_cli_simplified_flow: bool = Field(True, description="是否启用 codex 简化流程")
    id_token_add_organizations: bool = Field(True, description="是否在 id_token 中附带组织信息")


class OAuthCallbackParseRequest(BaseModel):
    """OAuth 回调解析请求"""
    callback_text: str = Field(..., description="完整回调 URL 或回调文本")
    code_verifier: Optional[str] = Field(None, description="PKCE code_verifier")
    expected_state: Optional[str] = Field(None, description="期望的 state 值")
    client_id: Optional[str] = Field("app_EMoamEEZ73f0CkXaXp7hrann", description="兜底 client_id")
    redirect_uri: str = Field("http://localhost:1455/auth/callback", description="回调地址")

class AddMemberRequest(BaseModel):
    """单邮箱成员请求"""
    email: str = Field(..., description="成员邮箱")


class DeleteMemberRequest(BaseModel):
    """删除成员请求"""
    email: Optional[str] = Field(None, description="成员邮箱")


class AddMembersRequest(BaseModel):
    """批量添加成员请求"""
    emails: List[str] = Field(..., description="成员邮箱列表")
    redemption_codes: List[str] = Field(..., description="与邮箱逐项对应的兑换码列表")

    @model_validator(mode="after")
    def validate_code_pairs(self):
        if len(self.emails) != len(self.redemption_codes):
            raise ValueError("每个邮箱都必须对应一个兑换码")
        if not self.emails:
            raise ValueError("请至少填写一个邮箱和兑换码")
        return self


class MemberSeatTypeUpdateRequest(BaseModel):
    """切换现有成员的官方席位类型。"""
    email: Optional[str] = Field(None, description="成员邮箱")
    seat_type: Literal["standard", "premium"] = Field(..., description="目标席位类型")


class CodeGenerateRequest(BaseModel):
    """兑换码生成请求"""
    type: str = Field(..., description="生成类型: single 或 batch")
    code: Optional[str] = Field(None, description="自定义兑换码 (单个生成)")
    count: Optional[int] = Field(None, description="生成数量 (批量生成)")
    expires_days: Optional[int] = Field(None, description="有效期天数")
    has_warranty: bool = Field(False, description="是否为质保兑换码")
    warranty_days: int = Field(30, ge=1, le=3650, description="质保天数（旧客户端兼容）")
    warranty_hours: Optional[int] = Field(None, ge=1, le=87600, description="精确质保时长（小时，优先于天数）")
    valid_hours_after_use: Optional[int] = Field(None, ge=0, le=8760, description="兑换后有效时长（小时），0表示关闭")
    validity_start_mode: Literal["redeem", "generation"] = Field(
        "redeem",
        description="卡密有效期起算方式：首次兑换后或生成后立即计时",
    )
    timing_buffer_minutes: int = Field(
        0, ge=0, le=10080,
        description="创建后计时的缓冲分钟数，0 表示创建完成立即起算",
    )
    seat_type: Literal["standard", "premium"] = Field(
        "standard",
        description="兑换席位类型：standard 标准席位，premium 高级席位",
    )
    product_id: Optional[int] = Field(None, ge=1, description="商品 ID；用于复制商品交付方式快照")
    delivery_mode: Literal["invite", "json"] = Field("invite", description="交付方式快照")
    redemption_policy: Literal["standard", "multi_account"] = "standard"
    max_redemptions: Optional[int] = Field(None, ge=1)
    max_bindings: Optional[int] = Field(None, ge=1, le=1000)
    warranty_start_mode: Literal["creation", "first_success"] = "first_success"
    warranty_duration_hours: Optional[int] = Field(None, ge=1, le=87600)
    activation_deadline: Optional[datetime] = None

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_reuse(cls, value):
        if isinstance(value, dict) and value.get("reusable_by_seat"):
            raise ValueError("旧席位复用参数已退役，请使用多账号质保配置")
        return value

    @model_validator(mode="after")
    def validate_multi_account(self):
        if self.redemption_policy == "multi_account":
            if "max_redemptions" not in self.model_fields_set:
                raise ValueError("请明确选择兑换次数，null 表示不限次数")
            if not self.max_bindings or not self.warranty_duration_hours:
                raise ValueError("多账号质保必须设置绑定上限和使用时长")
            if self.delivery_mode != "invite" or self.product_id is not None:
                raise ValueError("多账号质保目前仅支持后台直接生成的邮箱邀请卡")
            if self.warranty_start_mode == "first_success" and not self.activation_deadline:
                raise ValueError("首次成功起算模式必须设置首次兑换截止")
            if self.warranty_start_mode == "creation" and self.activation_deadline is not None:
                raise ValueError("创建即计时模式不使用首次兑换截止")
        return self

    def multi_account_config(self):
        if self.redemption_policy != "multi_account":
            return None
        return {key: getattr(self, key) for key in (
            "max_redemptions", "max_bindings", "warranty_start_mode",
            "warranty_duration_hours", "activation_deadline",
        )}


class MultiAccountCodeUpdateRequest(BaseModel):
    max_redemptions: Optional[int] = Field(None, ge=1)
    max_bindings: Optional[int] = Field(None, ge=1, le=1000)
    warranty_deadline: Optional[datetime] = None
    activation_deadline: Optional[datetime] = None
    warranty_duration_hours: Optional[int] = Field(None, ge=1, le=87600)

    model_config = {"extra": "forbid"}


class MultiAccountOperationRetryRequest(BaseModel):
    operation_id: str = Field(..., min_length=1, max_length=64)


class CodeDestroyRequest(BaseModel):
    reason: str = Field("", max_length=255)


class MultiAccountOperationResolveRequest(MultiAccountOperationRetryRequest):
    target: Literal["invite", "remove"]
    outcome: Literal["present", "absent"]
    binding_id: Optional[int] = Field(None, ge=1)
    request_settled: bool = False
    note: str = Field(..., min_length=5, max_length=1000)


class TeamUpdateRequest(BaseModel):
    """Team 更新请求"""
    email: Optional[str] = Field(None, description="新邮箱")
    account_id: Optional[str] = Field(None, description="新 Account ID")
    access_token: Optional[str] = Field(None, description="新 Access Token")
    id_token: Optional[str] = Field(None, description="新 ID Token")
    refresh_token: Optional[str] = Field(None, description="新 Refresh Token")
    session_token: Optional[str] = Field(None, description="新 Session Token")
    client_id: Optional[str] = Field(None, description="新 Client ID")
    max_members: Optional[int] = Field(None, description="最大成员数")
    standard_seat_limit: Optional[int] = Field(None, ge=0, le=1000, description="标准席位本地可售上限")
    standard_seat_limit_source: Optional[Literal["official", "manual"]] = Field(None, description="标准席位上限来源")
    redemption_enabled: Optional[bool] = Field(None, description="是否允许前台兑换")
    redemption_disabled_reason: Optional[str] = Field(None, max_length=255, description="关闭兑换原因")
    premium_seat_limit: Optional[int] = Field(None, ge=0, le=1000, description="高级席位手动上限")
    premium_seat_enabled: Optional[bool] = Field(None, description="是否启用高级席位池")
    premium_seat_limit_source: Optional[Literal["official", "manual"]] = Field(None, description="高级席位上限来源")
    warranty_standard_enabled: Optional[bool] = Field(None, description="标准席位是否用于质保兑换")
    warranty_premium_enabled: Optional[bool] = Field(None, description="高级席位是否用于质保兑换")
    team_name: Optional[str] = Field(None, description="Team 名称")
    status: Optional[str] = Field(None, description="状态: active/full/expired/delinquent/deactivated/error/banned")


class WarrantySeatToggleRequest(BaseModel):
    """Team 质保车位开关请求"""
    enabled: bool = Field(..., description="是否开启质保车位")
    seat_type: Optional[Literal["standard", "premium"]] = Field(None, description="指定席位类型；不传兼容旧客户端，同时修改两类")


class CodeUpdateRequest(BaseModel):
    """更新兑换码信息请求"""
    has_warranty: bool = Field(..., description="是否为质保兑换码")
    warranty_days: Optional[int] = Field(None, ge=1, le=3650, description="质保天数（旧客户端兼容）")
    warranty_hours: Optional[int] = Field(None, ge=1, le=87600, description="精确质保时长（小时，优先于天数）")
    valid_hours_after_use: Optional[int] = Field(None, ge=0, le=8760, description="兑换后有效时长（小时），0表示关闭")
    validity_start_mode: Optional[Literal["redeem", "generation"]] = Field(None, description="计时方式")
    timing_buffer_minutes: Optional[int] = Field(None, ge=0, le=10080, description="创建后计时缓冲分钟数")

class BulkCodeUpdateRequest(BaseModel):
    """批量兑换码更新请求"""
    codes: List[str] = Field(..., description="兑换码列表")
    has_warranty: Optional[bool] = Field(None, description="是否为质保兑换码；不传则保持原值")
    warranty_days: Optional[int] = Field(None, ge=1, le=3650, description="质保天数（旧客户端兼容）")
    warranty_hours: Optional[int] = Field(None, ge=1, le=87600, description="精确质保时长（小时，优先于天数）")
    valid_hours_after_use: Optional[int] = Field(None, ge=0, le=8760, description="兑换后有效时长（小时），0表示关闭")
    validity_start_mode: Optional[Literal["redeem", "generation"]] = Field(None, description="计时方式")
    timing_buffer_minutes: Optional[int] = Field(None, ge=0, le=10080, description="创建后计时缓冲分钟数")


class BulkCodeDeleteRequest(BaseModel):
    """批量兑换码删除请求"""
    codes: List[str] = Field(..., description="待删除兑换码列表")


class BulkCodeDestroyRequest(BaseModel):
    """批量兑换码销毁请求"""
    codes: List[str] = Field(..., description="待销毁兑换码列表")


class InvalidCodeCleanupRequest(BaseModel):
    """无效兑换码清理请求"""
    codes: List[str] = Field(..., description="待清理的无效兑换码列表")


class BulkActionRequest(BaseModel):
    """批量操作请求"""
    ids: List[int] = Field(..., description="Team ID 列表")


class BatchRefreshRequest(BaseModel):
    """批量刷新请求（整池检测固定为 normal Team）。"""
    ids: List[int] = Field(default_factory=list, description="Team ID 列表")
    all_in_pool: bool = Field(False, description="是否刷新全部普通 Team")
    force: bool = Field(False, description="是否强制刷新 Token（仅显式后台操作使用）")

    @model_validator(mode="before")
    @classmethod
    def reject_retired_pool_type(cls, value):
        if isinstance(value, dict) and "pool_type" in value:
            raise ValueError("pool_type 参数已退役，整池检测固定处理普通 Team")
        return value


@router.get("/", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    page: int = 1,
    per_page: int = 20,
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    legacy_status: Optional[str] = Query(None, alias="status"),
    availability: Optional[str] = Query(None, pattern="^(any|standard|premium)$"),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    管理员面板首页
    """
    try:
        from app.main import templates
        if status_filter is None and legacy_status is not None:
            status_filter = legacy_status

        logger.info(f"管理员访问控制台, search={search}, page={page}, per_page={per_page}, status_filter={status_filter}")

        # 设置每页数量
        # per_page = 20 (Removed hardcoded value)
        
        # 获取 Team 列表 (分页)
        teams_result = await team_service.get_all_teams(db, page=page, per_page=per_page, search=search, status=status_filter, pool_type="normal", availability=availability)
        
        # 获取统计信息 (使用专用统计方法优化)
        team_stats = await team_service.get_stats(db, pool_type="normal")

        # 计算统计数据
        stats = {
            "total_teams": team_stats["total"],
            "available_teams": team_stats["available"],
            "live_teams": team_stats["live"],
            "banned_teams": team_stats["banned"],
            "expired_teams": team_stats["expired"],
            "deactivated_teams": team_stats.get("deactivated", 0),
            "delinquent_teams": team_stats.get("delinquent", 0),
        }

        context = await build_admin_base_context(request, db, current_user, "dashboard")
        context.update({
            "teams": teams_result.get("teams", []),
            "stats": stats,
            "search": search,
            "status_filter": status_filter,
            "pagination": {
                "current_page": teams_result.get("current_page", page),
                "total_pages": teams_result.get("total_pages", 1),
                "total": teams_result.get("total", 0),
                "per_page": per_page
            }
        })
        return templates.TemplateResponse(
            request,
            "admin/index.html",
            context,
            headers=NO_STORE_HEADERS,
        )
    except Exception as e:
        logger.exception("加载管理员面板失败")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="加载管理员面板失败，请稍后重试"
        )




@router.post("/teams/{team_id}/delete")
async def delete_team(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    删除 Team

    Args:
        team_id: Team ID
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        删除结果
    """
    try:
        logger.info(f"管理员删除 Team: {team_id}")

        result = await team_service.delete_team(team_id, db)

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("删除 Team 失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "删除 Team 失败，请稍后重试"
            }
        )


@router.get("/teams/{team_id}/info")
async def get_team_info(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """获取 Team 详情 (包含解密后的 Token)"""
    try:
        # Retired welfare Teams remain available only to historical read paths;
        # this endpoint returns decrypted credentials and must never expose them.
        team = await db.get(Team, team_id)
        if not team or team.pool_type != "normal":
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"success": False, "error": "Team 不存在"},
            )

        result = await team_service.get_team_by_id(team_id, db)
        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content=result
            )
        return JSONResponse(content=result, headers=NO_STORE_HEADERS)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"},
            headers=NO_STORE_HEADERS,
        )


@router.post("/teams/{team_id}/seat-price-query")
async def query_team_seat_price(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_session_admin),
):
    from app.services.team_seat_price import QuoteError, query_seat_price
    try:
        quote = await query_seat_price(team_id, db)
        return JSONResponse(content={"success": True, "seat_price_quote": quote}, headers=NO_STORE_HEADERS)
    except QuoteError as error:
        return JSONResponse(status_code=error.status, content={"success": False, "error": str(error)}, headers=NO_STORE_HEADERS)
    except Exception as error:
        logger.error("工作区 %s 报价查询失败 error_type=%s", team_id, type(error).__name__)
        return JSONResponse(status_code=500, content={"success": False, "error": "报价查询失败，请稍后重试"}, headers=NO_STORE_HEADERS)


@router.post("/teams/{team_id}/update")
async def update_team(
    team_id: int,
    update_data: TeamUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新 Team 信息"""
    try:
        result = await team_service.update_team(
            team_id=team_id,
            db_session=db,
            email=update_data.email,
            account_id=update_data.account_id,
            access_token=update_data.access_token,
            id_token=update_data.id_token,
            refresh_token=update_data.refresh_token,
            session_token=update_data.session_token,
            client_id=update_data.client_id,
            max_members=update_data.max_members,
            standard_seat_limit=update_data.standard_seat_limit,
            standard_seat_limit_source=update_data.standard_seat_limit_source,
            redemption_enabled=update_data.redemption_enabled,
            redemption_disabled_reason=update_data.redemption_disabled_reason,
            premium_seat_limit=update_data.premium_seat_limit,
            premium_seat_enabled=update_data.premium_seat_enabled,
            premium_seat_limit_source=update_data.premium_seat_limit_source,
            warranty_standard_enabled=update_data.warranty_standard_enabled,
            warranty_premium_enabled=update_data.warranty_premium_enabled,
            team_name=update_data.team_name,
            status=update_data.status
        )
        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )
        return JSONResponse(content=result)
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


@router.post("/teams/{team_id}/warranty-seat")
async def toggle_team_warranty_seat(
    team_id: int,
    payload: WarrantySeatToggleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """切换 Team 质保车位开关。"""
    try:
        result = await team_service.set_warranty_seat_enabled(
            team_id=team_id,
            enabled=payload.enabled,
            db_session=db,
            seat_type=payload.seat_type,
        )
        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result,
            )
        return JSONResponse(content=result)
    except Exception:
        logger.exception("更新 Team 质保车位开关失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


@router.post("/teams/import")
async def team_import(
    import_data: TeamImportRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    处理 Team 导入

    Args:
        import_data: 导入数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        导入结果
    """
    try:
        logger.info("管理员导入普通 Team: %s", import_data.import_type)

        if import_data.import_type == "single":
            # 单个导入 - 允许通过 AT, RT 或 ST 导入
            if not any([import_data.access_token, import_data.refresh_token, import_data.session_token]):
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "success": False,
                        "error": "必须提供 Access Token、Refresh Token 或 Session Token 其中之一"
                    }
                )

            result = await team_service.import_team_single(
                access_token=import_data.access_token,
                db_session=db,
                email=import_data.email,
                account_id=import_data.account_id,
                id_token=import_data.id_token,
                refresh_token=import_data.refresh_token,
                session_token=import_data.session_token,
                client_id=import_data.client_id,
                overwrite_existing=True,
            )

            if not result["success"]:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=result
                )

            return JSONResponse(content=result)

        elif import_data.import_type == "batch":
            # 批量导入使用 StreamingResponse
            async def progress_generator():
                async for status_item in team_service.import_team_batch(
                    text=import_data.content,
                    db_session=db,
                ):
                    yield json.dumps(status_item, ensure_ascii=False) + "\n"

            return StreamingResponse(
                progress_generator(),
                media_type="application/x-ndjson"
            )

        elif import_data.import_type == "json":
            async def progress_generator():
                async for status_item in team_service.import_team_json(
                    json_text=import_data.content,
                    db_session=db,
                ):
                    yield json.dumps(status_item, ensure_ascii=False) + "\n"

            return StreamingResponse(
                progress_generator(),
                media_type="application/x-ndjson"
            )

        else:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "success": False,
                    "error": "无效的导入类型"
                }
            )

    except Exception as e:
        logger.exception("导入 Team 失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "导入失败，请稍后重试"
            }
        )



@router.post("/oauth/openai/authorize")
async def create_openai_oauth_authorize_url(
    payload: OAuthAuthorizeRequest,
    current_user: dict = Depends(require_admin)
):
    """生成 OpenAI OAuth 授权链接。"""
    try:
        client_id = (payload.client_id or "").strip()
        if not client_id:
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "client_id 不能为空"})

        auth_data = chatgpt_service.create_oauth_authorize_url(
            client_id=client_id,
            redirect_uri=payload.redirect_uri.strip(),
            scope=payload.scope.strip() or "openid email profile offline_access",
            audience=(payload.audience.strip() if payload.audience else None),
            codex_cli_simplified_flow=payload.codex_cli_simplified_flow,
            id_token_add_organizations=payload.id_token_add_organizations,
        )

        return JSONResponse(content={"success": True, "data": {
            "authorize_url": auth_data["authorize_url"],
            "code_verifier": auth_data["code_verifier"],
            "state": auth_data["state"],
            "client_id": client_id,
            "redirect_uri": payload.redirect_uri.strip(),
        }}, headers=NO_STORE_HEADERS)
    except Exception as e:
        logger.exception("生成 OAuth 授权链接失败")
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"success": False, "error": "操作失败，请稍后重试"})


@router.post("/oauth/openai/parse-callback")
async def parse_openai_oauth_callback(
    payload: OAuthCallbackParseRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """解析 OAuth 回调内容并提取 token。"""
    from urllib.parse import parse_qs, urlparse

    try:
        text = (payload.callback_text or "").strip()
        if not text:
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "回调内容不能为空"})

        parsed = urlparse(text)
        query = parse_qs(parsed.query, keep_blank_values=True)
        fragment = parse_qs(parsed.fragment, keep_blank_values=True)

        for key in ("code", "state", "error"):
            if len(query.get(key, [])) + len(fragment.get(key, [])) > 1:
                return JSONResponse(status_code=400, content={"success": False, "error": "回调参数无效，请粘贴本次授权的完整地址"}, headers=NO_STORE_HEADERS)

        merged: Dict[str, str] = {}
        for source in (query, fragment):
            for k, v in source.items():
                if v:
                    merged[k] = v[0]

        # 兼容非标准粘贴内容（如日志文本/JSON片段）
        if not merged:
            pairs = re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)=([^\s&]+)', text)
            for k, v in pairs:
                if k not in merged:
                    merged[k] = v

        # 兼容直接粘贴 JSON 的场景
        if "{" in text and "}" in text:
            try:
                json_candidate = json.loads(text)
                if isinstance(json_candidate, dict):
                    for key in ("access_token", "refresh_token", "id_token", "client_id", "account_id", "email", "expired", "last_refresh", "type"):
                        value = json_candidate.get(key)
                        if value and key not in merged:
                            merged[key] = str(value)
            except Exception:
                pass

        # 兜底直接提取 token/client_id
        if not merged.get("code") and not merged.get("access_token"):
            m = re.search(r'(eyJ[a-zA-Z0-9_\-.]+\.[a-zA-Z0-9_\-.]+\.[a-zA-Z0-9_\-.]+)', text)
            if m:
                merged["access_token"] = m.group(1)
        if not merged.get("code") and not merged.get("id_token"):
            token_matches = re.findall(r'(eyJ[a-zA-Z0-9_\-.]+\.[a-zA-Z0-9_\-.]+\.[a-zA-Z0-9_\-.]+)', text)
            if len(token_matches) >= 2:
                merged["id_token"] = token_matches[1]
        if not merged.get("code") and not merged.get("refresh_token"):
            m = re.search(r'(rt[_-][A-Za-z0-9._-]+)', text)
            if m:
                merged["refresh_token"] = m.group(1)
        if not merged.get("code") and not merged.get("client_id"):
            m = re.search(r'(app_[A-Za-z0-9]+)', text)
            if m:
                merged["client_id"] = m.group(1)

        if payload.expected_state and merged.get("state") != payload.expected_state:
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "回调与本次授权不匹配，请使用当前授权页面重新登录"})

        if merged.get("error"):
            return JSONResponse(status_code=400, content={"success": False, "error": "无法完成授权，请重新打开授权页面"}, headers=NO_STORE_HEADERS)

        access_token = merged.get("access_token")
        refresh_token = merged.get("refresh_token")
        id_token = merged.get("id_token")
        client_id = merged.get("client_id") or payload.client_id

        # 如果回调中只有 code，尝试自动换取 AT/RT
        code = merged.get("code")
        if code and any(merged.get(key) for key in ("access_token", "refresh_token", "id_token", "client_id")):
            return JSONResponse(status_code=400, content={"success": False, "error": "回调混入了其他凭据，请使用原始回调地址"}, headers=NO_STORE_HEADERS)
        if code and not access_token:
            if not payload.expected_state or merged.get("state") != payload.expected_state:
                return JSONResponse(status_code=400, content={"success": False, "error": "无法校验本次授权，请重新生成授权链接"}, headers=NO_STORE_HEADERS)
            if not payload.code_verifier:
                return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={
                    "success": False,
                    "error": "回调中是 code 流程，需要 code_verifier 才能兑换 token"
                })
            if not client_id:
                return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={
                    "success": False,
                    "error": "缺少 client_id，无法兑换 token"
                })

            exchange = await chatgpt_service.exchange_oauth_code(
                code=code,
                client_id=client_id,
                redirect_uri=payload.redirect_uri.strip(),
                code_verifier=payload.code_verifier.strip(),
                db_session=db,
                identifier=f"oauth_{current_user.get('username', 'admin')}"
            )
            if not exchange.get("success"):
                return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=exchange)

            access_token = exchange.get("access_token")
            refresh_token = exchange.get("refresh_token")
            id_token = exchange.get("id_token")
            if id_token:
                merged["id_token"] = id_token

        if not access_token and not refresh_token:
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={
                "success": False,
                "error": "未在回调内容中解析到 access_token/refresh_token 或可兑换的 code"
            })

        return JSONResponse(content={
            "success": True,
            "data": {
                "email": (team_service.jwt_parser.extract_email(access_token) if access_token else None)
                    or (team_service.jwt_parser.extract_email(id_token) if id_token else None) or "",
                "access_token": access_token or "",
                "refresh_token": refresh_token or "",
                "id_token": id_token or "",
                "client_id": client_id or "",
                "raw": merged
            }
        }, headers=NO_STORE_HEADERS)
    except Exception as e:
        logger.exception("解析 OAuth 回调失败")
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"success": False, "error": "操作失败，请稍后重试"})


@router.get("/teams/{team_id}/members/list")
async def team_members_list(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    获取 Team 成员列表 (JSON)

    Args:
        team_id: Team ID
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        成员列表 JSON
    """
    try:
        # 获取成员列表
        result = await team_service.get_team_members(team_id, db)
        return JSONResponse(content=result, headers=NO_STORE_HEADERS)
    except Exception as e:
        logger.exception("获取成员列表失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "获取成员列表失败，请稍后重试"
            }
        )


@router.post("/teams/{team_id}/members/add")
async def add_team_member(
    team_id: int,
    member_data: AddMembersRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    批量添加 Team 成员

    Args:
        team_id: Team ID
        member_data: 成员数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        添加结果
    """
    try:
        enrich_audit_context(
            target_type="team_member",
            target_id=f"team:{team_id}",
            target_label=f"Team #{team_id} · {', '.join(member_data.emails[:3])}",
            message="邀请成员",
            details={"team_id": team_id, "emails": member_data.emails, "count": len(member_data.emails), "codes_bound": len(member_data.redemption_codes)},
        )
        logger.info(f"管理员批量添加成员到 Team {team_id}: {member_data.emails}")

        result = await team_service.add_team_members(
            team_id=team_id,
            emails=member_data.emails,
            db_session=db,
            redemption_codes=member_data.redemption_codes,
        )
        processed_items = result.get("results") if isinstance(result.get("results"), list) else []
        failed = [item for item in processed_items if not item.get("success")]
        requested_count = len(member_data.emails)
        processed_count = len(processed_items)
        summary = result.get("summary") or {}
        failed_count = sum(
            int(summary.get(key, 0) or 0)
            for key in ("invalid", "duplicate", "already_exists", "no_seat", "failed", "not_processed")
        )
        enrich_audit_context(
            result=("success" if result.get("success") and not failed_count else ("partial" if processed_count else "failure")),
            message=result.get("message") or result.get("error") or "邀请成员完成",
            error_code=None if result.get("success") else "member_invite_failed",
            details={"requested_count": requested_count, "processed_count": processed_count, "failed_count": failed_count},
        )

        if not result.get("success"):
            # 逐条失败原因（例如"多账号质保码请走专用入口"）原本只留在 results[] 里，
            # 顶层只剩"均未发送成功"这类汇总，前端据此只能显示通用提示。这里把第一条
            # 可操作的原因提升到顶层，让管理员直接看到真正的原因。
            actionable = next(
                (item for item in processed_items
                 if not item.get("success") and str(item.get("error") or "").strip()),
                None,
            )
            if actionable is not None:
                result = {
                    **result,
                    "error": str(actionable["error"]).strip(),
                    "error_code": actionable.get("error_code") or result.get("error_code"),
                }

        if not result.get("success") and not processed_items:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as exc:
        logger.exception("添加成员失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": f"添加成员失败：{type(exc).__name__}，请稍后重试",
            }
        )


@router.post("/teams/{team_id}/members/{user_id}/seat-type")
async def update_team_member_seat_type(
    team_id: int,
    user_id: str,
    payload: MemberSeatTypeUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    enrich_audit_context(
        target_type="team_member",
        target_id=f"team:{team_id}/user:{user_id}",
        target_label=f"Team #{team_id} · {payload.email or '成员'}",
        message="切换成员席位类型",
        details={"team_id": team_id, "user_id": user_id, "email": payload.email, "seat_type": payload.seat_type},
    )
    result = await team_service.update_team_member_seat_type(
        team_id=team_id,
        user_id=user_id,
        email=payload.email,
        seat_type=payload.seat_type,
        db_session=db,
    )
    if not result.get("success"):
        enrich_audit_context(result="failure", error_code=result.get("error_code") or "seat_type_update_failed", message=result.get("error"))
        return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content=result)
    enrich_audit_context(result="success", message=result.get("message"))
    return JSONResponse(content=result)


@router.post("/teams/{team_id}/members/{user_id}/delete")
async def delete_team_member(
    team_id: int,
    user_id: str,
    payload: DeleteMemberRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    删除 Team 成员

    Args:
        team_id: Team ID
        user_id: 用户 ID
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        删除结果
    """
    try:
        enrich_audit_context(
            target_type="team_member",
            target_id=f"team:{team_id}/user:{user_id}",
            target_label=f"Team #{team_id} · {payload.email or '成员'}",
            message="移除成员",
            details={"team_id": team_id, "email": payload.email, "user_id": user_id},
        )
        logger.info(f"管理员从 Team {team_id} 删除成员: {user_id}")

        result = await team_service.delete_team_member(
            team_id=team_id,
            user_id=user_id,
            db_session=db,
            email=payload.email,
        )
        enrich_audit_context(
            result="success" if result.get("success") else "failure",
            message=result.get("message") or result.get("error") or "移除成员完成",
            error_code=None if result.get("success") else "member_remove_failed",
        )

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("删除成员失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "删除成员失败，请稍后重试"
            }
        )


@router.post("/teams/{team_id}/invites/revoke")
async def revoke_team_invite(
    team_id: int,
    member_data: AddMemberRequest, # 使用相同的包含 email 的模型
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    撤回 Team 邀请

    Args:
        team_id: Team ID
        member_data: 成员数据 (包含 email)
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        撤回结果
    """
    try:
        enrich_audit_context(
            target_type="team_invite",
            target_id=f"team:{team_id}",
            target_label=f"Team #{team_id} · {member_data.email}",
            message="撤回成员邀请",
            details={"team_id": team_id, "email": member_data.email},
        )
        logger.info(f"管理员从 Team {team_id} 撤回邀请: {member_data.email}")

        result = await team_service.revoke_team_invite(
            team_id=team_id,
            email=member_data.email,
            db_session=db
        )
        destroyed_count = result.get("destroyed_count")
        enrich_audit_context(
            result="success" if result.get("success") else "failure",
            message=result.get("message") or result.get("error") or "撤回邀请完成",
            error_code=None if result.get("success") else "invite_revoke_failed",
            details={"destroyed_count": destroyed_count} if type(destroyed_count) is int and destroyed_count >= 0 else None,
        )

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("撤回邀请失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "撤回邀请失败，请稍后重试"
            }
        )


@router.post("/teams/{team_id}/enable-device-auth")
async def enable_team_device_auth(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    开启 Team 的设备代码身份验证

    Args:
        team_id: Team ID
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        结果
    """
    try:
        logger.info(f"管理员开启 Team {team_id} 的设备身份验证")

        result = await team_service.enable_device_code_auth(
            team_id=team_id,
            db_session=db
        )

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("开启设备身份验证失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "操作失败，请稍后重试"
            }
        )


@router.get("/teams/{team_id}/export-json")
async def export_team_json(
    team_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """导出单个 Team 的 JSON 认证文件。"""
    try:
        logger.info("管理员导出 Team %s 的 JSON 认证文件", team_id)
        result = await auth_file_export_service.build_team_auth_file(team_id, db)
        if not result.get("success"):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        payload_bytes = json.dumps(
            result.get("payload") or {},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        filename = str(result.get("filename") or f"team-{team_id}.json")
        quoted_filename = json.dumps(filename, ensure_ascii=False)
        headers = {
            **NO_STORE_HEADERS,
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}; filename={quoted_filename}",
        }
        return Response(content=payload_bytes, media_type="application/json; charset=utf-8", headers=headers)
    except Exception as e:
        logger.error("导出 Team %s 的 JSON 认证文件失败: %s", team_id, e)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": str(e)}
        )


@router.post("/teams/batch-export-json")
async def batch_export_team_json(
    action_data: BulkActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """批量导出 Team 的 JSON 认证文件并打包为 zip。"""
    try:
        team_ids = [team_id for team_id in action_data.ids if isinstance(team_id, int)]
        if not team_ids:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "请选择要导出的 Team"}
            )

        logger.info("管理员批量导出 %s 个 Team 的 JSON 认证文件", len(team_ids))

        zip_buffer = BytesIO()
        exported_count = 0
        failed_count = 0
        warning_count = 0
        results = []

        with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            for team_id in team_ids:
                result = await auth_file_export_service.build_team_auth_file(team_id, db)
                if not result.get("success"):
                    failed_count += 1
                    results.append({
                        "team_id": team_id,
                        "email": result.get("email"),
                        "filename": None,
                        "warning": None,
                        "warnings": [],
                        "error": result.get("error"),
                    })
                    continue

                filename = str(result.get("filename") or f"team-{team_id}.json")
                payload_text = json.dumps(result.get("payload") or {}, ensure_ascii=False, indent=2)
                zip_file.writestr(filename, payload_text)

                exported_count += 1
                if result.get("warning"):
                    warning_count += 1
                results.append({
                    "team_id": team_id,
                    "email": result.get("email"),
                    "filename": filename,
                    "warning": result.get("warning"),
                    "warnings": result.get("warnings") or [],
                    "error": None,
                })

            if failed_count > 0:
                summary_payload = {
                    "success": failed_count == 0,
                    "message": f"批量导出完成：成功 {exported_count}，失败 {failed_count}",
                    "exported_count": exported_count,
                    "failed_count": failed_count,
                    "warning_count": warning_count,
                    "results": results,
                }
                zip_file.writestr("export-summary.json", json.dumps(summary_payload, ensure_ascii=False, indent=2))

        if exported_count == 0:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "success": False,
                    "error": "选中的 Team 都无法导出 JSON",
                    "failed_count": failed_count,
                    "results": results,
                }
            )

        zip_buffer.seek(0)
        archive_name = f"teams-json-export-{get_now().strftime('%Y%m%d%H%M%S')}.zip"
        quoted_archive_name = json.dumps(archive_name, ensure_ascii=False)
        headers = {
            **NO_STORE_HEADERS,
            "Content-Disposition": f"attachment; filename*=UTF-8''{archive_name}; filename={quoted_archive_name}",
            "X-Exported-Count": str(exported_count),
            "X-Failed-Count": str(failed_count),
            "X-Warning-Count": str(warning_count),
        }
        return Response(content=zip_buffer.getvalue(), media_type="application/zip", headers=headers)
    except Exception as e:
        logger.error("批量导出 Team JSON 失败: %s", e)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": str(e)}
        )


# ==================== 批量操作路由 ====================

@router.get("/teams/sync-status")
async def team_sync_status(current_user: dict = Depends(require_admin)):
    from app.services.team_auto_sync import latest_status
    return JSONResponse(content={"success": True, **await latest_status()}, headers=NO_STORE_HEADERS)


@router.post("/teams/auto-sync")
async def auto_sync_teams(current_user: dict = Depends(require_admin)):
    from app.services.team_auto_sync import synchronize
    try:
        result = await synchronize()
        return JSONResponse(content={"success": True, **result}, headers=NO_STORE_HEADERS)
    except Exception:
        logger.warning("Automatic team synchronization worker failed")
        return JSONResponse(status_code=503, content={"success": False, "error": "自动同步暂时失败，一分钟后重试"}, headers=NO_STORE_HEADERS)


@router.post("/teams/batch-refresh")
async def batch_refresh_teams(
    action_data: BatchRefreshRequest,
    current_user: dict = Depends(require_admin)
):
    """批量刷新 Team 信息，并以流式方式返回进度。"""
    try:
        # 去重且保持调用方顺序，避免同页自动刷新、手动刷新和批量操作
        # 在边界竞态下重复触发同一个 Team。
        team_ids = list(dict.fromkeys(
            team_id for team_id in action_data.ids if isinstance(team_id, int)
        ))

        if action_data.all_in_pool and team_ids:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "请勿同时提交 Team 列表和整池检测参数"},
                headers=NO_STORE_HEADERS,
            )

        async with AsyncSessionLocal() as db_session:
            if action_data.all_in_pool:
                stmt = (
                    select(Team.id)
                    .where(
                        Team.pool_type == "normal",
                        Team.status != "deleted",
                    )
                    .order_by(Team.created_at.desc())
                )
            else:
                stmt = select(Team.id).where(
                    Team.id.in_(team_ids),
                    Team.pool_type == "normal",
                    Team.status != "deleted",
                )
            result = await db_session.execute(stmt)
            team_ids = [team_id for team_id in result.scalars().all() if isinstance(team_id, int)]

        if not team_ids:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "success": False,
                    "error": "没有可检测的普通 Team" if action_data.all_in_pool else "请选择普通 Team 进行刷新"
                },
                headers=NO_STORE_HEADERS,
            )

        logger.info("管理员批量刷新 %s 个普通 Team", len(team_ids))

        async def progress_generator():
            success_count = 0
            failed_count = 0
            completed_count = 0
            total = len(team_ids)
            concurrency = min(3, total) if total > 0 else 1
            results = []

            yield json.dumps({
                "type": "start",
                "total": total,
                "success_count": success_count,
                "failed_count": failed_count,
                "completed_count": completed_count,
                "concurrency": concurrency,
            }, ensure_ascii=False) + "\n"

            async def refresh_single_team(team_id: int) -> Dict[str, object]:
                item_success = False
                item_error = None
                item_message = None
                item_summary: Dict[str, object] = {}
                item_stats: Dict[str, object] = {}

                try:
                    async with AsyncSessionLocal() as db_session:
                        result = await team_service.sync_team_info(
                            team_id,
                            db_session,
                            force_refresh=action_data.force,
                            reconcile_members=True,
                        )
                    item_success = bool(result.get("success"))
                    item_message = result.get("message")
                    # 进度流只返回管理员可读的错误和安全摘要，绝不转发 Token
                    # 或远端原始响应。
                    item_error = _safe_refresh_error(result.get("error")) if not item_success else None
                    item_message = _safe_refresh_error(result.get("message")) if result.get("message") else None
                    item_summary = _safe_refresh_team_summary(result.get("team"))
                    item_stats = _safe_refresh_stats(result.get("stats"))
                except Exception as ex:
                    logger.exception("批量刷新 Team %s 时出错", team_id)
                    item_error = "同步过程中发生异常，请稍后重试"

                return {
                    "team_id": team_id,
                    "success": item_success,
                    "message": item_message,
                    "error": item_error,
                    "team": item_summary,
                    "stats": item_stats,
                }

            for start_index in range(0, total, concurrency):
                team_batch = team_ids[start_index:start_index + concurrency]
                pending_tasks = {
                    asyncio.create_task(refresh_single_team(team_id))
                    for team_id in team_batch
                }

                while pending_tasks:
                    done_tasks, pending_tasks = await asyncio.wait(
                        pending_tasks,
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    for done_task in done_tasks:
                        item = await done_task
                        completed_count += 1
                        item_success = bool(item["success"])
                        if item_success:
                            success_count += 1
                        else:
                            failed_count += 1
                        results.append({
                            "team_id": item["team_id"],
                            "success": item_success,
                            "message": item.get("message"),
                            "error": item.get("error"),
                            "team": item.get("team") or {},
                            "stats": item.get("stats") or {},
                        })

                        yield json.dumps({
                            "type": "progress",
                            "current": completed_count,
                            "completed_count": completed_count,
                            "total": total,
                            "success_count": success_count,
                            "failed_count": failed_count,
                            "team_id": item["team_id"],
                            "concurrency": concurrency,
                            "last_result": {
                                "success": item_success,
                                "message": item["message"],
                                "error": item["error"],
                                "team": item.get("team") or {},
                                "stats": item.get("stats") or {},
                            }
                        }, ensure_ascii=False) + "\n"

            yield json.dumps({
                "type": "finish",
                "total": total,
                "success_count": success_count,
                "failed_count": failed_count,
                "completed_count": completed_count,
                "concurrency": concurrency,
                "message": f"批量刷新完成: 成功 {success_count}, 失败 {failed_count}",
                "results": results,
            }, ensure_ascii=False) + "\n"

        return StreamingResponse(
            progress_generator(),
            media_type="application/x-ndjson",
            headers={
                **NO_STORE_HEADERS,
                "X-Accel-Buffering": "no",
            }
        )
    except Exception:
        logger.exception("批量刷新 Team 失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"},
            headers=NO_STORE_HEADERS,
        )


@router.post("/teams/batch-delete")
async def batch_delete_teams(
    action_data: BulkActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    批量删除 Team
    """
    try:
        logger.info(f"管理员批量删除 {len(action_data.ids)} 个 Team")
        
        success_count = 0
        failed_count = 0
        
        for team_id in action_data.ids:
            try:
                result = await team_service.delete_team(team_id, db)
                if result.get("success"):
                    success_count += 1
                else:
                    failed_count += 1
            except Exception as ex:
                logger.error(f"批量删除 Team {team_id} 时出错: {ex}")
                failed_count += 1
        
        return JSONResponse(content={
            "success": True,
            "message": f"批量删除完成: 成功 {success_count}, 失败 {failed_count}",
            "success_count": success_count,
            "failed_count": failed_count
        })
    except Exception as e:
        logger.exception("批量删除 Team 失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


@router.post("/teams/batch-enable-device-auth")
async def batch_enable_device_auth(
    action_data: BulkActionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    批量开启设备代码身份验证
    """
    try:
        logger.info(f"管理员批量开启 {len(action_data.ids)} 个 Team 的设备验证")

        success_count = 0
        failed_count = 0

        for team_id in action_data.ids:
            try:
                result = await team_service.enable_device_code_auth(team_id, db)
                if result.get("success"):
                    success_count += 1
                else:
                    failed_count += 1
            except Exception as ex:
                logger.error(f"批量开启 Team {team_id} 设备验证时出错: {ex}")
                failed_count += 1

        return JSONResponse(content={
            "success": True,
            "message": f"批量处理完成: 成功 {success_count}, 失败 {failed_count}",
            "success_count": success_count,
            "failed_count": failed_count
        })
    except Exception as e:
        logger.exception("批量处理失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


# ==================== 兑换码管理路由 ====================

async def _prepare_json_code_assets(
    db: AsyncSession,
    code_values: list[str],
    *,
    product: Optional[CardProduct],
) -> None:
    """为新生成的 JSON 卡密绑定资产；失败时回收本批卡密，避免留下孤儿卡。"""
    if not code_values:
        raise JsonDeliveryError("没有生成可绑定的 JSON 卡密")

    try:
        ready_query = select(func.count(CredentialAsset.id)).where(CredentialAsset.status == "ready")
        if product and product.seat_type == "premium":
            ready_query = ready_query.where(CredentialAsset.team_id.is_not(None))
        ready_count = int((await db.execute(ready_query)).scalar_one() or 0)
        if ready_count < len(code_values):
            raise JsonDeliveryError(
                f"JSON 可售库存不足，当前可用 {ready_count} 个，本次需要 {len(code_values)} 个"
            )
        for code_value in code_values:
            code_row = (
                await db.execute(
                    select(RedemptionCode).where(RedemptionCode.code == code_value)
                )
            ).scalar_one_or_none()
            if code_row is None:
                raise JsonDeliveryError("生成的 JSON 卡密不存在")
            await json_delivery_service.reserve_asset(
                db,
                code_row,
                product=product,
                expires_at=code_row.expires_at,
            )
        await db.commit()
    except Exception:
        await db.rollback()
        # 生成服务已经单独提交了卡密；绑定失败时将本批卡密置为销毁，
        # 这样它们不会出现在可售列表，也不会被误发给用户。
        rows = list(
            (
                await db.execute(
                    select(RedemptionCode).where(RedemptionCode.code.in_(code_values))
                )
            ).scalars().all()
        )
        for row in rows:
            if row.status == "unused":
                row.status = "destroyed"
        await db.commit()
        raise

def code_query_filters(
    product_id: Optional[str] = None, created_by_agent_id: Optional[str] = None,
    state: Optional[Literal["unused", "reserved", "used", "usage_missing", "warranty_active", "expired", "inactive", "active", "closing", "migration_required", "destroyed", "refunded"]] = None,
    redemption_policy: Optional[Literal["standard", "multi_account"]] = None,
    seat_type: Optional[Literal["standard", "premium"]] = None,
    delivery_mode: Optional[Literal["invite", "json"]] = None,
    start_date: Optional[str] = None, end_date: Optional[str] = None,
    sort: Optional[Literal["id", "code", "created_at", "used_at", "expires_at"]] = None, order: Literal["asc", "desc"] = "desc",
):
    from app.utils.list_query import optional_id, date_bounds
    date_bounds(start_date, end_date)
    return dict(product_id=optional_id(product_id, "商品 ID"),
        created_by_agent_id=optional_id(created_by_agent_id, "创建会员 ID"),
        display_status=state, redemption_policy=redemption_policy, seat_type=seat_type,
        delivery_mode=delivery_mode, start_date=start_date, end_date=end_date, sort=sort, order=order)


@router.get("/codes", response_class=HTMLResponse)
async def codes_list_page(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=100),
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
    filters: dict = Depends(code_query_filters),
):
    """
    兑换码列表页面

    Args:
        request: FastAPI Request 对象
        page: 页码
        per_page: 每页数量
        search: 搜索关键词
        status_filter: 状态筛选
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        兑换码列表页面 HTML
    """
    try:
        from app.main import templates

        logger.info(f"管理员访问兑换码列表页面, search={search}, status={status_filter}, per_page={per_page}")

        # 获取兑换码 (分页)
        # per_page = 50 (Removed hardcoded value)
        codes_result = await redemption_service.get_all_codes(
            db, page=page, per_page=per_page, search=search, status=status_filter, pool_type="normal",
            include_warranty_detail=False, **filters
        )
        if not codes_result.get("success"):
            raise HTTPException(500, codes_result.get("error") or "卡密读取失败")
        codes = codes_result.get("codes", [])
        total_codes = codes_result.get("total", 0)
        total_pages = codes_result.get("total_pages", 1)
        current_page = codes_result.get("current_page", 1)

        # 获取统计信息
        stats = await redemption_service.get_stats(db, pool_type="normal")
        # 兼容旧模版中的 status 统计名 (unused/used/expired)
        # 注意: get_stats 返回的 used 已经包含了 warranty_active

        # 格式化日期时间；DTO 同时提供新旧别名，统一只格式化展示字段。
        from datetime import datetime
        for code in codes:
            for field_name in (
                "created_at", "redeem_deadline_at", "expires_at", "used_at",
                "warranty_expires_at", "usage_expires_at", "valid_until_at",
            ):
                raw_value = code.get(field_name)
                if not raw_value:
                    continue
                try:
                    dt = datetime.fromisoformat(str(raw_value).replace("Z", "+00:00"))
                    code[field_name] = dt.strftime("%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    logger.warning("兑换码日期字段格式异常: field=%s", field_name)

        context = await build_admin_base_context(request, db, current_user, "codes")
        context.update({
            "codes": codes,
            "list_stats": codes_result.get("list_stats", {}),
            "card_products": list((await db.execute(
                select(CardProduct)
                .order_by(CardProduct.name.asc(), CardProduct.id.asc())
            )).scalars().all()),
            "stats": stats,
            "search": search,
            "status_filter": status_filter,
            "pagination": {
                "current_page": current_page,
                "total_pages": total_pages,
                "total": total_codes,
                "per_page": per_page
            }
        })
        return templates.TemplateResponse(
            request,
            "admin/codes/index.html",
            context,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("加载兑换码列表页面失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="加载页面失败，请稍后重试"
        )




@router.post("/codes/generate")
async def generate_codes(
    generate_data: CodeGenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    处理兑换码生成

    Args:
        generate_data: 生成数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        生成结果
    """
    try:
        logger.info(f"管理员生成兑换码: {generate_data.type}")

        delivery_mode = generate_data.delivery_mode
        if generate_data.product_id:
            product = await db.get(CardProduct, generate_data.product_id)
            if product is None:
                return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "商品不存在"})
            delivery_mode = product.delivery_mode or "invite"
        if delivery_mode == "json" and not generate_data.product_id:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                content={"success": False, "error": "JSON 交付卡密必须绑定一个 JSON 商品"},
            )

        if generate_data.type == "single":
            # 单个生成
            result = await redemption_service.generate_code_single(
                db_session=db,
                code=generate_data.code,
                expires_days=generate_data.expires_days,
                has_warranty=generate_data.has_warranty,
                warranty_days=generate_data.warranty_days,
                warranty_hours=generate_data.warranty_hours,
                valid_hours_after_use=generate_data.valid_hours_after_use,
                validity_start_mode=generate_data.validity_start_mode,
                timing_buffer_minutes=generate_data.timing_buffer_minutes,
                seat_type=generate_data.seat_type,
                product_id=generate_data.product_id,
                delivery_mode_snapshot=delivery_mode,
                multi_account_config=generate_data.multi_account_config(),
            )

            if result.get("success") and delivery_mode == "json":
                try:
                    product = await db.get(CardProduct, generate_data.product_id) if generate_data.product_id else None
                    await _prepare_json_code_assets(
                        db,
                        [result["code"]],
                        product=product,
                    )
                except JsonDeliveryError as exc:
                    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"success": False, "error": str(exc)})

            if not result["success"]:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=result
                )

            return JSONResponse(content=result)

        elif generate_data.type == "batch":
            # 批量生成
            if not generate_data.count:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "success": False,
                        "error": "生成数量不能为空"
                    }
                )

            result = await redemption_service.generate_code_batch(
                db_session=db,
                count=generate_data.count,
                expires_days=generate_data.expires_days,
                has_warranty=generate_data.has_warranty,
                warranty_days=generate_data.warranty_days,
                warranty_hours=generate_data.warranty_hours,
                valid_hours_after_use=generate_data.valid_hours_after_use,
                validity_start_mode=generate_data.validity_start_mode,
                timing_buffer_minutes=generate_data.timing_buffer_minutes,
                seat_type=generate_data.seat_type,
                product_id=generate_data.product_id,
                delivery_mode_snapshot=delivery_mode,
                multi_account_config=generate_data.multi_account_config(),
            )

            if result.get("success") and delivery_mode == "json":
                try:
                    product = await db.get(CardProduct, generate_data.product_id) if generate_data.product_id else None
                    await _prepare_json_code_assets(
                        db,
                        list(result.get("codes", [])),
                        product=product,
                    )
                except JsonDeliveryError as exc:
                    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"success": False, "error": str(exc)})

            if not result["success"]:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content=result
                )

            return JSONResponse(content=result)

        else:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "success": False,
                    "error": "无效的生成类型"
                }
            )

    except Exception as e:
        logger.exception("生成兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "生成失败，请稍后重试"
            }
        )


@router.post("/codes/{code}/delete")
async def delete_code(
    code: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    删除兑换码

    Args:
        code: 兑换码
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        删除结果
    """
    try:
        logger.info(f"管理员删除兑换码: {code}")

        result = await redemption_service.delete_code(code, db)

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("删除兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "删除失败，请稍后重试"
            }
        )


@router.get("/codes/{code}/warranty")
async def multi_account_code_detail(
    code: str, db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    from app.services.multi_account_warranty import multi_account_warranty_service
    card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
    if card is None or card.redemption_policy != "multi_account":
        raise HTTPException(404, "多账号质保卡不存在")
    return JSONResponse({"success": True, "warranty": await multi_account_warranty_service.snapshot(db, card),
                        "destruction_preview": await multi_account_warranty_service.destruction_preview(db, card)},
                        headers={"Cache-Control": "no-store, private"})


@router.post("/codes/{code}/warranty/update")
async def multi_account_code_update(
    code: str, changes: MultiAccountCodeUpdateRequest,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin),
):
    from app.services.multi_account_warranty import multi_account_warranty_service
    card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
    if card is None or card.redemption_policy != "multi_account":
        raise HTTPException(404, "多账号质保卡不存在")
    values = changes.model_dump(exclude_unset=True)
    if any(value is None and key != "max_redemptions" for key, value in values.items()):
        raise HTTPException(422, "不能清空绑定上限或截止时间")
    try:
        result = await multi_account_warranty_service.edit(db, card, **values)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    enrich_audit_context(target_type="redemption_code", target_id=card.id,
        message="修改多账号质保规则", details={"fields": list(values)})
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/codes/{code}/warranty/retry")
async def retry_multi_account_operation(
    code: str, payload: MultiAccountOperationRetryRequest,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin),
):
    from app.services.multi_account_warranty import multi_account_warranty_service
    card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
    if card is None or card.redemption_policy != "multi_account":
        raise HTTPException(404, "多账号质保卡不存在")
    result = await multi_account_warranty_service.retry_operation(db, card, payload.operation_id)
    enrich_audit_context(target_type="redemption_code", target_id=card.id,
                         message="继续核对多账号质保操作", details={"operation_id": payload.operation_id})
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/codes/{code}/warranty/resolve")
async def resolve_multi_account_operation(
    code: str, payload: MultiAccountOperationResolveRequest,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin),
):
    from app.services.multi_account_warranty import multi_account_warranty_service
    if not payload.request_settled:
        raise HTTPException(409, "需先核实原远端请求已结束，不会再迟到生效")
    card = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
    if card is None or card.redemption_policy != "multi_account":
        raise HTTPException(404, "多账号质保卡不存在")
    result = await multi_account_warranty_service.resolve_uncertain(
        db, card, payload.operation_id, target=payload.target, outcome=payload.outcome,
        binding_id=payload.binding_id, request_settled=payload.request_settled, note=payload.note,
    )
    enrich_audit_context(target_type="redemption_code", target_id=card.id,
        message="人工核实多账号质保远端结果", details=payload.model_dump())
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/codes/{code}/destroy")
async def destroy_code(
    code: str,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
    payload: Optional[CodeDestroyRequest] = None,
):
    """安全销毁卡密，并同步踢出对应成员或退款释放订单席位。"""
    try:
        enrich_audit_context(
            target_type="redemption_code",
            target_id=code,
            target_label=code,
            message="销毁兑换码",
        )
        reason = payload.reason.strip() if payload else ""
        result = await redemption_service.destroy_code_and_dependencies(
            code, db, reason=reason or "admin_code_destroyed")
        enrich_audit_context(
            result="success" if result.get("success") else "failure",
            message=result.get("message") or result.get("error"),
            error_code=None if result.get("success") else "code_destroy_failed",
        )
        status_code = status.HTTP_200_OK if result.get("success") else status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=status_code, content=result)
    except HTTPException:
        raise
    except Exception:
        logger.exception("销毁兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "销毁失败，请稍后重试"},
        )


@router.get("/codes/invalid/scan")
async def scan_invalid_codes(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """扫描可安全清理的无效兑换码。"""
    try:
        result = await redemption_service.get_invalid_code_candidates(db, pool_type="normal")
        status_code = status.HTTP_200_OK if result["success"] else status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=status_code, content=result)
    except Exception:
        logger.exception("扫描无效兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "扫描无效兑换码失败，请稍后重试"}
        )


@router.post("/codes/invalid/cleanup")
async def cleanup_invalid_codes(
    cleanup_data: InvalidCodeCleanupRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """批量清理扫描出的无效兑换码。"""
    try:
        result = await redemption_service.cleanup_invalid_codes(
            cleanup_data.codes,
            db,
            pool_type="normal"
        )
        status_code = status.HTTP_200_OK if result["success"] else status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=status_code, content=result)
    except Exception:
        logger.exception("清理无效兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "清理无效兑换码失败，请稍后重试"}
        )


@router.get("/codes/export")
async def export_codes(
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    filters: dict = Depends(code_query_filters),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    导出兑换码为Excel文件

    Args:
        search: 搜索关键词
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        兑换码Excel文件
    """
    try:
        from fastapi.responses import Response
        from datetime import datetime
        import xlsxwriter
        from io import BytesIO

        logger.info("管理员导出兑换码为Excel")

        # 获取所有兑换码 (导出不分页，传入大数量)
        codes_result = await redemption_service.get_all_codes(db, page=1, per_page=100000, search=search,
            status=status_filter, pool_type="normal", **filters)
        if not codes_result.get("success"):
            raise HTTPException(500, codes_result.get("error") or "卡密导出失败")
        all_codes = codes_result.get("codes", [])
        
        # 结果可能带统计信息，我们只取 codes

        # 创建Excel文件到内存
        output = BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        worksheet = workbook.add_worksheet('兑换码列表')

        # 定义格式
        header_format = workbook.add_format({
            'bold': True,
            'fg_color': '#4F46E5',
            'font_color': 'white',
            'align': 'center',
            'valign': 'vcenter',
            'border': 1
        })

        cell_format = workbook.add_format({
            'align': 'left',
            'valign': 'vcenter',
            'border': 1
        })

        # 设置列宽
        worksheet.set_column('A:A', 25)  # 兑换码
        worksheet.set_column('B:B', 12)  # 状态
        worksheet.set_column('C:C', 18)  # 创建时间
        worksheet.set_column('D:D', 18)  # 过期时间
        worksheet.set_column('E:E', 30)  # 使用者邮箱
        worksheet.set_column('F:F', 18)  # 使用时间
        worksheet.set_column('G:G', 12)  # 质保时长（兼容天数）
        worksheet.set_column('H:H', 14)  # 精确质保小时

        # 保留旧天数列，并新增精确小时列，避免已有 Excel 使用方失效。
        headers = ['兑换码', '状态', '创建时间', '过期时间', '使用者邮箱', '使用时间', '质保时长(天)', '质保时长(小时)']
        for col, header in enumerate(headers):
            worksheet.write(0, col, header, header_format)

        # 写入数据
        for row, code in enumerate(all_codes, start=1):
            status_text = code.get("display_status_label") or {
                'unused': '未使用',
                'used': '已使用',
                'warranty_active': '质保中',
                'expired': '已过期',
                'destroyed': '已销毁'
            }.get(code.get('display_status') or code.get('status'), code.get('status') or '未知')

            worksheet.write(row, 0, code['code'], cell_format)
            worksheet.write(row, 1, status_text, cell_format)
            worksheet.write(row, 2, code.get('created_at', '-'), cell_format)
            worksheet.write(row, 3, code.get('redeem_deadline_at') or code.get('expires_at') or '永久有效', cell_format)
            worksheet.write(row, 4, code.get('used_by_email', '-'), cell_format)
            worksheet.write(row, 5, code.get('used_at', '-'), cell_format)
            worksheet.write(row, 6, code.get('warranty_days', '-') if code.get('has_warranty') else '-', cell_format)
            worksheet.write(row, 7, code.get('warranty_hours', '-') if code.get('has_warranty') else '-', cell_format)

        # 关闭workbook
        workbook.close()

        # 获取Excel数据
        excel_data = output.getvalue()
        output.close()

        # 生成文件名
        filename = f"redemption_codes_{get_now().strftime('%Y%m%d_%H%M%S')}.xlsx"

        # 返回Excel文件
        return Response(
            content=excel_data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                **NO_STORE_HEADERS,
                "Content-Disposition": f"attachment; filename={filename}",
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("导出兑换码失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="导出失败，请稍后重试"
        )


@router.get("/codes/{code_id}/detail")
async def code_detail(code_id: int, db: AsyncSession = Depends(get_db),
                      current_user: dict = Depends(require_admin)):
    result = await redemption_service.get_all_codes(db, code_id=code_id, per_page=1)
    if not result.get("success"):
        raise HTTPException(500, result.get("error") or "卡密读取失败")
    if not result["codes"]:
        raise HTTPException(404, "卡密不存在")
    card = result["codes"][0]
    records = await redemption_service.get_all_records(db, redemption_code_id=code_id, page=1, per_page=20)
    if not records.get("success"):
        raise HTTPException(500, records.get("error") or "使用记录读取失败")
    return JSONResponse(jsonable_encoder({"card": card, "records": records["records"], "record_total": records["total"]}), headers=NO_STORE_HEADERS)


@router.post("/codes/{code}/update")
async def update_code(
    code: str,
    update_data: CodeUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新兑换码信息"""
    try:
        requested_changes = {
            key: value
            for key, value in {
                "has_warranty": update_data.has_warranty,
                "warranty_days": update_data.warranty_days,
                "warranty_hours": update_data.warranty_hours,
                "valid_hours_after_use": update_data.valid_hours_after_use,
                "validity_start_mode": update_data.validity_start_mode,
                "timing_buffer_minutes": update_data.timing_buffer_minutes,
            }.items()
            if value is not None
        }
        enrich_audit_context(
            target_label=code,
            message="管理员更新兑换码时长或质保配置",
            details={"changes": requested_changes},
        )
        result = await redemption_service.update_code(
            code=code,
            db_session=db,
            has_warranty=update_data.has_warranty,
            warranty_days=update_data.warranty_days,
            warranty_hours=update_data.warranty_hours,
            valid_hours_after_use=update_data.valid_hours_after_use,
            validity_start_mode=update_data.validity_start_mode,
            timing_buffer_minutes=update_data.timing_buffer_minutes,
        )
        if not result["success"]:
            enrich_audit_context(
                result="failure",
                error_code="code_update_rejected",
                message=result.get("error"),
            )
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )
        enrich_audit_context(result="success", message=result.get("message"))
        return JSONResponse(content=result)
    except Exception:
        logger.exception("更新兑换码失败")
        enrich_audit_context(
            result="error",
            error_code="code_update_error",
            message="更新兑换码失败",
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


@router.post("/codes/bulk-update")
async def bulk_update_codes(
    update_data: BulkCodeUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """批量更新兑换码信息"""
    try:
        requested_changes = {
            key: value
            for key, value in {
                "has_warranty": update_data.has_warranty,
                "warranty_days": update_data.warranty_days,
                "warranty_hours": update_data.warranty_hours,
                "valid_hours_after_use": update_data.valid_hours_after_use,
                "validity_start_mode": update_data.validity_start_mode,
                "timing_buffer_minutes": update_data.timing_buffer_minutes,
            }.items()
            if value is not None
        }
        enrich_audit_context(
            message="管理员批量更新兑换码时长或质保配置",
            details={"requested_count": len(update_data.codes), "changes": requested_changes},
        )
        result = await redemption_service.bulk_update_codes(
            codes=update_data.codes,
            db_session=db,
            has_warranty=update_data.has_warranty,
            warranty_days=update_data.warranty_days,
            warranty_hours=update_data.warranty_hours,
            valid_hours_after_use=update_data.valid_hours_after_use,
            validity_start_mode=update_data.validity_start_mode,
            timing_buffer_minutes=update_data.timing_buffer_minutes,
        )
        if not result["success"]:
            enrich_audit_context(
                result="failure",
                error_code="code_bulk_update_rejected",
                message=result.get("error"),
            )
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )
        enrich_audit_context(result="success", message=result.get("message"))
        return JSONResponse(content=result)
    except Exception:
        logger.exception("批量更新兑换码失败")
        enrich_audit_context(
            result="error",
            error_code="code_bulk_update_error",
            message="批量更新兑换码失败",
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"}
        )


@router.post("/codes/batch-delete")
async def batch_delete_codes(
    delete_data: BulkCodeDeleteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """批量删除兑换码。"""
    try:
        result = await redemption_service.bulk_delete_codes(delete_data.codes, db)
        status_code = status.HTTP_200_OK if result.get("success") else status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=status_code, content=result)
    except Exception:
        logger.exception("批量删除兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "批量删除失败，请稍后重试"}
        )


@router.post("/codes/batch-destroy")
async def batch_destroy_codes(
    destroy_data: BulkCodeDestroyRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """逐张安全销毁卡密，返回每张卡的独立处理结果。"""
    try:
        enrich_audit_context(
            target_type="redemption_code_collection",
            target_label=f"{len(destroy_data.codes)} 张卡密",
            message="批量销毁兑换码",
            details={"count": len(destroy_data.codes)},
        )
        result = await redemption_service.bulk_destroy_codes_and_dependencies(
            destroy_data.codes,
            db,
        )
        enrich_audit_context(
            result="success" if result.get("success") else "failure",
            message=result.get("message") or result.get("error"),
            error_code=None if result.get("success") else "code_batch_destroy_partial_or_failed",
        )
        status_code = status.HTTP_200_OK if result.get("success") else status.HTTP_400_BAD_REQUEST
        return JSONResponse(status_code=status_code, content=result)
    except Exception:
        logger.exception("批量销毁兑换码失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "批量销毁失败，请稍后重试"},
        )


@router.get("/records", response_class=HTMLResponse)
async def records_page(
    request: Request, email: Optional[str] = None, code: Optional[str] = None,
    team_id: Optional[str] = None, record_id: Optional[str] = None, redemption_code_id: Optional[str] = None,
    product_id: Optional[str] = None, status_filter: Optional[str] = None,
    seat_type: Optional[Literal["standard", "premium"]] = None,
    start_date: Optional[str] = None, end_date: Optional[str] = None,
    sort: Optional[str] = None, order: Literal["asc", "desc"] = "desc",
    page: int = Query(1, ge=1), per_page: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin),
):
    from app.main import templates
    from app.utils.list_query import optional_id
    result = await redemption_service.get_all_records(
        db, email=email, code=code, team_id=optional_id(team_id, "Team ID"),
        record_id=optional_id(record_id, "使用记录 ID"),
        redemption_code_id=optional_id(redemption_code_id, "卡密 ID"),
        product_id=optional_id(product_id, "商品 ID"), status=status_filter,
        seat_type=seat_type, start_date=start_date, end_date=end_date,
        sort=sort, order=order, page=page, per_page=per_page,
    )
    if not result.get("success"):
        raise HTTPException(500, result.get("error") or "使用记录读取失败")
    context = await build_admin_base_context(request, db, current_user, "records")
    context.update({
        "records": result["records"], "stats": result["stats"],
        "filters": {"email": email, "code": code, "team_id": team_id, "record_id": record_id, "redemption_code_id": redemption_code_id,
                    "product_id": product_id, "status_filter": status_filter, "seat_type": seat_type,
                    "start_date": start_date, "end_date": end_date, "sort": sort, "order": order},
        "pagination": {"current_page": result["current_page"], "total_pages": result["total_pages"],
                       "total": result["total"], "per_page": per_page},
    })
    return templates.TemplateResponse(request, "admin/records/index.html", context)


@router.get("/records/{record_id}")
async def record_detail(record_id: int, db: AsyncSession = Depends(get_db),
                        current_user: dict = Depends(require_admin)):
    result = await redemption_service.get_all_records(db, record_id=record_id, page=1, per_page=1)
    if not result.get("success"):
        raise HTTPException(500, result.get("error") or "使用记录读取失败")
    if not result["records"]:
        raise HTTPException(404, "使用记录不存在")
    return JSONResponse({"record": result["records"][0]}, headers=NO_STORE_HEADERS)


@router.post("/records/{record_id}/withdraw")
async def withdraw_record(
    record_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    撤回使用记录并销毁绑定卡密 (管理员功能)

    Args:
        record_id: 记录 ID
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        结果 JSON
    """
    try:
        logger.info(f"管理员请求撤回记录并销毁卡密: {record_id}")
        result = await redemption_service.withdraw_record(record_id, db)

        if not result["success"]:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content=result
            )

        return JSONResponse(content=result)

    except Exception as e:
        logger.exception("撤回记录并销毁卡密失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "success": False,
                "error": "撤回并销毁失败，请稍后重试"
            }
        )


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    系统设置页面

    Args:
        request: FastAPI Request 对象
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        系统设置页面 HTML
    """
    try:
        from app.main import templates
        from app.services.settings import settings_service

        logger.info("管理员访问系统设置页面")

        # 兼容表单原生 GET 提交：?seat_template=xxx 同样落库保存
        seat_query = str(request.query_params.get("seat_template") or "").strip()
        if seat_query and request.headers.get("x-workspace-data") != "1":
            await settings_service.update_setting(
                db, "seat_display_template", settings_service.normalize_seat_template(seat_query)
            )

        # 获取当前配置
        proxy_config = await settings_service.get_proxy_config(db)
        log_level = await settings_service.get_log_level(db)
        epay_recharge_fee_bps = await settings_service.get_epay_recharge_fee_bps(db)
        from app.services.epay_config import read_config, public_config
        epay_merchant_config = public_config(await read_config(db))

        turnstile_config = await turnstile_service.get_config(db)
        maintenance_config = await settings_service.get_maintenance_config(db)
        context = await build_admin_base_context(request, db, current_user, "settings")
        if request.headers.get("x-workspace-data") != "1":
            context.update(await build_settings_tool_context(db))
        context.update({
            "proxy_enabled": proxy_config["enabled"],
            "proxy": proxy_config["proxy"],
            "log_level": log_level,
            "webhook_url": await settings_service.get_setting(db, "webhook_url", ""),
            "low_stock_threshold": await settings_service.get_setting(db, "low_stock_threshold", "10"),
            "api_key": await settings_service.get_setting(db, "api_key", ""),
            "token_refresh_interval_minutes": await settings_service.get_setting(db, "token_refresh_interval_minutes", "30"),
            "token_refresh_window_hours": await settings_service.get_setting(db, "token_refresh_window_hours", "2"),
            "token_refresh_client_id": await settings_service.get_setting(db, "token_refresh_client_id", ""),
            "periodic_team_sync_enabled": await settings_service.get_setting(db, "periodic_team_sync_enabled", "true"),
            "periodic_team_sync_interval_hours": await settings_service.get_setting(db, "periodic_team_sync_interval_hours", "12"),
            "periodic_team_sync_days": await settings_service.get_setting(db, "periodic_team_sync_days", "7"),
            "warranty_auto_kick_enabled": await settings_service.get_setting(db, "warranty_auto_kick_enabled", "false"),
            "warranty_auto_kick_interval_minutes": await settings_service.get_setting(db, "warranty_auto_kick_interval_minutes", "1"),
            "auto_kick_usage_period_days": await settings_service.get_setting(db, "auto_kick_usage_period_days", "30"),
            "auto_kick_unauthorized_enabled": await settings_service.get_setting(db, "auto_kick_unauthorized_enabled", "false"),
            "auto_kick_unauthorized_enabled_since": await settings_service.get_setting(db, "auto_kick_unauthorized_enabled_since", ""),
            "auto_kick_unauthorized_batch_size": await settings_service.get_setting(db, "auto_kick_unauthorized_batch_size", "100"),
            "auto_kick_admin_invited_enabled": await settings_service.get_setting(db, "auto_kick_admin_invited_enabled", "false"),
            "auto_kick_admin_invited_enabled_since": await settings_service.get_setting(db, "auto_kick_admin_invited_enabled_since", ""),
            "auto_kick_admin_invited_period_days": await settings_service.get_setting(db, "auto_kick_admin_invited_period_days", "30"),
            "default_team_max_members": await settings_service.get_setting(db, "default_team_max_members", "6"),
            "invite_precheck_seats_enabled": await settings_service.get_setting(db, "invite_precheck_seats_enabled", "true"),
            "seat_capacity_margin": await settings_service.get_setting(db, "seat_capacity_margin", "0"),
            "redemption_concurrency": await settings_service.get_setting(db, "redemption_concurrency", "1"),
            "warranty_expiration_mode": await settings_service.get_warranty_expiration_mode(db),
            "delivery_mode": await settings_service.get_delivery_mode(db),
            "agent_registration_enabled": await settings_service.is_agent_registration_enabled(db),
            "turnstile_enabled": turnstile_config.enabled,
            "turnstile_site_key": turnstile_config.site_key,
            "turnstile_secret_configured": bool(turnstile_config.secret_key),
            "turnstile_secret_fingerprint": turnstile_config.secret_fingerprint,
            "ui_theme": settings_service.normalize_ui_theme(await settings_service.get_setting(db, "ui_theme", DEFAULT_UI_THEME)),
            "ui_style": settings_service.normalize_ui_style(await settings_service.get_setting(db, "ui_style", DEFAULT_UI_STYLE)),
            "maintenance_enabled": maintenance_config["enabled"],
            "maintenance_title": maintenance_config["title"],
            "maintenance_message": maintenance_config["message"],
            "maintenance_eta": maintenance_config["eta"],
            "maintenance_contact": maintenance_config["contact"],
            "epay_recharge_fee_percent": epay_recharge_fee_bps / 100,
            "epay_merchant_config": epay_merchant_config,
            "smtp_config": await build_smtp_settings_context(db),
        })
        return templates.TemplateResponse(
            request,
            "admin/settings/index.html",
            context,
            headers=NO_STORE_HEADERS,
        )

    except Exception as e:
        logger.exception("获取系统设置失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取系统设置失败，请稍后重试"
        )


class ProxyConfigRequest(BaseModel):
    """代理配置请求"""
    enabled: bool = Field(..., description="是否启用代理")
    proxy: str = Field("", description="代理地址")


class DeliveryModeRequest(BaseModel):
    mode: Literal["invite", "json", "hybrid"] = Field(..., description="系统可用交付模式")


class AgentRegistrationSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = Field(..., strict=True)


class RedemptionQueueSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    concurrency: int = Field(..., strict=True, ge=1, le=10)


class EpayRechargeFeeSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    fee_percent: Decimal = Field(
        Decimal("0"),
        ge=Decimal("0"),
        le=Decimal("100"),
        max_digits=5,
        decimal_places=2,
    )


from app.dependencies.auth import require_super_admin_session
from app.services.epay_config import MerchantSettings, save_config


@router.post("/settings/epay")
async def update_epay_merchant_settings(
    request: Request,
    payload: MerchantSettings,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_super_admin_session),
):
    try:
        result = await save_config(db, payload, request=request)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from None
    enrich_audit_context(
        target_type="setting", target_id="epay_merchant_config",
        message="更新在线充值商户设置",
        details={"enabled": result["enabled"], "alipay_enabled": result["alipay_enabled"],
                 "wxpay_enabled": result["wxpay_enabled"], "max_amount_points": result["max_amount_points"],
                 "key_changed": bool(payload.merchant_secret.get_secret_value().strip())},
    )
    return JSONResponse({"success": True, "message": "支付配置已保存", "config": result}, headers=NO_STORE_HEADERS)


@router.get("/settings/epay-recharge-fee")
async def get_epay_recharge_fee_settings(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    fee_rate_bps = await settings_service.get_epay_recharge_fee_bps(db)
    return JSONResponse(
        {
            "success": True,
            "fee_rate_bps": fee_rate_bps,
            "fee_percent": fee_rate_bps / 100,
        },
        headers=NO_STORE_HEADERS,
    )


@router.post("/settings/epay-recharge-fee")
async def update_epay_recharge_fee_settings(
    payload: EpayRechargeFeeSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    fee_rate_bps = int(payload.fee_percent * 100)
    if not await settings_service.update_setting(
        db,
        EPAY_RECHARGE_FEE_SETTING_KEY,
        str(fee_rate_bps),
    ):
        raise HTTPException(status_code=500, detail="充值手续费设置保存失败")
    enrich_audit_context(
        target_type="setting",
        target_id="epay_recharge_fee_bps",
        message="更新在线充值手续费",
        details={"fee_rate_bps": fee_rate_bps},
    )
    return JSONResponse(
        {
            "success": True,
            "fee_rate_bps": fee_rate_bps,
            "fee_percent": fee_rate_bps / 100,
            "message": "在线充值手续费已保存",
        },
        headers=NO_STORE_HEADERS,
    )


@router.get("/settings/redemption-queue")
async def get_redemption_queue_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    from app.services.redemption_dispatch import configured_concurrency
    return JSONResponse({"success": True, "concurrency": await configured_concurrency(db)}, headers=NO_STORE_HEADERS)


@router.post("/settings/redemption-queue")
async def update_redemption_queue_settings(payload: RedemptionQueueSettingsRequest, db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    from app.services.redemption_dispatch import CONCURRENCY_KEY
    if not await settings_service.update_setting(db, CONCURRENCY_KEY, str(payload.concurrency)):
        raise HTTPException(status_code=500, detail="兑换并发设置保存失败")
    enrich_audit_context(target_type="setting", target_id=CONCURRENCY_KEY,
        message="更新兑换并发数", details={"concurrency": payload.concurrency})
    return JSONResponse({"success": True, "concurrency": payload.concurrency,
        "message": "兑换并发设置已保存，下次派发即生效"}, headers=NO_STORE_HEADERS)


class MaintenanceSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    enabled: bool = Field(..., strict=True)
    title: str = Field("", max_length=120)
    message: str = Field("", max_length=2000)
    eta: str = Field("", max_length=120)
    contact: str = Field("", max_length=200)


@router.get("/settings/agent-registration")
async def get_agent_registration_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    return JSONResponse({"success": True, "enabled": await settings_service.is_agent_registration_enabled(db)}, headers=NO_STORE_HEADERS)


@router.post("/settings/agent-registration")
async def update_agent_registration_settings(payload: AgentRegistrationSettingsRequest, db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    enabled = payload.enabled
    if not await settings_service.update_setting(db, "agent_registration_enabled", "true" if enabled else "false"):
        raise HTTPException(status_code=500, detail="会员注册开关保存失败")
    enrich_audit_context(target_type="setting", target_id="agent_registration_enabled", message="更新会员注册开关", details={"enabled": enabled})
    return JSONResponse({"success": True, "enabled": enabled, "message": "会员注册已开放" if enabled else "会员注册已关闭"}, headers=NO_STORE_HEADERS)


@router.get("/settings/maintenance")
async def get_maintenance_settings(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    return JSONResponse(
        content={"success": True, **(await settings_service.get_maintenance_config(db))},
        headers=NO_STORE_HEADERS,
    )


@router.post("/settings/maintenance")
async def update_maintenance_settings(
    payload: MaintenanceSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """保存公开维护页配置；后台和认证入口始终不受该开关影响。"""
    values = {
        "maintenance_enabled": "true" if payload.enabled else "false",
        "maintenance_title": settings_service._bounded_text(
            payload.title,
            fallback="系统维护中",
            max_length=120,
        ),
        "maintenance_message": settings_service._bounded_text(
            payload.message,
            fallback="系统正在进行维护升级，请稍后再试。",
            max_length=2000,
            preserve_newlines=True,
        ),
        "maintenance_eta": settings_service._bounded_text(payload.eta, max_length=120),
        "maintenance_contact": settings_service._bounded_text(payload.contact, max_length=200),
    }
    if not await settings_service.update_settings(db, values):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "维护模式配置保存失败"},
            headers=NO_STORE_HEADERS,
        )

    enrich_audit_context(
        target_type="setting",
        target_id="maintenance_mode",
        message="更新维护模式",
        details={
            "enabled": payload.enabled,
            "has_eta": bool(values["maintenance_eta"]),
            "has_contact": bool(values["maintenance_contact"]),
        },
    )
    return JSONResponse(
        content={
            "success": True,
            "message": "维护模式已开启" if payload.enabled else "维护模式已关闭",
            **await settings_service.get_maintenance_config(db),
        },
        headers=NO_STORE_HEADERS,
    )


@router.get("/settings/delivery-mode")
async def get_delivery_mode_settings(db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    mode = await settings_service.get_delivery_mode(db)
    return JSONResponse(content={"success": True, "mode": mode})


@router.post("/settings/delivery-mode")
async def update_delivery_mode_settings(payload: DeliveryModeRequest, db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin)):
    mode = settings_service.normalize_delivery_mode(payload.mode)
    if not await settings_service.update_setting(db, "delivery_mode", mode):
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"success": False, "error": "保存失败"})
    enrich_audit_context(target_type="setting", target_id="delivery_mode", message="更新系统交付模式", details={"mode": mode})
    return JSONResponse(content={"success": True, "message": "系统交付模式已保存", "mode": mode})


class LogLevelRequest(BaseModel):
    """日志级别请求"""
    level: str = Field(..., description="日志级别")


class WebhookSettingsRequest(BaseModel):
    """Webhook 设置请求"""
    webhook_url: str = Field("", description="Webhook URL")
    low_stock_threshold: int = Field(10, description="库存阈值")
    api_key: Optional[str] = Field(None, description="API Key；省略时保留原值")


class TokenRefreshSettingsRequest(BaseModel):
    """Token 自动刷新设置请求"""
    interval_minutes: int = Field(30, ge=5, le=1440, description="定时刷新间隔（分钟）")
    window_hours: int = Field(2, ge=1, le=24, description="过期前提前刷新窗口（小时）")
    client_id: str = Field("", description="OAuth Client ID（用于 RT 刷新）")


class TeamImportSettingsRequest(BaseModel):
    """Team 导入设置请求"""
    default_team_max_members: int = Field(6, ge=1, le=100, description="新导入 Team 的默认总席位")


class SeatSafetySettingsRequest(BaseModel):
    """席位安全设置请求"""
    enabled: bool = Field(True, description="是否在发邀请前实时复查 Team 席位")
    margin: int = Field(0, ge=0, le=20, description="席位安全余量：有效容量 = 席位上限 - 余量")


class SeatTemplateSettingsRequest(BaseModel):
    """前台车位展示模板设置。"""
    template: str = "classic"


class TeamAutoRefreshSettingsRequest(BaseModel):
    """Team 自动刷新设置请求"""
    enabled: bool = Field(True, description="是否启用 Team 周期状态自动刷新")
    interval_hours: int = Field(12, ge=1, le=168, description="检查间隔（小时）")
    refresh_interval_days: int = Field(7, ge=1, le=30, description="同步周期（天）")


class WarrantyAutoKickSettingsRequest(BaseModel):
    """兑换码过期自动踢人设置请求"""
    enabled: bool = Field(False, description="是否启用兑换码过期自动踢人")
    interval_minutes: int = Field(1, ge=1, le=1440, description="检查间隔（分钟）")
    usage_period_days: int = Field(
        30,
        ge=1,
        le=3650,
        description="无质保兑换码的使用期限（天）；用于自动踢人判定，不影响质保码（质保码按自身小时/天配置计算）",
    )
    unauthorized_enabled: bool = Field(
        False,
        description=(
            "无邮箱成员按当前官方名单清退，不受历史授权或加入时间豁免；"
            "有邮箱成员必须有当前工作区有效卡密授权；到期、历史加入和手工邀请均不豁免。"
        ),
    )
    unauthorized_batch_size: int = Field(
        100,
        ge=1,
        le=1000,
        description="非授权成员每轮清退批次；剩余成员将在下一轮继续处理",
    )
    admin_invited_enabled: bool = Field(
        False,
        description=(
            "是否启用'后台邀请成员过期踢人'：仅扫该开关启用之后新发出的后台邀请，"
            "超过 admin_invited_period_days 天未补发邀请则踢除。开启之前已经邀请的成员永远豁免。"
        ),
    )
    admin_invited_period_days: int = Field(
        30,
        ge=1,
        le=3650,
        description="后台邀请成员的使用期限（天）；超过该期限未补发邀请则踢除",
    )


class WarrantyExpirationSettingsRequest(BaseModel):
    """质保时长计算模式设置请求"""
    expiration_mode: Literal["first_use", "refresh_on_redeem"] = Field(
        DEFAULT_WARRANTY_EXPIRATION_MODE,
        description="质保时长计算模式"
    )


class UiThemeSettingsRequest(BaseModel):
    """系统配色设置请求"""
    theme: Literal["ocean", "warm", "dark"] = Field(DEFAULT_UI_THEME, description="系统配色主题")


class UiStyleSettingsRequest(BaseModel):
    """界面风格设置请求"""
    style: Literal["cartoon", "classic"] = Field(DEFAULT_UI_STYLE, description="界面风格")


class AdminProfileRequest(BaseModel):
    """管理员个人资料更新请求"""
    nickname: str = Field("", max_length=32, description="昵称")
    avatar: str = Field("", description="头像 data URL（image/* base64）；空字符串表示清除")


class AnnouncementUpdateRequest(BaseModel):
    """旧单公告兼容请求。"""
    enabled: bool = Field(False, description="是否启用公告")
    markdown: str = Field("", max_length=100_000, description="公告 Markdown 内容")


class AnnouncementWriteRequest(BaseModel):
    template: Optional[Literal["notice", "promo", "maintenance", "urgent", "policy"]] = None
    display_mode: Optional[Literal["scroll", "modal", "both"]] = None
    audience: Optional[Literal["user", "agent", "all"]] = None
    """公告新增/编辑请求；前台只展示正文，标题仅为历史数据兼容字段。"""
    title: str = Field("系统公告", min_length=1, max_length=255)
    markdown: str = Field("", max_length=100_000)
    enabled: bool = False
    sort_order: int = Field(0, ge=-1_000_000, le=1_000_000)
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    target_scope: Optional[Literal["all", "selected"]] = None
    target_level_ranks: Optional[List[StrictInt]] = Field(None, max_length=10_000)
    target_account_ids: Optional[List[StrictInt]] = Field(None, max_length=10_000)
    target_customer_types: Optional[List[Literal["platform", "direct", "distributor"]]] = Field(None, max_length=3)


class AnnouncementToggleRequest(BaseModel):
    enabled: bool


class AnnouncementReorderRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1, max_length=10_000)


class TurnstileSettingsRequest(BaseModel):
    """Turnstile 配置；空 secret 默认保留已配置值。"""
    enabled: bool = False
    site_key: str = ""
    secret_key: Optional[str] = None
    clear_secret: bool = False


@router.get("/settings/ui-theme")
async def get_ui_theme_settings(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """获取系统配色设置。"""
    theme = settings_service.normalize_ui_theme(
        await settings_service.get_setting(db, "ui_theme", DEFAULT_UI_THEME)
    )
    return JSONResponse(content={"success": True, "theme": theme})


@router.post("/settings/ui-theme")
async def update_ui_theme_settings(
    theme_data: UiThemeSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新系统配色设置。"""
    try:
        theme = settings_service.normalize_ui_theme(theme_data.theme)
        logger.info("管理员更新系统配色: %s", theme)

        success = await settings_service.update_setting(db, "ui_theme", theme)
        if success:
            return JSONResponse(content={"success": True, "message": "系统配色已保存", "theme": theme})

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"}
        )
    except Exception as e:
        logger.exception("更新系统配色失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.get("/settings/ui-style")
async def get_ui_style_settings(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """获取界面风格设置。"""
    style = settings_service.normalize_ui_style(
        await settings_service.get_setting(db, "ui_style", DEFAULT_UI_STYLE)
    )
    return JSONResponse(content={"success": True, "style": style})


@router.post("/settings/ui-style")
async def update_ui_style_settings(
    style_data: UiStyleSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新界面风格设置。"""
    try:
        style = settings_service.normalize_ui_style(style_data.style)
        logger.info("管理员更新界面风格: %s", style)

        success = await settings_service.update_setting(db, "ui_style", style)
        if success:
            return JSONResponse(content={"success": True, "message": "界面风格已保存", "style": style})

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"}
        )
    except Exception as e:
        logger.exception("更新界面风格失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


# 头像 data URL 上限（约等于 1MB 二进制 + base64 30% 膨胀）
_ADMIN_AVATAR_MAX_LEN = 1_400_000


@router.get("/settings/profile")
async def get_admin_profile(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """获取管理员个人资料（昵称 + 头像）。"""
    profile = await resolve_admin_profile(db)
    return JSONResponse(content={"success": True, **profile})


@router.post("/settings/profile")
async def update_admin_profile(
    profile_data: AdminProfileRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新管理员个人资料。"""
    try:
        nickname = (profile_data.nickname or "").strip()
        avatar = (profile_data.avatar or "").strip()

        if avatar and not avatar.startswith("data:image/"):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "头像格式无效，请上传图片"}
            )
        if avatar and len(avatar) > _ADMIN_AVATAR_MAX_LEN:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "头像太大，请压缩后再上传"}
            )

        # 用 update_settings（复数）单事务写入，避免半成功 + 检查返回值
        success = await settings_service.update_settings(db, {
            "admin_nickname": nickname,
            "admin_avatar": avatar,
        })
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败，请稍后重试"}
            )

        logger.info(
            "管理员更新个人资料: nickname_len=%s, has_avatar=%s",
            len(nickname),
            bool(avatar),
        )

        return JSONResponse(content={
            "success": True,
            "message": "已保存",
            "nickname": nickname,
            "avatar": avatar,
        })
    except Exception:
        logger.exception("更新管理员个人资料失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"}
        )

@router.get("/announcement", response_class=HTMLResponse)
async def announcement_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """独立的多公告管理页面。"""
    try:
        from app.main import templates

        logger.info("管理员访问公告管理页面")
        announcements = await announcement_service.list_all(db)
        context = await build_admin_base_context(request, db, current_user, "announcement")
        context.update({
            "announcements": [
                announcement_service.serialize(item) for item in announcements
            ],
        })
        return templates.TemplateResponse(
            request,
            "admin/announcement/index.html",
            context,
        )
    except Exception:
        logger.exception("获取公告列表失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="获取公告列表失败，请稍后重试",
        )


@router.get("/announcements")
async def list_announcements(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    announcements = await announcement_service.list_all(db)
    return JSONResponse(content={
        "success": True,
        "announcements": [announcement_service.serialize(item) for item in announcements],
    })


@router.get("/announcements/options")
async def announcement_options(
    owner_agent_id: Optional[int] = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    return JSONResponse(content={"success": True, **await announcement_service.options(
        db, owner_agent_id=owner_agent_id, authorize_owner=False)}, headers=NO_STORE_HEADERS)


@router.post("/announcements")
async def create_announcement(
    payload: AnnouncementWriteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        announcement = await announcement_service.create(db, **payload.model_dump())
        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content={
                "success": True,
                "message": "公告已创建",
                "announcement": announcement_service.serialize(announcement),
            },
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"success": False, "error": str(exc)},
        )
    except Exception:
        logger.exception("创建公告失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "创建失败，请稍后重试"},
        )


@router.put("/announcements/{announcement_id}")
async def edit_announcement(
    announcement_id: int,
    payload: AnnouncementWriteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        announcement = await announcement_service.update(
            db, announcement_id, **payload.model_dump()
        )
        if announcement is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"success": False, "error": "公告不存在"},
            )
        return JSONResponse(content={
            "success": True,
            "message": "公告已保存",
            "announcement": announcement_service.serialize(announcement),
        })
    except ValueError as exc:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"success": False, "error": str(exc)},
        )
    except Exception:
        logger.exception("编辑公告失败: id=%s", announcement_id)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"},
        )


@router.delete("/announcements/{announcement_id}")
async def delete_announcement(
    announcement_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        if not await announcement_service.delete(db, announcement_id):
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"success": False, "error": "公告不存在"},
            )
        return JSONResponse(content={"success": True, "message": "公告已删除"})
    except Exception:
        logger.exception("删除公告失败: id=%s", announcement_id)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "删除失败，请稍后重试"},
        )


@router.post("/announcements/{announcement_id}/enabled")
async def toggle_announcement(
    announcement_id: int,
    payload: AnnouncementToggleRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        announcement = await announcement_service.set_enabled(
            db, announcement_id, payload.enabled
        )
        if announcement is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"success": False, "error": "公告不存在"},
            )
        return JSONResponse(content={
            "success": True,
            "message": "公告已启用" if payload.enabled else "公告已停用",
            "announcement": announcement_service.serialize(announcement),
        })
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"success": False, "error": str(exc)})
    except Exception:
        logger.exception("切换公告状态失败: id=%s", announcement_id)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "操作失败，请稍后重试"},
        )


class AnnouncementPinRequest(BaseModel):
    pinned: bool


@router.post("/announcements/{announcement_id}/pin")
async def pin_announcement(
    announcement_id: int, payload: AnnouncementPinRequest,
    db: AsyncSession = Depends(get_db), current_user: dict = Depends(require_admin),
):
    try:
        announcement = await announcement_service.set_pinned(db, announcement_id, payload.pinned)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from None
    if announcement is None:
        raise HTTPException(404, detail="公告不存在")
    return JSONResponse({"success": True, "announcement": announcement_service.serialize(announcement)},
                        headers=NO_STORE_HEADERS)


@router.post("/announcements/reorder")
async def reorder_announcements(
    payload: AnnouncementReorderRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    try:
        announcements = await announcement_service.reorder(db, payload.ids)
        return JSONResponse(content={
            "success": True,
            "message": "公告排序已保存",
            "announcements": [
                announcement_service.serialize(item) for item in announcements
            ],
        })
    except ValueError as exc:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"success": False, "error": str(exc)},
        )
    except Exception:
        logger.exception("公告排序失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "排序失败，请稍后重试"},
        )


@router.post("/announcement")
async def update_announcement(
    payload: AnnouncementUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """兼容旧单公告接口：同步更新默认公告与旧 Setting。"""
    try:
        announcement = await announcement_service.update_legacy_default(
            db,
            enabled=payload.enabled,
            markdown=payload.markdown,
        )
        success = await settings_service.update_settings(db, {
            "announcement_enabled": "true" if payload.enabled else "false",
            "announcement_markdown": payload.markdown.strip(),
        })
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存兼容设置失败"},
            )
        return JSONResponse(content={
            "success": True,
            "message": "默认公告已保存",
            "announcement": announcement_service.serialize(announcement),
        })
    except Exception:
        logger.exception("保存默认公告失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"},
        )


@router.post("/settings/turnstile")
async def update_turnstile_settings(
    payload: TurnstileSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """保存 Turnstile 配置，响应永不返回 Secret Key 明文。"""
    try:
        site_key = payload.site_key.strip()
        current_secret = str(
            await settings_service.get_setting(db, "turnstile_secret_key", "", use_cache=False)
            or ""
        ).strip()
        submitted_secret = str(payload.secret_key or "").strip()
        secret_key = "" if payload.clear_secret else (submitted_secret or current_secret)
        if len(site_key) > 255 or len(secret_key) > 255:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "Turnstile Key 长度无效"},
            )

        if payload.enabled and (not site_key or not secret_key):
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "success": False,
                    "error": "启用 Turnstile 前必须配置 Site Key 和 Secret Key",
                },
            )

        success = await settings_service.update_settings(db, {
            "turnstile_enabled": "true" if payload.enabled else "false",
            "turnstile_site_key": site_key,
            "turnstile_secret_key": secret_key,
        })
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败，请稍后重试"},
            )

        config = await turnstile_service.get_config(db)
        logger.info(
            "管理员更新 Turnstile 配置: enabled=%s, has_site_key=%s, has_secret=%s",
            config.enabled,
            bool(config.site_key),
            bool(config.secret_key),
        )
        return JSONResponse(content={
            "success": True,
            "message": "Turnstile 安全配置已保存",
            "enabled": config.enabled,
            "site_key": config.site_key,
            "secret_configured": bool(config.secret_key),
            "secret_fingerprint": config.secret_fingerprint,
        })
    except Exception:
        logger.exception("保存 Turnstile 配置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"},
        )


class SiteIdentityUpdateRequest(BaseModel):
    """站点信息更新请求；Logo 只允许受控本地路径或 data:image。"""
    site_name: str = Field("运营平台", max_length=60, description="系统名称")
    site_logo: str = Field("", max_length=2_000_000, description="Logo 本地资源路径或 data:image")


class CardPurchaseUrlRequest(BaseModel):
    """兑换页与会员端购卡渠道设置，保留旧字段供兼容调用。"""
    redeem_card_purchase_url: Optional[str] = Field(None, max_length=2_000, description="兑换页卡网购买链接")
    agent_card_purchase_url: Optional[str] = Field(None, max_length=2_000, description="会员端卡网购买链接")
    card_purchase_url: Optional[str] = Field(None, max_length=2_000, description="旧版统一卡网购买链接")


@router.post("/settings/site-identity")
async def update_site_identity(
    payload: SiteIdentityUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """保存站点名称与 Logo。"""
    try:
        from app.services.settings import settings_service

        site_name = payload.site_name.strip() or "运营平台"
        site_logo = payload.site_logo.strip()
        if not site_logo:
            site_logo = "/static/brand/black-cat-logo.png"
        elif site_logo.startswith("data:"):
            if not re.fullmatch(r"data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/=\s]+", site_logo, re.IGNORECASE):
                return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "Logo 仅支持 PNG/JPEG/GIF/WebP data:image"})
        elif not site_logo.startswith("/static/brand/") or ".." in site_logo or "\\" in site_logo:
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"success": False, "error": "Logo 必须使用 /static/brand/ 下的本地资源"})
        settings_payload = {
            "site_name": site_name,
            "site_logo": site_logo,
        }
        success = await settings_service.update_settings(db, settings_payload)

        if success:
            return JSONResponse(content={"success": True, "message": "站点信息已保存"})

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"}
        )
    except Exception as e:
        logger.exception("保存站点信息失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"}
        )


@router.post("/codes/{code}/repair-usage-record")
async def repair_code_usage_record(
    code: str,
    replacement_team_id: Optional[int] = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """Recover a missing usage row only when a matching success audit exists."""
    result = await redemption_service.repair_missing_usage_record(
        code,
        db,
        replacement_team_id=replacement_team_id,
    )
    if not result.get("success"):
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=result)
    return JSONResponse(content=result)


@router.post("/codes/{code}/restore-revoked-record")
async def restore_revoked_code_record(
    code: str,
    team_id: int = Query(..., ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    result = await redemption_service.restore_revoked_usage_record(code, team_id, db)
    if not result.get("success"):
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=result)
    return JSONResponse(content=result)


@router.post("/settings/card-purchase")
async def update_card_purchase_url(
    payload: CardPurchaseUrlRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """分别保存兑换页与会员端外部购卡链接。"""
    legacy_value = payload.card_purchase_url
    current_urls = await settings_service.get_card_purchase_urls(db)
    redeem_raw = (
        payload.redeem_card_purchase_url
        if payload.redeem_card_purchase_url is not None
        else legacy_value if legacy_value is not None else current_urls["redeem"]
    )
    agent_raw = (
        payload.agent_card_purchase_url
        if payload.agent_card_purchase_url is not None
        else legacy_value if legacy_value is not None else current_urls["agent"]
    )
    purchase_urls = {
        "redeem_card_purchase_url": str(redeem_raw or "").strip(),
        "agent_card_purchase_url": str(agent_raw or "").strip(),
    }
    for field_name, purchase_url in purchase_urls.items():
        if purchase_url and not settings_service.normalize_purchase_url(purchase_url):
            label = "兑换页" if field_name == "redeem_card_purchase_url" else "会员端"
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": f"{label}购卡链接必须是完整且不含账号密码的 http(s) 地址"},
            )
    try:
        success = await settings_service.update_settings(db, purchase_urls)
        if success:
            enabled_count = sum(bool(value) for value in purchase_urls.values())
            return JSONResponse(content={
                "success": True,
                "message": "购卡渠道已分别保存" if enabled_count else "购卡渠道已全部关闭",
                **purchase_urls,
            })
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"},
        )
    except Exception:
        logger.exception("保存购卡渠道失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败，请稍后重试"},
        )


@router.post("/settings/proxy")
async def update_proxy_config(
    proxy_data: ProxyConfigRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    更新代理配置

    Args:
        proxy_data: 代理配置数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        更新结果
    """
    try:
        from app.services.settings import settings_service

        masked_proxy = ""
        if proxy_data.proxy:
            try:
                masked_proxy = mask_proxy_url(proxy_data.proxy)
            except ValueError:
                masked_proxy = "<invalid-proxy>"
        logger.info(f"管理员更新代理配置: enabled={proxy_data.enabled}, proxy={masked_proxy}")

        # 验证代理地址格式
        if proxy_data.enabled:
            if not str(proxy_data.proxy or "").strip():
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "success": False,
                        "error": "启用代理时必须填写代理地址"
                    }
                )
            try:
                normalize_proxy_url(proxy_data.proxy)
            except ValueError as exc:
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={
                        "success": False,
                        "error": str(exc)
                    }
                )

        # 更新配置
        success = await settings_service.update_proxy_config(
            db,
            proxy_data.enabled,
            proxy_data.proxy.strip() if proxy_data.proxy else ""
        )

        if success:
            # 清理 ChatGPT 服务的会话,确保下次请求使用新代理
            from app.services.chatgpt import chatgpt_service
            await chatgpt_service.clear_session()
            
            return JSONResponse(content={"success": True, "message": "代理配置已保存"})
        else:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

    except Exception as e:
        logger.exception("更新代理配置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/log-level")
async def update_log_level(
    log_data: LogLevelRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    更新日志级别

    Args:
        log_data: 日志级别数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        更新结果
    """
    try:
        from app.services.settings import settings_service

        logger.info(f"管理员更新日志级别: {log_data.level}")

        # 更新日志级别
        success = await settings_service.update_log_level(db, log_data.level)

        if success:
            return JSONResponse(content={"success": True, "message": "日志级别已保存"})
        else:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"success": False, "error": "无效的日志级别"}
            )

    except Exception as e:
        logger.exception("更新日志级别失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/webhook")
async def update_webhook_settings(
    webhook_data: WebhookSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    更新 Webhook 和 API Key 设置
    """
    try:
        from app.services.settings import settings_service

        logger.info(f"管理员更新 Webhook/API 配置: url={webhook_data.webhook_url}, threshold={webhook_data.low_stock_threshold}")

        settings = {
            "webhook_url": webhook_data.webhook_url.strip(),
            "low_stock_threshold": str(webhook_data.low_stock_threshold),
        }
        if webhook_data.api_key is not None:
            settings["api_key"] = webhook_data.api_key.strip()

        success = await settings_service.update_settings(db, settings)

        if success:
            return JSONResponse(content={"success": True, "message": "配置已保存"})
        else:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

    except Exception as e:
        logger.exception("更新配置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/token-refresh")
async def update_token_refresh_settings(
    token_data: TokenRefreshSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新 Token 自动刷新设置。"""
    try:
        from app.main import configure_proactive_refresh_job
        from app.services.settings import settings_service

        logger.info(
            "管理员更新 Token 自动刷新配置: interval=%s, window=%s",
            token_data.interval_minutes,
            token_data.window_hours,
        )

        settings = {
            "token_refresh_interval_minutes": str(token_data.interval_minutes),
            "token_refresh_window_hours": str(token_data.window_hours),
            "token_refresh_client_id": token_data.client_id.strip(),
        }

        success = await settings_service.update_settings(db, settings)
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

        interval = configure_proactive_refresh_job(token_data.interval_minutes)
        return JSONResponse(
            content={
                "success": True,
                "message": f"Token 自动刷新配置已保存（当前间隔: {interval} 分钟）",
                "interval": interval
            }
        )

    except Exception as e:
        logger.exception("更新 Token 自动刷新设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/team-auto-refresh")
async def update_team_auto_refresh_settings(
    team_refresh_data: TeamAutoRefreshSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新 Team 周期状态自动刷新设置。"""
    try:
        from app.main import configure_periodic_team_sync_job
        from app.services.settings import settings_service

        logger.info(
            "管理员更新 Team 自动刷新配置: enabled=%s, interval_hours=%s, days=%s",
            team_refresh_data.enabled,
            team_refresh_data.interval_hours,
            team_refresh_data.refresh_interval_days,
        )

        settings_payload = {
            "periodic_team_sync_enabled": str(team_refresh_data.enabled).lower(),
            "periodic_team_sync_interval_hours": str(team_refresh_data.interval_hours),
            "periodic_team_sync_days": str(team_refresh_data.refresh_interval_days),
        }

        success = await settings_service.update_settings(db, settings_payload)
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

        applied_interval = configure_periodic_team_sync_job(
            team_refresh_data.enabled,
            team_refresh_data.interval_hours,
        )

        if team_refresh_data.enabled:
            message = (
                "Team 自动刷新配置已保存（每 "
                f"{applied_interval} 小时检查一次，超过 {team_refresh_data.refresh_interval_days} 天未同步则执行刷新）"
            )
        else:
            message = "Team 自动刷新已关闭"

        return JSONResponse(
            content={
                "success": True,
                "message": message,
                "enabled": team_refresh_data.enabled,
                "interval_hours": applied_interval,
                "refresh_interval_days": team_refresh_data.refresh_interval_days,
            }
        )
    except Exception as e:
        logger.exception("更新 Team 自动刷新设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/warranty")
async def update_warranty_settings(
    warranty_data: WarrantyExpirationSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新质保时长计算模式。"""
    try:
        expiration_mode = settings_service.normalize_warranty_expiration_mode(
            warranty_data.expiration_mode
        )
        logger.info("管理员更新质保计算模式: %s", expiration_mode)

        success = await settings_service.update_setting(
            db,
            "warranty_expiration_mode",
            expiration_mode,
        )
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

        message = (
            "质保设置已保存：按首次使用时间计算质保期"
            if expiration_mode == DEFAULT_WARRANTY_EXPIRATION_MODE
            else "质保设置已保存：质保重兑成功后刷新完整质保期"
        )
        return JSONResponse(
            content={
                "success": True,
                "message": message,
                "expiration_mode": expiration_mode,
            }
        )
    except Exception as e:
        logger.exception("更新质保设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/warranty-auto-kick")
async def update_warranty_auto_kick_settings(
    auto_kick_data: WarrantyAutoKickSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新兑换码过期自动踢人设置。"""
    try:
        from app.main import configure_warranty_auto_kick_job
        from app.utils.time_utils import get_now

        logger.info(
            "管理员更新自动踢人配置: enabled=%s, interval_hours=%s, usage_period_days=%s, unauthorized_enabled=%s, unauthorized_batch_size=%s, admin_invited_enabled=%s, admin_invited_period_days=%s",
            auto_kick_data.enabled,
            auto_kick_data.interval_minutes,
            auto_kick_data.usage_period_days,
            auto_kick_data.unauthorized_enabled,
            auto_kick_data.unauthorized_batch_size,
            auto_kick_data.admin_invited_enabled,
            auto_kick_data.admin_invited_period_days,
        )

        # 兑换码过期自动踢人主开关控制所有 active 到期记录，不再按启用时间豁免历史兑换。
        prev_main_raw = await settings_service.get_setting(
            db, "warranty_auto_kick_enabled", "false"
        )
        prev_main = str(prev_main_raw).strip().lower() in ("1", "true", "yes", "on")
        new_main = bool(auto_kick_data.enabled)

        # 处理"非授权成员清退"开关：仅在 false→true 翻转时记录启用时间戳。
        prev_unauth_raw = await settings_service.get_setting(
            db, "auto_kick_unauthorized_enabled", "false"
        )
        prev_unauth = str(prev_unauth_raw).strip().lower() in ("1", "true", "yes", "on")
        new_unauth = bool(auto_kick_data.unauthorized_enabled)

        # 处理"后台邀请过期踢人"开关：同样仅在 false→true 翻转时记录启用时间戳。
        prev_admin_inv_raw = await settings_service.get_setting(
            db, "auto_kick_admin_invited_enabled", "false"
        )
        prev_admin_inv = str(prev_admin_inv_raw).strip().lower() in ("1", "true", "yes", "on")
        new_admin_inv = bool(auto_kick_data.admin_invited_enabled)

        settings_to_save = {
            "warranty_auto_kick_enabled": str(auto_kick_data.enabled).lower(),
            "warranty_auto_kick_interval_minutes": str(auto_kick_data.interval_minutes),
            "auto_kick_usage_period_days": str(auto_kick_data.usage_period_days),
            "auto_kick_unauthorized_enabled": str(new_unauth).lower(),
            "auto_kick_unauthorized_batch_size": str(auto_kick_data.unauthorized_batch_size),
            "auto_kick_admin_invited_enabled": str(new_admin_inv).lower(),
            "auto_kick_admin_invited_period_days": str(auto_kick_data.admin_invited_period_days),
        }

        # 有邮箱的非授权成员和后台邀请保留启用边界；匿名独立按实时名单清理。
        if new_unauth and not prev_unauth:
            settings_to_save["auto_kick_unauthorized_enabled_since"] = get_now().isoformat()
        if new_admin_inv and not prev_admin_inv:
            settings_to_save["auto_kick_admin_invited_enabled_since"] = get_now().isoformat()

        success = await settings_service.update_settings(db, settings_to_save)
        if not success:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "error": "保存失败"}
            )

        applied_interval = configure_warranty_auto_kick_job(
            auto_kick_data.enabled,
            auto_kick_data.interval_minutes,
        )

        message_parts = []
        if auto_kick_data.enabled:
            message_parts.append(
                f"自动踢人配置已保存（每 {applied_interval} 小时检查一次，所有 active 到期记录统一处理）"
            )
        else:
            message_parts.append("过期自动踢人已关闭")
        if new_unauth and not prev_unauth:
            message_parts.append(
                f"无邮箱及未授权成员统一清退已启用（每轮共最多 {auto_kick_data.unauthorized_batch_size} 个）"
            )
        elif not new_unauth and prev_unauth:
            message_parts.append("非授权成员清退已关闭")
        if new_admin_inv and not prev_admin_inv:
            message_parts.append(
                f"后台邀请过期踢人已启用，仅扫此后新发出的邀请，期限 {auto_kick_data.admin_invited_period_days} 天"
            )
        elif not new_admin_inv and prev_admin_inv:
            message_parts.append("后台邀请过期踢人已关闭")
        message = "；".join(message_parts)

        enabled_since_value = settings_to_save.get("auto_kick_unauthorized_enabled_since")
        if enabled_since_value is None:
            enabled_since_value = await settings_service.get_setting(
                db, "auto_kick_unauthorized_enabled_since", ""
            )
        admin_inv_since_value = settings_to_save.get("auto_kick_admin_invited_enabled_since")
        if admin_inv_since_value is None:
            admin_inv_since_value = await settings_service.get_setting(
                db, "auto_kick_admin_invited_enabled_since", ""
            )

        return JSONResponse(
            content={
                "success": True,
                "message": message,
                "enabled": auto_kick_data.enabled,
                "enabled_since": None,
                "interval_hours": applied_interval,
                "usage_period_days": auto_kick_data.usage_period_days,
                "unauthorized_enabled": new_unauth,
                "unauthorized_enabled_since": enabled_since_value or None,
                "admin_invited_enabled": new_admin_inv,
                "admin_invited_enabled_since": admin_inv_since_value or None,
                "admin_invited_period_days": auto_kick_data.admin_invited_period_days,
            }
        )
    except Exception:
        logger.exception("更新质保过期自动踢人设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/team-import")
async def update_team_import_settings(
    team_import_data: TeamImportSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新 Team 导入默认配置。"""
    try:
        logger.info(
            "管理员更新 Team 导入配置: default_team_max_members=%s",
            team_import_data.default_team_max_members,
        )

        success = await settings_service.update_setting(
            db,
            "default_team_max_members",
            str(team_import_data.default_team_max_members),
        )

        if success:
            return JSONResponse(content={"success": True, "message": "Team 导入配置已保存"})

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"}
        )

    except Exception as e:
        logger.exception("更新 Team 导入设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )


@router.post("/settings/seat-safety")
async def update_seat_safety_settings(
    seat_safety_data: SeatSafetySettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """更新邀请前席位复查设置。"""
    try:
        logger.info(
            "管理员更新席位安全设置: invite_precheck_seats_enabled=%s, seat_capacity_margin=%s",
            seat_safety_data.enabled,
            seat_safety_data.margin,
        )

        success = await settings_service.update_settings(
            db,
            {
                "invite_precheck_seats_enabled": str(seat_safety_data.enabled).lower(),
                "seat_capacity_margin": str(seat_safety_data.margin),
            },
        )

        if success:
            return JSONResponse(content={"success": True, "message": "席位安全设置已保存"})

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "保存失败"}
        )

    except Exception as e:
        logger.exception("更新席位安全设置失败")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"success": False, "error": "更新失败，请稍后重试"}
        )

@router.get("/settings/seat-template")
async def get_seat_template_settings(
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """读取前台车位展示模板。"""
    template = settings_service.normalize_seat_template(
        await settings_service.get_setting(db, "seat_display_template", "classic")
    )
    return JSONResponse(content={"success": True, "template": template})


@router.post("/settings/seat-template")
async def update_seat_template_settings(
    payload: SeatTemplateSettingsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """保存前台车位展示模板。"""
    template = settings_service.normalize_seat_template(payload.template)
    logger.info("管理员更新前台展示模板: %s", template)
    success = await settings_service.update_setting(db, "seat_display_template", template)
    if success:
        return JSONResponse(content={"success": True, "message": "前台模板已保存", "template": template})
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"success": False, "error": "保存失败"},
    )
