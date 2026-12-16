"""
数据库模型定义
定义所有数据库表的 SQLAlchemy 模型
"""
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    text,
)
from sqlalchemy.orm import relationship, synonym
from sqlalchemy.sql import func
from app.database import Base
from app.utils.time_utils import get_now


class Team(Base):
    """Team 信息表"""
    __tablename__ = "teams"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, comment="Team 管理员邮箱")
    access_token_encrypted = Column(Text, nullable=False, comment="加密存储的 AT")
    id_token_encrypted = Column(Text, comment="加密存储的 ID Token")
    refresh_token_encrypted = Column(Text, comment="加密存储的 RT")
    session_token_encrypted = Column(Text, comment="加密存储的 Session Token")
    client_id = Column(String(100), comment="OAuth Client ID")
    encryption_key_id = Column(String(50), comment="加密密钥 ID")
    account_id = Column(String(100), comment="当前使用的 account-id")
    team_name = Column(String(255), comment="Team 名称")
    plan_type = Column(String(50), comment="计划类型")
    subscription_plan = Column(String(100), comment="订阅计划")
    expires_at = Column(DateTime, comment="订阅到期时间")
    seat_price_quote_json = Column(Text, nullable=True, comment="手动查询的新增一席报价、人民币汇率及账单时间快照")
    seat_price_checked_at = Column(DateTime, nullable=True, comment="最近席位报价查询开始时间")
    current_members = Column(Integer, default=0, comment="当前成员数")
    reserved_members = Column(Integer, nullable=False, default=0, comment="代理订单已锁定、尚未兑换的席位数")
    max_members = Column(Integer, default=6, comment="最大成员数")
    status = Column(String(20), default="active", comment="状态: active/full/expired/delinquent/deactivated/error/banned/deleted")
    redemption_enabled = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("1"),
        comment="是否允许前台兑换；管理员关闭后同步不得自动恢复",
    )
    redemption_disabled_reason = Column(String(255), nullable=True, comment="管理员关闭兑换原因")
    redemption_retry_at = Column(DateTime, nullable=True, index=True, comment="429自动暂停的下次复查时间；NULL不自动开启")
    standard_seat_limit = Column(
        Integer,
        nullable=True,
        comment="标准席位本地可售上限；NULL 或 official 表示跟随官方容量",
    )
    standard_seat_limit_source = Column(
        String(16),
        nullable=False,
        default="official",
        server_default="official",
        comment="标准席位上限来源: official/manual",
    )
    account_role = Column(String(50), comment="账号角色: account-owner/standard-user 等")
    device_code_auth_enabled = Column(Boolean, default=False, comment="是否开启设备代码身份验证")
    warranty_seat_enabled = Column(Boolean, default=False, comment="是否作为质保兑换码分流目标 Team")
    warranty_standard_enabled = Column(Boolean, nullable=True, comment="标准席位质保分流；NULL继承旧整号设置")
    warranty_premium_enabled = Column(Boolean, nullable=True, comment="高级席位质保分流；NULL继承旧整号设置")
    error_count = Column(Integer, default=0, comment="连续报错次数")
    last_sync = Column(DateTime, comment="最后同步时间")
    created_at = Column(DateTime, default=get_now, comment="创建时间")
    pool_type = Column(String(20), default="normal", comment="池类型: normal/welfare")
    seat_source = Column(String(20), default="default", comment="席位上限来源: real(解析自OpenAI)/default(回退默认值)")
    remote_maximum_seats = Column(Integer, nullable=True, comment="OpenAI 官方返回的工作区总席位上限")
    remote_seats_entitled = Column(Integer, nullable=True, comment="OpenAI 官方返回的可使用席位数 seats_entitled")
    remote_seat_type_counts = Column(Text, nullable=True, comment="OpenAI 官方返回的席位类型数量 JSON")
    remote_seat_capacity = Column(Text, nullable=True, comment="OpenAI 官方订阅返回的分类型席位容量 JSON")
    remote_usage_limits = Column(Text, nullable=True, comment="OpenAI 官方返回的额度窗口 JSON")
    remote_seat_synced_at = Column(DateTime, nullable=True, comment="官方席位快照读取时间")
    identity_status = Column(String(20), nullable=False, default="valid", server_default="valid",
                             comment="上游工作区身份状态: valid/invalid")
    identity_error = Column(String(128), nullable=True, comment="身份同步异常代码")
    identity_checked_at = Column(DateTime, nullable=True, comment="最近身份核验时间")

    # 关系
    team_accounts = relationship("TeamAccount", back_populates="team", cascade="all, delete-orphan")
    redemption_records = relationship("RedemptionRecord", back_populates="team", cascade="all, delete-orphan")
    email_mappings = relationship("TeamEmailMapping", back_populates="team", cascade="all, delete-orphan")
    seat_pools = relationship("TeamSeatPool", back_populates="team", cascade="all, delete-orphan")

    # 索引
    __table_args__ = (
        Index("idx_status", "status"),
    )


class TeamAccount(Base):
    """Team Account 关联表"""
    __tablename__ = "team_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    account_id = Column(String(100), nullable=False, comment="Account ID")
    account_name = Column(String(255), comment="Account 名称")
    is_primary = Column(Boolean, default=False, comment="是否为主 Account")
    created_at = Column(DateTime, default=get_now, comment="创建时间")

    # 关系
    team = relationship("Team", back_populates="team_accounts")

    # 唯一约束
    __table_args__ = (
        Index("idx_team_account", "team_id", "account_id", unique=True),
    )


class TeamEmailMapping(Base):
    """Team 与邮箱关系映射表"""
    __tablename__ = "team_email_mappings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    email = Column(String(255), nullable=False, comment="成员邮箱(统一存小写)")
    seat_type = Column(String(64), nullable=False, default="default", server_default="default", comment="OpenAI 成员席位类型")
    status = Column(String(20), default="invited", nullable=False, comment="状态: invited/joined/removed")
    source = Column(String(20), default="sync", nullable=False, comment="来源: redeem/admin_add/sync/api")
    is_admin_invited = Column(
        Boolean,
        default=False,
        nullable=False,
        comment="是否由后台管理员手工邀请（永久标记，自动同步流程不会覆盖）",
    )
    last_seen_at = Column(DateTime, default=get_now, comment="最后一次确认该状态的时间")
    missing_sync_count = Column(Integer, default=0, nullable=False, comment="连续同步缺失次数")
    created_at = Column(DateTime, default=get_now, comment="创建时间")
    updated_at = Column(DateTime, default=get_now, onupdate=get_now, comment="更新时间")

    # 关系
    team = relationship("Team", back_populates="email_mappings")

    # 索引
    __table_args__ = (
        Index("idx_team_email_unique", "team_id", "email", unique=True),
        Index("idx_team_email_email", "email"),
        Index("idx_team_email_status", "team_id", "status"),
        Index("idx_team_email_mappings_email_history", func.lower(func.trim(email))),
    )


class RedemptionCode(Base):
    """兑换码表"""
    __tablename__ = "redemption_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(32), unique=True, nullable=False, comment="兑换码")
    status = Column(String(20), default="unused", comment="状态: unused/used/expired/warranty_active")
    created_at = Column(DateTime, default=get_now, comment="创建时间")
    expires_at = Column(DateTime, comment="过期时间")
    available_at = Column(DateTime, nullable=True, comment="下单占位商品结束缓冲并开始计时的时间")
    absolute_expires_at = Column(DateTime, nullable=True, comment="固定计时规则生成的绝对失效时间")
    fixed_expires_at = Column(DateTime, nullable=True, comment="商品统一到期时间的发卡快照")
    used_by_email = Column(String(255), comment="使用者邮箱")
    used_team_id = Column(Integer, ForeignKey("teams.id"), comment="使用的 Team ID")
    workspace_policy_json = Column(Text, nullable=True, comment="发卡时快照的可用 Team 范围")
    used_at = Column(DateTime, comment="使用时间")
    has_warranty = Column(Boolean, default=False, comment="是否为质保兑换码")
    warranty_days = Column(Integer, default=30, comment="质保时长(天，兼容旧数据)")
    warranty_hours = Column(Integer, nullable=True, comment="精确质保时长(小时); NULL=按 warranty_days 计算")
    extension_days = Column(Integer, default=0, comment="人工延长累计天数")
    legacy_usage_period_days = Column(
        Integer, nullable=True,
        comment="迁入旧卡的普通使用天数；NULL遵循现网设置，不重置任何原始计时字段",
    )
    warranty_expires_at = Column(DateTime, comment="质保到期时间(首次使用后根据质保时长计算)")
    pool_type = Column(String(20), default="normal", comment="兑换池类型: normal/welfare")
    reusable_by_seat = Column(Boolean, default=False, comment="是否可按席位重复使用")
    # reusable_by_seat is retained only for one-time migration inspection.
    redemption_policy = Column(String(32), nullable=False, default="standard", server_default="standard")
    max_redemptions = Column(Integer, nullable=True)
    max_bindings = Column(Integer, nullable=True)
    used_redemptions = Column(Integer, nullable=True, default=0, server_default="0")
    reserved_redemptions = Column(Integer, nullable=False, default=0, server_default="0")
    warranty_start_mode = Column(String(32), nullable=True)
    warranty_duration_hours = Column(Integer, nullable=True)
    warranty_started_at = Column(DateTime, nullable=True)
    warranty_deadline = Column(DateTime, nullable=True)
    activation_deadline = Column(DateTime, nullable=True)
    warranty_state = Column(String(32), nullable=False, default="inactive", server_default="inactive")
    warranty_version = Column(Integer, nullable=False, default=1, server_default="1")
    warranty_close_reason = Column(String(255), nullable=True)
    warranty_closed_at = Column(DateTime, nullable=True)
    valid_hours_after_redeem = Column(
        Integer,
        nullable=True,
        comment="兑换后有效时长(小时); NULL=不启用时效语义, 按传统按天字段判定",
    )
    valid_until_at = Column(
        DateTime,
        nullable=True,
        comment="卡密绝对到期时间; 起算点由生成规则决定，独立于质保字段",
    )
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="SET NULL"), nullable=True, comment="代理商品套餐")
    delivery_mode_snapshot = Column(
        String(16), nullable=False, default="invite", server_default="invite",
        comment="交付方式快照: invite/json；生成后不可变"
    )
    created_by_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True, comment="即时生成该卡密的代理")
    seat_type = Column(String(32), nullable=False, default="standard", server_default="standard", comment="兑换席位类型: standard/premium")
    redeeming_at = Column(DateTime, nullable=True, comment="跨进程兑换占领时间；超时后可安全重试")
    redeeming_token = Column(String(64), nullable=True, comment="跨进程兑换占领令牌")

    # 关系
    redemption_records = relationship("RedemptionRecord", back_populates="redemption_code")
    product = relationship("CardProduct", foreign_keys=[product_id], back_populates="redemption_codes")
    created_by_agent = relationship("Account", foreign_keys=[created_by_agent_id])

    # 索引
    __table_args__ = (
        Index("idx_code_status", "code", "status"),
        Index("idx_code_pool_created", "pool_type", "created_at", "id"),
        Index("idx_redemption_codes_email_history", func.lower(func.trim(used_by_email))),
    )


