"""Durable, bounded administrative batches with per-item outcomes."""
import asyncio
import hashlib
import json
import logging
import secrets
import re
from datetime import datetime, timedelta

from sqlalchemy import select, update, func
from sqlalchemy.exc import IntegrityError

from app.database import AsyncSessionLocal
from app.register.models import AccountOperation, RegisteredAccount
from app.utils.time_utils import get_now, to_app_timezone_iso

logger = logging.getLogger(__name__)
RUNNING: dict[int, asyncio.Task] = {}
# 记录每个在跑批次所属通道，供 tick() 按通道统计并发。
RUNNING_LANE: dict[int, str] = {}


# 加入工作区与测活走各自独立的通道，不再和补授权/成品核验共享同一批名额。
# shared 通道保留原有的 2 批次上限（由 account_op_concurrency 控制）；
# join / liveness 通道几乎不设批次上限，并发由各自批内账号数决定。
LANE_SHARED = "shared"
LANE_JOIN = "join"
LANE_LIVENESS = "liveness"
_LANE_OPERATIONS = {"join": LANE_JOIN, "liveness": LANE_LIVENESS,
                    "add_phone": LANE_SHARED, "verify_asset": LANE_SHARED}


def lane_of(operation: str) -> str:
    return _LANE_OPERATIONS.get(operation, LANE_SHARED)


def _view(job):
    outcomes = json.loads(job.results_json or "[]")
    from app.register.service import _clean_message
    def message(value):
        return _clean_message(value)
    events=json.loads(job.events_json or "[]")
    for row in outcomes:
        row["message"]=message(row.get("message"))
    for row in events:
        row["message"]=message(row.get("message"))
    started = job.started_at
    estimated = False
    if started is None and events:
        try:
            started = datetime.fromisoformat(events[0].get("time", ""))
            estimated = True
        except (ValueError, TypeError):
            pass
    return {"job_id": job.operation_uuid, "operation": job.operation, "status": job.status,
            "events": events,
            "total": job.total, "completed": job.cursor,
            "success_count": sum(bool(item.get("success")) for item in outcomes),
            "failed_count": sum(not item.get("success") for item in outcomes),
            "results": outcomes, "error": message(job.error_message) if job.error_message else None,
            "created_at": to_app_timezone_iso(job.created_at),
            "started_at": to_app_timezone_iso(started), "timing_estimated": estimated,
            "finished_at": to_app_timezone_iso(job.finished_at)}


async def create(operation: str, account_ids: list[int], *, actor_id: int, idempotency_key: str,
                 workspace_type: str = "", pool_ids: list[int] | None = None,
                 team_ids: list[int] | None = None):
    ids = list(dict.fromkeys(account_ids))
    if operation not in {"join", "add_phone", "verify_asset", "liveness"} or not 1 <= len(ids) <= 500:
        raise ValueError("任务类型或数量不正确（单批最多 500 个账号）")
    if operation == "join" and workspace_type not in {"standard", "premium"}:
        raise ValueError("请选择标准或高级席位")
    if not idempotency_key or len(idempotency_key) > 128:
        raise ValueError("缺少或无效的请求标识")
    pools: list[int] = []
    if pool_ids:
        pools = list(dict.fromkeys(int(value) for value in pool_ids if str(value).isdigit() or isinstance(value, int)))
        if operation != "join":
            raise ValueError("只有加入工作区才能指定目标工作区")
        if len(pools) > 50:
            raise ValueError("一次最多指定 50 个目标工作区")
    teams: list[int] = []
    if team_ids:
        teams = list(dict.fromkeys(int(value) for value in team_ids if str(value).isdigit() or isinstance(value, int)))
        if operation != "join":
            raise ValueError("只有加入工作区才能指定目标工作区")
        if len(teams) > 50:
            raise ValueError("一次最多指定 50 个目标工作区")
    payload = json.dumps({"account_ids": ids, "workspace_type": workspace_type,
                          "pool_ids": pools, "team_ids": teams}, sort_keys=True)
    fingerprint = hashlib.sha256((operation + payload).encode()).hexdigest()
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(AccountOperation).where(AccountOperation.created_by == actor_id,
            AccountOperation.idempotency_key == idempotency_key))
        if job is None:
            from app.models import CredentialAsset
            model=CredentialAsset if operation=="verify_asset" else RegisteredAccount
            existing = set((await db.scalars(select(model.id).where(model.id.in_(ids)))).all())
            if existing != set(ids):
                raise ValueError("部分账号不存在，请刷新后选择")
            job = AccountOperation(operation_uuid=secrets.token_hex(16), operation=operation, payload_json=payload,
                status="pending", total=len(ids), created_by=actor_id, idempotency_key=idempotency_key,
                request_fingerprint=fingerprint, results_json="[]", cursor=0)
            db.add(job)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                job = await db.scalar(select(AccountOperation).where(AccountOperation.created_by == actor_id,
                    AccountOperation.idempotency_key == idempotency_key))
                if job is None:
                    raise
        if job.request_fingerprint != fingerprint:
            raise ValueError("同一个请求标识不能用于不同任务")
        return _view(job)


