"""
GPT Team 管理和兑换码自动邀请系统
FastAPI 应用入口文件
"""
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from app.utils.console_templates import ConsoleTemplates
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, FileResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.gzip import GZipMiddleware
import logging
import os
import asyncio
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from contextlib import asynccontextmanager
# 导入路由
from app import __version__
from app.routes import redeem, auth, agent_auth, admin, api, scoped_api, user, warranty, operation_logs, console, distribution_announcements, epay
import app.register.models  # noqa: F401  注册引擎数据模型（保证 init_db create_all 建表）
from app.config import settings
from app.database import init_db, close_db, AsyncSessionLocal
from app.middleware.audit import AuditMiddleware
from app.middleware.console_navigation import ConsoleNavigationMiddleware
from app.middleware.csrf import CSRFMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.services.audit import audit_service, audit_system_task
from app.services.auth import auth_service
from app.services.account_auth import account_service
from app.services.deployment_gate import DeploymentGateMiddleware, activate_after_commit, guarded_job, paused
from app.services.team import team_service
from app.utils.time_utils import get_now

os.umask(0o077)

# 获取项目根目录
BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"

from starlette.exceptions import HTTPException as StarletteHTTPException


# 全局调度器
try:
    scheduler = AsyncIOScheduler(timezone=settings.timezone)
except Exception:
    # Minimal production images may not ship IANA zoneinfo files.  Application
    # timestamps remain normalized by time_utils; use UTC only for scheduler
    # startup so the process does not crash-loop.
    scheduler = AsyncIOScheduler(timezone="UTC")

DEFAULT_TOKEN_REFRESH_INTERVAL_MINUTES = 30
DEFAULT_TOKEN_REFRESH_WINDOW_HOURS = 2
MIN_TOKEN_REFRESH_INTERVAL_MINUTES = 5
MAX_TOKEN_REFRESH_INTERVAL_MINUTES = 24 * 60
MIN_TOKEN_REFRESH_WINDOW_HOURS = 1
MAX_TOKEN_REFRESH_WINDOW_HOURS = 24
DEFAULT_PERIODIC_TEAM_SYNC_ENABLED = True
DEFAULT_PERIODIC_TEAM_SYNC_INTERVAL_HOURS = 12
DEFAULT_PERIODIC_TEAM_SYNC_DAYS = 7
MIN_PERIODIC_TEAM_SYNC_INTERVAL_HOURS = 1
MAX_PERIODIC_TEAM_SYNC_INTERVAL_HOURS = 24 * 7
MIN_PERIODIC_TEAM_SYNC_DAYS = 1
MAX_PERIODIC_TEAM_SYNC_DAYS = 30
DEFAULT_WARRANTY_AUTO_KICK_ENABLED = False
DEFAULT_WARRANTY_AUTO_KICK_INTERVAL_HOURS = 12
MIN_WARRANTY_AUTO_KICK_INTERVAL_HOURS = 1
MAX_WARRANTY_AUTO_KICK_INTERVAL_HOURS = 24 * 7
DEFAULT_WARRANTY_AUTO_KICK_INTERVAL_MINUTES = 1
MIN_WARRANTY_AUTO_KICK_INTERVAL_MINUTES = 1
MAX_WARRANTY_AUTO_KICK_INTERVAL_MINUTES = 24 * 60
DEFAULT_AUDIT_RETENTION_DAYS = 30
MIN_AUDIT_RETENTION_DAYS = 1
MAX_AUDIT_RETENTION_DAYS = 3650


def _safe_int(value, default):
    try:
        return int(str(value).strip())
    except Exception:
        return default


def normalize_token_refresh_interval(interval_minutes: int) -> int:
    return max(MIN_TOKEN_REFRESH_INTERVAL_MINUTES, min(MAX_TOKEN_REFRESH_INTERVAL_MINUTES, interval_minutes))


def normalize_token_refresh_window(window_hours: int) -> int:
    return max(MIN_TOKEN_REFRESH_WINDOW_HOURS, min(MAX_TOKEN_REFRESH_WINDOW_HOURS, window_hours))




def normalize_periodic_team_sync_interval_hours(interval_hours: int) -> int:
    return max(MIN_PERIODIC_TEAM_SYNC_INTERVAL_HOURS, min(MAX_PERIODIC_TEAM_SYNC_INTERVAL_HOURS, interval_hours))


def normalize_periodic_team_sync_days(refresh_interval_days: int) -> int:
    return max(MIN_PERIODIC_TEAM_SYNC_DAYS, min(MAX_PERIODIC_TEAM_SYNC_DAYS, refresh_interval_days))


def normalize_warranty_auto_kick_interval_hours(interval_hours: int) -> int:
    return max(MIN_WARRANTY_AUTO_KICK_INTERVAL_HOURS, min(MAX_WARRANTY_AUTO_KICK_INTERVAL_HOURS, interval_hours))


