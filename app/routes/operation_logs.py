"""操作日志页面与只读 API；仅 Session 管理员可访问。"""
from __future__ import annotations

import json
from datetime import datetime, time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_session_admin
from app.models import OperationLog
from app.services.audit import AUDIT_REASON_MESSAGES, audit_service, resolve_action, safe_audit_path, safe_audit_text, safe_audit_details
from app.utils.redaction import fingerprint, short_redemption_code

router = APIRouter(prefix="/admin/operation-logs", tags=["operation-logs"])

ACTION_LABELS = {
    "agent.login": "会员登录", "agent.logout": "会员退出登录",
    "agent.inventory.read": "读取会员席位库存", "agent.session.read": "查询会员登录状态",
    "agent.orders.read": "查看会员订单列表", "agent.order.read": "查看会员订单",
    "agent.order.create": "会员下单", "agent.purchase": "会员采购卡密",
    "agent.recharge.redeem": "会员充值卡充值", "agent.recharge": "会员充值卡充值",
    "agent.cdk.issue": "会员发行 CDK", "agent.cdk.redeem": "会员兑换 CDK",
    "agent.profile.update": "修改会员资料", "agent.pricing.update": "修改会员商品价格",
    "agent.pricing.inherit": "恢复继承商品价格", "agent.login_code.send": "发送会员登录验证码",
    "agent.verification.send": "发送会员注册验证码", "agent.application.submit": "提交会员申请",
    "agent.password.change": "修改会员密码", "agent.password.reset": "重置会员密码",
    "agent.password.reset.request": "申请重置会员密码", "agent.create": "创建会员",
    "agent.application.approve": "通过会员申请", "agent.application.reject": "拒绝会员申请",
    "agent.disable": "停用会员", "agent.enable": "启用会员", "agent.delete": "注销会员",
    "agent.password.reset.admin": "管理员重置会员密码", "agent.session.invalidate": "注销会员登录会话",
    "agent.wallet.admin_adjust": "调整会员余额", "agent.level.manual": "设置会员等级",
    "agent_level.create": "创建会员等级", "agent_level.update": "修改会员等级", "agent_level.delete": "删除会员等级",
    "card_product.create": "创建商品", "card_product.update": "修改商品", "card_product.delete": "删除商品",
    "card_product.toggle": "切换商品上架状态", "recharge_card.batch.generate": "批量生成充值卡",
    "agent_order.refund": "订单退款", "agent_order.allocation.refund": "订单单张卡密退款",
    "agent_invite.create.admin": "创建会员邀请码", "agent_invite.disable.admin": "停用会员邀请码",
    "api_key.create": "创建接口密钥", "api_key.rotate": "轮换接口密钥", "api_key.revoke": "撤销接口密钥",
    "code.destroy": "销毁兑换码", "code.batch_destroy": "批量销毁兑换码",
    "settings.card_purchase.update": "保存卡密购买设置",
    "customer.code.verify": "验证卡密", "customer.warranty.status": "查询质保卡状态",
    "customer.warranty.preview": "核对质保卡新增或换绑", "customer.warranty.confirm": "提交质保卡新增或换绑",
    "customer.warranty.cancel": "取消质保卡排队", "customer.warranty.operation": "查询质保卡处理进度",
    "customer.repair.card.verify":"卡密核对修复订单",
    "customer.repair.card.confirm":"确认订单并刷新 JSON",
    "customer.redeem":"前台确认兑换",
    "customer.download":"前台下载成品 JSON",
    "customer.repair.verify":"前台核对修复文件",
    "customer.repair.submit":"前台提交账号修复",
    "customer.repair.download":"前台下载修复 JSON",
    "sms.profile.update":"保存接码平台配置",
    "sms.runtime.apply":"应用接码方案",
    "sms.runtime.disable":"停用接码通道",
    "team.delete": "删除 Team",
    "team.update": "编辑 Team",
    "team.warranty_seat.update": "切换质保车位",
    "team.import": "导入 Team",
    "team.import.api": "API 导入 Team",
    "team.import.api.execute": "API 导入结果",
    "team.member.invite": "新增成员",
    "team.member.seat_type.update": "切换成员席位",
    "team.member.remove": "移除成员",
    "team.member.joined": "成员加入",
    "team.member.left": "成员离开",
    "team.invite.revoke": "撤回成员邀请",
    "team.device_auth.enable": "开启设备验证",
    "team.device_auth.batch_enable": "批量开启设备验证",
    "team.refresh.batch": "刷新 Team 信息",
    "team.refresh": "刷新 Team 信息",
    "team.info.read": "查看 Team 信息",
    "team.status.list": "读取 Team 状态列表",
    "team.status.read": "读取 Team 状态",
    "team.import.status": "查询 Team 导入任务",
    "team.export": "导出 Team 凭据",
    "oauth.authorize": "生成授权链接",
    "oauth.callback.parse": "解析授权回调",
    "settings.ui_style.update": "切换界面风格",
    "card_product.read": "查看商品配置",
    "system.member.warranty_auto_kick": "质保到期自动踢人",
    "system.member.unauthorized_auto_kick": "清退非授权成员",
    "system.member.identity_verification_pending": "成员 UID 自动核验中",
    "system.member.admin_invited_auto_kick": "清退过期后台邀请",
    "team.export.batch": "批量导出 Team 凭据",
    "team.integration.push": "推送 Team 到 CliproxyAPI",
    "team.integration.push.batch": "批量推送 Team",
    "team.delete.batch": "批量删除 Team",
    "code.generate": "生成兑换码",
    "code.delete": "删除兑换码",
    "code.update": "编辑兑换码",
    "code.bulk_update": "批量修改兑换码",
    "code.batch_delete": "批量删除兑换码",
    "code.invalid.cleanup": "销毁无效兑换码",
    "code.expired.auto": "兑换码到期自动撤销",
    "code.restored.after_leave": "成员离开后恢复兑换码",
    "code.destroyed.after_leave": "成员离开后销毁兑换码",
    "redemption.completed": "使用兑换码",
    "code.export": "导出兑换码",
    "record.withdraw": "撤回使用记录",
    "redemption.record.recovered": "恢复使用记录",
    "redemption.record.restored": "恢复已撤回记录",
    "settings.ui_theme.update": "切换深浅色主题",
    "settings.profile.update": "修改个人资料",
    "settings.site_identity.update": "保存站点信息",
    "settings.proxy.update": "保存代理配置",
    "settings.log_level.update": "保存日志级别",
    "settings.webhook.update": "保存库存预警配置",
    "settings.token_refresh.update": "保存 Token 刷新配置",
    "settings.team_auto_refresh.update": "保存 Team 自动刷新配置",
    "settings.warranty.update": "保存质保设置",
    "settings.warranty_auto_kick.update": "保存自动踢人配置",
    "settings.team_import.update": "保存 Team 导入设置",
    "settings.seat_safety.update": "保存席位安全配置",
    "settings.cliproxyapi.update": "保存 CliproxyAPI 配置",
    "system.update.source": "保存在线更新源",
    "system.update.check": "检查在线更新",
    "system.update.guide": "生成更新指引",
    "announcement.update": "保存公告",
    "auth.login": "管理员登录",
    "auth.logout": "管理员退出",
    "auth.password.change": "修改管理员密码",
    "auth.access.denied": "访问被拒绝",
    "agent.dashboard.read": "访问会员后台",
    "system.token.pre_refresh": "系统预刷新 Token",
    "system.team.periodic_sync": "系统周期同步 Team",
    "system.warranty.auto_kick": "系统自动踢出过期成员",
    "system.audit.retention_cleanup": "系统清理过期操作日志",
}
CATEGORY_LABELS = {
    "agent": "会员管理", "agent_level": "会员等级", "product": "商品管理", "order": "订单管理",
    "wallet": "资金账户", "recharge": "充值卡", "api_key": "接口密钥", "credential": "账号交付",
    "team": "Team 管理", "member": "成员管理", "code": "兑换码", "redemption": "使用记录",
    "settings": "系统设置", "authentication": "认证", "integration": "外部集成",
    "sensitive_read": "敏感读取", "system": "系统更新", "system_task": "系统任务", "admin": "后台操作",
}
RESULT_LABELS = {
    "success": "成功", "failure": "失败", "partial": "部分成功", "denied": "已拒绝",
    "error": "异常", "warning": "警告", "noop": "无变更", "aborted": "已中止",
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(sep=" ") if value else None


def _parse_date(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None
    if end_of_day and parsed.time() == time.min:
        return datetime.combine(parsed.date(), time.max)
    return parsed


_BUSINESS_ACTIONS = {
    "team.import", "team.import.api", "team.import.api.execute", "team.delete", "team.update", "team.warranty_seat.update",
    "team.member.invite", "team.member.seat_type.update", "team.member.remove", "team.member.joined", "team.member.left",
    "code.generate", "code.delete", "code.batch_delete", "code.invalid.cleanup",
    "code.expired.auto", "code.destroyed.after_leave", "code.destroyed.anonymous_member", "redemption.completed",
    "record.withdraw", "auth.login",
}
_TARGET_DEFAULTS = {
    "agent.login": "会员登录会话", "agent.inventory.read": "会员可用席位库存",
    "agent.session.read": "会员登录会话", "agent.dashboard.read": "会员后台",
    "team.import": "Team 账号",
    "team.import.api": "Team 导入任务",
    "team.import.api.execute": "Team 导入结果",
    "team.delete": "Team 账号",
    "team.update": "Team 账号",
    "team.warranty_seat.update": "Team 车位设置",
    "team.member.invite": "工作区成员",
    "team.member.seat_type.update": "工作区成员",
    "team.member.remove": "工作区成员",
    "team.member.joined": "工作区成员",
    "team.member.left": "工作区成员",
    "code.generate": "兑换码",
    "code.delete": "兑换码",
    "code.batch_delete": "兑换码",
    "code.invalid.cleanup": "兑换码",
    "code.expired.auto": "兑换码",
    "code.destroyed.after_leave": "兑换码",
    "redemption.completed": "兑换记录",
    "record.withdraw": "兑换记录",
    "auth.login": "管理后台",
}


def _business_message(log: OperationLog) -> str:
    if log.message and log.message not in {"操作成功", "系统任务完成"}:
        return str(log.message)
    if log.result == "success":
        return "操作已完成"
    if log.result == "partial":
        return "部分项目处理成功"
    if log.result in {"failure", "error", "denied"}:
        return "操作未完成，请检查错误状态与审计摘要"
    if log.result == "noop":
        return "没有产生变更"
    return RESULT_LABELS.get(log.result, "操作已记录")


def _stored_details(log: OperationLog) -> dict:
    """读取已脱敏详情；坏数据不影响日志列表渲染。"""
    if not log.details_json:
        return {}
    try:
        value = json.loads(log.details_json)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    safe = safe_audit_details(value)
    if safe.get("request_path"):
        safe["request_path"] = safe_audit_path(log.method, value["request_path"])
    if str(value.get("requested_target_type") or "").startswith("redemption_code"):
        if value.get("requested_target_label"):
            safe["requested_target_label"] = short_redemption_code(value["requested_target_label"])
        if value.get("requested_target_id"):
            safe["requested_target_id"] = fingerprint(value["requested_target_id"], purpose="redemption-code")
    if str(safe.get("requested_action") or "").startswith("admin.write."):
        safe["requested_action"] = resolve_action(log.method or "GET", safe_audit_path(log.method, value.get("request_path") or log.path))[0]
    return safe


_GENERIC_MESSAGES = {
    "操作成功", "操作已完成", "操作失败", "操作异常", "业务操作", "系统任务完成",
    "认证或授权被拒绝", "兑换码状态已更新", "兑换码操作失败", "兑换码操作异常", "兑换码操作被拒绝",
    "Internal Server Error",
}


def _safe_log_path(log: OperationLog, details: dict) -> str:
    return safe_audit_path(log.method, details.get("request_path") or log.path)[:512]


def _effective_action(log: OperationLog, details: dict) -> str:
    action = str(details.get("requested_action") or "") if log.result == "denied" else str(log.action or "")
    if action not in ACTION_LABELS:
        resolved = resolve_action(log.method or "GET", _safe_log_path(log, details))[0]
        if resolved in ACTION_LABELS:
            action = resolved
    return action


def _action_label(log: OperationLog, details: dict) -> str:
    action = _effective_action(log, details)
    if action in ACTION_LABELS:
        return ACTION_LABELS[action]
    verb = {"GET": "读取", "POST": "提交", "PUT": "更新", "PATCH": "修改", "DELETE": "删除"}.get(log.method, "执行")
    path = _safe_log_path(log, details)
    return f"{verb} {path}" if path else f"执行{CATEGORY_LABELS.get(log.category, '业务')}任务"


def _failure_reason(log: OperationLog, details: dict) -> tuple[str | None, bool]:
    if log.result not in {"failure", "error", "denied", "partial"}:
        return None, False
    code = details.get("reason_code") or log.error_code
    if code in AUDIT_REASON_MESSAGES:
        return AUDIT_REASON_MESSAGES[code], True
    reason = details.get("denial_detail") or log.message
    if isinstance(reason, str) and reason.strip() and reason.strip() not in _GENERIC_MESSAGES:
        if not (str(log.target_type or "").startswith("redemption_code") or log.category == "code"):
            return safe_audit_text(reason), True
    status = f"（HTTP {log.http_status}）" if log.http_status else ""
    return ("接口未记录可安全展示的具体原因" if "reason_recorded" in details else "历史日志未记录具体原因") + status, False


def _denial_summary(log: OperationLog, details: dict) -> str | None:
    """给拒绝记录生成一行可读的“尝试了什么/为何拒绝”摘要。"""
    if str(log.result or "").lower() != "denied":
        return None
    requested_action = str(details.get("requested_action") or "").strip()
    requested_path = str(details.get("request_path") or log.path or "").strip()
    # 兼容 v1.6.20 之前记录的短路由 fallback action，避免历史日志继续
    # 显示成 admin.write.get.v1.teams 这类内部实现名。
    legacy_action_labels = {
        "admin.write.get.v1.teams": "team.status.list",
        "admin.write.get.card-products.product_id": "card_product.read",
        "admin.write.get.agent": "agent.dashboard.read",
    }
    requested_action = legacy_action_labels.get(requested_action, requested_action)
    legacy_path_labels = {
        "/v1/teams": "team.status.list",
        "/api/v1/teams": "team.status.list",
        "/api/v1/teams/{team_id}/status": "team.status.read",
        "/admin/teams/{team_id}/info": "team.info.read",
        "/card-products/{product_id}": "card_product.read",
        "/admin/card-products/{product_id}": "card_product.read",
    }
    if not requested_action or requested_action.startswith("admin.write."):
        requested_action = legacy_path_labels.get(requested_path, requested_action)
    requested_label = _action_label(log, details)
    target = safe_audit_text(details.get("requested_target_label") or log.target_label, preserve_email=True) or ""
    if str(log.target_type or "").startswith("redemption_code") or log.category == "code":
        target = short_redemption_code(target) if target else "兑换码"
    path = _safe_log_path(log, details)
    status = f"HTTP {log.http_status}" if log.http_status else None
    reason = _failure_reason(log, details)[0] or "认证或授权被拒绝"
    if log.http_status in {301, 302, 303, 307, 308} and requested_path.rstrip("/") == "/agent":
        reason = "未登录，已正常跳转至会员登录页"
    pieces = [f"尝试：{requested_label}"]
    if target and target not in {"protected_resource", "System setting"}:
        pieces.append(target)
    if status:
        pieces.append(status)
    if reason:
        pieces.append(reason[:240])
    if path and path != "/":
        pieces.append(path[:160])
    return " · ".join(pieces)


def _operation_summary(log: OperationLog, details: dict) -> str | None:
    """Render stable Team references for import audit rows without credentials."""
    if log.action not in {"team.import.api", "team.import.api.execute"}:
        return None
    refs = details.get("team_refs") if isinstance(details, dict) else None
    if not isinstance(refs, list) or not refs:
        return None
    labels = []
    for ref in refs[:12]:
        if not isinstance(ref, dict):
            continue
        team_id = ref.get("team_id")
        account_id = str(ref.get("account_id") or "").strip()
        outcome = str(ref.get("outcome") or "").strip()
        outcome_label = {"imported": "新增", "overwritten": "覆盖", "duplicate": "重复"}.get(outcome, "处理")
        if isinstance(team_id, int) and account_id:
            labels.append(f"{outcome_label} Team #{team_id} · {account_id[:48]}")
        elif isinstance(team_id, int):
            labels.append(f"{outcome_label} Team #{team_id}")
    return "；".join(labels) if labels else None


ACTION_ACTOR_LABELS = {
    "redemption.completed": "用户自助兑换",
    "record.withdraw": "管理员撤销兑换码",
    "team.member.remove": "管理员移除成员",
    "team.member.invite": "管理员新增成员",
    "team.member.seat_type.update": "管理员切换成员席位",
    "team.invite.revoke": "管理员撤回邀请",
    "code.restored.after_leave": "成员离开后恢复",
    "code.destroyed.after_leave": "成员离开后销毁",
    "code.destroyed.anonymous_member": "匿名成员清退后销毁卡密",
    "code.expired.auto": "系统自动撤销",
    "code.invalid.cleanup": "系统销毁无效码",
    "system.member.warranty_auto_kick": "系统质保到期踢人",
    "system.member.unauthorized_auto_kick": "系统清退非授权成员",
    "system.member.identity_verification_pending": "系统自动核验成员 UID",
    "system.member.admin_invited_auto_kick": "系统清退过期后台邀请",
    "code.update": "管理员编辑兑换码",
    "code.bulk_update": "管理员批量修改兑换码",
    "code.generate": "管理员生成兑换码",
    "code.delete": "管理员删除兑换码",
    "code.batch_delete": "管理员批量删除兑换码",
}


def _summary(log: OperationLog) -> dict:
    actor_label = "管理员手动任务" if log.actor_type == "admin" else (
        "API 任务" if log.actor_type == "api_client" else (
            "系统自动任务" if log.actor_type == "system" or log.source == "system" else (
                "匿名请求" if log.actor_type == "anonymous" else "已登录用户"
            )
        )
    )
    actor_display = ACTION_ACTOR_LABELS.get(log.action) or actor_label
    if log.result == "denied":
        source_label = "API 请求" if str(log.path or "").startswith("/api/") else actor_label
        actor_display = f"{source_label} · {log.ip}" if log.ip and log.ip != "unknown" else source_label
    details = _stored_details(log)
    action = _effective_action(log, details)
    target_label = safe_audit_text(log.target_label, preserve_email=True)
    if str(log.target_type or "").startswith("redemption_code") or log.category == "code":
        target_label = short_redemption_code(log.target_label) if log.target_label else None
    target_defaults = {"agent_session": "会员登录会话", "seat_inventory": "会员可用席位库存",
                       "agent_order": "会员订单", "card_product": "商品", "warranty_card": "质保卡",
                       "warranty_operation": "质保卡处理任务", "redemption_code": "兑换码",
                       "team": "Team 工作区", "team_member": "工作区成员", "setting": "系统设置"}
    target_display = target_label or _TARGET_DEFAULTS.get(action) or target_defaults.get(log.target_type)
    if not target_display:
        target_display = _safe_log_path(log, details) or CATEGORY_LABELS.get(log.category, "业务对象")
    denial_summary = _denial_summary(log, details)
    operation_summary = _operation_summary(log, details)
    requested_path = str(details.get("request_path") or log.path or "").strip()
    is_agent_login_redirect = bool(
        log.result == "denied"
        and log.http_status in {301, 302, 303, 307, 308}
        and requested_path.rstrip("/") == "/agent"
    )
    action_label = _action_label(log, details)
    result_label = RESULT_LABELS.get(log.result, log.result)
    failure_reason, reason_recorded = _failure_reason(log, details)
    display_message = safe_audit_text(log.message)
    if str(log.target_type or "").startswith("redemption_code") or log.category == "code":
        display_message = None
    if failure_reason:
        display_message = failure_reason
    elif not display_message or display_message in _GENERIC_MESSAGES:
        display_message = f"{action_label}：{result_label or '已记录'}"
    if log.action == "team.invite.revoke" and log.result == "success" and "绑定卡密已销毁" in str(log.message or ""):
        count = details.get("destroyed_count")
        display_message = (f"邀请已撤回；已同步销毁 {count} 张绑定卡密" if type(count) is int and count > 0
                           else "邀请已撤回；没有需要销毁的活动绑定卡密" if count == 0 and type(count) is int
                           else "邀请已撤回；历史日志未记录关联卡密销毁数量")
    business_message = display_message
    if not operation_summary:
        operation_summary = " · ".join(str(value) for value in (action_label, target_display, result_label, failure_reason) if value)
    if is_agent_login_redirect:
        action_label = "未登录访问会员后台"
        result_label = "已跳转"
        target_display = "会员后台"
        display_message = "未登录，已正常跳转至会员登录页"
        business_message = display_message
        failure_reason, reason_recorded = None, False
        operation_summary = f"{action_label} · {target_display} · {display_message}"
    projection = {
        "id": log.id,
        "created_at": _iso(log.created_at),
        "request_id": log.request_id,
        "parent_request_id": log.parent_request_id,
        "source": log.source,
        "actor_type": log.actor_type,
        "actor_id": log.actor_id,
        "actor_name": safe_audit_text(log.actor_name, preserve_email=True),
        "actor_label": actor_label,
        "actor_display": safe_audit_text(actor_display, preserve_email=True),
        "auth_method": log.auth_method,
        "method": log.method,
        "path": _safe_log_path(log, details),
        "route_name": log.route_name,
        "action": log.action if not str(log.action or "").startswith("admin.write.") else f"request.{str(log.method or 'unknown').lower()}",
        "effective_action": action if not action.startswith("admin.write.") else f"request.{str(log.method or 'unknown').lower()}",
        "action_label": action_label,
        "category": log.category,
        "category_label": CATEGORY_LABELS.get(log.category, log.category),
        "target_type": log.target_type,
        "target_id": fingerprint(log.target_id, purpose="redemption-code") if log.target_id and (str(log.target_type or "").startswith("redemption_code") or log.category == "code") and not str(log.target_id).startswith("hmac-sha256:") else log.target_id,
        "target_label": target_label,
        "target_display": target_display,
        "result": log.result,
        "result_label": result_label,
        "http_status": log.http_status,
        "duration_ms": log.duration_ms,
        "error_code": log.error_code,
        "message": display_message,
        "business_message": business_message,
        "failure_reason": failure_reason,
        "reason_recorded": reason_recorded,
        "denial_summary": denial_summary,
        "operation_summary": operation_summary,
        "requested_action": action if log.result == "denied" else None,
        "requested_path": _safe_log_path(log, details) if log.result == "denied" else None,
        "denial_detail": safe_audit_text(details.get("denial_detail")),
    }
    return {key: safe_audit_text(value, preserve_email=True) if isinstance(value, str) else value
            for key, value in projection.items()}


def _detail(log: OperationLog) -> dict:
    result = _summary(log)
    details = _stored_details(log)
    raw_email = None
    if isinstance(details, dict):
        for key in ("email", "member_email", "user_email", "owner_email"):
            value = details.get(key)
            if isinstance(value, str) and value.strip():
                raw_email = value.strip()[:120]
                break
    result.update({
        "session_fingerprint": log.session_fingerprint,
        "ip": safe_audit_text(log.ip),
        "peer_ip": safe_audit_text(log.peer_ip),
        "user_agent": safe_audit_text(log.user_agent),
        "target_email": raw_email,
        "details": details,
    })
    return result


@router.get("", response_class=HTMLResponse, name="operation_logs_page")
async def operation_logs_page(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    action: Optional[str] = None,
    category: Optional[str] = None,
    result: Optional[str] = None,
    source: Optional[str] = None,
    actor_type: Optional[str] = None,
    actor_id: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    request_id: Optional[str] = None,
    http_status: Optional[int] = Query(None, ge=100, le=599),
    ip: Optional[str] = None,
    method: Optional[str] = None,
    path: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    keyword: Optional[str] = Query(None, max_length=200),
    include_system: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_session_admin),
):
    from app.main import templates
    from app.routes.admin import build_admin_base_context

    context = await build_admin_base_context(
        request, db, current_user, "operation_logs"
    )

    data = await audit_service.query_logs(
        db,
        page=page,
        per_page=per_page,
        action=action,
        category=category,
        result=result,
        source=source,
        actor_type=actor_type,
        actor_id=actor_id,
        target_type=target_type,
        target_id=target_id,
        request_id=request_id,
        http_status=http_status,
        ip=ip,
        method=method,
        path=path,
        started_at=_parse_date(start_date),
        ended_at=_parse_date(end_date, end_of_day=True),
        search=keyword,
        include_system=include_system,
        business_only=not include_system,
    )
    context.update({
        "items": [_summary(item) for item in data["items"]],
        "pagination": {
            "current_page": data["page"],
            "per_page": data["per_page"],
            "total": data["total"],
            "total_pages": data["total_pages"],
        },
        "filters": {
            "action": action or "",
            "category": category or "",
            "result": result or "",
            "actor_type": actor_type or "",
            "actor_id": actor_id or "",
            "target_type": target_type or "",
            "target_id": target_id or "",
            "source": source or "",
            "request_id": request_id or "",
            "http_status": http_status or "",
            "ip": ip or "",
            "method": method or "",
            "path": path or "",
            "keyword": keyword or "",
            "start_date": start_date or "",
            "end_date": end_date or "",
            "include_system": include_system,
        },
    })
    return templates.TemplateResponse(
        request,
        "admin/operation_logs.html",
        context,
    )


@router.get("/api", name="operation_logs_list")
async def list_operation_logs(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    action: Optional[str] = None,
    category: Optional[str] = None,
    result: Optional[str] = None,
    source: Optional[str] = None,
    actor_type: Optional[str] = None,
    actor_id: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    request_id: Optional[str] = None,
    http_status: Optional[int] = Query(None, ge=100, le=599),
    ip: Optional[str] = None,
    method: Optional[str] = None,
    path: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    keyword: Optional[str] = Query(None, max_length=200),
    include_system: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_session_admin),
):
    data = await audit_service.query_logs(
        db,
        page=page,
        per_page=per_page,
        action=action,
        category=category,
        result=result,
        source=source,
        actor_type=actor_type,
        actor_id=actor_id,
        target_type=target_type,
        target_id=target_id,
        request_id=request_id,
        http_status=http_status,
        ip=ip,
        method=method,
        path=path,
        started_at=_parse_date(start_date),
        ended_at=_parse_date(end_date, end_of_day=True),
        search=keyword,
        include_system=include_system,
        business_only=not include_system,
    )
    return {
        "items": [_summary(item) for item in data["items"]],
        "total": data["total"],
        "page": data["page"],
        "per_page": data["per_page"],
        "total_pages": data["total_pages"],
    }


@router.get("/api/{log_id}", name="operation_log_detail")
async def operation_log_detail(
    log_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_session_admin),
):
    log = await audit_service.get_log(db, log_id)
    if log is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="操作日志不存在",
        )
    return _detail(log)