class RedemptionRecord(Base):
    """使用记录表"""
    __tablename__ = "redemption_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False, comment="用户邮箱")
    code = Column(String(32), ForeignKey("redemption_codes.code"), nullable=False, comment="兑换码")
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False, comment="Team ID")
    account_id = Column(String(100), nullable=False, comment="Account ID")
    redeemed_at = Column(DateTime, default=get_now, comment="兑换时间")
    is_warranty_redemption = Column(Boolean, default=False, comment="是否为质保兑换")
    status = Column(
        String(20),
        default="active",
        server_default="active",
        nullable=False,
        comment="记录状态: active/revoked/expired",
    )
    revoked_at = Column(DateTime, comment="撤销或失效时间")
    revoke_reason = Column(String(100), comment="撤销或失效原因")
    seat_type = Column(String(32), nullable=False, default="standard", server_default="standard", comment="实际使用的席位类型: standard/premium")
    member_user_id = Column(String(255), nullable=True)
    identity_verified_at = Column(DateTime, nullable=True)
    identity_evidence_type = Column(String(32), nullable=True)

    # 关系
    team = relationship("Team", back_populates="redemption_records")
    redemption_code = relationship("RedemptionCode", back_populates="redemption_records")

    # 索引
    __table_args__ = (
        Index("idx_email", "email"),
        Index("idx_redemption_records_email_history", func.lower(func.trim(email))),
        Index("idx_redemption_record_code_status", "code", "status"),
        Index("idx_redemption_record_member", "account_id", "member_user_id", "status"),
    )


class StandardSeatReinvite(Base):
    """标准席位"发送成功但官方未落位"的有界补发计数。

    审计日志是异步入队、可能被丢弃，不能作为限流依据；这里用可靠事务存储
    保证"绝不无限邀请"。
    """
    __tablename__ = "standard_seat_reinvites"

    record_id = Column(Integer, ForeignKey("redemption_records.id", ondelete="CASCADE"), primary_key=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_attempt_at = Column(DateTime, nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    verification_state = Column(String(32), nullable=False, default="pending", server_default="pending")
    exhausted_notified = Column(Boolean, nullable=False, default=False, server_default="0")
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now)


class RedemptionQueueJob(Base):
    """Durable confirmed redemptions; delivery facts remain in their original tables."""
    __tablename__ = "redemption_queue_jobs"
    id = Column(Integer, primary_key=True)
    public_id = Column(String(64), nullable=False, unique=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    token_encrypted = Column(Text, nullable=False)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=False)
    receipt_id = Column(Integer, ForeignKey("customer_action_receipts.id", ondelete="RESTRICT"), nullable=False, unique=True)
    confirmation_nonce = Column(String(64), nullable=False, unique=True)
    request_fingerprint = Column(String(64), nullable=False)
    payload_encrypted = Column(Text, nullable=False)
    subject_json = Column(Text, nullable=False)
    email = Column(String(255), nullable=True)
    delivery_mode = Column(String(16), nullable=False)
    status = Column(String(24), nullable=False, default="queued")
    stage = Column(String(48), nullable=False, default="queued")
    message = Column(String(512), nullable=True)
    run_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    invite_phase = Column(String(24), nullable=False, default="none")
    target_team_id = Column(Integer, ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True)
    claim_token = Column(String(64), nullable=True)
    redemption_record_id = Column(Integer, ForeignKey("redemption_records.id", ondelete="RESTRICT"), nullable=True)
    delivery_record_id = Column(Integer, ForeignKey("credential_delivery_records.id", ondelete="RESTRICT"), nullable=True)
    result_encrypted = Column(Text, nullable=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    __table_args__ = (
        Index("idx_redemption_queue_state_order", "status", "id"),
        Index("idx_redemption_queue_jobs_email_history", func.lower(func.trim(email))),
        Index("uq_redemption_queue_active_code", "redemption_code_id", unique=True,
              sqlite_where=text("status IN ('queued','processing','needs_review')"),
              postgresql_where=text("status IN ('queued','processing','needs_review')")),
        CheckConstraint("status IN ('queued','processing','completed','failed','needs_review','cancelled')", name="ck_redemption_queue_status"),
    )


class RedemptionQueueConfirmation(Base):
    __tablename__ = "redemption_queue_confirmations"
    nonce = Column(String(64), primary_key=True)
    task_id = Column(Integer, ForeignKey("redemption_queue_jobs.id", ondelete="RESTRICT"), nullable=False, index=True)
    receipt_id = Column(Integer, ForeignKey("customer_action_receipts.id", ondelete="RESTRICT"), nullable=False, unique=True)
    subject_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)


class RedemptionQueueEvent(Base):
    __tablename__ = "redemption_queue_events"
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("redemption_queue_jobs.id", ondelete="RESTRICT"), nullable=False)
    stage = Column(String(48), nullable=False)
    message = Column(String(1024), nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_redemption_queue_events_task", "task_id", "id"),)


class Setting(Base):
    """系统设置表"""
    __tablename__ = "settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(100), unique=True, nullable=False, comment="配置项名称")
    value = Column(Text, comment="配置项值")
    description = Column(String(255), comment="配置项描述")
    created_at = Column(DateTime, default=get_now, comment="创建时间")
    updated_at = Column(DateTime, default=get_now, onupdate=get_now, comment="更新时间")

    # 索引
    __table_args__ = (
        Index("idx_key", "key"),
    )


class Announcement(Base):
    """前台公告表，支持多条公告、排序和展示时间窗口。"""
    __tablename__ = "announcements"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(255), nullable=False, comment="公告标题")
    markdown = Column(Text, nullable=False, default="", comment="安全渲染的 Markdown 内容")
    audience = Column(String(16), nullable=False, default="user", server_default="user", comment="发布范围: user/agent/all")
    display_mode = Column(String(16), nullable=False, default="scroll", server_default="scroll")
    template = Column(String(16), nullable=False, default="notice", server_default="notice")
    owner_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True)
    owner = relationship("Account", lazy="selectin")
    target_scope = Column(String(16), nullable=False, default="all", server_default="all")
    target_level_ranks = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    target_account_ids = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    target_customer_types = Column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    enabled = Column(Boolean, nullable=False, default=False, comment="是否启用")
    is_pinned = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    sort_order = Column(Integer, nullable=False, default=0, comment="升序展示顺序")
    starts_at = Column(DateTime, nullable=True, comment="展示开始时间；空表示不限制")
    ends_at = Column(DateTime, nullable=True, comment="展示结束时间；空表示不限制")
    created_at = Column(DateTime, nullable=False, default=get_now, comment="创建时间")
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now, comment="更新时间")

    __table_args__ = (
        Index("idx_announcements_enabled_sort", "enabled", "sort_order", "id"),
        Index("idx_announcements_window", "starts_at", "ends_at"),
        Index("idx_announcements_owner", "owner_agent_id", "enabled"),
        CheckConstraint("audience IN ('user', 'agent', 'all')", name="ck_announcements_audience"),
        CheckConstraint("target_scope IN ('all', 'selected')", name="ck_announcements_target_scope"),
        CheckConstraint("display_mode IN ('scroll', 'modal', 'both')", name="ck_announcements_display_mode"),
        CheckConstraint("template IN ('notice', 'promo', 'maintenance', 'urgent', 'policy')", name="ck_announcements_template"),
    )


class OperationLog(Base):
    """安全操作日志；刻意不与业务表建立外键，避免业务删除破坏审计历史。"""
    __tablename__ = "operation_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, default=get_now, comment="记录时间")
    request_id = Column(String(128), nullable=False, comment="请求或任务追踪 ID")
    parent_request_id = Column(String(128), comment="上游请求追踪 ID")
    source = Column(String(32), nullable=False, default="web", comment="来源: web/system")
    actor_type = Column(String(32), nullable=False, default="anonymous", comment="操作者类型")
    actor_id = Column(String(255), comment="操作者标识（敏感凭据仅保存 HMAC 指纹）")
    actor_name = Column(String(255), comment="操作者显示名")
    auth_method = Column(String(32), comment="认证方式: session/api_key/anonymous/system")
    session_fingerprint = Column(String(128), comment="Session Cookie 的 HMAC 指纹")
    ip = Column(String(128), comment="客户端 IP")
    peer_ip = Column(String(128), comment="直连对端 IP")
    user_agent = Column(String(512), comment="User-Agent")
    method = Column(String(16), comment="HTTP 方法")
    path = Column(String(512), comment="路由模板或安全归一化路径")
    route_name = Column(String(255), comment="ASGI 路由名称")
    action = Column(String(128), nullable=False, comment="稳定操作标识")
    category = Column(String(64), nullable=False, comment="操作分类")
    target_type = Column(String(64), comment="目标类型")
    target_id = Column(String(255), comment="目标标识")
    target_label = Column(String(255), comment="目标显示标签")
    result = Column(String(32), nullable=False, comment="success/failure/denied/error")
    http_status = Column(Integer, comment="HTTP 状态码")
    duration_ms = Column(Integer, comment="执行耗时（毫秒）")
    error_code = Column(String(128), comment="稳定错误码")
    message = Column(Text, comment="安全摘要")
    details_json = Column(Text, comment="已脱敏且限长的 JSON 详情")

    __table_args__ = (
        Index("idx_operation_logs_created_at", "created_at"),
        Index("idx_operation_logs_request_id", "request_id"),
        Index("idx_operation_logs_parent_request_id", "parent_request_id"),
        Index("idx_operation_logs_actor_created_at", "actor_type", "actor_id", "created_at"),
        Index("idx_operation_logs_action_created_at", "action", "created_at"),
        Index("idx_operation_logs_category_created_at", "category", "created_at"),
        Index("idx_operation_logs_result_created_at", "result", "created_at"),
        Index("idx_operation_logs_target_created_at", "target_type", "target_id", "created_at"),
        Index("idx_operation_logs_source_created_at", "source", "created_at"),
    )


