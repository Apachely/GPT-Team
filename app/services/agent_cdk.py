"""Funded generated CDKs: reserve, settle and release without touching debt."""
from sqlalchemy import select, update

from app.models import AgentCdk, AgentCdkLedger, AgentWallet, WalletLedger
from app.services.agent_commerce import CommerceError, _refund_transaction, agent_commerce_service
from app.utils.time_utils import get_now


async def reserve_funds(db, *, agent_id, amount, idempotency_key):
    wallet = await agent_commerce_service._wallet_for_agent(db, agent_id)
    amount = int(amount)
    changed = await db.execute(update(AgentWallet).where(
        AgentWallet.id == wallet.id, AgentWallet.balance >= amount,
    ).values(balance=AgentWallet.balance - amount,
             frozen_amount=AgentWallet.frozen_amount + amount,
             cdk_reserved_amount=AgentWallet.cdk_reserved_amount + amount,
             version=AgentWallet.version + 1, updated_at=get_now()))
    if changed.rowcount != 1:
        raise CommerceError("INSUFFICIENT_BALANCE", "余额不足，无法冻结 CDK 面值")
    await db.refresh(wallet)
    ledger = WalletLedger(wallet_id=wallet.id, agent_id=agent_id, amount=-amount,
        balance_before=int(wallet.balance) + amount, balance_after=int(wallet.balance),
        ledger_type="cdk_issue", idempotency_key=idempotency_key,
        reference_type="agent_cdk", description="发行 CDK，面值已冻结")
    db.add(ledger)
    await db.flush()
    return ledger


async def release_funds(db, row, *, ledger_type, idempotency_key, refund_to_balance, description):
    if await db.scalar(select(WalletLedger.id).where(WalletLedger.idempotency_key == idempotency_key)):
        return
    wallet = await agent_commerce_service._wallet_for_agent(db, row.generated_by_agent_id)
    amount = int(row.debit_amount or row.face_value or 0)
    reserved = int(row.reserved_amount or 0)
    delta = amount if refund_to_balance else 0
    changed = await db.execute(update(AgentWallet).where(
        AgentWallet.id == wallet.id, AgentWallet.frozen_amount >= reserved,
        AgentWallet.cdk_reserved_amount >= reserved,
    ).values(balance=AgentWallet.balance + delta,
             frozen_amount=AgentWallet.frozen_amount - reserved,
             cdk_reserved_amount=AgentWallet.cdk_reserved_amount - reserved,
             version=AgentWallet.version + 1, updated_at=get_now()))
    if changed.rowcount != 1:
        raise CommerceError("WALLET_UPDATE_FAILED", "CDK 冻结余额状态已变化，请重试")
    await db.refresh(wallet)
    row.reserved_amount = 0
    db.add(WalletLedger(wallet_id=wallet.id, agent_id=row.generated_by_agent_id, amount=delta,
        balance_before=int(wallet.balance) - delta, balance_after=int(wallet.balance),
        ledger_type=ledger_type, idempotency_key=idempotency_key,
        reference_type="agent_cdk", reference_id=str(row.id), description=description))
    db.add(AgentCdkLedger(cdk_id=row.id, action=ledger_type, actor_id=row.generated_by_agent_id, amount=amount))
    await db.flush()


async def expire_generated_cdks(db, *, limit=100):
    async with _refund_transaction(db):
        rows = list((await db.scalars(select(AgentCdk).join(
            AgentWallet, AgentWallet.agent_id == AgentCdk.generated_by_agent_id,
        ).where(AgentCdk.status == "unused", AgentCdk.expires_at <= get_now(),
                AgentWallet.funds_review_required.is_(False))
            .order_by(AgentCdk.id).limit(max(1, min(100, int(limit)))).with_for_update())).all())
        for row in rows:
            await release_funds(db, row, ledger_type="cdk_expire", idempotency_key=f"cdk-expire:{row.id}",
                                refund_to_balance=True, description="CDK 过期，解除余额冻结")
            row.status = "expired"
        return len(rows)