async def status(job_uuid: str):
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(AccountOperation).where(AccountOperation.operation_uuid == job_uuid))
        return _view(job) if job else None


async def recent():
    async with AsyncSessionLocal() as db:
        jobs = (await db.scalars(select(AccountOperation).order_by(AccountOperation.id.desc()).limit(20))).all()
        return [{key: value for key, value in _view(job).items() if key != "results"} for job in jobs]


async def cancel(job_uuid: str):
    async with AsyncSessionLocal() as db:
        job = await db.scalar(select(AccountOperation).where(AccountOperation.operation_uuid == job_uuid))
        if job is None:
            raise ValueError("任务不存在")
        if job.status in {"pending", "waiting_seat"}:
            job.status = "cancelled"
            job.finished_at = get_now()
            job.run_token = None
            job.lease_expires_at = None
        elif job.status == "running":
            job.status = "cancelling"
        await db.commit()
        return _view(job)


async def _worker(job_id: int):
    owner = secrets.token_hex(16)
    pending_event = None
    _tasks = []
    stop_new = asyncio.Event()
    no_seats = False
    def emit(account_id, message, level="INFO", *, final=False):
        nonlocal pending_event
        from app.register.service import _clean_message
        from app.utils.redaction import redact
        if str(message).startswith("指纹:"):
            return
        previous = pending_event
        async def write():
            if previous:
                await previous
            async with AsyncSessionLocal() as db:
                job = await db.scalar(select(AccountOperation).where(AccountOperation.id == job_id,
                    AccountOperation.run_token == owner, AccountOperation.status.in_(("running", "cancelling"))))
                if job:
                    entries = json.loads(job.events_json or "[]")
                    clean_message = _clean_message(message)
                    if final and entries and entries[-1].get("account_id") == account_id and entries[-1].get("message") == clean_message:
                        entries[-1]["level"] = level
                    else:
                        entries.append({"id":(entries[-1].get("id", len(entries)) if entries else 0)+1,
                                    "time":get_now().isoformat(timespec="seconds"), "account_id":account_id,
                                    "level":level,
                                    "message":clean_message})
                    job.events_json = json.dumps(entries, ensure_ascii=False)
                    await db.commit()
        pending_event = asyncio.create_task(write())
    try:
        async with AsyncSessionLocal() as db:
            claimed = await db.execute(update(AccountOperation).where(AccountOperation.id == job_id, AccountOperation.status == "pending")
                .values(status="running", run_token=owner, started_at=func.coalesce(AccountOperation.started_at, get_now()),
                        error_message=None, lease_expires_at=get_now() + timedelta(minutes=15)))
            await db.commit()
            if claimed.rowcount != 1:
                return
            job = await db.get(AccountOperation, job_id)
            payload = json.loads(job.payload_json)
            operation = job.operation
            finished_ids = {item["id"] for item in json.loads(job.results_json or "[]")}
        from app.register import join
        try:
            from app.services.production_config import load_config
            async with AsyncSessionLocal() as cfg_db:
                cfg, _ = await load_config(cfg_db)
            if operation == "join":
                _worker_concurrency = max(1, min(200, int(getattr(cfg, "join_concurrency", None) or _JOIN_WORKER_CONCURRENCY)))
            elif operation == "liveness":
                _worker_concurrency = max(1, min(500, int(getattr(cfg, "liveness_concurrency", None) or _LIVENESS_WORKER_CONCURRENCY)))
            else:
                _worker_concurrency = max(1, min(10, int(getattr(cfg, "add_phone_concurrency", None) or _WORKER_CONCURRENCY)))
        except Exception:
            _worker_concurrency = _LANE_DEFAULT_WORKERS.get(operation, _WORKER_CONCURRENCY)
        _accounts = [aid for aid in payload["account_ids"] if aid not in finished_ids]
        _sem = asyncio.Semaphore(_worker_concurrency)

        async def _run_one(account_id: int):
            """Run one account under the concurrency semaphore.

            Returns None when the batch must stop (job cancelled / released),
            {"waiting": ...} for a seat-waiting join, otherwise the outcome dict.
            """
            async with _sem:
                if stop_new.is_set():
                    return None
                async with AsyncSessionLocal() as db:
                    job = await db.get(AccountOperation, job_id)
                    if job.run_token != owner or job.status not in {"running", "cancelling"}:
                        return None
                    if job.status == "cancelling":
                        stop_new.set()
                        return None
                    job.lease_expires_at = get_now() + timedelta(minutes=15)
                    await db.commit()
                try:
                    if operation == "verify_asset":
                        from app.services.asset_readiness import verify_assets
                        call = verify_assets([account_id], event=emit)
                    elif operation == "liveness":
                        from app.services.account_liveness import check_liveness
                        call = check_liveness([account_id], event=emit)
                    elif operation == "join":
                        call = join.start_join([account_id], payload["workspace_type"], event=emit,
                                               pool_ids=payload.get("pool_ids") or None,
                                               team_ids=payload.get("team_ids") or None)
                    else:
                        call = join.start_add_phone([account_id], event=emit)
                    result = await asyncio.wait_for(call, timeout=720)
                    if pending_event:
                        await asyncio.shield(pending_event)
                    detail = (result.get("details") or [{}])[0]
                    if operation == "join" and (result.get("waiting") or detail.get("waiting")):
                        stop_new.set()
                        waiting_message = detail.get("result") or ("等待高级席位" if payload.get("workspace_type") == "premium" else "等待标准席位")
                        emit(account_id, waiting_message, "INFO", final=True)
                        if pending_event:
                            await asyncio.shield(pending_event)
                        return {"waiting": True, "message": waiting_message, "account_id": account_id}
                    return {"outcome": {"id": account_id, "success": bool(result.get("success")),
                                        "message": detail.get("result") or result.get("error") or ("处理完成" if result.get("success") else "未完成，需核对")}}
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("account operation failed job=%s account=%s type=%s", job_id, account_id, type(exc).__name__)
                    return {"outcome": {"id": account_id, "success": False, "message": "处理未完成，请核对上游状态后再试"}}

        _tasks = [asyncio.create_task(_run_one(aid)) for aid in _accounts]
        for _fut in asyncio.as_completed(_tasks):
            _item = await _fut
            if _item is None:
                continue
            if _item.get("waiting"):
                no_seats = True
                async with AsyncSessionLocal() as db:
                    current = await db.get(AccountOperation, job_id)
                    if current.run_token == owner:
                        current.error_message = "没有可用席位，已停止重试，待恢复产能后重新发起加入"
                        _waiting_aid = _item.get("account_id")
                        if _waiting_aid:
                            _acc = await db.get(RegisteredAccount, _waiting_aid)
                            if _acc and not _acc.asset_id and _acc.join_status == "waiting_seat":
                                _acc.join_status = "none"
                        await db.commit()
                _outcome = {"id": _item["account_id"], "success": False,
                            "message": "没有可用席位，未完成加入，已恢复账号状态"}
            else:
                _outcome = _item["outcome"]
            emit(_outcome["id"], _outcome["message"], "INFO" if _outcome["success"] else "ERROR", final=True)
            if pending_event:
                await asyncio.shield(pending_event)
            async with AsyncSessionLocal() as db:
                job = await db.get(AccountOperation, job_id)
                if job.run_token != owner:
                    stop_new.set()
                    continue
                outcomes = json.loads(job.results_json or "[]")
                outcomes.append(_outcome)
                job.results_json = json.dumps(outcomes, ensure_ascii=False)
                job.cursor = len(outcomes)
                await db.commit()
        async with AsyncSessionLocal() as db:
            job = await db.get(AccountOperation, job_id)
            if job.run_token == owner:
                outcomes = json.loads(job.results_json)
                job.status = ("cancelled" if job.status == "cancelling" else "failed" if no_seats
                              else "completed" if all(item["success"] for item in outcomes) else "partial_failed")
                job.finished_at = get_now()
                job.run_token = None
                job.lease_expires_at = None
                await db.commit()
    except asyncio.CancelledError:
        stop_new.set()
        for task in _tasks:
            task.cancel()
        await asyncio.gather(*_tasks, return_exceptions=True)
        async with AsyncSessionLocal() as db:
            await db.execute(update(AccountOperation).where(AccountOperation.id == job_id, AccountOperation.run_token == owner)
                .values(status="failed", error_message="服务退出，已完成记录保留；请核对未完成账号", run_token=None,
                        lease_expires_at=None, finished_at=get_now()))
            await db.commit()
        raise
    except Exception as exc:
        logger.error("account batch failed job=%s type=%s", job_id, type(exc).__name__)
        async with AsyncSessionLocal() as db:
            await db.execute(update(AccountOperation).where(AccountOperation.id == job_id, AccountOperation.run_token == owner)
                .values(status="failed", error_message="任务中断，请核对未完成账号", run_token=None, lease_expires_at=None, finished_at=get_now()))
            await db.commit()
    finally:
        if any(not task.done() for task in _tasks):
            stop_new.set()
            for task in _tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*_tasks, return_exceptions=True)
        if pending_event:
            try:
                await asyncio.shield(pending_event)
            except (Exception, asyncio.CancelledError):
                logger.warning("operation event flush failed job=%s", job_id)
        if RUNNING.get(job_id) is asyncio.current_task():
            RUNNING.pop(job_id, None)
            RUNNING_LANE.pop(job_id, None)