class Account(Base):
    """代理平台账号与结算关系。金额字段均为整数 minor units。"""

    __tablename__ = "accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_uuid = Column(String(36), nullable=False, unique=True, default=lambda: str(__import__("uuid").uuid4()))
    # 对外只展示短随机编号；agent_uuid 仅用于内部绑定与审计。
    agent_no = Column(String(36), nullable=True, unique=True, comment="对外展示的短随机代理编号")
    username = Column(String(128), nullable=False, unique=True)
    email = Column(String(255), nullable=False, unique=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(32), nullable=False, default="agent")
    status = Column(String(32), nullable=False, default="active")
    cdk_enabled = Column(Boolean, nullable=False, default=True, server_default=text("1"), comment="是否允许发行代理CDK")
    supply_upload_enabled = Column(Boolean, nullable=False, default=False, server_default=text("0"), comment="是否允许提交账号供货")
    distribution_enabled = Column(Boolean, nullable=False, default=False, server_default=text("0"), comment="是否授权分销工作台")
    display_name = Column(String(255), nullable=True)
    email_verified_at = Column(DateTime, nullable=True)
    must_change_password = Column(Boolean, nullable=False, default=False, server_default=text("0"))
    session_version = Column(Integer, nullable=False, default=0)
    last_login_at = Column(DateTime, nullable=True)
    manual_level = Column(Integer, nullable=True)
    current_level_rank = Column(Integer, nullable=False, default=0)
    total_recharge_amount = Column(Integer, nullable=False, default=0)
    total_consumption_amount = Column(Integer, nullable=False, default=0)
    billing_parent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    billing_parent = relationship(
        "Account", remote_side=[id], back_populates="billing_children"
    )
    billing_children = relationship("Account", back_populates="billing_parent")
    wallet = relationship("AgentWallet", back_populates="agent", uselist=False, cascade="all, delete-orphan")
    applications = relationship(
        "AgentApplication", foreign_keys="AgentApplication.account_id", back_populates="account"
    )
    reviewed_applications = relationship(
        "AgentApplication", foreign_keys="AgentApplication.reviewed_by", back_populates="reviewer"
    )
    referrals = relationship(
        "AgentReferral", foreign_keys="AgentReferral.agent_id", back_populates="agent"
    )
    referred_agents = relationship(
        "AgentReferral", foreign_keys="AgentReferral.billing_parent_id", back_populates="referrer"
    )
    invite_codes = relationship(
        "AgentInviteCode", foreign_keys="AgentInviteCode.agent_id", back_populates="agent"
    )
    level_history = relationship("AgentLevelHistory", back_populates="agent")
    orders = relationship("AgentOrder", back_populates="agent")
    api_keys = relationship("ApiKey", back_populates="agent", cascade="all, delete-orphan")
    team_import_tasks = relationship("TeamImportTask", back_populates="agent")
    channel_profile = relationship("AgentChannelProfile", back_populates="agent", uselist=False, cascade="all, delete-orphan")

    __table_args__ = (
        Index("idx_accounts_status", "status"),
        Index("idx_accounts_billing_parent", "billing_parent_id"),
    )

    # These aliases keep the model compatible with callers that use the shorter
    # approved schema names while the project convention remains *_at.
    created = synonym("created_at")
    updated = synonym("updated_at")


class AgentChannelProfile(Base):
    """Per-agent purchase and after-sales channel shown to direct customers."""

    __tablename__ = "agent_channel_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, unique=True)
    purchase_url = Column(String(2000), nullable=True)
    contact_type = Column(String(32), nullable=True)
    contact_value = Column(String(255), nullable=True)
    support_note = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=text("1"))
    contact_confirmed_at = Column(DateTime, nullable=True)
    contact_policy_version = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account", back_populates="channel_profile")
    __table_args__ = (
        Index("idx_agent_channel_profiles_agent_enabled", "agent_id", "enabled"),
    )


class AgentApplication(Base):
    """代理申请及审核结果。"""

    __tablename__ = "agent_applications"

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    username = Column(String(128), nullable=True)
    email = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    contact_type = Column(String(16), nullable=True, comment="申请人联系方式类型: qq/wechat")
    contact_value = Column(String(128), nullable=True, comment="申请人联系方式")
    invite_code_id = Column(Integer, ForeignKey("agent_invite_codes.id", ondelete="SET NULL"), nullable=True)
    referral_code = Column(String(128), nullable=True)
    status = Column(String(32), nullable=False, default="pending")
    reviewed_by = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    review_note = Column(Text, nullable=True)
    metadata_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    account = relationship("Account", foreign_keys=[account_id], back_populates="applications")
    reviewer = relationship(
        "Account", foreign_keys=[reviewed_by], back_populates="reviewed_applications"
    )
    invite_code = relationship("AgentInviteCode", foreign_keys=[invite_code_id])
    review_reason = synonym("review_note")
    __table_args__ = (
        Index("idx_agent_applications_email", "email"),
        Index("idx_agent_applications_status", "status"),
    )


class AgentReferral(Base):
    """审核后锁定的代理结算关系。"""

    __tablename__ = "agent_referrals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, unique=True)
    billing_parent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True)
    root_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    invite_code_id = Column(Integer, ForeignKey("agent_invite_codes.id", ondelete="SET NULL"), nullable=True)
    depth = Column(Integer, nullable=False, default=1)
    referral_code = Column(String(128), nullable=False, unique=True)
    status = Column(String(32), nullable=False, default="active")
    locked_at = Column(DateTime, nullable=False, default=get_now)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account", foreign_keys=[agent_id], back_populates="referrals")
    referrer = relationship("Account", foreign_keys=[billing_parent_id], back_populates="referred_agents")
    root_agent = relationship("Account", foreign_keys=[root_agent_id])
    invite_code = relationship("AgentInviteCode", foreign_keys=[invite_code_id])
    __table_args__ = (
        Index("idx_agent_referrals_agent", "agent_id", unique=True),
        Index("idx_agent_referrals_parent_depth", "billing_parent_id", "depth"),
        Index("idx_agent_referrals_code", "referral_code", unique=True),
        CheckConstraint("billing_parent_id IS NULL OR billing_parent_id <> agent_id", name="ck_agent_referral_no_self"),
        CheckConstraint("depth >= 1", name="ck_agent_referral_depth_positive"),
    )


