"""Scoped API-client endpoints with durable, idempotent Team imports."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.models import AgentCodeAllocation, CardProduct, RedemptionCode, RedemptionRecord, Team, TeamImportTask
from app.services.api_keys import ApiKeyPrincipal, require_any_api_scope, require_api_scope
from app.services.audit import audit_system_task, enrich_audit_context
from app.services.encryption import encryption_service
from app.services.team import team_service
from app.utils.redaction import fingerprint
from app.utils.time_utils import get_now, to_app_timezone_iso
from app.utils.warranty_seats import team_warranty_fields

# Included by app.routes.api whose router already owns the /api prefix.
router = APIRouter(prefix="/v1", tags=["scoped-api"])
logger = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"(?i)(?:bearer\s+)?(?:eyJ[A-Za-z0-9._-]{16,}|(?:rt|sk|sess)[_-][A-Za-z0-9._-]{8,})")
_SECRET_KEYS = frozenset({
    "access_token", "id_token", "refresh_token", "session_token", "token",
    "authorization", "api_key", "key", "raw",
})
_resumed_import_tasks: dict[int, asyncio.Task[None]] = {}


async def _run_tracked_import_task(task_db_id: int) -> None:
    """Run one import while retaining it in the shutdown wait registry."""
    current = asyncio.current_task()
    if current is not None:
        _resumed_import_tasks[task_db_id] = current
    try:
        await execute_import_task(task_db_id)
    finally:
        if current is not None and _resumed_import_tasks.get(task_db_id) is current:
            _resumed_import_tasks.pop(task_db_id, None)


class ScopedTeamImportRequest(BaseModel):
    import_type: Literal["single", "batch", "json"] = "single"
    access_token: str | None = Field(None, repr=False)
    id_token: str | None = Field(None, repr=False)
    refresh_token: str | None = Field(None, repr=False)
    session_token: str | None = Field(None, repr=False)
    client_id: str | None = None
    email: str | None = None
    account_id: str | None = None
    content: str | None = Field(None, repr=False)


async def parse_scoped_team_import_request(request: Request) -> ScopedTeamImportRequest:
    """Accept the documented JSON envelope, exported Team JSON, or a raw AT."""
    raw = await request.body()
    if not raw or not raw.strip():
        raise HTTPException(status_code=422, detail="导入内容不能为空")
    text = raw.decode("utf-8", errors="replace").strip()
    content_type = request.headers.get("content-type", "").lower()
    parsed: Any = None
    if "json" in content_type or text[:1] in {"{", "[", '"'}:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="JSON 格式不正确") from exc
    if parsed is None:
        return ScopedTeamImportRequest(import_type="single", access_token=text)
    if isinstance(parsed, str):
        return ScopedTeamImportRequest(import_type="single", access_token=parsed.strip())
    if isinstance(parsed, list):
        return ScopedTeamImportRequest(
            import_type="json",
            content=json.dumps(parsed, ensure_ascii=False),
        )
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=422, detail="请求正文必须是 AT 文本、JSON 对象或 JSON 数组")

    if "import_type" not in parsed:
        # 仅含 access_token/refresh_token/session_token 的轻量对象继续按
        # single 处理；带账号元数据的完整导出文件走 JSON 导入，以便触发
        # 相同 account_id 的自动覆盖逻辑。
        team_json_markers = {
            "teams",
            "account_id",
            "chatgpt_account_id",
            "email",
            "id_token",
            "client_id",
            "type",
            "expired",
            "expires_at",
            "last_refresh",
            "metadata",
            "token",
        }
        if (
            not any(key in parsed for key in ("access_token", "refresh_token", "session_token"))
            or any(key in parsed for key in team_json_markers)
        ):
            return ScopedTeamImportRequest(
                import_type="json",
                content=json.dumps(parsed, ensure_ascii=False),
            )
    normalized = dict(parsed)
    if isinstance(normalized.get("content"), (dict, list)):
        normalized["content"] = json.dumps(normalized["content"], ensure_ascii=False)
    try:
        return ScopedTeamImportRequest.model_validate(normalized)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Team 导入请求字段不正确") from exc


def _validate_import_request(payload: ScopedTeamImportRequest) -> None:
    """Validate credential presence without echoing the model in a 422 error."""
    if payload.import_type == "single":
        if not any((payload.access_token, payload.refresh_token, payload.session_token)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="必须提供 Access Token、Refresh Token 或 Session Token 其中之一",
            )
    elif not payload.content or not payload.content.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="批量导入内容不能为空",
        )


def _safe_text(value: Any) -> str:
    return _TOKEN_RE.sub("<redacted>", str(value or ""))[:500]


def _sanitize(value: Any, *, key: str = "") -> Any:
    if key.lower() in _SECRET_KEYS:
        return None
    if isinstance(value, dict):
        return {
            str(item_key): _sanitize(item_value, key=str(item_key))
            for item_key, item_value in value.items()
            if str(item_key).lower() not in _SECRET_KEYS
        }
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return _safe_text(value)
    return value


def _serialized_request(payload: ScopedTeamImportRequest) -> str:
    """Return the complete canonical request JSON used for encryption."""
    return json.dumps(
        payload.model_dump(mode="json", exclude_none=False),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _request_fingerprint(payload: ScopedTeamImportRequest) -> str:
    """Preserve the original idempotency canonicalization across upgrades."""
    canonical = json.dumps(
        payload.model_dump(mode="json", exclude_none=True),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return str(fingerprint(canonical, purpose="scoped-team-import-request"))


def _task_result(task: TeamImportTask) -> dict[str, Any] | None:
    if not task.result_summary_json:
        return None
    try:
        value = json.loads(task.result_summary_json)
    except (TypeError, ValueError):
        return None
    return _sanitize(value) if isinstance(value, dict) else None


def _task_dto(task: TeamImportTask) -> dict[str, Any]:
    result = _task_result(task)
    task_status = str(task.status)
    return {
        "success": task_status == "completed",
        "mode": "asynchronous",
        "task_id": task.task_id,
        "status": task_status,
        "result_id": result.get("result_id") if result else None,
        "result": result,
        "error": _safe_text(task.error) if task.error else None,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "finished_at": task.finished_at,
    }


_TEAM_STATUS_FILTERS = frozenset({"active", "full", "expired", "delinquent", "deactivated", "banned", "error", "deleted", "unknown"})
_TEAM_STATUS_LABELS = {
    "active": "正常",
    "full": "正常（已满）",
    "expired": "失效（已过期）",
    "delinquent": "不可用（订阅欠费）",
    "deactivated": "失效（工作区已停用）",
    "banned": "失效（已封禁）",
    "error": "异常",
    "deleted": "已删除",
    "unknown": "未知",
}


def _team_status_item(team: Team, *, now=None) -> dict[str, Any]:
    """Build a credential-free, JSON-safe Team status snapshot."""
    now = now or get_now()
    raw_status = str(team.status or "unknown").strip().lower() or "unknown"
    if raw_status not in _TEAM_STATUS_FILTERS:
        raw_status = "unknown"

    # Do not wait for the periodic job to mark an already expired subscription.
    effective_status = raw_status
    if (
        team.expires_at is not None
        and team.expires_at <= now
        and raw_status in {"active", "full"}
    ):
        effective_status = "expired"

    is_valid: bool | None
    validity: str
    if effective_status in {"active", "full"}:
        is_valid = True
        validity = "normal"
    elif effective_status in {"expired", "delinquent", "deactivated", "banned", "deleted"}:
        is_valid = False
        validity = "invalid"
    else:
        is_valid = None
        validity = "unknown"

    current_members = max(int(team.current_members or 0), 0)
    reserved_members = max(int(team.reserved_members or 0), 0)
    max_members = max(int(team.max_members or 0), 0)
    redeemable_seats = (
        max(max_members - current_members, 0)
        if effective_status in {"active", "full"}
        else 0
    )
    sellable_seats = (
        max(max_members - current_members - reserved_members, 0)
        if effective_status == "active"
        else 0
    )
    last_sync = to_app_timezone_iso(team.last_sync)
    expires_at = to_app_timezone_iso(team.expires_at)
    official_standard = team_service._official_seat_pair(team, "default")
    official_premium = team_service._official_seat_pair(team, "prolite")
    return {
        "team_id": int(team.id),
        "account_id": team.account_id,
        "email": team.email,
        "team_name": team.team_name,
        "pool_type": team.pool_type or "normal",
        "plan_type": team.plan_type,
        "subscription_plan": team.subscription_plan,
        "account_role": team.account_role,
        "status": effective_status,
        "status_label": _TEAM_STATUS_LABELS.get(effective_status, "未知"),
        "validity": validity,
        "is_valid": is_valid,
        "current_members": current_members,
        "reserved_members": reserved_members,
        "max_members": max_members,
        "official_maximum_seats": getattr(team, "remote_maximum_seats", None),
        "official_seats_entitled": getattr(team, "remote_seats_entitled", None),
        "official_usage_limits": team_service._decode_usage_limits(getattr(team, "remote_usage_limits", None)),
        "official_standard_seats": official_standard,
        "official_premium_seats": official_premium,
        "occupied_seats": current_members + reserved_members,
        "redeemable_seats": redeemable_seats,
        "sellable_seats": sellable_seats,
        "seat_source": team.seat_source or "default",
        **team_warranty_fields(team),
        "device_code_auth_enabled": bool(team.device_code_auth_enabled),
        "expires_at": expires_at,
        "last_sync": last_sync,
        "updated_at": last_sync,
        "status_source": "database_snapshot",
    }


def _scoped_json_response(payload: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(payload),
        headers={"Cache-Control": "no-store, no-cache, no-transform", "Pragma": "no-cache"},
    )


@router.get("/redemptions")
async def list_agent_redemptions(
    record_status: str | None = Query(None, alias="status", max_length=20),
    page: int = Query(1, ge=1),
    per_page: int = Query(25, ge=1, le=100),
    principal: ApiKeyPrincipal = Depends(require_api_scope("redemptions.read")),
    db: AsyncSession = Depends(get_db),
):
    """List redemption records belonging to the API key's agent.

    The redemption code itself is never returned; callers receive a stable
    fingerprint suitable for reconciliation without exposing a credential.
    """
    normalized_status = str(record_status or "").strip().lower() or None
    ownership = select(AgentCodeAllocation.id).where(
        AgentCodeAllocation.agent_id == principal.agent_id,
        AgentCodeAllocation.redemption_code_id == RedemptionCode.id,
    ).exists()
    filters = [ownership]
    if normalized_status:
        filters.append(RedemptionRecord.status == normalized_status)
    total = int(await db.scalar(
        select(func.count(func.distinct(RedemptionRecord.id)))
        .select_from(RedemptionRecord)
        .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
        .outerjoin(Team, Team.id == RedemptionRecord.team_id)
        .where(*filters)
    ) or 0)
    rows = (await db.execute(
        select(RedemptionRecord, CardProduct.name.label("product_name"), Team.team_name)
        .select_from(RedemptionRecord)
        .join(RedemptionCode, RedemptionCode.code == RedemptionRecord.code)
        .outerjoin(CardProduct, CardProduct.id == RedemptionCode.product_id)
        .outerjoin(Team, Team.id == RedemptionRecord.team_id)
        .where(*filters)
        .order_by(RedemptionRecord.redeemed_at.desc(), RedemptionRecord.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )).all()
    items = [{
        "id": int(record.id),
        "code_fingerprint": fingerprint(record.code, purpose="redemption-code"),
        "email": record.email,
        "team_id": int(record.team_id),
        "team_name": team_name,
        "status": record.status,
        "seat_type": record.seat_type,
        "redeemed_at": record.redeemed_at,
        "revoked_at": record.revoked_at,
        "revoke_reason": record.revoke_reason,
        "product_name": product_name,
    } for record, product_name, team_name in rows]
    return _scoped_json_response({
        "success": True,
        "items": items,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, (total + per_page - 1) // per_page),
        },
    })


@router.get("/teams")
async def list_team_statuses(
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=500),
    status_filter: str | None = Query(None, alias="status"),
    pool_type: str | None = Query(None),
    principal: ApiKeyPrincipal = Depends(require_any_api_scope("team.read", "team.status")),
    db: AsyncSession = Depends(get_db),
):
    """List current credential/seat status for all non-deleted Teams."""
    normalized_status = str(status_filter or "").strip().lower() or None
    if normalized_status and normalized_status not in _TEAM_STATUS_FILTERS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"不支持的 Team 状态筛选值: {normalized_status}",
        )
    normalized_pool = str(pool_type or "").strip().lower() or None
    if normalized_pool and normalized_pool not in {"normal", "welfare"}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="pool_type 只能是 normal 或 welfare",
        )

    filters = [Team.status != "deleted"]
    if normalized_pool:
        filters.append(Team.pool_type == normalized_pool)
    rows = list(
        (
            await db.execute(
                select(Team)
                .where(*filters)
                .order_by(Team.id.asc())
            )
        ).scalars().all()
    )
    now = get_now()
    items = [_team_status_item(team, now=now) for team in rows]
    if normalized_status:
        items = [item for item in items if item["status"] == normalized_status]

    total = len(items)
    start = (page - 1) * per_page
    page_items = items[start:start + per_page]
    status_counts = {key: 0 for key in ("active", "full", "expired", "banned", "error", "unknown")}
    for item in items:
        status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
    validity_counts = {
        "normal": sum(1 for item in items if item["validity"] == "normal"),
        "invalid": sum(1 for item in items if item["validity"] == "invalid"),
        "unknown": sum(1 for item in items if item["validity"] == "unknown"),
    }
    payload = {
        "success": True,
        "items": page_items,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": max(1, (total + per_page - 1) // per_page),
        },
        "summary": {
            "total": total,
            "status": status_counts,
            "validity": validity_counts,
        },
        "generated_at": to_app_timezone_iso(now),
    }
    enrich_audit_context(
        target_type="team_collection",
        target_id="scoped-teams",
        message="Scoped API 读取 Team 状态",
        details={
            "api_key_id": principal.key_id,
            "scopes": sorted(principal.scopes),
            "count": len(page_items),
            "total": total,
            "page": page,
            "per_page": per_page,
            "status_filter": normalized_status,
            "pool_type": normalized_pool,
        },
    )
    return _scoped_json_response(payload)


@router.get("/teams/{team_id}/status")
async def get_team_status(
    team_id: int,
    principal: ApiKeyPrincipal = Depends(require_any_api_scope("team.read", "team.status")),
    db: AsyncSession = Depends(get_db),
):
    """Read one credential-free Team status snapshot."""
    team = await db.get(Team, team_id)
    if team is None or team.status == "deleted":
        enrich_audit_context(
            target_type="team",
            target_id=str(team_id),
            result="failure",
            error_code="team_status_not_found",
            details={"api_key_id": principal.key_id, "scopes": sorted(principal.scopes)},
        )
        raise HTTPException(status_code=404, detail="Team 不存在或已删除")
    item = _team_status_item(team)
    enrich_audit_context(
        target_type="team",
        target_id=team_id,
        message="Scoped API 读取单个 Team 状态",
        details={"api_key_id": principal.key_id, "scopes": sorted(principal.scopes)},
    )
    return _scoped_json_response({"success": True, "team": item})


async def _find_idempotent_task(
    db: AsyncSession,
    *,
    owner_key_id: int,
    idempotency_key: str,
) -> TeamImportTask | None:
    return (
        await db.execute(
            select(TeamImportTask).where(
                TeamImportTask.owner_key_id == owner_key_id,
                TeamImportTask.idempotency_key == idempotency_key,
            )
        )
    ).scalar_one_or_none()


async def _collect_import_events(import_data: ScopedTeamImportRequest, db: AsyncSession) -> dict[str, Any]:
    """Return a strict safe DTO rather than forwarding service payloads.

    The import service necessarily handles raw credentials and remote errors.
    Only stable IDs/counts cross this API boundary, which guarantees that a
    future service field cannot accidentally echo a submitted token.
    """
    if import_data.import_type == "single":
        result = await team_service.import_team_single(
            access_token=import_data.access_token,
            db_session=db,
            email=import_data.email,
            account_id=import_data.account_id,
            id_token=import_data.id_token,
            refresh_token=import_data.refresh_token,
            session_token=import_data.session_token,
            client_id=import_data.client_id,
        )
        team_id = result.get("team_id")
        success = bool(result.get("success"))
        team_refs = result.get("team_refs") if isinstance(result.get("team_refs"), list) else []
        imported_count = int(result.get("imported_count", 0) or 0)
        overwritten_count = int(result.get("overwritten_count", 0) or 0)
        duplicate_count = int(result.get("duplicate_count", 0) or 0)
        if success and not imported_count and not overwritten_count:
            imported_count = sum(1 for ref in team_refs if isinstance(ref, dict) and ref.get("outcome") == "imported")
            overwritten_count = sum(1 for ref in team_refs if isinstance(ref, dict) and ref.get("outcome") == "overwritten")
            duplicate_count = sum(1 for ref in team_refs if isinstance(ref, dict) and ref.get("outcome") == "duplicate")
        summary = {
            "total": len(team_refs) or (1 if success else 0),
            "success_count": imported_count + overwritten_count,
            "imported_count": imported_count,
            "overwritten_count": overwritten_count,
            "duplicate_count": duplicate_count,
            "failed_count": 0 if success else 1,
            "team_refs": team_refs[:200],
        }
        summary["message"] = (
            f"导入完成：新增 {summary['imported_count']} 条，"
            f"覆盖 {summary['overwritten_count']} 条，"
            f"重复跳过 {summary['duplicate_count']} 条，"
            f"失败 {summary['failed_count']} 条"
        )
        return {
            "success": success,
            "import_type": import_data.import_type,
            "team_id": team_id if isinstance(team_id, int) else None,
            "team_refs": team_refs[:200],
            "summary": summary,
            "result_id": f"team:{team_id}" if success and isinstance(team_id, int) else None,
            "message": "Team 导入完成" if success else None,
            "error": None if success else "Team 导入失败，请检查凭据、账号状态与请求格式",
        }

    finish: dict[str, Any] | None = None
    team_refs: list[dict[str, Any]] = []
    generator = (
        team_service.import_team_batch(import_data.content or "", db)
        if import_data.import_type == "batch"
        else team_service.import_team_json(import_data.content or "", db)
    )
    async for event in generator:
        if isinstance(event, dict) and event.get("type") == "progress":
            last_result = event.get("last_result")
            refs = last_result.get("team_refs") if isinstance(last_result, dict) else None
            if isinstance(refs, list):
                for ref in refs:
                    if isinstance(ref, dict) and len(team_refs) < 200:
                        team_refs.append({
                            "team_id": ref.get("team_id"),
                            "account_id": str(ref.get("account_id") or "")[:128],
                            "team_name": str(ref.get("team_name") or "")[:160],
                            "outcome": str(ref.get("outcome") or "processed")[:24],
                            "status": str(ref.get("status") or "")[:32],
                        })
        if isinstance(event, dict) and event.get("type") == "finish":
            finish = event
    if finish is None:
        return {
            "success": False,
            "error": "Team 导入未完成，请检查凭据与请求格式",
            "result_id": None,
        }
    summary = {
        "total": int(finish.get("total", 0) or 0),
        "success_count": int(finish.get("success_count", 0) or 0),
        "imported_count": int(finish.get("imported_count", 0) or 0),
        "overwritten_count": int(finish.get("overwritten_count", 0) or 0),
        "duplicate_count": int(finish.get("duplicate_count", 0) or 0),
        "failed_count": int(finish.get("failed_count", 0) or 0),
        "team_refs": team_refs,
    }
    success = summary["failed_count"] == 0
    summary["message"] = (
        f"导入完成：新增 {summary['imported_count']} 条，"
        f"覆盖更新 {summary['overwritten_count']} 条，"
        f"重复跳过 {summary['duplicate_count']} 条，"
        f"失败 {summary['failed_count']} 条"
    )
    return {
        "success": success,
        "import_type": import_data.import_type,
        "result_id": f"import-result:{fingerprint(json.dumps(summary, sort_keys=True), purpose='team-import-result')}",
        "summary": summary,
        "error": None if success else "部分 Team 导入失败",
    }


def _import_audit_message(result: dict[str, Any]) -> str:
    """Build a compact, credential-free audit message for one import task."""
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else result
    counts = (
        f"新增 {int(summary.get('imported_count', 0) or 0)} 条，"
        f"覆盖 {int(summary.get('overwritten_count', 0) or 0)} 条，"
        f"重复 {int(summary.get('duplicate_count', 0) or 0)} 条，"
        f"失败 {int(summary.get('failed_count', 0) or 0)} 条"
    )
    refs = summary.get("team_refs") or result.get("team_refs") or []
    labels = []
    for ref in refs[:20] if isinstance(refs, list) else []:
        if not isinstance(ref, dict):
            continue
        team_id = ref.get("team_id")
        account_id = str(ref.get("account_id") or "").strip()
        if isinstance(team_id, int) and account_id:
            labels.append(f"Team #{team_id} ({account_id[:48]})")
        elif isinstance(team_id, int):
            labels.append(f"Team #{team_id}")
    suffix = f"；对象：{'、'.join(labels)}" if labels else ""
    return f"API 导入完成：{counts}{suffix}"[:2000]


async def _finish_task(
    db: AsyncSession,
    task: TeamImportTask,
    *,
    result: dict[str, Any],
) -> None:
    safe_result = _sanitize(result)
    succeeded = bool(safe_result.get("success"))
    finished_at = get_now()
    task.status = "completed" if succeeded else "failed"
    task.result_summary_json = json.dumps(
        safe_result,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    task.error = None if succeeded else _safe_text(
        safe_result.get("error") or "Team 导入执行失败"
    )
    task.request_payload_encrypted = None
    task.finished_at = finished_at
    task.updated_at = finished_at
    await db.commit()


async def _fail_task(db: AsyncSession, task_db_id: int, safe_error: str) -> None:
    """Persist a generic failure without carrying exception or request text."""
    await db.rollback()
    task = await db.get(TeamImportTask, task_db_id)
    if task is None or task.status not in {"pending", "running"}:
        return
    await _finish_task(
        db,
        task,
        result={"success": False, "result_id": None, "error": safe_error},
    )


async def execute_import_task(task_db_id: int) -> None:
    """Atomically claim and execute one durable task in an independent session."""
    task_public_id: str | None = None
    task_result_id: str | None = None
    final_status = "skipped"
    error_code: str | None = None
    async with audit_system_task(
        "team.import.api.execute",
        "team",
        target_type="team_import_task",
        details={"task_db_id": task_db_id},
    ) as audit:
        async with AsyncSessionLocal() as db:
            try:
                now = get_now()
                claimed = await db.execute(
                    update(TeamImportTask)
                    .where(
                        TeamImportTask.id == task_db_id,
                        TeamImportTask.status == "pending",
                        TeamImportTask.request_payload_encrypted.is_not(None),
                    )
                    .values(status="running", updated_at=now)
                )
                if claimed.rowcount != 1:
                    await db.rollback()
                    audit.update(task_status=final_status)
                    return
                await db.commit()

                task = await db.get(TeamImportTask, task_db_id)
                if task is None or not task.request_payload_encrypted:
                    audit.update(task_status=final_status)
                    return
                task_public_id = task.task_id
                try:
                    serialized_payload = encryption_service.decrypt_token(
                        task.request_payload_encrypted
                    )
                    import_data = ScopedTeamImportRequest.model_validate_json(
                        serialized_payload
                    )
                    _validate_import_request(import_data)
                except Exception:
                    final_status = "failed"
                    error_code = "team_import_payload_unavailable"
                    await _fail_task(db, task_db_id, "导入任务载荷无法安全读取")
                    audit.update(
                        task_id=task_public_id,
                        task_status=final_status,
                        _audit_result="failure",
                        _audit_error_code=error_code,
                    )
                    return

                try:
                    result = await _collect_import_events(import_data, db)
                    task = await db.get(TeamImportTask, task_db_id)
                    if task is None:
                        final_status = "failed"
                        error_code = "team_import_task_missing"
                        audit.update(
                            task_id=task_public_id,
                            task_status=final_status,
                            _audit_result="failure",
                            _audit_error_code=error_code,
                        )
                        return
                    await _finish_task(db, task, result=result)
                    final_status = str(task.status)
                    task_result_id = (_task_result(task) or {}).get("result_id")
                    if final_status != "completed":
                        error_code = "team_import_failed"
                    result_summary = result.get("summary") if isinstance(result.get("summary"), dict) else result
                    refs = result_summary.get("team_refs") or result.get("team_refs") or []
                    audit.update(
                        import_type=import_data.import_type,
                        team_refs=refs[:200] if isinstance(refs, list) else [],
                        _audit_message=_import_audit_message(result),
                    )
                except Exception:
                    final_status = "failed"
                    error_code = "team_import_execution_failed"
                    await _fail_task(db, task_db_id, "Team 导入执行失败")
            except Exception as exc:
                # Never render exception text: remote/service exceptions may contain
                # credentials. The type is sufficient for operational diagnosis.
                final_status = "failed"
                error_code = type(exc).__name__[:128]
                try:
                    await _fail_task(db, task_db_id, "Team 导入执行失败")
                except Exception as persist_exc:
                    logger.error(
                        "持久化 Team 导入失败状态失败: task_db_id=%s error_type=%s",
                        task_db_id,
                        type(persist_exc).__name__,
                    )
            audit.update(
                task_id=task_public_id,
                task_status=final_status,
                result_id=task_result_id,
                _audit_result="success" if final_status == "completed" else "failure",
                _audit_error_code=error_code,
            )


def _schedule_resumed_task(task_db_id: int) -> None:
    existing = _resumed_import_tasks.get(task_db_id)
    if existing is not None and not existing.done():
        return
    scheduled = asyncio.create_task(
        _run_tracked_import_task(task_db_id),
        name=f"team-import-{task_db_id}",
    )
    _resumed_import_tasks[task_db_id] = scheduled

    def discard(done: asyncio.Task[None]) -> None:
        _resumed_import_tasks.pop(task_db_id, None)
        if done.cancelled():
            return
        try:
            failure = done.exception()
        except asyncio.CancelledError:
            return
        if failure is not None:
            logger.error(
                "Team 导入后台任务异常结束: task_db_id=%s error_type=%s",
                task_db_id,
                type(failure).__name__,
            )

    scheduled.add_done_callback(discard)


async def resume_pending_import_tasks() -> int:
    """Requeue recoverable tasks after the database and migrations are ready."""
    async with AsyncSessionLocal() as db:
        now = get_now()
        await db.execute(
            update(TeamImportTask)
            .where(
                TeamImportTask.status == "running",
                TeamImportTask.request_payload_encrypted.is_not(None),
            )
            .values(status="pending", updated_at=now)
        )
        task_ids = list(
            (
                await db.execute(
                    select(TeamImportTask.id).where(
                        TeamImportTask.status == "pending",
                        TeamImportTask.request_payload_encrypted.is_not(None),
                    )
                )
            ).scalars().all()
        )
        await db.commit()
    for task_db_id in task_ids:
        _schedule_resumed_task(int(task_db_id))
    return len(task_ids)


async def shutdown_import_tasks() -> None:
    """Wait for startup-resumed tasks before the shared DB engine is closed."""
    pending = [task for task in _resumed_import_tasks.values() if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@router.post("/teams/import", status_code=status.HTTP_202_ACCEPTED)
async def import_teams(
    background_tasks: BackgroundTasks,
    payload: ScopedTeamImportRequest = Depends(parse_scoped_team_import_request),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=255),
    principal: ApiKeyPrincipal = Depends(require_api_scope("team.import")),
    db: AsyncSession = Depends(get_db),
):
    """Persist a pending task and return before any Team import is performed."""
    _validate_import_request(payload)
    idempotency_key = idempotency_key.strip()
    if len(idempotency_key) < 8:
        raise HTTPException(status_code=422, detail="Idempotency-Key 至少需要 8 个字符")
    serialized_payload = _serialized_request(payload)
    request_fingerprint = _request_fingerprint(payload)
    idempotency_fingerprint = fingerprint(
        idempotency_key,
        purpose="team-import-idempotency",
    )
    enrich_audit_context(
        target_type="team_collection",
        target_id="scoped-import",
        message="Scoped Team 导入任务已受理",
        details={
            "api_key_id": principal.key_id,
            "scopes": sorted(principal.scopes),
            "import_type": payload.import_type,
            "idempotency_fingerprint": idempotency_fingerprint,
        },
    )

    task = await _find_idempotent_task(
        db,
        owner_key_id=principal.key_id,
        idempotency_key=idempotency_key,
    )
    idempotent_replay = task is not None
    if task is not None and task.request_fingerprint != request_fingerprint:
        enrich_audit_context(
            result="denied",
            error_code="idempotency_key_conflict",
            details={"task_id": task.task_id},
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key 已用于不同的导入请求",
        )

    if task is None:
        try:
            encrypted_payload = encryption_service.encrypt_token(serialized_payload)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="导入任务无法安全保存",
            )
        task = TeamImportTask(
            task_id=str(uuid.uuid4()),
            owner_key_id=principal.key_id,
            agent_id=principal.agent_id,
            status="pending",
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            request_payload_encrypted=encrypted_payload,
        )
        db.add(task)
        try:
            await db.commit()
            await db.refresh(task)
        except IntegrityError:
            await db.rollback()
            task = await _find_idempotent_task(
                db,
                owner_key_id=principal.key_id,
                idempotency_key=idempotency_key,
            )
            if task is None:
                raise HTTPException(status_code=409, detail="导入任务创建冲突")
            if task.request_fingerprint != request_fingerprint:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key 已用于不同的导入请求",
                )
            idempotent_replay = True
        else:
            background_tasks.add_task(_run_tracked_import_task, task.id)

    enrich_audit_context(
        target_type="team_import_task",
        target_id=task.task_id,
        result="success",
        details={
            "task_id": task.task_id,
            "task_status": task.status,
            "idempotent_replay": idempotent_replay,
        },
    )
    # Build the DTO from the creation-time object. Starlette may run
    # BackgroundTasks before TestClient returns, but this response remains the
    # accepted/pending representation promised by POST.
    return {**_task_dto(task), "idempotent_replay": idempotent_replay}


@router.get("/teams/import/{task_id}")
async def get_import_status(
    task_id: str,
    principal: ApiKeyPrincipal = Depends(require_any_api_scope("team.read", "team.status")),
    db: AsyncSession = Depends(get_db),
):
    task = (
        await db.execute(
            select(TeamImportTask).where(
                TeamImportTask.task_id == task_id,
                TeamImportTask.agent_id == principal.agent_id,
            )
        )
    ).scalar_one_or_none()
    if task is None:
        enrich_audit_context(
            target_type="team_import_task",
            target_id=fingerprint(task_id, purpose="team-import-task"),
            result="failure",
            error_code="team_import_task_not_found",
            details={"api_key_id": principal.key_id, "scopes": sorted(principal.scopes)},
        )
        raise HTTPException(status_code=404, detail="导入任务不存在")
    enrich_audit_context(
        target_type="team_import_task",
        target_id=task.task_id,
        result="success",
        details={"api_key_id": principal.key_id, "scopes": sorted(principal.scopes), "task_status": task.status},
    )
    return _task_dto(task)
