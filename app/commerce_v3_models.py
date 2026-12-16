"""Additive commercial records. Existing account and wallet namespaces stay intact."""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Text, text

from app.database import Base
from app.utils.time_utils import get_now


class CommerceMembership(Base):
    __tablename__ = "commerce_memberships"
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), primary_key=True)
    qualified_amount = Column(Integer, nullable=False, default=0)
    grace_rank = Column(Integer, nullable=True)
    grace_until = Column(DateTime, nullable=True)
    manual_until = Column(DateTime, nullable=True)
    review_required = Column(Boolean, nullable=False, default=False)
    version = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, nullable=False, default=get_now)


class QualifiedConsumption(Base):
    __tablename__ = "qualified_consumption_ledgers"
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="RESTRICT"), nullable=True)
    amount = Column(Integer, nullable=False)
    event_key = Column(String(255), nullable=False, unique=True)
    reason = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_qualified_consumption_account", "account_id", "id"),)


class DistributionGrant(Base):
    __tablename__ = "distribution_grants"
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, unique=True)
    parent_id = Column(Integer, ForeignKey("distribution_grants.id", ondelete="RESTRICT"), nullable=True)
    granted_by_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    can_delegate = Column(Boolean, nullable=False, default=False)
    remaining_depth = Column(Integer, nullable=False, default=1)
    product_ids = Column(JSON, nullable=True)
    max_markup_bps = Column(Integer, nullable=False, default=0)
    expires_at = Column(DateTime, nullable=True)
    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=get_now)
    updated_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (
        CheckConstraint("remaining_depth >= 0 AND remaining_depth <= 1", name="ck_distribution_grant_depth"),
        CheckConstraint("max_markup_bps >= 0", name="ck_distribution_grant_cap"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_distribution_grant_self"),
    )


class CommerceQuote(Base):
    __tablename__ = "commerce_quotes"
    id = Column(String(36), primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    product_id = Column(Integer, ForeignKey("card_products.id", ondelete="RESTRICT"), nullable=False)
    quantity = Column(Integer, nullable=False)
    channel_account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True)
    snapshot = Column(JSON, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    order_id = Column(Integer, ForeignKey("agent_orders.id", ondelete="RESTRICT"), nullable=True, unique=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_commerce_quote_owner_expiry", "account_id", "expires_at"),)


class CommerceBenefit(Base):
    __tablename__ = "commerce_benefits"
    id = Column(Integer, primary_key=True)
    order_item_id = Column(Integer, ForeignKey("agent_order_items.id", ondelete="RESTRICT"), nullable=False)
    beneficiary_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=True)
    benefit_type = Column(String(32), nullable=False)
    amount = Column(Integer, nullable=False)
    reversed_amount = Column(Integer, nullable=False, default=0)
    commission_ledger_id = Column(Integer, ForeignKey("agent_commission_ledgers.id", ondelete="RESTRICT"), nullable=True)
    state = Column(String(16), nullable=False, default="pending")
    reason = Column(String(64), nullable=True)
    ready_at = Column(DateTime, nullable=False)
    event_key = Column(String(255), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (
        Index("idx_commerce_benefit_ready", "state", "ready_at"),
        CheckConstraint("amount >= 0 AND reversed_amount >= 0 AND reversed_amount <= amount", name="ck_commerce_benefit_amount"),
    )


class CommerceEvent(Base):
    __tablename__ = "commerce_events"
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False)
    event_key = Column(String(255), nullable=False, unique=True)
    kind = Column(String(64), nullable=False)
    payload = Column(JSON, nullable=False, default=dict)
    created_at = Column(DateTime, nullable=False, default=get_now)
    __table_args__ = (Index("idx_commerce_event_account_cursor", "account_id", "id"),)