class AgentInviteCode(Base):
    """管理员或代理邀请码；HMAC 用于校验，密文用于后台再次复制。"""

    __tablename__ = "agent_invite_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True)
    invite_type = Column(String(16), nullable=False, default="agent")
    code_hash = Column(String(128), nullable=False, unique=True)
    code_prefix = Column(String(16), nullable=True)
    code_encrypted = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="active")
    max_uses = Column(Integer, nullable=False, default=1)
    reserved_uses = Column(Integer, nullable=False, default=0)
    consumed_uses = Column(Integer, nullable=False, default=0)
    depth = Column(Integer, nullable=False, default=1)
    root_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    price_policy_id = Column(Integer, ForeignKey("agent_price_policies.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account", foreign_keys=[agent_id], back_populates="invite_codes")
    root_agent = relationship("Account", foreign_keys=[root_agent_id])
    price_policy = relationship("AgentPricePolicy", foreign_keys=[price_policy_id])
    uses = relationship("AgentInviteUse", back_populates="invite_code", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_agent_invite_codes_agent_status", "agent_id", "status"),
        Index("idx_agent_invite_codes_hash", "code_hash", unique=True),
        CheckConstraint("invite_type IN ('admin', 'agent')", name="ck_agent_invite_type"),
        CheckConstraint("reserved_uses >= 0 AND consumed_uses >= 0", name="ck_agent_invite_usage_nonnegative"),
    )


class AgentInviteUse(Base):
    """邀请码申请预占与消费记录。"""

    __tablename__ = "agent_invite_uses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    invite_code_id = Column(Integer, ForeignKey("agent_invite_codes.id", ondelete="CASCADE"), nullable=False)
    application_id = Column(Integer, ForeignKey("agent_applications.id", ondelete="CASCADE"), nullable=False, unique=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    email = Column(String(255), nullable=False)
    status = Column(String(16), nullable=False, default="reserved")
    reserved_at = Column(DateTime, nullable=False, default=get_now)
    consumed_at = Column(DateTime, nullable=True)
    released_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    invite_code = relationship("AgentInviteCode", back_populates="uses")
    application = relationship("AgentApplication", foreign_keys=[application_id])
    account = relationship("Account", foreign_keys=[account_id])
    __table_args__ = (
        Index("idx_agent_invite_uses_application", "application_id", unique=True),
        Index("idx_agent_invite_uses_code_status", "invite_code_id", "status"),
        CheckConstraint("status IN ('reserved', 'consumed', 'released', 'expired')", name="ck_agent_invite_use_status"),
    )


class AgentLevel(Base):
    """代理等级及充值/消费门槛。"""

    __tablename__ = "agent_levels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    rank = Column(Integer, nullable=False, unique=True)
    name = Column(String(64), nullable=False)
    discount_bps = Column(Integer, nullable=False, default=10000)
    recharge_threshold = Column(Integer, nullable=False, default=0)
    consumption_threshold = Column(Integer, nullable=False, default=0)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_agent_levels_rank", "rank", unique=True),
        CheckConstraint("discount_bps > 0 AND discount_bps <= 10000", name="ck_agent_levels_discount_bps"),
    )


class AgentLevelHistory(Base):
    """等级变化审计历史，不覆盖既有记录。"""

    __tablename__ = "agent_level_histories"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    level_id = Column(Integer, ForeignKey("agent_levels.id", ondelete="SET NULL"), nullable=True)
    previous_rank = Column(Integer, nullable=True)
    new_rank = Column(Integer, nullable=False)
    source = Column(String(32), nullable=False, default="computed")
    reference_type = Column(String(64), nullable=True)
    reference_id = Column(String(128), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    agent = relationship("Account", back_populates="level_history")
    level = relationship("AgentLevel")
    __table_args__ = (
        Index("idx_agent_level_history_agent_created", "agent_id", "created_at"),
        Index("idx_agent_level_history_reference", "reference_type", "reference_id"),
    )


class AgentWallet(Base):
    """代理钱包；balance 为 minor units，数据库层面禁止负数。"""

    __tablename__ = "agent_wallets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, unique=True)
    balance = Column(Integer, nullable=False, default=0)
    frozen_amount = Column(Integer, nullable=False, default=0)
    cdk_reserved_amount = Column(Integer, nullable=False, default=0, server_default="0")
    funds_review_required = Column(Boolean, nullable=False, default=False, server_default="0")
    cumulative_recharge = Column(Integer, nullable=False, default=0)
    cumulative_spend = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account", back_populates="wallet")
    ledgers = relationship("WalletLedger", back_populates="wallet")
    __table_args__ = (
        Index("idx_agent_wallets_agent", "agent_id", unique=True),
        CheckConstraint("balance >= 0", name="ck_agent_wallets_balance_nonnegative"),
        CheckConstraint("frozen_amount >= 0", name="ck_agent_wallets_frozen_nonnegative"),
        CheckConstraint("cdk_reserved_amount >= 0 AND cdk_reserved_amount <= frozen_amount", name="ck_agent_wallets_cdk_reserved"),
    )


class WalletLedger(Base):
    """不可变钱包流水；amount 可正可负，仍使用整数 minor units。"""

    __tablename__ = "wallet_ledgers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet_id = Column(Integer, ForeignKey("agent_wallets.id", ondelete="CASCADE"), nullable=False)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    amount = Column(Integer, nullable=False)
    balance_before = Column(Integer, nullable=False, default=0)
    balance_after = Column(Integer, nullable=False)
    ledger_type = Column(String(32), nullable=False)
    idempotency_key = Column(String(255), nullable=False, unique=True)
    reference_type = Column(String(64), nullable=True)
    reference_id = Column(String(128), nullable=True)
    description = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    wallet = relationship("AgentWallet", back_populates="ledgers")
    agent = relationship("Account")
    __table_args__ = (
        Index("idx_wallet_ledgers_agent_created", "agent_id", "created_at"),
        Index("idx_wallet_ledgers_reference", "reference_type", "reference_id"),
        Index("idx_wallet_ledgers_idempotency", "idempotency_key", unique=True),
        CheckConstraint("balance_after >= 0", name="ck_wallet_ledgers_balance_after_nonnegative"),
    )


class EpayRechargeOrder(Base):
    """易支付在线充值订单；余额只在异步成功回调中入账。"""

    __tablename__ = "epay_recharge_orders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_no = Column(String(64), nullable=False, unique=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    # amount_minor is the amount credited to the member wallet.
    amount_minor = Column(Integer, nullable=False)
    fee_rate_bps = Column(Integer, nullable=False, default=0, server_default="0")
    fee_amount_minor = Column(Integer, nullable=False, default=0, server_default="0")
    payment_amount_minor = Column(Integer, nullable=False, default=0, server_default="0")
    payment_type = Column(String(32), nullable=False, default="alipay")
    merchant_config_encrypted = Column(Text, nullable=True)
    status = Column(String(16), nullable=False, default="pending")
    gateway_trade_no = Column(String(128), nullable=True, unique=True)
    request_key = Column(String(64), nullable=True)
    expires_at = Column(DateTime, nullable=True)
    debt_offset_minor = Column(Integer, nullable=False, default=0, server_default="0")
    callback_count = Column(Integer, nullable=False, default=0)
    last_callback_status = Column(String(32), nullable=True)
    last_callback_at = Column(DateTime, nullable=True)
    callback_payload_hash = Column(String(64), nullable=True)
    paid_at = Column(DateTime, nullable=True)
    failure_reason = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account")
    __table_args__ = (
        Index("idx_epay_recharge_orders_agent_created", "agent_id", "created_at"),
        Index("idx_epay_recharge_orders_status_created", "status", "created_at"),
        Index("idx_epay_recharge_orders_agent_request", "agent_id", "request_key", unique=True),
        CheckConstraint("amount_minor > 0", name="ck_epay_recharge_amount_positive"),
        CheckConstraint("fee_rate_bps >= 0 AND fee_rate_bps <= 10000", name="ck_epay_recharge_fee_rate"),
        CheckConstraint("fee_amount_minor >= 0", name="ck_epay_recharge_fee_nonnegative"),
        CheckConstraint("payment_amount_minor > 0", name="ck_epay_recharge_payment_positive"),
        CheckConstraint("debt_offset_minor >= 0 AND debt_offset_minor <= amount_minor", name="ck_epay_recharge_debt_offset"),
          CheckConstraint(
              "status IN ('pending', 'paid', 'failed', 'expired', 'reconciling')",
              name="ck_epay_recharge_status",
          ),
    )


class RechargeCardBatch(Base):
    """充值卡批次。"""

    __tablename__ = "recharge_card_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_no = Column(String(128), nullable=False, unique=True)
    card_product_id = Column(Integer, ForeignKey("card_products.id", ondelete="SET NULL"), nullable=True)
    amount = Column(Integer, nullable=False)
    quantity = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="active")
    created_by_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    cards = relationship("RechargeCard", back_populates="batch", cascade="all, delete-orphan")
    card_product = relationship("CardProduct")
    __table_args__ = (Index("idx_recharge_card_batches_status", "status"),)


class RechargeCard(Base):
    """充值卡；HMAC 用于兑换，加密密文仅供超级管理员主动回看。"""

    __tablename__ = "recharge_cards"

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("recharge_card_batches.id", ondelete="CASCADE"), nullable=True)
    code_hash = Column(String(128), nullable=False, unique=True)
    code_encrypted = Column(Text, nullable=True)
    amount = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False, default="unused")
    expires_at = Column(DateTime, nullable=True)
    redeemed_by_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    redeemed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    batch = relationship("RechargeCardBatch", back_populates="cards")
    redeemed_by = relationship("Account", foreign_keys=[redeemed_by_agent_id])
    __table_args__ = (
        Index("idx_recharge_cards_status_expires", "status", "expires_at"),
        Index("idx_recharge_cards_code_hash", "code_hash", unique=True),
        CheckConstraint("amount > 0", name="ck_recharge_cards_amount_positive"),
    )


class CardProduct(Base):
    """可采购的 Team 卡产品，standard_price 为 minor units。"""

    __tablename__ = "card_products"

    id = Column(Integer, primary_key=True, autoincrement=True)
    sku = Column(String(128), nullable=False, unique=True)
    name = Column(String(255), nullable=False)
    standard_price = Column(Integer, nullable=False)
    pickup_price = Column(Integer, nullable=True, comment="授权分销提货价，整数分")
    sale_mode = Column(String(16), nullable=False, default="instant", server_default="instant")
    product_type = Column(String(16), nullable=False, default="team", server_default="team")
    fulfillment_mode = Column(String(16), nullable=False, default="automatic", server_default="automatic")
    fulfillment_trigger = Column(String(32), nullable=False, default="resource_ready", server_default="resource_ready")
    delivery_type = Column(String(32), nullable=False, default="cdk", server_default="cdk")
    supply_mode = Column(String(16), nullable=False, default="instant")
    seat_allocation_mode = Column(String(16), nullable=False, default="redeem")
    delivery_delay_minutes = Column(Integer, nullable=False, default=0)
    first_redeem_days = Column(Integer, nullable=True)
    fixed_expires_at = Column(DateTime, nullable=True, comment="统一到期时间；NULL 使用相对有效期")
    validity_days = Column(Integer, nullable=True)
    has_warranty = Column(Boolean, nullable=False, default=False)
    warranty_hours = Column(Integer, nullable=True)
    valid_hours_after_redeem = Column(Integer, nullable=True)
    redemption_policy = Column(String(32), nullable=False, default="standard", server_default="standard")
    max_redemptions = Column(Integer, nullable=True, comment="每张新卡成功兑换次数；NULL为不限次数")
    max_bindings = Column(Integer, nullable=True, comment="每张新卡同时绑定上限")
    warranty_start_mode = Column(String(32), nullable=True)
    warranty_duration_hours = Column(Integer, nullable=True)
    activation_window_hours = Column(Integer, nullable=True, comment="发卡后首次成功兑换的相对窗口小时数")
    seat_type = Column(String(32), nullable=False, default="standard", server_default="standard", comment="商品席位类型: standard/premium")
    delivery_mode = Column(
        String(16), nullable=False, default="invite", server_default="invite",
        comment="商品交付方式: invite/json"
    )
    workspace_policy_json = Column(Text, nullable=True, comment="JSON 账号/邀请的工作区自动分配规则")
    sellable_inventory_mode = Column(
        String(16), nullable=False, default="auto", server_default="auto",
        comment="可售卡密库存模式: auto/manual",
    )
    sellable_inventory_limit = Column(
        Integer, nullable=True, comment="手动可售卡密总上限",
    )
    inventory_min = Column(Integer, nullable=False, default=0, server_default="0", comment="JSON 最低库存")
    inventory_target = Column(Integer, nullable=False, default=0, server_default="0", comment="JSON 目标库存")
    inventory_max = Column(Integer, nullable=False, default=0, server_default="0", comment="JSON 最大库存")
    max_markup_bps = Column(Integer, nullable=False, default=10000)
    status = Column(String(32), nullable=False, default="active")
    metadata_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    level_prices = relationship("ProductLevelPrice", back_populates="product", cascade="all, delete-orphan")
    policy_items = relationship("AgentPricePolicyItem", back_populates="product")
    order_items = relationship("AgentOrderItem", back_populates="product")
    redemption_codes = relationship("RedemptionCode", back_populates="product")
    seat_reservations = relationship("SeatReservation", back_populates="product")
    __table_args__ = (
        Index("idx_card_products_status", "status"),
        CheckConstraint("standard_price >= 0", name="ck_card_products_standard_price_nonnegative"),
        CheckConstraint("pickup_price IS NULL OR (pickup_price >= 0 AND pickup_price <= standard_price)", name="ck_card_products_pickup_price"),
        CheckConstraint("supply_mode IN ('instant', 'inventory')", name="ck_card_products_supply_mode"),
        CheckConstraint("seat_allocation_mode IN ('redeem', 'order')", name="ck_card_products_seat_allocation_mode"),
        CheckConstraint("delivery_delay_minutes >= 0", name="ck_card_products_delivery_delay_nonnegative"),
        CheckConstraint("max_markup_bps >= 0", name="ck_card_products_markup_nonnegative"),
        CheckConstraint("seat_type IN ('standard', 'premium')", name="ck_card_products_seat_type"),
        CheckConstraint("delivery_mode IN ('invite', 'json')", name="ck_card_products_delivery_mode"),
        CheckConstraint("redemption_policy IN ('standard', 'multi_account')", name="ck_card_products_redemption_policy"),
        CheckConstraint("inventory_min >= 0 AND inventory_target >= 0 AND inventory_max >= 0", name="ck_card_products_inventory_nonnegative"),
        CheckConstraint("sellable_inventory_mode IN ('auto', 'manual')", name="ck_card_products_sellable_inventory_mode"),
        CheckConstraint("sellable_inventory_limit IS NULL OR sellable_inventory_limit >= 0", name="ck_card_products_sellable_inventory_limit_nonnegative"),
    )
    price = synonym("standard_price")
    base_price = synonym("standard_price")


