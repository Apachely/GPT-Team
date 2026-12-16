"""Read-only mailbox usage projection, independent of the worker state machine."""
from sqlalchemy import or_, select

from app.models import ProvisioningJob, ProvisioningMailbox, CredentialAsset
from app.register.models import RegisteredAccount


USED_STATES = ("queued", "processing", "consumed", "failed", "manual_required")
USAGE_OPTIONS = [("unused", "未使用"), ("used", "已使用")]
REGISTRATION_LABELS = {
    "not_started": "未注册",
    "queued": "待注册",
    "processing": "注册中",
    "completed": "已注册",
    "sms_pending": "已注册，待接码",
    "retryable_failed": "注册失败",
    "permanent_failed": "注册失败",
    "failed": "注册失败",
    "manual_required": "待人工处理",
    "paused": "已暂停",
    "quarantined": "已隔离",
    "cancelled": "已取消",
    "unknown": "待确认",
    "account_exists": "已有账号记录",
    "account_pending":"账号待授权",
    "account_authorized":"账号已授权",
    "account_authorizing":"账号授权中",
    "asset_exists":"已有成品记录",
    "executor_missing":"执行器未配置",
}


def used_expression():
    has_job = select(ProvisioningJob.id).where(
        ProvisioningJob.mailbox_id == ProvisioningMailbox.id,
        or_(ProvisioningJob.error_code.is_(None),ProvisioningJob.error_code!="BATCH_CANCELLED",ProvisioningJob.attempt_count>0),
    ).correlate(ProvisioningMailbox).exists()
    return or_(
        has_job,
        select(CredentialAsset.id).where(CredentialAsset.email_normalized==ProvisioningMailbox.email_normalized).correlate(ProvisioningMailbox).exists(),
        select(RegisteredAccount.id).where(RegisteredAccount.email==ProvisioningMailbox.email_normalized).correlate(ProvisioningMailbox).exists(),
        ProvisioningMailbox.status.in_(USED_STATES),
        ProvisioningMailbox.attempt_count > 0,
        ProvisioningMailbox.last_error_code == "TASK_DELETED",
    ).is_(True)


def describe_usage(mailbox, job, *, known_account=False, account=None):
    cancelled_unused=job is not None and job.error_code=="BATCH_CANCELLED" and not job.attempt_count
    used = bool(
        known_account or (job is not None and not cancelled_unused) or mailbox.status in USED_STATES
        or (mailbox.attempt_count or 0) > 0 or mailbox.last_error_code == "TASK_DELETED"
    )
    if job is not None:
        registration = job.status if job.status in REGISTRATION_LABELS else "unknown"
        if cancelled_unused:
            registration="cancelled"
        # The executor parks registered accounts while phone verification is pending.
        if job.status == "paused" and job.error_code == "SMS_PENDING" and job.stage == "completed":
            registration = "sms_pending"
    elif mailbox.status == "consumed" or used:
        # A consumed source alone does not prove successful account registration.
        registration = "unknown"
    elif mailbox.status == "quarantined":
        registration = "quarantined"
    else:
        registration = "not_started"
    if known_account and registration in {"not_started","unknown","manual_required"}:
        registration="account_exists"
    hint = {
        "sms_pending": "已有账号记录，手机验证尚未完成；可在账号工作台补授权。",
        "paused": "任务已暂停；可在账号工作台查看日志和批次状态。",
        "manual_required": "注册流程已停止，需要检查任务日志并处理原因后再重试；不代表正在排队。",
    }.get(registration, "")
    if registration == "manual_required" and job.error_code == "PROVIDER_ADAPTER_REQUIRED":
        hint = "此前任务因注册执行器未接入而停止；请检查当前运行配置后再重试。"
        registration="executor_missing"
    if account is not None:
        registration="account_authorized" if account.oauth_status=="completed" else "account_authorizing" if account.oauth_status=="running" else "account_pending"
        phone={"pending":"曾检测到手机验证，尚未完成", "submitted":"短信已提交，等待授权回调确认", "done":"手机验证后已确认授权回调"}.get(account.sms_verified,"未确认需要手机验证")
        hint=f"邮箱已关联账号 #{account.id}；{phone}。后续在账号工作台继续授权，不要重新注册。"
    elif known_account:
        registration="asset_exists"
        hint="邮箱已关联成品库存，不再作为未用邮箱分配。"
    return {
        "usage_status": "used" if used else "unused",
        "usage_status_label": "已使用" if used else "未使用",
        "registration_status": registration,
        "registration_status_label": REGISTRATION_LABELS[registration],
        "registration_status_hint": hint,
    }