# Maximum concurrent account-operations tasks (join/add_phone/liveness run in parallel;
# registration engine has its own separate concurrency limit).
_MAX_CONCURRENT_OPS = 3
_SHARED_MAX_CONCURRENT_OPS = _MAX_CONCURRENT_OPS

# Accounts processed in parallel within one operation batch.
_WORKER_CONCURRENCY = 5
_JOIN_WORKER_CONCURRENCY = 10
_LIVENESS_WORKER_CONCURRENCY = 30
_LANE_DEFAULT_WORKERS = {"join": _JOIN_WORKER_CONCURRENCY, "liveness": _LIVENESS_WORKER_CONCURRENCY}

# join / liveness 通道没有固定批次名额：把上限设得足够高，使等待中的批次能立即启动，
# 真正的节流交给批内账号并发（join_concurrency / liveness_concurrency）。
_LANE_BATCH_LIMIT = {"join": 1000, "liveness": 4000}


def _running_by_lane():
    counts = {LANE_SHARED: 0, LANE_JOIN: 0, LANE_LIVENESS: 0}
    for jid in RUNNING:
        counts[RUNNING_LANE.get(jid, LANE_SHARED)] += 1
    return counts


async def tick():
    # Clean up finished tasks first.
    for jid in list(RUNNING):
        t = RUNNING[jid]
        if t.done():
            RUNNING.pop(jid, None)
            RUNNING_LANE.pop(jid, None)

    # Recover stale leases and reset stuck states.
    async with AsyncSessionLocal() as db:
        await db.execute(update(AccountOperation).where(AccountOperation.status.in_(("running", "cancelling")),
            (AccountOperation.lease_expires_at.is_(None)) | (AccountOperation.lease_expires_at < get_now()))
            .values(status="failed", error_message="旧执行任务中断，已完成结果保留，请人工核对", run_token=None, finished_at=get_now()))
        # A running join owns its account; periodic ticks must not overwrite it.
        # Startup recovery reconciles interrupted joins separately.
        await db.execute(update(AccountOperation).where(AccountOperation.status == "waiting_seat",
            (AccountOperation.lease_expires_at.is_(None)) | (AccountOperation.lease_expires_at <= get_now()))
            .values(status="failed", run_token=None, lease_expires_at=None, finished_at=get_now(),
                    error_message="没有可用席位，旧等待任务已结束，请在恢复席位后重新发起"))
        await db.execute(update(RegisteredAccount).where(RegisteredAccount.oauth_status == "running",
            (RegisteredAccount.oauth_lease_expires_at.is_(None)) | (RegisteredAccount.oauth_lease_expires_at < get_now()))
            .values(oauth_status="pending", oauth_error="旧授权执行已中断，请核对后继续授权",
                    oauth_run_token=None, oauth_lease_expires_at=None))
        await db.commit()

        try:
            from app.services.production_config import load_config
            cfg, _ = await load_config(db)
            shared_limit = max(1, min(10, int(getattr(cfg, "account_op_concurrency", None) or _SHARED_MAX_CONCURRENT_OPS)))
        except Exception:
            shared_limit = _SHARED_MAX_CONCURRENT_OPS
        lane_limit = {LANE_SHARED: shared_limit, **{lane: _LANE_BATCH_LIMIT[lane] for lane in _LANE_BATCH_LIMIT}}
        running = _running_by_lane()

        pending = (await db.scalars(
            select(AccountOperation)
            .where(AccountOperation.status == "pending",
                   AccountOperation.id.notin_(list(RUNNING.keys())))
            .order_by(AccountOperation.id)
            .limit(2000)
        )).all()

    selected: list[tuple[int, str]] = []
    for job in pending:
        lane = lane_of(job.operation)
        if running[lane] >= lane_limit[lane]:
            continue
        running[lane] += 1
        selected.append((job.id, lane))

    for job_id, lane in selected:
        if job_id not in RUNNING:
            RUNNING[job_id] = asyncio.create_task(_worker(job_id), name=f"account-operation-{lane}-{job_id}")
            RUNNING_LANE[job_id] = lane


async def shutdown():
    tasks = list(RUNNING.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    RUNNING.clear()
    RUNNING_LANE.clear()