class ManualInventoryItem(Base):
    """管理员录入的非 Team 手动交付库存；内容只保存密文。"""

    __tablename__ = "manual_inventory_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="CASCADE"), nullable=False)
    payload_encrypted = Column(Text, nullable=False)
    payload_kind = Column(String(16), nullable=False, default="text", server_default="text")
    status = Column(String(16), nullable=False, default="in_stock", server_default="in_stock")
    note = Column(String(512), nullable=True)
    created_by_admin_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    # Set atomically when a manual product order reserves this inventory row.
    # Keeping the order-item link makes release/refund and delivery idempotent
    # without exposing the encrypted payload in list responses.
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="SET NULL"), nullable=True)
    reserved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    delivered_at = Column(DateTime, nullable=True)

    product = relationship("CardProduct")
    created_by_admin = relationship("Account", foreign_keys=[created_by_admin_id])
    __table_args__ = (
        Index("idx_manual_inventory_product_status", "product_id", "status"),
        CheckConstraint("payload_kind IN ('text', 'file')", name="ck_manual_inventory_payload_kind"),
        CheckConstraint("status IN ('in_stock', 'reserved', 'delivered', 'voided')", name="ck_manual_inventory_status"),
    )


class ProductLevelPrice(Base):
    """产品的等级价覆盖。"""

    __tablename__ = "product_level_prices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="CASCADE"), nullable=False)
    level_id = Column(Integer, ForeignKey("agent_levels.id", ondelete="CASCADE"), nullable=True)
    level_rank = Column(Integer, nullable=True)
    price = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    product = relationship("CardProduct", back_populates="level_prices")
    level = relationship("AgentLevel")
    __table_args__ = (
        Index("idx_product_level_prices_product_level", "product_id", "level_id", unique=True),
        Index("idx_product_level_prices_product_rank", "product_id", "level_rank", unique=True),
        CheckConstraint("price >= 0", name="ck_product_level_prices_nonnegative"),
    )


class AgentPricePolicy(Base):
    """代理定价策略；percent 与 fixed 只能二选一。"""

    __tablename__ = "agent_price_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    mode = Column(String(16), nullable=False, default="percent")
    value = Column(Integer, nullable=False, default=0)
    percent = Column(Integer, nullable=True)
    fixed = Column(Integer, nullable=True)
    max_markup_bps = Column(Integer, nullable=False, default=0)
    # v1 stored fixed as an absolute resale price; v2 stores a markup amount
    # (minor units) or percentage (basis points).  Keep both for compatibility.
    pricing_semantics_version = Column(Integer, nullable=False, default=1, server_default="1")
    fixed_markup_minor = Column(Integer, nullable=True)
    percent_bps = Column(Integer, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account")
    items = relationship("AgentPricePolicyItem", back_populates="policy", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_agent_price_policies_agent_enabled", "agent_id", "enabled"),
        CheckConstraint("mode IN ('percent', 'fixed')", name="ck_agent_price_policies_mode"),
        CheckConstraint("NOT (percent IS NOT NULL AND fixed IS NOT NULL)", name="ck_agent_price_policies_percent_fixed"),
        CheckConstraint("max_markup_bps >= 0", name="ck_agent_price_policies_markup_nonnegative"),
    )


class AgentPricePolicyItem(Base):
    """单产品定价策略覆盖。"""

    __tablename__ = "agent_price_policy_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    policy_id = Column(Integer, ForeignKey("agent_price_policies.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="CASCADE"), nullable=False)
    mode = Column(String(16), nullable=True)
    value = Column(Integer, nullable=True)
    percent = Column(Integer, nullable=True)
    fixed = Column(Integer, nullable=True)
    max_markup_bps = Column(Integer, nullable=True)
    pricing_semantics_version = Column(Integer, nullable=True)
    fixed_markup_minor = Column(Integer, nullable=True)
    percent_bps = Column(Integer, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)

    policy = relationship("AgentPricePolicy", back_populates="items")
    product = relationship("CardProduct", back_populates="policy_items")
    __table_args__ = (
        Index("idx_agent_price_policy_items_unique", "policy_id", "product_id", unique=True),
        CheckConstraint("mode IS NULL OR mode IN ('percent', 'fixed')", name="ck_agent_price_policy_items_mode"),
        CheckConstraint("NOT (percent IS NOT NULL AND fixed IS NOT NULL)", name="ck_agent_price_policy_items_percent_fixed"),
    )


class AgentOrder(Base):
    """代理采购订单。"""

    __tablename__ = "agent_orders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    idempotency_key = Column(String(255), nullable=False)
    request_fingerprint = Column(String(128), nullable=True)
    status = Column(String(32), nullable=False, default="paid")
    order_type = Column(String(16), nullable=False, default="instant", server_default="instant")
    fulfillment_status = Column(String(32), nullable=False, default="fulfilled", server_default="fulfilled")
    queue_seq = Column(Integer, nullable=True)
    fulfilled_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    cancel_reason = Column(String(255), nullable=True)
    total_amount = Column(Integer, nullable=False, default=0)
    refunded_amount = Column(Integer, nullable=False, default=0)
    platform_commission_amount = Column(Integer, nullable=False, default=0, server_default="0")
    platform_commission_rate_bps = Column(Integer, nullable=False, default=0, server_default="0")
    refunded_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    agent = relationship("Account", back_populates="orders")
    items = relationship("AgentOrderItem", back_populates="order", cascade="all, delete-orphan")
    commission_ledgers = relationship("AgentCommissionLedger", back_populates="order")
    __table_args__ = (
        Index("idx_agent_orders_agent_idempotency", "agent_id", "idempotency_key", unique=True),
        Index("idx_agent_orders_status_created", "status", "created_at"),
        Index("idx_agent_orders_fulfillment_queue", "fulfillment_status", "queue_seq", "created_at"),
        CheckConstraint("total_amount >= 0", name="ck_agent_orders_total_nonnegative"),
        CheckConstraint("refunded_amount >= 0", name="ck_agent_orders_refunded_nonnegative"),
    )


class AgentOrderItem(Base):
    """采购订单明细。"""

    __tablename__ = "agent_order_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="RESTRICT"), nullable=False)
    quantity = Column(Integer, nullable=False)
    standard_price_snapshot = Column(Integer, nullable=False, default=0)
    pickup_price_snapshot = Column(Integer, nullable=True)
    acquisition_price_snapshot = Column(Integer, nullable=False, default=0)
    agent_markup_amount = Column(Integer, nullable=True, comment="本明细分销加价原额；NULL为历史口径")
    pricing_snapshot_json = Column(Text, nullable=True, comment="下单时各分销加价及抽佣比例快照")
    unit_price = Column(Integer, nullable=False)
    line_total = Column(Integer, nullable=False)
    platform_commission_amount = Column(Integer, nullable=False, default=0, server_default="0")
    platform_commission_rate_bps = Column(Integer, nullable=False, default=0, server_default="0")
    markup_bps_snapshot = Column(Integer, nullable=True)
    product_snapshot_json = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    order = relationship("AgentOrder", back_populates="items")
    product = relationship("CardProduct", back_populates="order_items")
    allocations = relationship("AgentCodeAllocation", back_populates="order_item", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_agent_order_items_order", "order_id"),
        CheckConstraint("quantity > 0", name="ck_agent_order_items_quantity_positive"),
        CheckConstraint("unit_price >= 0 AND line_total >= 0", name="ck_agent_order_items_amount_nonnegative"),
    )


class CustomerAccount(Base):
    """平台客户账号，customer_id 为不可变资金归属主键。"""
    __tablename__ = "customer_accounts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(String(36), nullable=False, unique=True, default=lambda: str(__import__("uuid").uuid4()))
    email = Column(String(255), nullable=True, unique=True)
    display_name = Column(String(255), nullable=True)
    password_hash = Column(String(255), nullable=True)
    status = Column(String(32), nullable=False, default="active")
    billing_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    wallet = relationship("CustomerWallet", back_populates="customer", uselist=False, cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_customer_accounts_customer_id", "customer_id", unique=True),
        Index("idx_customer_accounts_billing_agent", "billing_agent_id"),
    )


class CustomerWallet(Base):
    __tablename__ = "customer_wallets"
    id = Column(Integer, primary_key=True, autoincrement=True)
    customer_id = Column(Integer, ForeignKey("customer_accounts.id", ondelete="CASCADE"), nullable=False, unique=True)
    balance = Column(Integer, nullable=False, default=0)
    version = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    customer = relationship("CustomerAccount", back_populates="wallet")
    ledgers = relationship("CustomerWalletLedger", back_populates="wallet", cascade="all, delete-orphan")