def normalize_warranty_auto_kick_interval_minutes(interval_minutes: int) -> int:
    return max(MIN_WARRANTY_AUTO_KICK_INTERVAL_MINUTES, min(MAX_WARRANTY_AUTO_KICK_INTERVAL_MINUTES, interval_minutes))


def normalize_audit_retention_days(retention_days: int) -> int:
    return max(MIN_AUDIT_RETENTION_DAYS, min(MAX_AUDIT_RETENTION_DAYS, retention_days))


def configure_provisioning_engine_job() -> None:
    """Configure bounded scheduler passes with independently traceable timings."""
    from app.register.engine import tick as provisioning_engine_tick
    from app.services.redemption_queue import tick as redemption_queue_tick, maintenance_tick as redemption_review_tick
    from app.services.multi_account_warranty import multi_account_warranty_service
    from app.services.scheduler_observability import observed_job
    scheduler.add_job(observed_job("multi_account_warranty_tick", multi_account_warranty_service.tick, interval_seconds=5), trigger=IntervalTrigger(seconds=5),
                      id="multi_account_warranty_tick", name="multi_account_warranty_tick", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(observed_job("member_security_cleanup", scheduled_member_security_cleanup, interval_seconds=60), trigger=IntervalTrigger(minutes=1),
                      id="member_security_cleanup", name="member_security_cleanup", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(observed_job("redemption_queue_tick", redemption_queue_tick, interval_seconds=1),trigger=IntervalTrigger(seconds=1),
                      id="redemption_queue_tick",name="redemption_queue_tick",replace_existing=True,max_instances=1,coalesce=True)
    scheduler.add_job(observed_job("redemption_review_tick", redemption_review_tick, interval_seconds=30), trigger=IntervalTrigger(seconds=30),
                      id="redemption_review_tick", name="redemption_review_tick", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(
        observed_job("provisioning_engine_tick", provisioning_engine_tick, interval_seconds=1),
        trigger=IntervalTrigger(seconds=1),
        id="provisioning_engine_tick",
        name="provisioning_engine_tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(observed_job("account_operation_tick", scheduled_account_jobs, interval_seconds=15), trigger=IntervalTrigger(seconds=15),
                      id="account_operation_tick", name="account_operation_tick", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(observed_job("preorder_fulfillment_tick", scheduled_preorder_fulfillment, interval_seconds=10), trigger=IntervalTrigger(seconds=10),
                      id="preorder_fulfillment_tick", name="preorder_fulfillment_tick", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(observed_job("commerce_benefits_tick", scheduled_commerce_benefits, interval_seconds=5), trigger=IntervalTrigger(seconds=5),
                      id="commerce_benefits_tick", name="commerce_benefits_tick", replace_existing=True, max_instances=1, coalesce=True)
    if not scheduler.running:
        scheduler.start()


async def scheduled_commerce_benefits():
    from app.services.commerce_v3 import commerce_v3
    async with AsyncSessionLocal() as session:
        try:
            await commerce_v3.release_due(session)
            await commerce_v3.expire_membership_overrides(session)
        except Exception:
            logger.exception("待结算收益处理失败，保留原事件等待重试")


async def scheduled_account_jobs():
    from app.register import refresh
    from app.register.service import EngineDb
    from app.services import account_operations
    await EngineDb().clear_expired_otp()
    await refresh.start_refresh_jobs()
    await account_operations.tick()
    from app.services.asset_readiness import sweep_delivered_assets_liveness
    await sweep_delivered_assets_liveness()


async def scheduled_preorder_fulfillment():
    """Process paid reservation orders when their configured resource is ready."""
    from app.services.agent_commerce import agent_commerce_service
    async with AsyncSessionLocal() as session:
        try:
            stats = await agent_commerce_service.fulfill_queued_preorders(session, limit=20)
            if stats.get("fulfilled"):
                logger.info("预约订单自动履约: %s", stats)
        except Exception:
            logger.exception("预约订单自动履约失败")


def configure_audit_retention_job() -> None:
    scheduler.add_job(
        scheduled_audit_retention_cleanup,
        trigger=IntervalTrigger(days=1),
        id="audit_retention_cleanup",
        replace_existing=True,
        max_instances=1,
    )
    if not scheduler.running:
        scheduler.start()


def configure_seat_reservation_expiry_job() -> None:
    scheduler.add_job(
        scheduled_seat_reservation_expiry,
        trigger=IntervalTrigger(minutes=1),
        id="seat_reservation_expiry",
        replace_existing=True,
        max_instances=1,
    )
    if not scheduler.running:
        scheduler.start()


def configure_periodic_team_sync_job(enabled: bool, interval_hours: int) -> int:
    """配置（或重配置）Team 周期状态同步任务。"""
    normalized_interval = normalize_periodic_team_sync_interval_hours(interval_hours)
    existing_job = scheduler.get_job("periodic_team_status_sync")

    if not enabled:
        if existing_job:
            scheduler.remove_job("periodic_team_status_sync")
        return normalized_interval

    trigger = IntervalTrigger(hours=normalized_interval)
    if existing_job:
        scheduler.reschedule_job("periodic_team_status_sync", trigger=trigger)
    else:
        scheduler.add_job(
            scheduled_periodic_team_status_sync,
            trigger=trigger,
            id="periodic_team_status_sync",
            replace_existing=True
        )

    if not scheduler.running:
        scheduler.start()

    return normalized_interval


async def configure_periodic_team_sync_job_from_settings() -> tuple[bool, int, int]:
    """从系统设置读取 Team 周期同步配置并应用到定时任务。"""
    from app.services.settings import settings_service

    async with AsyncSessionLocal() as session:
        enabled_raw = await settings_service.get_setting(
            session,
            "periodic_team_sync_enabled",
            str(DEFAULT_PERIODIC_TEAM_SYNC_ENABLED).lower()
        )
        interval_raw = await settings_service.get_setting(
            session,
            "periodic_team_sync_interval_hours",
            str(DEFAULT_PERIODIC_TEAM_SYNC_INTERVAL_HOURS)
        )
        days_raw = await settings_service.get_setting(
            session,
            "periodic_team_sync_days",
            str(DEFAULT_PERIODIC_TEAM_SYNC_DAYS)
        )

    enabled = str(enabled_raw).lower() in {"1", "true", "yes", "on"}
    interval_hours = normalize_periodic_team_sync_interval_hours(
        _safe_int(interval_raw, DEFAULT_PERIODIC_TEAM_SYNC_INTERVAL_HOURS)
    )
    refresh_days = normalize_periodic_team_sync_days(
        _safe_int(days_raw, DEFAULT_PERIODIC_TEAM_SYNC_DAYS)
    )

    applied_interval = configure_periodic_team_sync_job(enabled, interval_hours)
    return enabled, applied_interval, refresh_days


def configure_proactive_refresh_job(interval_minutes: int) -> int:
    """配置（或重配置）Token 预刷新任务。"""
    normalized_interval = normalize_token_refresh_interval(interval_minutes)
    trigger = IntervalTrigger(minutes=normalized_interval)

    existing_job = scheduler.get_job("proactive_refresh_tokens")
    if existing_job:
        scheduler.reschedule_job("proactive_refresh_tokens", trigger=trigger)
    else:
        scheduler.add_job(
            scheduled_proactive_refresh,
            trigger=trigger,
            id="proactive_refresh_tokens",
            replace_existing=True
        )

    if not scheduler.running:
        scheduler.start()

    return normalized_interval


def configure_token_validity_job(interval_hours: int = 1) -> int:
    """配置 Token 有效性探测任务（默认每小时一次）。"""
    normalized = max(1, min(int(interval_hours), 24))
    trigger = IntervalTrigger(hours=normalized)

    existing_job = scheduler.get_job("token_validity_check")
    if existing_job:
        scheduler.reschedule_job("token_validity_check", trigger=trigger)
    else:
        scheduler.add_job(
            scheduled_token_validity_check,
            trigger=trigger,
            id="token_validity_check",
            replace_existing=True,
        )

    if not scheduler.running:
        scheduler.start()

    return normalized


async def configure_proactive_refresh_job_from_settings() -> int:
    """从系统设置读取间隔并应用到定时任务。"""
    from app.services.settings import settings_service

    async with AsyncSessionLocal() as session:
        interval_raw = await settings_service.get_setting(
            session,
            "token_refresh_interval_minutes",
            str(DEFAULT_TOKEN_REFRESH_INTERVAL_MINUTES)
        )

    interval = _safe_int(interval_raw, DEFAULT_TOKEN_REFRESH_INTERVAL_MINUTES)
    return configure_proactive_refresh_job(interval)


def configure_warranty_auto_kick_job(enabled: bool, interval_minutes: int) -> int:
    """配置（或重配置）质保过期自动踢人任务（分钟级）。"""
    normalized_interval = normalize_warranty_auto_kick_interval_minutes(interval_minutes)
    existing_job = scheduler.get_job("warranty_auto_kick")

    if not enabled:
        if existing_job:
            scheduler.remove_job("warranty_auto_kick")
        return normalized_interval

    trigger = IntervalTrigger(minutes=normalized_interval)
    if existing_job:
        scheduler.reschedule_job("warranty_auto_kick", trigger=trigger)
    else:
        scheduler.add_job(
            scheduled_warranty_auto_kick,
            trigger=trigger,
            id="warranty_auto_kick",
            replace_existing=True,
            max_instances=1,
            # 不指定 next_run_time：启动或重载服务时只注册任务，不立即执行
            # 远端成员移除。首次检查在完整 interval 后运行，避免启动瞬间触发
            # 真实 Team 的破坏性清退。
        )

    if not scheduler.running:
        scheduler.start()

    return normalized_interval


async def configure_warranty_auto_kick_job_from_settings() -> tuple[bool, int]:
    """从系统设置读取质保过期自动踢人配置并应用到定时任务。"""
    from app.services.settings import settings_service

    async with AsyncSessionLocal() as session:
        enabled_raw = await settings_service.get_setting(
            session,
            "warranty_auto_kick_enabled",
            str(DEFAULT_WARRANTY_AUTO_KICK_ENABLED).lower(),
        )
        interval_raw = await settings_service.get_setting(
            session,
            "warranty_auto_kick_interval_minutes",
            str(DEFAULT_WARRANTY_AUTO_KICK_INTERVAL_MINUTES),
        )

    enabled = str(enabled_raw).lower() in {"1", "true", "yes", "on"}
    interval_minutes = normalize_warranty_auto_kick_interval_minutes(
        _safe_int(interval_raw, DEFAULT_WARRANTY_AUTO_KICK_INTERVAL_MINUTES)
    )
    applied_interval = configure_warranty_auto_kick_job(enabled, interval_minutes)
    return enabled, applied_interval


@guarded_job
async def scheduled_proactive_refresh():
    """定时执行 Team Token 预刷新（间隔可配置）。"""
    from app.services.settings import settings_service

    async with audit_system_task("system.token.pre_refresh", "system_task", target_type="team_collection") as audit:
        try:
            async with AsyncSessionLocal() as session:
                window_raw = await settings_service.get_setting(
                    session,
                    "token_refresh_window_hours",
                    str(DEFAULT_TOKEN_REFRESH_WINDOW_HOURS)
                )
                window_hours = normalize_token_refresh_window(
                    _safe_int(window_raw, DEFAULT_TOKEN_REFRESH_WINDOW_HOURS)
                )
                stats = await team_service.proactive_refresh_tokens(session, refresh_window_hours=window_hours)
                audit.update({"window_hours": window_hours, **stats})
                if stats.get("failed"):
                    audit.update(_audit_result="failure", _audit_error_code="partial_failure")
                logger.info(
                    "Token 预刷新任务完成: total=%s refreshed=%s skipped=%s failed=%s window=%sh",
                    stats["total"], stats["refreshed"], stats["skipped"], stats["failed"], window_hours
                )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"Token 预刷新任务执行失败: {e}")


@guarded_job
async def scheduled_token_validity_check():
    """定时用真实请求探测 Team Token 有效性，标记服务端已吊销的令牌。"""
    from app.services.team import team_service

    async with audit_system_task(
        "system.token.validity_check", "system_task", target_type="team_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                stats = await team_service.check_all_teams_token_validity(session)
                audit.update(stats)
                if stats.get("invalid"):
                    audit.update(_audit_result="failure", _audit_error_code="invalid_tokens")
                logger.info(
                    "Token 有效性探测完成: total=%s valid=%s invalid=%s skipped=%s",
                    stats["total"], stats["valid"], stats["invalid"], stats["skipped"],
                )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"Token 有效性探测任务执行失败: {e}")


@guarded_job
async def scheduled_periodic_team_status_sync():
    """定时按配置周期同步 Team 状态（基于导入/最近同步时间）。"""
    from app.services.settings import settings_service

    async with audit_system_task("system.team.periodic_sync", "system_task", target_type="team_collection") as audit:
        try:
            async with AsyncSessionLocal() as session:
                days_raw = await settings_service.get_setting(
                    session,
                    "periodic_team_sync_days",
                    str(DEFAULT_PERIODIC_TEAM_SYNC_DAYS)
                )
                refresh_days = normalize_periodic_team_sync_days(
                    _safe_int(days_raw, DEFAULT_PERIODIC_TEAM_SYNC_DAYS)
                )

                stats = await team_service.sync_teams_due_for_periodic_refresh(
                    session,
                    refresh_interval_days=refresh_days,
                    reconcile_members=True,
                )
                audit.update({"refresh_days": refresh_days, **stats})
                if stats.get("failed"):
                    audit.update(_audit_result="failure", _audit_error_code="partial_failure")
                logger.info(
                    "Team 周期状态同步完成: total=%s due=%s synced=%s failed=%s skipped=%s days=%s",
                    stats["total"], stats["due"], stats["synced"], stats["failed"], stats["skipped"], refresh_days
                )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"Team 周期状态同步任务执行失败: {e}")


@guarded_job
async def scheduled_warranty_auto_kick():
    """质保到期清退；成员安全清理由独立任务负责。"""
    from app.services.warranty import warranty_service

    async with audit_system_task(
        "system.member.warranty_auto_kick", "system_task", target_type="team_member_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                stats = await warranty_service.run_warranty_auto_kick(session)
                audit.update(stats)
                # 每轮检查都写日志会把日志淹没；只有真正清退或失败时才留痕。
                audit["_audit_skip"] = not (stats.get("processed") or stats.get("failed"))
                if not stats.get("success") or stats.get("failed"):
                    audit.update(_audit_result="failure", _audit_error_code="partial_failure")
                logger.info(
                    "质保自动踢人完成: scanned=%s candidates=%s processed=%s destroyed=%s skipped=%s failed=%s",
                    stats.get("scanned", 0), stats.get("expired_candidates", 0),
                    stats.get("processed", 0), stats.get("destroyed", 0),
                    stats.get("skipped", 0), stats.get("failed", 0),
                )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"质保自动踢人任务执行失败: {e}")

async def scheduled_member_security_cleanup():
    """Security cleanup is independent of warranty expiry and its enable flag."""
    from app.services.anonymous_cleanup import anonymous_member_cleanup
    from app.services.warranty import warranty_service

    async with audit_system_task(
        "system.member.unauthorized_auto_kick", "system_task", target_type="team_member_collection"
    ) as audit:
        try:
            stats = await anonymous_member_cleanup.run()
            audit.update(stats)
            audit["_audit_message"] = (
                f"成员授权清理：检查 {stats.get('checked', 0)} 个 Team，"
                f"确认移除 {stats.get('kicked', 0)} 人，历史收尾 {stats.get('reconciled', 0)} 条，"
                f"失败 {stats.get('failed', 0)} 项，下轮处理 {stats.get('deferred', 0)} 项")
            audit["_audit_skip"] = not (stats.get("kicked") or stats.get("reconciled") or stats.get("failed"))
            if stats.get("failed"):
                audit.update(_audit_result="failure", _audit_error_code="partial_failure")
        except Exception as exc:
            audit.update(_audit_result="error", _audit_error_code=type(exc).__name__)
            logger.exception("匿名成员自动清退异常")

    async with audit_system_task(
        "system.member.admin_invited_auto_kick", "system_task", target_type="team_member_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                from app.services.settings import settings_service
                strict = await settings_service.get_setting(session, "auto_kick_unauthorized_enabled", "false")
                stats = ({"enabled": False, "success": True, "skipped": 0}
                         if str(strict).lower() in ("true", "1", "yes", "on")
                         else await warranty_service.run_admin_invited_member_auto_kick(session))
                audit.update(stats)
                audit["_audit_skip"] = not (stats.get("kicked") or stats.get("failed"))
                if not stats.get("success", True) or stats.get("failed"):
                    audit.update(_audit_result="failure", _audit_error_code="partial_failure")
                if stats.get("enabled"):
                    logger.info(
                        "后台邀请过期踢人完成: scanned=%s kicked=%s skipped=%s failed=%s",
                        stats.get("scanned", 0), stats.get("kicked", 0),
                        stats.get("skipped", 0), stats.get("failed", 0),
                    )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"后台邀请过期踢人任务执行失败: {e}")

    async with audit_system_task(
        "system.member.standard_seat_reconcile", "system_task", target_type="team_member_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                stats = await warranty_service.reconcile_standard_seat_invites(session)
                audit.update(stats)
                audit["_audit_skip"] = not (
                    stats.get("reinvited") or stats.get("exhausted") or stats.get("failed") or stats.get("identity_pending")
                )
                if stats.get("identity_pending") and not stats.get("failed"):
                    audit.update(_audit_result="warning")
                if stats.get("failed"):
                    audit.update(_audit_result="failure", _audit_error_code="partial_failure")
                if stats.get("checked") or stats.get("reinvited") or stats.get("exhausted"):
                    logger.info(
                        "标准席位邀请核对完成: scanned=%s checked=%s present=%s reinvited=%s throttled=%s exhausted=%s skipped=%s failed=%s",
                        stats.get("scanned", 0), stats.get("checked", 0), stats.get("present", 0),
                        stats.get("reinvited", 0), stats.get("throttled", 0), stats.get("exhausted", 0),
                        stats.get("skipped", 0), stats.get("failed", 0),
                    )
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error(f"标准席位邀请核对任务执行失败: {e}")


@guarded_job
async def scheduled_seat_reservation_expiry():
    """Release order-reserved seats whose cards were never redeemed."""
    from app.services.seat_inventory import seat_inventory_service
    from app.services.json_delivery import json_delivery_service
    from app.services.agent_cdk import expire_generated_cdks
    from app.services.product_expiry import expire_unused_cards
    from app.services.warranty import warranty_service

    async with audit_system_task(
        "system.seat_reservation.expiry", "system_task", target_type="seat_reservation_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                stats = await seat_inventory_service.expire_unredeemed(session)
                json_stats = await json_delivery_service.expire_reservations(session)
                stats["json_scanned"] = json_stats.get("scanned", 0)
                stats["json_released"] = json_stats.get("released", 0)
                await session.rollback()
                stats["generated_cdks_expired"] = await expire_generated_cdks(session)
                stats["fixed_cards_expired"] = await expire_unused_cards(session)
                fixed_cleanup = await warranty_service.run_warranty_auto_kick(session, limit=100, fixed_only=True)
                stats["fixed_cards_cleaned"] = fixed_cleanup.get("destroyed", 0)
                stats["fixed_cleanup_failed"] = fixed_cleanup.get("failed", 0)
                if not fixed_cleanup.get("success"):
                    audit.update(_audit_result="failure", _audit_error_code="fixed_cleanup_failed")
                audit.update(stats)
                audit["_audit_skip"] = not (
                    stats.get("released") or stats.get("json_released")
                    or stats.get("generated_cdks_expired")
                    or stats.get("fixed_cards_expired")
                    or stats.get("fixed_cards_cleaned") or stats.get("fixed_cleanup_failed")
                )
        except Exception as exc:
            audit.update(_audit_result="error", _audit_error_code=type(exc).__name__)
            logger.error("订单席位预留到期释放失败: %s", exc)


@guarded_job
async def scheduled_audit_retention_cleanup():
    """每天按配置分批删除超过保留期的操作日志。"""
    from app.services.settings import settings_service

    async with audit_system_task(
        "system.audit.retention_cleanup", "system_task", target_type="operation_log_collection"
    ) as audit:
        try:
            async with AsyncSessionLocal() as session:
                raw_days = await settings_service.get_setting(
                    session,
                    "audit_retention_days",
                    str(settings.audit_retention_days or DEFAULT_AUDIT_RETENTION_DAYS),
                )
            retention_days = normalize_audit_retention_days(
                _safe_int(raw_days, DEFAULT_AUDIT_RETENTION_DAYS)
            )
            deleted = await audit_service.cleanup_retention(retention_days=retention_days)
            audit.update(retention_days=retention_days, deleted=deleted)
            logger.info("操作日志保留清理完成: retention_days=%s deleted=%s", retention_days, deleted)
        except Exception as e:
            audit.update(_audit_result="error", _audit_error_code=type(e).__name__)
            logger.error("操作日志保留清理失败: %s", e)


async def start_business_runtime():
    from app.services.task_recovery import recover_interrupted_tasks
    from app.services import redemption_queue
    from app.services.multi_account_warranty import multi_account_warranty_service
    recovered = await recover_interrupted_tasks()
    await redemption_queue.recover()
    await multi_account_warranty_service.recover()
    if any(recovered.values()):
        logger.warning("已标记服务重启前的中断任务: %s", recovered)
    await scoped_api.resume_pending_import_tasks()
    configure_audit_retention_job()
    configure_seat_reservation_expiry_job()
    configure_provisioning_engine_job()
    await configure_proactive_refresh_job_from_settings()
    configure_token_validity_job(1)
    await configure_periodic_team_sync_job_from_settings()
    await configure_warranty_auto_kick_job_from_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    应用生命周期管理
    启动时初始化数据库，关闭时释放资源
    """
    logger.info("系统正在启动，正在初始化数据库...")
    # 密钥缺失时只允许开发环境继续；生产环境应在部署前由清单阻断启动。
    if not settings.effective_session_secret_key or not settings.effective_encryption_key:
        logger.warning("未配置独立 Session/Encryption 密钥；生产环境必须通过 Secret 注入")
    # Bootstrap settings are intentionally kept separate from the general
    # application settings model.  Reading attributes from ``settings`` here
    # always returned an empty value and produced a false warning even when
    # SUPER_ADMIN_EMAIL/ADMIN_EMAIL was configured.
    if not account_service.bootstrap.email:
        logger.warning("未配置 SUPER_ADMIN_EMAIL/ADMIN_EMAIL，统一管理员初始化将跳过")
    if not settings.session_cookie_secure:
        logger.warning(
            "session_cookie_secure=False，生产环境（HTTPS）应将其设为 True，"
            "否则 Session Cookie 可能被明文传输。"
        )
    try:
        # 0. 仅在 sqlite 驱动时才尝试创建数据库目录；非文件型数据库（如 mysql/postgres）没有路径概念。
        if settings.database_url.startswith("sqlite"):
            db_file = settings.database_url.split("///")[-1]
            if db_file:
                Path(db_file).parent.mkdir(parents=True, exist_ok=True)

        # 1. 创建数据库表
        await init_db()
        
        # 2. 运行自动数据库迁移
        from app.db_migrations import run_auto_migration
        run_auto_migration()
        
        # 3. 保留旧管理员密码初始化，同时幂等初始化统一 Account。
        async with AsyncSessionLocal() as session:
            await auth_service.initialize_admin_password(session)
            await account_service.initialize_super_admin(session)

        # Candidates may validate the database, but cannot act on remote accounts
        # until the updater has committed and removed its maintenance marker.
        await audit_service.start_writer()
        app.state.business_ready = False
        app.state.business_failed = False
        activation = None
        if paused():
            activation = asyncio.create_task(activate_after_commit(start_business_runtime, app.state))
        else:
            await start_business_runtime()
            app.state.business_ready = True

        logger.info("数据库初始化完成")
    except Exception:
        logger.exception("数据库初始化失败，应用拒绝进入就绪状态")
        raise

    try:
        yield
    finally:
        if activation:
            activation.cancel()
            await asyncio.gather(activation, return_exceptions=True)

        # 关闭定时任务
        if scheduler.running:
            scheduler.shutdown(wait=False)

        # 启动恢复的导入任务和审计 writer 都必须在数据库连接关闭前收尾。
        await scoped_api.shutdown_import_tasks()
        from app.services.redemption_queue import shutdown as shutdown_redemption_queue
        await shutdown_redemption_queue()
        from app.services.multi_account_warranty import multi_account_warranty_service
        await multi_account_warranty_service.shutdown()
        from app.register import engine as register_engine, refresh as credential_refresh
        from app.services import account_operations, account_quota
        await register_engine.shutdown()
        await credential_refresh.shutdown()
        await account_operations.shutdown()
        await account_quota.shutdown()
        await audit_service.shutdown()

        # 关闭连接
        await close_db()
        logger.info("系统正在关闭，已释放数据库连接")


# 创建 FastAPI 应用实例
# 生产默认关闭交互式文档，避免公网暴露全部接口结构；需要时设置 ENABLE_API_DOCS=true。
_docs_enabled = bool(settings.enable_api_docs)
app = FastAPI(
    title="运营平台",
    description="账号管理、兑换分配与到期清退系统",
    version=__version__,
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

# 全局异常处理
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """ 处理 HTTP 异常：HTML 请求按访问端跳转到对应登录页。 """
    if exc.status_code in [401, 403]:
        # 检查是否是 HTML 请求
        accept = request.headers.get("accept", "")
        if "text/html" in accept and request.headers.get("x-workspace-data") != "1":
            # 首次登录强制改密期间仍然是有效会话；回到改密页，避免把业务权限拦截误显示成“已退出登录”。
            if (
                exc.status_code == 403
                and str(exc.detail) == "请先修改初始密码"
                and request.url.path.startswith("/admin")
                and request.url.path != "/admin/settings"
            ):
                return RedirectResponse(
                    url="/admin/settings#settings-password",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
            # 代理端跳代理登录，管理端跳管理员登录
            if request.url.path.startswith("/agent"):
                return RedirectResponse(url="/agent/login")
            return RedirectResponse(url="/admin/login")
    
    # 默认返回 JSON 响应（FastAPI 的默认行为）
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail}, headers=exc.headers,
    )

@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    """Return useful validation metadata without echoing request inputs."""
    safe_errors = []
    for error in exc.errors():
        safe_errors.append({
            key: value
            for key, value in error.items()
            if key not in {"input", "ctx"}
        })
    return JSONResponse(status_code=422, content={"detail": safe_errors})


# Audit/CSRF 先加入、SessionMiddleware 后加入：Starlette 后加入的中间件
# 位于外层，使两者都能读取签名 Session。CSRF 先于 Audit 拒绝非法请求。
app.add_middleware(AuditMiddleware)
app.add_middleware(ConsoleNavigationMiddleware)
app.add_middleware(
    CSRFMiddleware,
    cookie_secure=settings.session_cookie_secure,
)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.effective_session_secret_key,
    session_cookie="session",
    max_age=14 * 24 * 60 * 60,  # 14 天
    same_site="lax",
    https_only=settings.session_cookie_secure,
)
app.add_middleware(
    SecurityHeadersMiddleware,
    enable_hsts=settings.session_cookie_secure,
)
app.add_middleware(DeploymentGateMiddleware)

# 配置静态文件
# Compress only public assets; authenticated responses and event streams keep
# their original transport and are never buffered by this middleware.
app.mount("/static", GZipMiddleware(StaticFiles(directory=str(APP_DIR / "static")),
                                   minimum_size=1024, compresslevel=5), name="static")

# 配置模板引擎
templates = ConsoleTemplates(directory=str(APP_DIR / "templates"))

# 添加模板过滤器
def format_datetime(dt):
    """格式化日期时间"""
    if not dt:
        return "-"
    if isinstance(dt, str):
        try:
            # 兼容包含时区信息的字符串
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except:
            return dt
    
    # 统一转换为北京时间显示 (如果它是 aware datetime)
    import pytz
    from app.config import settings
    if dt.tzinfo is None:
        # 如果是 naive datetime，假设它是本地时区（CST）的时间
        pass
    else:
        # 如果是 aware datetime，转换为目标时区
        tz = pytz.timezone(settings.timezone)
        dt = dt.astimezone(tz)
        
    return dt.strftime("%Y-%m-%d %H:%M:%S")

def escape_js(value):
    """转义字符串用于嵌入到 HTML 内 <script> 块中的 JS 字面量。

    直接使用 json.dumps 以同时处理：
    - 反斜杠 / 引号 / 控制字符
    - </script> 造成的标签提前闭合（ensure_ascii=True 会把 / 之前的字符转义，
      再额外把 `<` 和 `>` 转为 unicode 转义，避免 HTML 解析器先于 JS 触发）
    - U+2028 / U+2029 等 JS 行终止符
    """
    import json
    if value is None:
        value = ""
    encoded = json.dumps(str(value), ensure_ascii=True)
    return (
        encoded
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

templates.env.filters["format_datetime"] = format_datetime
templates.env.filters["escape_js"] = escape_js

# 版本号在所有模板中可用，无需在每个 TemplateResponse 里手动传
templates.env.globals["app_version"] = __version__
templates.env.globals["asset_version"] = __version__
from app.services.customer_confirmation import WARRANTY_NOTICE
templates.env.globals["warranty_notice"] = WARRANTY_NOTICE

# 配置日志
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)
from app.utils.access_log import install as _protect_access_logs
_protect_access_logs()

# 注册路由
app.include_router(console.router)
app.include_router(user.router)  # 用户路由(根路径)
app.include_router(redeem.router)
from app.routes import register_routes as _register_ext
app.include_router(_register_ext.router)
app.include_router(warranty.router)
app.include_router(auth.router)
app.include_router(agent_auth.router)
app.include_router(distribution_announcements.router)
from app.routes import commerce_v3 as commerce_v3_routes
app.include_router(commerce_v3_routes.router)
app.include_router(admin.router)

app.include_router(api.router)
app.include_router(operation_logs.router)
app.include_router(epay.agent_router)
app.include_router(epay.public_router)
app.include_router(epay.admin_router)
from app.routes import system_update
app.include_router(system_update.router)


async def _admin_login_page(request: Request):
    """管理员登录页面（/admin/login 与 /login 共用）。"""
    ui_theme = "ocean"
    ui_style = "cartoon"
    site_name = "运营平台"
    site_logo = "/static/brand/black-cat-logo.png"
    turnstile_enabled = False
    turnstile_site_key = ""
    try:
        from app.services.settings import settings_service, DEFAULT_UI_THEME, DEFAULT_UI_STYLE
        async with AsyncSessionLocal() as db:
            ui_theme = settings_service.normalize_ui_theme(
                await settings_service.get_setting(db, "ui_theme", DEFAULT_UI_THEME)
            )
            ui_style = settings_service.normalize_ui_style(
                await settings_service.get_setting(db, "ui_style", DEFAULT_UI_STYLE)
            )
            site_name = await settings_service.get_setting(db, "site_name", site_name) or site_name
            site_logo = await settings_service.get_setting(db, "site_logo", "/static/brand/black-cat-logo.png") or "/static/brand/black-cat-logo.png"
            from app.services.turnstile import turnstile_service
            turnstile = await turnstile_service.get_public_config(db)
            turnstile_enabled = turnstile["enabled"]
            turnstile_site_key = turnstile["site_key"]
    except Exception:
        ui_theme = "ocean"
        ui_style = "cartoon"
    return templates.TemplateResponse(
        request,
        "auth/login.html",
        {
            "request": request,
            "user": None,
            "ui_theme": ui_theme,
            "ui_style": ui_style,
            "site_name": site_name,
            "site_logo": site_logo,
            "app_version": __version__,
            "turnstile_enabled": turnstile_enabled,
            "turnstile_site_key": turnstile_site_key,
        }
    )


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    """管理员登录页面（独立入口）。"""
    return await _admin_login_page(request)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """兼容旧入口：统一跳转到 /admin/login。"""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/admin/login", status_code=301)


@app.get("/health")
async def health_check():
    """进程存活检查；不替代数据库就绪检查。"""
    return {"status": "healthy"}


@app.get("/ready")
async def readiness_check():
    """验证数据库可读且关键代理平台迁移已经完成。"""
    from sqlalchemy import text

    try:
        if getattr(app.state, "business_failed", False):
            raise RuntimeError("Business runtime activation failed")
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
            if settings.database_url.startswith("sqlite"):
                account_columns = {
                    str(row[1])
                    for row in (await session.execute(text("PRAGMA table_info(accounts)"))).all()
                }
                if "must_change_password" not in account_columns:
                    raise RuntimeError("accounts schema is outdated")
                task_table = (await session.execute(text(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='team_import_tasks'"
                ))).scalar_one_or_none()
                if not task_table:
                    raise RuntimeError("team import task schema is missing")
                task_columns = {
                    str(row[1])
                    for row in (
                        await session.execute(
                            text("PRAGMA table_info(team_import_tasks)")
                        )
                    ).all()
                }
                if "request_payload_encrypted" not in task_columns:
                    raise RuntimeError("team import task schema is outdated")
        return {"status": "ready"}
    except Exception:
        logger.exception("数据库就绪检查失败")
        return JSONResponse(status_code=503, content={"status": "not_ready"})


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """ favicon.ico 路由 """
    return FileResponse(APP_DIR / "static" / "favicon.png")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.debug and __package__ not in {None, ""}
    )
