"""Provider identity evidence and scoped self-service ownership challenges."""
from sqlalchemy import Boolean, Column, Integer, String, DateTime, ForeignKey, UniqueConstraint, Index
from app.database import Base
from app.utils.time_utils import get_now


class MemberIdentity(Base):
    __tablename__ = "member_identities"
    id = Column(Integer, primary_key=True)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
    account_id = Column(String(100), nullable=False)
    user_id = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    provider_email_present = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
        comment="最近一次官方成员快照是否返回邮箱；历史 email 字段不因此覆盖",
    )
    display_name = Column(String(255), nullable=True)
    seat_type = Column(String(32), nullable=False)
    evidence_type = Column(String(32), nullable=False)
    verified_at = Column(DateTime, nullable=False, default=get_now)
    created_at = Column(DateTime, nullable=False, default=get_now)
    last_removed_at = Column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint("account_id", "user_id", name="uq_member_identity_account_user"),
        Index("idx_member_identity_email", "account_id", "email"),
    )


class MemberIdentityChallenge(Base):
    __tablename__ = "member_identity_challenges"
    id = Column(String(64), primary_key=True)
    card_id = Column(Integer, ForeignKey("redemption_codes.id"), nullable=False)
    binding_id = Column(Integer, ForeignKey("warranty_bindings.id"), nullable=False)
    binding_version = Column(Integer, nullable=False)
    card_version = Column(Integer, nullable=False)
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=False)
    account_id = Column(String(100), nullable=False)
    name_hash = Column(String(64), nullable=False)
    state = Column(String(32), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    user_id = Column(String(255), nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_member_challenge_card", "card_id", "created_at"),)