class CustomerWalletLedger(Base):
    __tablename__ = "customer_wallet_ledgers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet_id = Column(Integer, ForeignKey("customer_wallets.id", ondelete="CASCADE"), nullable=False)
    customer_id = Column(Integer, ForeignKey("customer_accounts.id", ondelete="CASCADE"), nullable=False)
    amount = Column(Integer, nullable=False)
    balance_before = Column(Integer, nullable=False, default=0)
    balance_after = Column(Integer, nullable=False)
    ledger_type = Column(String(32), nullable=False)
    idempotency_key = Column(String(255), nullable=False, unique=True)
    reference_type = Column(String(64), nullable=True)
    reference_id = Column(String(128), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    wallet = relationship("CustomerWallet", back_populates="ledgers")
    __table_args__ = (Index("idx_customer_wallet_ledgers_customer", "customer_id", "created_at"),)


class AgentCdk(Base):
    __tablename__ = "agent_cdks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    code_hash = Column(String(128), nullable=False, unique=True)
    code_encrypted = Column(Text, nullable=True)
    generated_by_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    recipient_type = Column(String(16), nullable=False)  # agent/customer
    recipient_account_id = Column(String(128), nullable=False)
    face_value = Column(Integer, nullable=False)
    debit_amount = Column(Integer, nullable=False)
    reserved_amount = Column(Integer, nullable=False, default=0, server_default="0")
    status = Column(String(16), nullable=False, default="unused")
    expires_at = Column(DateTime, nullable=True)
    redeemed_account_id = Column(String(128), nullable=True)
    redeemed_kind = Column(String(16), nullable=True)
    redeemed_at = Column(DateTime, nullable=True)
    refunded_by_admin_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    refunded_at = Column(DateTime, nullable=True)
    refunded_amount = Column(Integer, nullable=True)
    idempotency_key = Column(String(255), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    generated_by = relationship("Account", foreign_keys=[generated_by_agent_id])
    __table_args__ = (Index("idx_agent_cdks_status_expires", "status", "expires_at"), CheckConstraint("face_value > 0", name="ck_agent_cdks_face_positive"))


class AgentCdkLedger(Base):
    __tablename__ = "agent_cdk_ledgers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    cdk_id = Column(Integer, ForeignKey("agent_cdks.id", ondelete="CASCADE"), nullable=False)
    action = Column(String(32), nullable=False)
    actor_id = Column(Integer, nullable=True)
    amount = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=get_now)


class ImportedCdk(Base):
    """External distributor codes funded atomically when redeemed."""

    __tablename__ = "imported_cdks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    code_hash = Column(String(64), nullable=False, unique=True)
    code_encrypted = Column(Text, nullable=False)
    import_batch_key = Column(String(128), nullable=False)
    import_fingerprint = Column(String(64), nullable=False)
    purpose = Column(String(16), nullable=False)
    balance_amount = Column(Integer, nullable=False, default=0)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="RESTRICT"), nullable=True)
    quantity = Column(Integer, nullable=False, default=1)
    sale_price_minor = Column(Integer, nullable=True, comment="分销对外售价，仅展示，不参与平台扣款")
    status = Column(String(16), nullable=False, default="unused")
    expires_at = Column(DateTime, nullable=True)
    redeemed_kind = Column(String(16), nullable=True)
    redeemed_account_id = Column(String(128), nullable=True)
    redeemed_at = Column(DateTime, nullable=True)
    disabled_at = Column(DateTime, nullable=True)
    debit_amount = Column(Integer, nullable=True)
    debt_offset_amount = Column(Integer, nullable=False, default=0, server_default="0")
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="RESTRICT"), nullable=True, unique=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    __table_args__ = (
        Index("idx_imported_cdks_owner_created", "owner_agent_id", "created_at"),
        Index("idx_imported_cdks_owner_batch", "owner_agent_id", "import_batch_key"),
        CheckConstraint("purpose IN ('balance', 'product')", name="ck_imported_cdks_purpose"),
        CheckConstraint("status IN ('unused', 'redeeming', 'redeemed', 'disabled')", name="ck_imported_cdks_status"),
        CheckConstraint("quantity > 0 AND quantity <= 1000", name="ck_imported_cdks_quantity"),
        CheckConstraint("(purpose = 'balance' AND balance_amount > 0 AND product_id IS NULL) OR (purpose = 'product' AND balance_amount = 0 AND product_id IS NOT NULL)", name="ck_imported_cdks_benefit"),
        CheckConstraint("debit_amount IS NULL OR debit_amount >= 0", name="ck_imported_cdks_debit"),
        CheckConstraint("debt_offset_amount >= 0 AND debt_offset_amount <= balance_amount", name="ck_imported_cdks_debt_offset"),
        CheckConstraint("sale_price_minor IS NULL OR sale_price_minor >= 0", name="ck_imported_cdks_sale_price"),
    )


class AgentSupplySubmission(Base):
    __tablename__ = "agent_supply_submissions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    account_type = Column(String(64), nullable=False)
    seat_type = Column(String(32), nullable=False, default="standard")
    credential_encrypted = Column(Text, nullable=False)
    agent_note = Column(Text, nullable=True)
    suggested_price = Column(Integer, nullable=True)
    support_note = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="submitted")
    sale_price = Column(Integer, nullable=True)
    settlement_amount = Column(Integer, nullable=True)
    review_note = Column(Text, nullable=True)
    reviewed_by = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    sale_status = Column(String(32), nullable=False, default="available")
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)




class AgentCodeAllocation(Base):
    """订单与 Team 兑换码的唯一分配关系。"""

    __tablename__ = "agent_code_allocations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="CASCADE"), nullable=False)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=False, unique=True)
    status = Column(String(32), nullable=False, default="allocated")
    allocated_at = Column(DateTime, nullable=False, default=get_now)
    redeemed_at = Column(DateTime, nullable=True)
    voided_at = Column(DateTime, nullable=True)
    seat_type = Column(String(32), nullable=False, default="standard", server_default="standard", comment="订单分配的席位类型")

    order_item = relationship("AgentOrderItem", back_populates="allocations")
    redemption_code = relationship("RedemptionCode")
    seat_reservation = relationship("SeatReservation", back_populates="allocation", uselist=False)
    __table_args__ = (
        Index("idx_agent_code_allocations_order_item", "order_item_id"),
        Index("idx_agent_code_allocations_redemption", "redemption_code_id", unique=True),
        Index("idx_agent_code_allocations_status", "status"),
    )


class SeatReservation(Base):
    """一张代理卡对应的一次席位锁定及其完整生命周期。"""

    __tablename__ = "seat_reservations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="RESTRICT"), nullable=False)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="RESTRICT"), nullable=False)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="CASCADE"), nullable=False)
    allocation_id = Column(Integer, ForeignKey("agent_code_allocations.id", ondelete="CASCADE"), nullable=False, unique=True)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=False, unique=True)
    status = Column(String(32), nullable=False, default="reserved")
    reserved_at = Column(DateTime, nullable=False, default=get_now)
    available_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    redeemed_at = Column(DateTime, nullable=True)
    released_at = Column(DateTime, nullable=True)
    release_reason = Column(String(64), nullable=True)
    seat_type = Column(String(32), nullable=False, default="standard", server_default="standard", comment="预留的席位类型")

    team = relationship("Team")
    product = relationship("CardProduct", back_populates="seat_reservations")
    allocation = relationship("AgentCodeAllocation", back_populates="seat_reservation")
    redemption_code = relationship("RedemptionCode")
    __table_args__ = (
        Index("idx_seat_reservations_status_expires", "status", "expires_at"),
        Index("idx_seat_reservations_team_status", "team_id", "status"),
        Index("idx_seat_reservations_product_status", "product_id", "status"),
    )


class TeamSeatPool(Base):
    """可选席位池；标准席位继续使用 Team.max_members 兼容字段。"""

    __tablename__ = "team_seat_pools"

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    seat_type = Column(String(32), nullable=False, default="premium", server_default="premium")
    provider_seat_type = Column(String(64), nullable=False, default="prolite", server_default="prolite")
    manual_limit = Column(Integer, nullable=False, default=0, server_default="0")
    remote_member_count = Column(Integer, nullable=False, default=0, server_default="0")
    reserved_count = Column(Integer, nullable=False, default=0, server_default="0")
    enabled = Column(Boolean, nullable=False, default=True, server_default="1")
    limit_source = Column(String(32), nullable=False, default="official", server_default="official", comment="高级席位上限来源: official/manual")
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    team = relationship("Team", back_populates="seat_pools")
    __table_args__ = (
        Index("idx_team_seat_pools_team_type", "team_id", "seat_type", unique=True),
        CheckConstraint("seat_type = 'premium'", name="ck_team_seat_pools_type"),
        CheckConstraint("manual_limit >= 0", name="ck_team_seat_pools_manual_limit"),
        CheckConstraint("remote_member_count >= 0", name="ck_team_seat_pools_remote_count"),
        CheckConstraint("reserved_count >= 0", name="ck_team_seat_pools_reserved_count"),
    )



class AgentCommissionLedger(Base):
    """逐级上游佣金流水；amount 为整数 minor units。"""

    __tablename__ = "agent_commission_ledgers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="CASCADE"), nullable=False)
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="CASCADE"), nullable=True)
    from_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    to_agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    amount = Column(Integer, nullable=False)
    commission_type = Column(String(32), nullable=False, default="commission")
    idempotency_key = Column(String(255), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    order = relationship("AgentOrder", back_populates="commission_ledgers")
    order_item = relationship("AgentOrderItem")
    from_agent = relationship("Account", foreign_keys=[from_agent_id])
    to_agent = relationship("Account", foreign_keys=[to_agent_id])
    __table_args__ = (
        Index("idx_agent_commission_to_created", "to_agent_id", "created_at"),
        Index("idx_agent_commission_order", "order_id"),
        Index("idx_agent_commission_idempotency", "idempotency_key", unique=True),
        CheckConstraint("from_agent_id <> to_agent_id", name="ck_agent_commission_no_self"),
    )


class EmailVerificationCode(Base):
    """邮箱验证码摘要；明文验证码不落库。"""

    __tablename__ = "email_verification_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), nullable=False)
    purpose = Column(String(16), nullable=False)
    code_hash = Column(String(128), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_email_verification_email_purpose_created", "email", "purpose", "created_at"),
        Index("idx_email_verification_expires", "expires_at"),
        CheckConstraint("purpose IN ('register', 'login', 'reset')", name="ck_email_verification_purpose"),
        CheckConstraint("attempts >= 0 AND max_attempts > 0", name="ck_email_verification_attempts"),
    )


class ApiKey(Base):
    """API Key 元数据，只保存不可逆 hash。"""

    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_account_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)
    key_prefix = Column(String(24), nullable=False)
    key_hash = Column(String(128), nullable=False, unique=True)
    name = Column(String(128), nullable=True)
    scopes_json = Column(Text, nullable=False, default="[]")
    ip_allowlist_json = Column(Text, nullable=True)
    status = Column(String(32), nullable=False, default="active")
    last_used_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    revoked_at = Column(DateTime, nullable=True)

    agent = relationship("Account", foreign_keys=[owner_account_id], back_populates="api_keys")
    import_tasks = relationship("TeamImportTask", back_populates="owner_key")
    owner = synonym("agent")
    agent_id = synonym("owner_account_id")
    __table_args__ = (
        Index("idx_api_keys_agent_status", "owner_account_id", "status"),
        Index("idx_api_keys_hash", "key_hash", unique=True),
    )


class TeamImportTask(Base):
    """Scoped Team 导入任务；请求仅存密文，结果仅存安全摘要。"""

    __tablename__ = "team_import_tasks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(String(36), nullable=False, unique=True)
    owner_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="RESTRICT"), nullable=False)
    agent_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    status = Column(String(32), nullable=False, default="pending")
    idempotency_key = Column(String(255), nullable=False)
    request_fingerprint = Column(String(128), nullable=False)
    request_payload_encrypted = Column(Text, nullable=True)
    result_summary_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    finished_at = Column(DateTime, nullable=True)

    owner_key = relationship("ApiKey", back_populates="import_tasks")
    agent = relationship("Account", back_populates="team_import_tasks")
    __table_args__ = (
        Index("idx_team_import_tasks_task_id", "task_id", unique=True),
        Index(
            "idx_team_import_tasks_owner_idempotency",
            "owner_key_id",
            "idempotency_key",
            unique=True,
        ),
        Index("idx_team_import_tasks_agent_created", "agent_id", "created_at"),
        CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="ck_team_import_tasks_status",
        ),
    )


