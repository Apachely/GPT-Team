"""新增数据模型：注册账号库（注册链路的落点）与工作区池（独立加队功能）。"""
from __future__ import annotations

from sqlalchemy import Column, Integer, String, Text, DateTime, Index, CheckConstraint, ForeignKey, text
from app.database import Base
from app.utils.time_utils import get_now
from app.utils.encrypted_type import EncryptedText


class RegisteredAccount(Base):
    """浏览器注册成功后的账号（注册链路终点；加队/出售由独立功能推进）。"""

    __tablename__ = "registered_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, unique=True, index=True)
    chatgpt_password = Column(EncryptedText, nullable=True)
    chatgpt_totp_secret = Column(EncryptedText, nullable=True)
    access_token = Column(EncryptedText, nullable=True)
    session_token = Column(EncryptedText, nullable=True)
    refresh_token = Column(EncryptedText, nullable=True)
    id_token = Column(EncryptedText, nullable=True)
    oauth_access_token = Column(EncryptedText, nullable=True)
    oauth_account_id = Column(String(255), nullable=True)
    oauth_status = Column(String(32), nullable=False, default="pending", server_default="pending")
    oauth_error = Column(String(512), nullable=True)
    oauth_checked_at = Column(DateTime, nullable=True)
    oauth_run_token = Column(String(64), nullable=True)
    oauth_lease_expires_at = Column(DateTime, nullable=True)
    # Registration/OAuth success is not evidence that an account is still alive.
    liveness_status = Column(String(32), nullable=False, default="unchecked", server_default="unchecked")
    liveness_checked_at = Column(DateTime, nullable=True)
    liveness_message = Column(String(512), nullable=True)
    account_id = Column(String(255), nullable=True)
    chatgpt_account_id = Column(String(255), nullable=True)
    organization_id = Column(String(255), nullable=True)
    device_id = Column(String(255), nullable=True)
    verification_url_encrypted = Column(Text, nullable=True)   # 邮箱收码 URL（加队/修复时 OTP 登录用，加密保存）
    sms_verified = Column(String(32), nullable=False, default="none", server_default="none")
    phone_number = Column(String(64), nullable=True)           # 接码使用的手机号
    password_set = Column(String(1), nullable=False, default="1", server_default="1")  # 1=注册时已设置密码 / 0=免密注册（生成密码未绑定）
    # ---- 加入工作区（独立功能）状态 ----
    workspace_type = Column(String(32), nullable=True)          # standard / premium / NULL
    join_status = Column(String(32), nullable=False, default="none", server_default="none")
    join_error = Column(String(512), nullable=True)
    assigned_pool_id = Column(Integer, nullable=True)
    team_account_id = Column(String(255), nullable=True)
    team_name = Column(String(255), nullable=True)
    expires_at = Column(DateTime, nullable=True)                 # 团队订阅到期
    # ---- 出售状态 ----
    sell_status = Column(String(32), nullable=False, default="pending", server_default="pending")
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="SET NULL"), nullable=True)
    source_job_id = Column(Integer, ForeignKey("provisioning_jobs.id", ondelete="SET NULL"), nullable=True)
    archived_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_registered_accounts_join", "join_status", "workspace_type"),
        Index("idx_registered_accounts_sell", "sell_status"),
    )


class RefreshJob(Base):
    """前台 401 重新授权任务（兑换页上传 JSON 修复）。"""

    __tablename__ = "refresh_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_uuid = Column(String(64), nullable=False, unique=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="CASCADE"), nullable=False)
    delivery_id = Column(Integer, ForeignKey("credential_delivery_records.id", ondelete="RESTRICT"), nullable=True)
    email_masked = Column(String(255), nullable=True)
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    result_json = Column(Text, nullable=True)
    events_json = Column(Text, nullable=False, default="[]", server_default="[]")
    error_code = Column(String(128), nullable=True)
    error_message = Column(String(512), nullable=True)
    download_token_hash = Column(String(128), nullable=True)
    download_token_expires_at = Column(DateTime, nullable=True)
    download_token_consumed_at = Column(DateTime, nullable=True)
    run_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    ip_hash = Column(String(64), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_refresh_jobs_status", "status"),
        Index("idx_refresh_jobs_asset", "asset_id"),
        Index("uq_refresh_jobs_active_asset", "asset_id", unique=True,
              sqlite_where=text("status IN ('pending', 'running')")),
    )


class WorkspacePool(Base):
    """标准/高级工作区池（加队功能的分配来源）。"""

    __tablename__ = "workspace_pools"

    id = Column(Integer, primary_key=True, autoincrement=True)
    seat_type = Column(String(32), nullable=False)               # standard / premium
    team_name = Column(String(255), nullable=True)
    team_account_id = Column(String(255), nullable=True)         # 团队账号 id（回查/刷新用）
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    total_seats = Column(Integer, nullable=False, default=0, server_default="0")
    used_seats = Column(Integer, nullable=False, default=0, server_default="0")
    reserved_seats = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(32), nullable=False, default="active", server_default="active")
    note = Column(String(512), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_workspace_pools_type_status", "seat_type", "status"),
        CheckConstraint("seat_type IN ('standard', 'premium')", name="ck_workspace_pools_seat_type"),
        CheckConstraint("total_seats >= 0 AND used_seats >= 0 AND reserved_seats >= 0", name="ck_workspace_pools_capacity_nonnegative"),
    )


class AccountQuotaSnapshot(Base):
    __tablename__ = "account_quota_snapshots"

    id = Column(Integer, primary_key=True)
    subject_type = Column(String(16), nullable=False)
    subject_id = Column(Integer, nullable=False)
    credential_fingerprint = Column(String(64), nullable=False)
    windows_json = Column(Text, nullable=False, default="[]")
    status = Column(String(24), nullable=False, default="unknown")
    checked_at = Column(DateTime, nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    error_message = Column(String(255), nullable=True)
    plan_type = Column(String(64), nullable=True)
    plan_checked_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("uq_quota_subject", "subject_type", "subject_id", unique=True),
        CheckConstraint("subject_type IN ('accounts', 'assets')", name="ck_quota_subject_type"),
    )


class AccountOperation(Base):
    __tablename__ = "account_operations"

    id = Column(Integer, primary_key=True)
    operation_uuid = Column(String(64), nullable=False, unique=True)
    operation = Column(String(32), nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending")
    results_json = Column(Text, nullable=False, default="[]")
    events_json = Column(Text, nullable=False, default="[]", server_default="[]")
    cursor = Column(Integer, nullable=False, default=0)
    total = Column(Integer, nullable=False)
    created_by = Column(Integer, nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    request_fingerprint = Column(String(64), nullable=False)
    started_at = Column(DateTime, nullable=True)
    run_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    error_message = Column(String(512), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("uq_account_operations_idempotency", "created_by", "idempotency_key", unique=True),
        Index("idx_account_operations_status", "status"),
    )
