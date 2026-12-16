"""注册任务执行器：调度 tick → 拾取/租约任务 → 浏览器注册 → 账号库入库。

- 每个 job 独立 asyncio 任务，全局并发受 runtime-config concurrency 限制
- 强验证与中断转人工核对，网络异常在次数上限内重试
- 任务阶段、短时验证码与凭据完整性分别记录
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid

from app.register.browser import BrowserEngine, BrowserError
from app.register.config import select_proxy, sms_config_dict
from app.register.service import EngineDb
from app.register.credentials import oauth_complete
from app.database import AsyncSessionLocal
from app.services.production_config import load_config, ProductionConfig
from app.services.encryption import encryption_service
from app.register import fingerprint as fp_lib

logger = logging.getLogger(__name__)

RUNNING: dict[int, asyncio.Task] = {}


def _owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class _JobEvents:
    def __init__(self, db, job_id):
        self.db, self.job_id, self.pending = db, job_id, None

    def __call__(self, message, level="INFO", stage="register", status="processing"):
        previous = self.pending
        if str(message).startswith("指纹:"):
            level = "DEBUG"
        async def write():
            if previous:
                try:
                    await previous
                except Exception:
                    logger.warning("previous task event write failed job=%s", self.job_id)
            await self.db.add_event(self.job_id, level, stage, status, message)
        self.pending = asyncio.create_task(write())

    async def flush(self):
        if self.pending:
            await asyncio.shield(self.pending)


async def _run_job(job: dict) -> None:
    job_id = job["job_id"]
    db = EngineDb(owner=job.get("lease_owner"))
    events = _JobEvents(db, job_id)
    worker = asyncio.current_task()
    async def watch_lease():
        while True:
            await asyncio.sleep(30)
            if not await db.heartbeat(job_id):
                worker.cancel()
                return
    heartbeat = asyncio.create_task(watch_lease())
    retry_delay = 60
    account_id = None
    async def pause_batch(reason, force=False):
        """记录失败原因到批次，但不再暂停批次（全自动运行）。

        原先单个任务转人工就会把整批设为 paused，之后 pick_queued_jobs 只派发
        active 批次，导致剩余任务全部停住、必须人工恢复。现在只写 pause_reason
        供排查，批次保持 active 继续跑。
        """
        if not job.get("execution_batch_id"):
            return
        from app.models import ProvisioningBatch
        from sqlalchemy import update
        from app.register.service import _clean_message
        from app.utils.redaction import redact
        reason = f"任务 #{job_id}：" + str(redact(_clean_message(reason)))[:220]
        async with AsyncSessionLocal() as session:
            await session.execute(update(ProvisioningBatch)
                .where(ProvisioningBatch.id == job["execution_batch_id"])
                .values(pause_reason=reason))
            await session.commit()
    async def continue_workspace(existing_account_id, cfg):
        from app.register.join import start_join
        await db.mark_job_stage(job_id, "workspace")
        await db.add_event(job_id, "INFO", "workspace", "processing", "自动核验工作区及对应席位")
        result = await asyncio.wait_for(start_join([existing_account_id], job["seat_type"], config=cfg,
            event=lambda _account_id, message: events(message, stage="workspace")), timeout=650)
        await events.flush()
        if result.get("success"):
            await db.complete_job(job_id, account_id=existing_account_id,
                                  asset_id=result["details"][0].get("asset_id"))
            await db.add_event(job_id, "INFO", "completed", "completed", "成品已生成并入库")
        elif result.get("waiting"):
            await db.defer_workspace(job_id, job["seat_type"])
            message = "等待高级席位" if job["seat_type"] == "premium" else "等待标准席位"
            await db.add_event(job_id, "INFO", "workspace", "waiting_seat", message + "，60 秒后自动核验")
        else:
            detail = (result.get("details") or [{}])[0]
            await db.fail_job(job_id, retryable=False, error_code="WORKSPACE_PENDING",
                error_message=detail.get("result") or "账号保留，工作区或席位尚未确认")
            await pause_batch("工作区或席位尚未核验通过；详情见该账号任务日志")
    try:
        await db.add_event(job_id, "INFO", "register", "processing", "任务开始执行")
        await db.mark_job_stage(job_id, "register")

        # 每次任务启动都读取最新生产配置：修改接码平台/国家/并发等配置立即生效，
        # 不再使用创建批次时的快照。
        async with AsyncSessionLocal() as _cfg_db:
            cfg, _raw = await load_config(_cfg_db)
        retry_delay = cfg.retry_delay
        if job.get("goal", "authorize") in {"register", "authorize", "deliver"}:
            from sqlalchemy import select
            from app.register.models import RegisteredAccount
            async with AsyncSessionLocal() as session:
                existing = await session.scalar(select(RegisteredAccount).where(
                    RegisteredAccount.source_job_id == job_id))
                complete = existing and oauth_complete({key: getattr(existing, key) for key in
                    ("oauth_status", "refresh_token", "oauth_access_token", "id_token")})
                existing_id = existing.id if existing else None
                existing_asset_id = existing.asset_id if existing else None
            if existing_asset_id or existing_id and job.get("goal") == "register":
                account_id = existing_id
                await db.complete_job(job_id, account_id=account_id, asset_id=existing_asset_id)
                return
            if complete:
                account_id = existing_id
                if job.get("goal") == "deliver":
                    await continue_workspace(account_id, cfg)
                else:
                    await db.complete_job(job_id, account_id=account_id)
                return
            if existing_id:
                # A saved account is never registered a second time, including if
                # its authorization changed while waiting for a workspace seat.
                from app.register.join import start_add_phone
                account_id = existing_id
                await db.mark_job_stage(job_id, "oauth")
                authorized = await start_add_phone([account_id], config=cfg,
                    event=lambda _account_id, message: events(message, stage="oauth"))
                await events.flush()
                if authorized.get("success"):
                    if job.get("goal") == "deliver":
                        await continue_workspace(account_id, cfg)
                    else:
                        await db.complete_job(job_id, account_id=account_id)
                        await db.add_event(job_id, "INFO", "completed", "completed", "RT 已保存，授权完成")
                else:
                    detail = (authorized.get("details") or [{}])[0]
                    await db.fail_job(job_id, retryable=True, error_code="OAUTH_PENDING",
                        error_message=detail.get("result") or "已有账号等待补授权，原账号保留",
                        retry_delay_seconds=retry_delay)
                return
        from app.services.runtime_proxy import resolve_proxy
        proxy = await resolve_proxy(cfg, job["email"], event=events)
        fp = fp_lib.generate_fingerprint()

        engine = BrowserEngine(proxy=proxy, fingerprint=fp, event=events,
                               email_timeout=cfg.email_timeout,
                               otp_sink=lambda code: db.record_email_otp(job_id, code),
                               debug_dir="/app/data/register_debug")
        password = fp_lib_rand_password()
        sms_ctrl = None
        sms_cfg = sms_config_dict(cfg, proxy=proxy)
        if sms_cfg:
            from app.register.sms_provider import PhoneCallbackController
            from app.services.provisioning_batches import SmsBudget
            budget=SmsBudget(job) if job.get("execution_batch_id") else None
            sms_ctrl = PhoneCallbackController(
                cfg.sms_platform, sms_cfg,
                service=sms_cfg["sms_service"], country=sms_cfg["sms_country"],
                log_fn=lambda m: logger.info(m),
                before_rent=(lambda:budget.call(budget.reserve,cfg.sms_max_price)) if budget else None,
                after_rent=(lambda activation:budget.call(budget.update,"held",activation.activation_id)) if budget else None,
                settlement=(lambda state:budget.call(budget.update,state)) if budget else None,
            )

        from app.register.mail_url import URLMailboxProvider
        mail_provider = URLMailboxProvider(job["email"], job["verification_url"])

        await db.mark_job_stage(job_id, "verify")
        # 注册阶段固定不做浏览器 OAuth（authorize=False），
        # OAuth 授权统一由下方的 HTTP 协议流完成。
        tokens = await asyncio.wait_for(engine.register(
            job["email"], password,
            mail_provider=mail_provider, sms_controller=sms_ctrl,
            timeout=600, authorize=False,
        ), timeout=900)

        await events.flush()

        # 如果 goal 不是纯注册，用 HTTP 协议流完成 Codex OAuth + 手机验证
        if job.get("goal") != "register":
            await db.mark_job_stage(job_id, "oauth")
            await db.add_event(job_id, "INFO", "oauth", "processing", "开始 HTTP 协议 OAuth 授权（接码换 RT）")
            from app.register.protocol_oauth import run_protocol_oauth
            # 传入注册时生成的密码，协议流走密码登录路径（不依赖邮箱 OTP）。
            # 必须有硬超时：add_phone_handler 在授权步骤异常时会在
            # 国家/供应商之间无限循环重复租号，会持续消耗接码额度。
            try:
                oauth_result = await asyncio.wait_for(
                    run_protocol_oauth(
                        email=job["email"],
                        password=password,
                        verification_url=job.get("verification_url") or "",
                        cfg=cfg,
                        proxy=proxy,
                        event=events,
                        prefer_email_otp=False,
                    ),
                    timeout=420,
                )
            except asyncio.TimeoutError:
                oauth_result = {
                    "oauth_status": "pending",
                    "oauth_error": "协议 OAuth 超时（420s），已中止接码重试",
                    "sms_verified": "failed",
                }
            tokens.update(oauth_result)
            if tokens.get("refresh_token"):
                await db.add_event(job_id, "INFO", "oauth", "processing", "RT 已取得，协议 OAuth 完成")
            else:
                await db.add_event(job_id, "WARN", "oauth", "processing",
                    f"RT 未取得：{tokens.get('oauth_error', 'OAuth 尚未完成')}")

        await db.add_event(job_id, "INFO", "export", "processing", "写入账号库")
        await db.mark_job_stage(job_id, "export")
        account_id = await db.save_account(job_id, job["mailbox_id"], tokens,
                                           verification_url=job.get("verification_url") or "",goal=job.get("goal","authorize"))
        await db.add_event(job_id, "INFO", "persist", "processing", f"账号已入库 (id={account_id})")
        if job.get("goal")=="register":
            await db.add_event(job_id,"INFO","completed","completed","账号注册完成，后续操作可在工作台继续")
        elif oauth_complete(tokens) and job.get("goal")=="deliver":
            await continue_workspace(account_id, cfg)
        elif oauth_complete(tokens):
            await db.add_event(job_id, "INFO", "completed", "completed", "RT 已保存，注册与授权完成")
        else:
            # 账号已入库但未取得 RT：走可重试失败，引擎会自动再跑补授权，
            # 重试时会走“已注册则只登录”分支，不会重复注册该邮箱。
            oauth_error = tokens.get("oauth_error") or "OAuth 未完成，等待自动重试补授权"
            await db.add_event(job_id, "WARN", "oauth", "processing",
                               f"账号已保存但未取得 RT，将自动重试补授权：{oauth_error}")
            await db.fail_job(job_id, retryable=True, error_code="OAUTH_PENDING",
                              error_message=oauth_error,
                              retry_delay_seconds=retry_delay)
            await pause_batch(oauth_error)
    except asyncio.CancelledError:
        await db.fail_job(job_id, retryable=False, error_code="INTERRUPTED", error_message="任务已暂停或中断",
                          release_mailbox=not bool(account_id), mailbox_id=job["mailbox_id"])
        raise
    except BrowserError as e:
        await db.add_event(job_id, "ERROR", "register", "failed", f"{e.code}: {e}")
        release = e.code == "CAPTCHA_REQUIRED"
        retryable = e.code in ("TIMEOUT", "NETWORK", "HOME_UNAVAILABLE") and job["attempt_count"] < job["max_attempts"]
        await db.fail_job(
            job_id, retryable=retryable, error_code=e.code, error_message=str(e),
            retry_delay_seconds=retry_delay, release_mailbox=release or (not retryable),
            mailbox_id=job["mailbox_id"],
        )
        if not retryable:
            await pause_batch(f"{e.code}: {e}",force=e.code=="SMS_BUDGET")
    except Exception as e:  # noqa: BLE001 - 兜底记录
        logger.exception("job %s unexpected error", job_id)
        await db.add_event(job_id, "ERROR", "register", "failed", f"异常: {e}")
        retryable = not account_id and job["attempt_count"] < job["max_attempts"]
        await db.fail_job(
            job_id, retryable=retryable, error_code="WORKSPACE_PENDING" if account_id else "UNEXPECTED", error_message=str(e)[:400],
            retry_delay_seconds=retry_delay, release_mailbox=not retryable and not account_id, mailbox_id=job["mailbox_id"],
        )
        if not retryable:
            await pause_batch(str(e) or "任务重试次数已用完，请检查任务日志")
    finally:
        try:
            await events.flush()
        except (Exception, asyncio.CancelledError):
            logger.warning("task event flush failed job=%s", job_id)
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        if RUNNING.get(job_id) is asyncio.current_task():
            RUNNING.pop(job_id, None)


def fp_lib_rand_password() -> str:
    import secrets
    chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%^&*"
    return "".join(secrets.choice(chars) for _ in range(16))


async def tick() -> None:
    """调度器每 15s 调用：拾取任务并启动 worker（受并发限制）。"""
    async with AsyncSessionLocal() as cfg_db:
        try:
            cfg, _ = await load_config(cfg_db)
        except Exception as e:
            logger.warning("engine tick: 读取配置失败: %s", e)
            return
    if (cfg.executor or "unconfigured") != "browser":
        return
    free = 20 - len(RUNNING)
    if free <= 0:
        return
    db = EngineDb()
    jobs = await db.pick_queued_jobs(limit=free)
    for job in jobs:
        if job["job_id"] in RUNNING:
            continue
        owner = _owner() + ":" + uuid.uuid4().hex
        if await db.lease_job(job["job_id"], owner,legacy_limit=cfg.concurrency):
            job["attempt_count"] += 1
            job["lease_owner"] = owner
            task = asyncio.create_task(_run_job(job), name=f"provisioning-{job['job_id']}")
            RUNNING[job["job_id"]] = task


async def cancel_local_job(job_id: int):
    task = RUNNING.get(job_id)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def shutdown():
    tasks = list(RUNNING.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    RUNNING.clear()