class ProvisioningMailbox(Base):
    """JSON 账号生产的邮箱来源。"""

    __tablename__ = "provisioning_mailboxes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email_normalized = Column(String(255), nullable=False)
    verification_url_encrypted = Column(Text, nullable=False)
    source_fingerprint = Column(String(128), nullable=False, unique=True)
    batch_id = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_error_code = Column(String(128), nullable=True)
    last_error_message = Column(String(512), nullable=True)
    next_retry_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    jobs = relationship("ProvisioningJob", back_populates="mailbox", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_provisioning_mailboxes_batch", "batch_id"),
        Index("idx_provisioning_mailboxes_status", "status"),
        Index("idx_provisioning_mailboxes_email", "email_normalized"),
        CheckConstraint(
            "status IN ('pending', 'queued', 'processing', 'consumed', 'failed', 'manual_required', 'quarantined')",
            name="ck_provisioning_mailboxes_status",
        ),
    )


class ProvisioningBatch(Base):
    __tablename__ = "provisioning_batches"

    id = Column(Integer, primary_key=True)
    public_id = Column(String(36), nullable=False, unique=True)
    request_key = Column(String(128), nullable=False, unique=True)
    request_fingerprint = Column(String(128), nullable=False)
    quantity = Column(Integer, nullable=False)
    goal = Column(String(24), nullable=False, default="authorize")
    seat_type = Column(String(32), nullable=True)
    mode = Column(String(16), nullable=False, default="serial")
    concurrency = Column(Integer, nullable=False, default=1)
    start_interval = Column(Integer, nullable=False, default=0)
    state = Column(String(16), nullable=False, default="active")
    pause_on_manual = Column(Boolean, nullable=False, default=True, server_default="1")
    pause_reason = Column(String(255), nullable=True)
    next_dispatch_at = Column(DateTime, nullable=True)
    sms_budget_units = Column(Integer, nullable=False, default=0)
    sms_allocated_units = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (CheckConstraint("concurrency > 0 AND start_interval >= 0 AND sms_allocated_units >= 0 AND sms_allocated_units <= sms_budget_units", name="ck_batch_limits"),)


class ProvisioningJob(Base):
    """可恢复的 JSON 账号生产任务。"""

    __tablename__ = "provisioning_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    public_job_id = Column(String(36), nullable=False, unique=True)
    mailbox_id = Column(Integer, ForeignKey("provisioning_mailboxes.id", ondelete="CASCADE"), nullable=False)
    execution_batch_id = Column(Integer, ForeignKey("provisioning_batches.id", ondelete="RESTRICT"), nullable=True, index=True)
    status = Column(String(32), nullable=False, default="queued", server_default="queued")
    stage = Column(String(32), nullable=False, default="queued", server_default="queued")
    lease_owner = Column(String(128), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)
    action = Column(String(255), nullable=True, comment="当前动作（引擎每步实时更新）")
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    max_attempts = Column(Integer, nullable=False, default=3, server_default="3")
    runtime_config_encrypted = Column(Text, nullable=True)
    email_otp_encrypted = Column(Text, nullable=True)
    email_otp_received_at = Column(DateTime, nullable=True)
    email_otp_expires_at = Column(DateTime, nullable=True)
    next_retry_at = Column(DateTime, nullable=True)
    error_code = Column(String(128), nullable=True)
    error_message = Column(String(512), nullable=True)
    result_asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    mailbox = relationship("ProvisioningMailbox", back_populates="jobs")
    result_asset = relationship("CredentialAsset", foreign_keys=[result_asset_id])
    __table_args__ = (
        Index("idx_provisioning_jobs_status_retry", "status", "next_retry_at"),
        Index("idx_provisioning_jobs_mailbox", "mailbox_id"),
        CheckConstraint(
            "status IN ('queued', 'processing', 'completed', 'retryable_failed', 'manual_required', 'permanent_failed', 'quarantined', 'paused')",
            name="ck_provisioning_jobs_status",
        ),
    )


class ProvisioningSmsCharge(Base):
    __tablename__ = "provisioning_sms_charges"

    id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, ForeignKey("provisioning_batches.id", ondelete="RESTRICT"), nullable=False)
    job_id = Column(Integer, ForeignKey("provisioning_jobs.id", ondelete="RESTRICT"), nullable=False)
    attempt = Column(Integer, nullable=False)
    amount_units = Column(Integer, nullable=False)
    status = Column(String(24), nullable=False, default="held")
    activation_encrypted = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)
    __table_args__ = (Index("uq_sms_job_attempt", "job_id", "attempt", unique=True),)


class ProvisioningJobEvent(Base):
    """Append-only task actions; existing tasks have no fabricated event history."""

    __tablename__ = "provisioning_job_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(Integer, ForeignKey("provisioning_jobs.id", ondelete="CASCADE"), nullable=False)
    level = Column(String(16), nullable=False, default="INFO")
    stage = Column(String(32), nullable=False)
    status = Column(String(32), nullable=False)
    message = Column(String(1024), nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)

    __table_args__ = (
        Index("idx_provisioning_events_job_id", "job_id", "id"),
    )


class CredentialAsset(Base):
    """已经准备完成、可用于 JSON 交付的加密账号资产。"""

    __tablename__ = "credential_assets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    asset_uuid = Column(String(36), nullable=False, unique=True)
    provider = Column(String(64), nullable=False, default="default", server_default="default")
    schema_version = Column(Integer, nullable=False, default=1, server_default="1")
    email_normalized = Column(String(255), nullable=False)
    provider_account_id = Column(String(255), nullable=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    workspace_account_id = Column(String(255), nullable=True)
    seat_type = Column(String(32), nullable=True)
    payload_encrypted = Column(Text, nullable=False)
    payload_fingerprint = Column(String(128), nullable=False, unique=True)
    encryption_key_id = Column(String(64), nullable=True)
    status = Column(String(32), nullable=False, default="ready", server_default="ready")
    reserved_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="SET NULL"), nullable=True)
    reserved_order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="SET NULL"), nullable=True)
    reserved_at = Column(DateTime, nullable=True)
    reservation_expires_at = Column(DateTime, nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    credential_expires_at = Column(DateTime, nullable=True)
    last_validated_at = Column(DateTime, nullable=True)
    validation_error = Column(String(512), nullable=True)
    validation_run_token = Column(String(64), nullable=True)
    validation_lease_expires_at = Column(DateTime, nullable=True)
    source_job_id = Column(Integer, ForeignKey("provisioning_jobs.id", ondelete="SET NULL"), nullable=True)
    archived_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    team = relationship("Team")
    reservations = relationship("AssetReservation", back_populates="asset", cascade="all, delete-orphan")
    deliveries = relationship("CredentialDeliveryRecord", back_populates="asset", cascade="all, delete-orphan")
    __table_args__ = (
        Index("idx_credential_assets_status", "status"),
        Index("idx_credential_assets_team_status", "team_id", "status"),
        Index("idx_credential_assets_type_status", "seat_type", "status"),
        Index("idx_credential_assets_email", "email_normalized"),
        CheckConstraint(
            "status IN ('ready', 'reserved', 'delivered', 'revoked', 'expired', 'quarantined')",
            name="ck_credential_assets_status",
        ),
    )


class AssetReservation(Base):
    """保留预留历史；已释放关联不占用账号，已交付关联仍保持排他性。"""

    __tablename__ = "asset_reservations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="RESTRICT"), nullable=False)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=False, unique=True)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="SET NULL"), nullable=True)
    status = Column(String(32), nullable=False, default="reserved", server_default="reserved")
    reserved_at = Column(DateTime, nullable=False, default=get_now)
    expires_at = Column(DateTime, nullable=True)
    released_at = Column(DateTime, nullable=True)
    consumed_at = Column(DateTime, nullable=True)
    release_reason = Column(String(128), nullable=True)

    asset = relationship("CredentialAsset", back_populates="reservations")
    redemption_code = relationship("RedemptionCode")
    __table_args__ = (
        Index("idx_asset_reservations_asset", "asset_id"),
        Index(
            "uq_asset_reservations_active_asset", "asset_id", unique=True,
            sqlite_where=text("status IN ('reserved', 'consumed')"),
            postgresql_where=text("status IN ('reserved', 'consumed')"),
        ),
        Index("idx_asset_reservations_status_expires", "status", "expires_at"),
        CheckConstraint("status IN ('reserved', 'released', 'consumed')", name="ck_asset_reservations_status"),
    )


class CredentialDeliveryRecord(Base):
    """JSON 资产的交付和下载事实。"""

    __tablename__ = "credential_delivery_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=False, unique=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="RESTRICT"), nullable=False)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="SET NULL"), nullable=True)
    delivery_token_hash = Column(String(128), nullable=False, unique=True)
    delivery_token_expires_at = Column(DateTime, nullable=False)
    delivery_token_consumed_at = Column(DateTime, nullable=True)
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    issued_ip = Column(String(64), nullable=True)
    issued_user_agent = Column(String(512), nullable=True)
    delivered_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    revoke_reason = Column(String(128), nullable=True)
    replacement_of_id = Column(Integer, ForeignKey("credential_delivery_records.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    asset = relationship("CredentialAsset", back_populates="deliveries")
    redemption_code = relationship("RedemptionCode")
    replacement_of = relationship("CredentialDeliveryRecord", remote_side=[id], uselist=False)
    __table_args__ = (
        Index("idx_credential_deliveries_status", "status"),
        Index("idx_credential_deliveries_order", "order_id"),
        CheckConstraint("status IN ('pending', 'delivered', 'replaced', 'revoked')", name="ck_credential_deliveries_status"),
    )


class CredentialDownloadEvent(Base):
    __tablename__ = "credential_download_events"

    id = Column(Integer, primary_key=True)
    delivery_id = Column(Integer, ForeignKey("credential_delivery_records.id", ondelete="RESTRICT"), nullable=False)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="RESTRICT"), nullable=False)
    source = Column(String(24), nullable=False, default="redemption", server_default="redemption")
    receipt_id = Column(Integer, ForeignKey("customer_action_receipts.id", ondelete="RESTRICT"), nullable=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    outcome = Column(String(24), nullable=False)
    http_status = Column(Integer, nullable=False)
    bytes_returned = Column(Integer, nullable=False, default=0)
    content_sha256 = Column(String(64), nullable=True)
    message = Column(String(255), nullable=True)
    requested_at = Column(DateTime, nullable=False, default=get_now)
    completed_at = Column(DateTime, nullable=True)
    __table_args__ = (Index("idx_download_delivery_time", "delivery_id", "requested_at"),
                     Index("idx_download_asset_outcome", "asset_id", "outcome"))


class AdminNotificationRead(Base):
    __tablename__ = "admin_notification_reads"
    principal_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    event_key = Column(String(160), primary_key=True)
    read_at = Column(DateTime, nullable=False, default=get_now)


class CustomerActionReceipt(Base):
    __tablename__ = "customer_action_receipts"

    id = Column(Integer, primary_key=True)
    nonce = Column(String(64), nullable=False, unique=True)
    action = Column(String(32), nullable=False, index=True)
    subject_json = Column(Text, nullable=False)
    notice_version = Column(String(32), nullable=False)
    notice_hash = Column(String(64), nullable=False)
    notice_text = Column(Text, nullable=False)
    email = Column(String(255), nullable=True)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="RESTRICT"), nullable=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="RESTRICT"), nullable=True)
    delivery_id = Column(Integer, ForeignKey("credential_delivery_records.id", ondelete="RESTRICT"), nullable=True)
    repair_job_id = Column(Integer, ForeignKey("refresh_jobs.id", ondelete="RESTRICT"), nullable=True, index=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    outcome = Column(String(24), nullable=False, default="accepted")
    message = Column(String(255), nullable=True)
    bytes_returned = Column(Integer, nullable=False, default=0)
    content_sha256 = Column(String(64), nullable=True)
    accepted_at = Column(DateTime, nullable=False, default=get_now, index=True)
    completed_at = Column(DateTime, nullable=True)


class WarrantyBinding(Base):
    """One card's entitlement; remote membership may be shared with other cards."""
    __tablename__ = "warranty_bindings"
    id = Column(Integer, primary_key=True)
    card_id = Column(Integer, ForeignKey("redemption_codes.id"), nullable=False)
    slot_no = Column(Integer, nullable=False)
    email = Column(String(255), nullable=False)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=True)
    account_id = Column(String(100), nullable=True)
    member_user_id = Column(String(255), nullable=True, comment="Official member ID established by unique email evidence")
    seat_type = Column(String(32), nullable=False)
    state = Column(String(32), nullable=False, default="reserved")
    version = Column(Integer, nullable=False, default=1)
    operation_id = Column(String(64), nullable=True)
    record_id = Column(Integer, ForeignKey("redemption_records.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    released_at = Column(DateTime, nullable=True)
    release_reason = Column(String(255), nullable=True)
    remove_phase = Column(String(32), nullable=False, default="none")
    last_error = Column(String(1024), nullable=True)
    remove_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    manual_resend_count = Column(Integer, nullable=False, default=0, server_default="0")
    manual_resend_at = Column(DateTime, nullable=True)
    next_check_at = Column(DateTime, nullable=True)
    identity_checked_at = Column(DateTime, nullable=True)
    __table_args__ = (
        Index("uq_warranty_binding_slot", "card_id", "slot_no", unique=True,
              sqlite_where=text("state != 'removed'"), postgresql_where=text("state != 'removed'")),
        Index("uq_warranty_binding_email", "card_id", "email", unique=True,
              sqlite_where=text("state != 'removed'"), postgresql_where=text("state != 'removed'")),
        Index("idx_warranty_binding_member", "team_id", "email", "state"),
        Index("idx_warranty_binding_reconcile_due", "state", "next_check_at", "id"),
        Index("idx_warranty_binding_card_history", "card_id", "id"),
        Index("idx_warranty_bindings_email_history", func.lower(func.trim(email))),
        CheckConstraint("slot_no > 0", name="ck_warranty_binding_slot"),
    )


class WarrantyOperation(Base):
    """Durable command and outbox. Sending is never blindly requeued."""
    __tablename__ = "warranty_operations"
    id = Column(String(64), primary_key=True)
    card_id = Column(Integer, ForeignKey("redemption_codes.id"), nullable=False)
    nonce = Column(String(64), nullable=False, unique=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    token_encrypted = Column(Text, nullable=False)
    kind = Column(String(16), nullable=False)
    status = Column(String(32), nullable=False, default="queued")
    stage = Column(String(64), nullable=False, default="queued")
    card_version = Column(Integer, nullable=False)
    email = Column(String(255), nullable=True)
    old_binding_id = Column(Integer, ForeignKey("warranty_bindings.id"), nullable=True)
    binding_id = Column(Integer, ForeignKey("warranty_bindings.id"), nullable=True)
    slot_no = Column(Integer, nullable=True)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=True)
    seat_type = Column(String(32), nullable=True)
    shared_old = Column(Boolean, nullable=False, default=False)
    quota_reserved = Column(Boolean, nullable=False, default=False)
    old_released = Column(Boolean, nullable=False, default=False)
    invite_phase = Column(String(32), nullable=False, default="none")
    remote_status = Column(String(32), nullable=True)
    target_was_present = Column(Boolean, nullable=False, default=False)
    account_id = Column(String(100), nullable=True)
    cancel_requested = Column(Boolean, nullable=False, default=False)
    lease_owner = Column(String(64), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    confirmation_json = Column(Text, nullable=True)
    message = Column(String(1024), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now)
    finished_at = Column(DateTime, nullable=True)
    __table_args__ = (
        Index("uq_warranty_active_operation", "card_id", unique=True,
              sqlite_where=text("kind != 'close' AND status IN ('queued','running','review')"),
              postgresql_where=text("kind != 'close' AND status IN ('queued','running','review')")),
        Index("uq_warranty_close_operation", "card_id", unique=True,
              sqlite_where=text("kind = 'close'"), postgresql_where=text("kind = 'close'")),
        Index("idx_warranty_operation_queue", "status", "created_at"),
        Index("idx_warranty_operation_card_history", "card_id", "created_at"),
        Index("idx_warranty_operations_email_history", func.lower(func.trim(email))),
    )


class WarrantyMemberGuard(Base):
    """Persistent serialization against late external membership actions."""
    __tablename__ = "warranty_member_guards"
    key = Column(String(64), primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
    account_id = Column(String(100), nullable=False)
    email = Column(String(255), nullable=False)
    owner = Column(String(64), nullable=True)
    action = Column(String(16), nullable=True)
    phase = Column(String(32), nullable=False, default="idle")
    version = Column(Integer, nullable=False, default=0)
    lease_until = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("uq_warranty_member_identity", "account_id", "email", unique=True),)


class WarrantySeatHold(Base):
    """Physical seat reservation, including exclusive same-Team transfer."""
    __tablename__ = "warranty_seat_holds"
    id = Column(Integer, primary_key=True)
    operation_id = Column(String(64), ForeignKey("warranty_operations.id"), nullable=False, unique=True)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
    seat_type = Column(String(32), nullable=False)
    state = Column(String(32), nullable=False, default="reserved")
    transfer_binding_id = Column(Integer, ForeignKey("warranty_bindings.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_warranty_hold_team", "team_id", "state"),)


class WarrantyEvent(Base):
    __tablename__ = "warranty_events"
    id = Column(Integer, primary_key=True)
    card_id = Column(Integer, ForeignKey("redemption_codes.id"), nullable=False)
    operation_id = Column(String(64), nullable=True)
    kind = Column(String(64), nullable=False)
    detail_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_warranty_event_operation_id", "operation_id", "id"),)


class WarrantyTicket(Base):
    """JSON 账号质保和替换工单。"""

    __tablename__ = "warranty_tickets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="SET NULL"), nullable=True)
    redemption_code_id = Column(Integer, ForeignKey("redemption_codes.id", ondelete="SET NULL"), nullable=True)
    asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="SET NULL"), nullable=True)
    replacement_asset_id = Column(Integer, ForeignKey("credential_assets.id", ondelete="SET NULL"), nullable=True)
    requester_type = Column(String(32), nullable=False, default="user", server_default="user")
    requester_id = Column(String(128), nullable=True)
    reason = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    resolution = Column(Text, nullable=True)
    handled_by = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    handled_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now, onupdate=get_now)

    __table_args__ = (
        Index("idx_warranty_tickets_status_created", "status", "created_at"),
        Index("idx_warranty_tickets_code", "redemption_code_id"),
        CheckConstraint(
            "status IN ('pending', 'reviewing', 'waiting_user', 'replaced', 'rejected', 'closed')",
            name="ck_warranty_tickets_status",
        ),
    )


class WarrantyTicketMessage(Base):
    """Append-only conversation history, separate from legacy ticket summaries."""

    __tablename__ = "warranty_ticket_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(Integer, ForeignKey("warranty_tickets.id", ondelete="RESTRICT"), nullable=False)
    sender_type = Column(String(16), nullable=False)
    sender_id = Column(String(128), nullable=False, default="")
    body = Column(Text, nullable=False)
    kind = Column(String(16), nullable=False, default="message")
    status_after = Column(String(32), nullable=True)
    client_key = Column(String(80), nullable=True)
    created_at = Column(DateTime, nullable=False, default=get_now)

    __table_args__ = (
        Index("idx_ticket_messages_ticket_id", "ticket_id", "id"),
        Index("idx_ticket_messages_request", "ticket_id", "sender_type", "sender_id", "client_key", unique=True),
        CheckConstraint("sender_type IN ('agent', 'admin', 'user')", name="ck_ticket_message_sender"),
        CheckConstraint("kind IN ('message', 'legacy', 'status')", name="ck_ticket_message_kind"),
    )


class WarrantyTicketAttachment(Base):
    """Private image bytes belong to an immutable support message."""

    __tablename__ = "warranty_ticket_attachments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    message_id = Column(Integer, ForeignKey("warranty_ticket_messages.id", ondelete="RESTRICT"), nullable=False, index=True)
    content_type = Column(String(32), nullable=False)
    content = Column(LargeBinary, nullable=False)
    sha256 = Column(String(64), nullable=False)
    size = Column(Integer, nullable=False)
    width = Column(Integer, nullable=False)
    height = Column(Integer, nullable=False)


# Register evidence tables for new databases and normal startup create_all.
from app.member_identity_models import MemberIdentity, MemberIdentityChallenge  # noqa: E402,F401
from app.commerce_v3_models import (  # noqa: E402,F401
    CommerceMembership, QualifiedConsumption, DistributionGrant, CommerceQuote, CommerceBenefit, CommerceEvent,
)
