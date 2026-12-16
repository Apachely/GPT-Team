"""External CDKs: importing never creates credit; redemption funds the benefit."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Account, AgentCodeAllocation, AgentOrder, AgentOrderItem, AgentWallet, CardProduct, CustomerAccount,
    CustomerWallet, CustomerWalletLedger, ImportedCdk, ManualInventoryItem, RedemptionCode, WalletLedger,
)
from app.services.agent_commerce import CommerceError, agent_commerce_service
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now, to_app_timezone_iso


class ImportedCdkService:
    @staticmethod
    def _success(**values: Any) -> dict[str, Any]:
        return {"success": True, "error": None, **values}

    @staticmethod
    def _failure(code: str, message: str) -> dict[str, Any]:
        return {"success": False, "error_code": code, "error": message}

    @staticmethod
    def _normalize_code(code: str) -> str:
        if not isinstance(code, str):
            raise CommerceError("INVALID_CODE", "卡密必须是文本")
        normalized = code.strip()
        if not 8 <= len(normalized) <= 128 or any(ord(char) < 32 for char in normalized):
            raise CommerceError("INVALID_CODE", "每条卡密须为 8 至 128 个字符，不能包含换行或控制字符")
        return normalized

    @staticmethod
    def _digest(code: str) -> str:
        secret = str(settings.effective_encryption_key or "").encode()
        if not secret:
            raise CommerceError("CDK_KEY_REQUIRED", "卡密加密配置不可用")
        return hmac.new(secret, b"imported-cdk/v1\0" + code.encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def _validate_product(product: CardProduct | None) -> None:
        if product is None or product.status != "active":
            raise CommerceError("PRODUCT_NOT_FOUND", "商品不存在或未上架")
        if str(product.sale_mode or "instant").lower() == "reservation":
            # Match fulfill_preorder's supported delivery boundary. Manual
            # instant inventory follows its own delivery path and stays valid.
            delivery_mode = str(product.delivery_mode or "invite").lower()
            delivery_type = str(product.delivery_type or "cdk").lower()
            if delivery_mode != "invite" or delivery_type != "cdk":
                raise CommerceError("UNSUPPORTED_RESERVATION_DELIVERY", "该商品的预约交付方式暂不支持，请联系管理员；未扣款")

    @staticmethod
    async def _owner(session: AsyncSession, owner_agent_id: int, *, lock: bool = False,
                     history_only: bool = False) -> Account:
        condition = [
            Account.id == int(owner_agent_id), Account.role == "agent", Account.status == "active",
        ]
        if not history_only or lock:
            condition.extend([Account.distribution_enabled.is_(True), Account.cdk_enabled.is_(True)])
        if lock:
            # Also serializes same-owner import idempotency on SQLite, where
            # SELECT FOR UPDATE cannot provide a write lock.
            changed = await session.execute(update(Account).where(*condition).values(updated_at=Account.updated_at))
            if changed.rowcount != 1:
                raise CommerceError("CDK_NOT_AUTHORIZED", "当前账号未获外部卡密管理授权")
        owner = await session.scalar(select(Account).where(*condition))
        if owner is None:
            raise CommerceError("CDK_NOT_AUTHORIZED", "当前账号未获外部卡密管理授权")
        from app.services.commerce_v3 import commerce_v3
        if (not history_only or lock) and await commerce_v3.uses_rules(session):
            await commerce_v3.grant_path(session, owner_agent_id)
        return owner

    @staticmethod
    def projection(row: ImportedCdk, *, plaintext: bool = False) -> dict[str, Any]:
        code = encryption_service.decrypt_token(row.code_encrypted) if plaintext else "****" + row.code_hash[-6:]
        status = "expired" if row.status == "unused" and row.expires_at and row.expires_at <= get_now() else row.status
        return {
            "id": row.id, "code": code, "owner_agent_id": row.owner_agent_id,
            "purpose": row.purpose, "balance_amount": row.balance_amount,
            "product_id": row.product_id, "quantity": row.quantity,
            "sale_price_minor": row.sale_price_minor, "status": status,
            "expires_at": to_app_timezone_iso(row.expires_at),
            "created_at": to_app_timezone_iso(row.created_at),
            "redeemed_at": to_app_timezone_iso(row.redeemed_at),
            "redeemed_kind": row.redeemed_kind, "redeemed_account_id": row.redeemed_account_id,
            "debit_amount": row.debit_amount, "order_id": row.order_id,
            "debt_offset_amount": int(row.debt_offset_amount or 0),
        }

    async def import_codes(self, session: AsyncSession, *, owner_agent_id: int,
                           codes: list[str], purpose: str, idempotency_key: str,
                           balance_amount: int | None = None, product_id: int | None = None,
                           quantity: int = 1, expires_at: datetime | None = None,
                           sale_price_minor: int | None = None) -> dict[str, Any]:
        try:
            if not isinstance(codes, list) or not 1 <= len(codes) <= 1000:
                raise CommerceError("INVALID_BATCH", "每批须导入 1 至 1000 条卡密")
            key = str(idempotency_key or "").strip()
            if not 8 <= len(key) <= 128:
                raise CommerceError("INVALID_IDEMPOTENCY_KEY", "导入操作编号须为 8 至 128 个字符")
            normalized = list(dict.fromkeys(self._normalize_code(code) for code in codes))
            # The platform-generated CDK namespace must never be accepted as
            # an imported external code; otherwise a generated code could be
            # registered twice through the external-import path.
            if any(code.upper().startswith("CDK-") for code in normalized):
                raise CommerceError("RESERVED_CODE_PREFIX", "CDK- 前缀用于平台生成卡密，请使用其他外部卡密编号")
            duplicate_count = len(codes) - len(normalized)
            if purpose not in {"balance", "product"}:
                raise CommerceError("INVALID_PURPOSE", "兑换用途须为余额或商品")
            if not isinstance(quantity, int) or isinstance(quantity, bool) or not 1 <= quantity <= 1000:
                raise CommerceError("INVALID_QUANTITY", "商品数量须为 1 至 1000")
            if purpose == "balance":
                if not isinstance(balance_amount, int) or isinstance(balance_amount, bool) or not 0 < balance_amount <= 10**12 or product_id is not None:
                    raise CommerceError("INVALID_AMOUNT", "余额额度须为正整数分，不能同时指定商品")
                quantity = 1
            elif balance_amount not in (None, 0) or not isinstance(product_id, int) or isinstance(product_id, bool) or product_id <= 0:
                raise CommerceError("INVALID_PRODUCT", "商品用途须指定商品，不能同时配置余额")
            if sale_price_minor is not None and (not isinstance(sale_price_minor, int) or isinstance(sale_price_minor, bool) or not 0 <= sale_price_minor <= 10**12):
                raise CommerceError("INVALID_SALE_PRICE", "对外售价须为非负整数分")
            if expires_at is not None and (not isinstance(expires_at, datetime) or expires_at.tzinfo is not None or expires_at <= get_now()):
                raise CommerceError("INVALID_EXPIRY", "到期时间须晚于当前时间并使用平台时区")
            digests = [self._digest(code) for code in normalized]
            fingerprint = hashlib.sha256(json.dumps({
                "codes": sorted(digests), "purpose": purpose, "balance_amount": balance_amount or 0,
                "product_id": product_id, "quantity": quantity, "sale_price_minor": sale_price_minor,
                "expires_at": expires_at.isoformat() if expires_at else None,
            }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            async with session.begin():
                await self._owner(session, owner_agent_id, lock=True)
                existing = list((await session.scalars(select(ImportedCdk).where(
                    ImportedCdk.owner_agent_id == owner_agent_id, ImportedCdk.import_batch_key == key,
                ).order_by(ImportedCdk.id))).all())
                if existing:
                    if len(existing) != len(normalized) or any(row.import_fingerprint != fingerprint for row in existing):
                        raise CommerceError("IDEMPOTENCY_CONFLICT", "相同操作编号对应不同导入内容")
                    return self._success(items=[self.projection(row, plaintext=True) for row in existing], imported_count=len(existing), duplicate_count=duplicate_count, idempotent=True)
                if purpose == "product":
                    product = await session.get(CardProduct, product_id)
                    self._validate_product(product)
                if await session.scalar(select(ImportedCdk.id).where(ImportedCdk.code_hash.in_(digests)).limit(1)) is not None:
                    raise CommerceError("CDK_ALREADY_REGISTERED", "本批存在已登记卡密，未导入任何新卡密")
                rows = [ImportedCdk(owner_agent_id=owner_agent_id, code_hash=digest,
                    code_encrypted=encryption_service.encrypt_token(code), import_batch_key=key,
                    import_fingerprint=fingerprint, purpose=purpose, balance_amount=balance_amount or 0,
                    product_id=product_id, quantity=quantity, sale_price_minor=sale_price_minor,
                    expires_at=expires_at, status="unused") for code, digest in zip(normalized, digests)]
                session.add_all(rows)
                await session.flush()
                result = self._success(items=[self.projection(row, plaintext=True) for row in rows], imported_count=len(rows), duplicate_count=duplicate_count, idempotent=False)
            return result
        except CommerceError as exc:
            return self._failure(exc.code, exc.message)
        except IntegrityError:
            await session.rollback()
            return self._failure("CDK_IMPORT_CONFLICT", "卡密登记冲突，请刷新后重试；本批未新增卡密")

    async def list_codes(self, session: AsyncSession, *, owner_agent_id: int, page: int = 1,
                         page_size: int = 50, status: str | None = None) -> dict[str, Any]:
        try:
            await self._owner(session, owner_agent_id, history_only=True)
            page, page_size = max(1, int(page)), max(1, min(100, int(page_size)))
            filters = [ImportedCdk.owner_agent_id == owner_agent_id]
            if status == "expired":
                filters.extend([ImportedCdk.status == "unused", ImportedCdk.expires_at <= get_now()])
            elif status:
                if status not in {"unused", "redeemed", "disabled"}:
                    raise CommerceError("INVALID_STATUS", "卡密状态无效")
                filters.append(ImportedCdk.status == status)
                if status == "unused":
                    filters.append(or_(ImportedCdk.expires_at.is_(None), ImportedCdk.expires_at > get_now()))
            total = await session.scalar(select(func.count(ImportedCdk.id)).where(*filters))
            rows = list((await session.scalars(select(ImportedCdk).where(*filters).order_by(ImportedCdk.id.desc()).offset((page - 1) * page_size).limit(page_size))).all())
            return self._success(items=[self.projection(row, plaintext=True) for row in rows], total=int(total or 0), page=page, page_size=page_size)
        except CommerceError as exc:
            return self._failure(exc.code, exc.message)

    async def disable_code(self, session: AsyncSession, *, owner_agent_id: int, cdk_id: int) -> dict[str, Any]:
        try:
            async with session.begin():
                changed = await session.execute(update(ImportedCdk).where(
                    ImportedCdk.id == cdk_id, ImportedCdk.owner_agent_id == owner_agent_id,
                    ImportedCdk.status == "unused",
                ).values(status="disabled", disabled_at=get_now()))
                await self._owner(session, owner_agent_id, lock=True)
                row = await session.scalar(select(ImportedCdk).where(ImportedCdk.id == cdk_id, ImportedCdk.owner_agent_id == owner_agent_id))
                if row is None:
                    raise CommerceError("CDK_NOT_FOUND", "卡密不存在")
                if changed.rowcount != 1 and row.status != "disabled":
                    raise CommerceError("CDK_ALREADY_USED", "已兑换卡密不能作废")
                result = self._success(item=self.projection(row), idempotent=changed.rowcount == 0)
            return result
        except CommerceError as exc:
            return self._failure(exc.code, exc.message)

    @staticmethod
    async def _redeemer(session: AsyncSession, kind: str, account_id: str) -> Account | CustomerAccount:
        if kind == "agent":
            try:
                numeric_id = int(account_id)
            except ValueError as exc:
                raise CommerceError("INVALID_REDEEMER", "兑换账号无效") from exc
            row = await session.scalar(select(Account).where(Account.id == numeric_id, Account.role == "agent", Account.status == "active").with_for_update())
        elif kind == "customer":
            row = await session.scalar(select(CustomerAccount).where(CustomerAccount.customer_id == account_id, CustomerAccount.status == "active").with_for_update())
        else:
            row = None
        if row is None:
            raise CommerceError("INVALID_REDEEMER", "兑换账号不存在或不可用")
        return row

    async def _redemption_result(self, session: AsyncSession, row: ImportedCdk, *, idempotent: bool) -> dict[str, Any]:
        order = await session.get(AgentOrder, row.order_id) if row.order_id else None
        downloadable = order is not None and order.status not in {"refunded", "cancelled"}
        codes = list((await session.scalars(select(RedemptionCode.code)
            .join(AgentCodeAllocation, AgentCodeAllocation.redemption_code_id == RedemptionCode.id)
            .join(AgentOrderItem, AgentOrderItem.id == AgentCodeAllocation.order_item_id)
            .where(AgentOrderItem.order_id == row.order_id,
                   AgentCodeAllocation.status.in_(("allocated", "redeemed")),
                   RedemptionCode.status != "destroyed")
            .order_by(AgentCodeAllocation.id))).all()) if downloadable else []
        manual_delivery_items = []
        if downloadable:
            manual_rows = list((await session.scalars(select(ManualInventoryItem)
                .join(AgentOrderItem, AgentOrderItem.id == ManualInventoryItem.order_item_id)
                .where(AgentOrderItem.order_id == row.order_id, ManualInventoryItem.status == "delivered")
                .order_by(ManualInventoryItem.id))).all())
            for item in manual_rows:
                try:
                    payload = encryption_service.decrypt_token(item.payload_encrypted)
                except Exception:
                    payload = None
                manual_delivery_items.append({"payload_kind": item.payload_kind, "payload": payload,
                    "delivered_at": to_app_timezone_iso(item.delivered_at)})
        return self._success(id=row.id, kind=row.purpose, purpose=row.purpose,
            balance_amount=row.balance_amount, debit_amount=row.debit_amount,
            debt_offset_amount=int(row.debt_offset_amount or 0),
            credited_amount=row.balance_amount - int(row.debt_offset_amount or 0),
            product_id=row.product_id, quantity=row.quantity,
            order_id=row.order_id, codes=codes, manual_delivery_items=manual_delivery_items,
            fulfillment_status=order.fulfillment_status if order else None,
            order_status=order.status if order else None, status=row.status, idempotent=idempotent)

    async def redeem(self, session: AsyncSession, *, code: str, redeemer_kind: str,
                     redeemer_id: int | str, channel_agent_no: str | None = None) -> dict[str, Any]:
        try:
            digest = self._digest(self._normalize_code(code))
            canonical_id = str(int(redeemer_id)) if redeemer_kind == "agent" else str(redeemer_id)
            async with session.begin():
                now = get_now()
                # Conditional claim is the first SQL statement: exactly one
                # redeemer wins on both SQLite and row-locking databases.
                claimed = await session.execute(update(ImportedCdk).where(
                    ImportedCdk.code_hash == digest, ImportedCdk.status == "unused",
                    or_(ImportedCdk.expires_at.is_(None), ImportedCdk.expires_at > now),
                ).values(status="redeeming"))
                row = await session.scalar(select(ImportedCdk).where(ImportedCdk.code_hash == digest))
                if row is None:
                    raise CommerceError("INVALID_CODE", "卡密无效")
                if channel_agent_no is not None:
                    from app.services.distribution_channel import public_channel
                    channel_owner, _ = await public_channel(session, channel_agent_no)
                    if row.owner_agent_id != channel_owner.id:
                        raise CommerceError("INVALID_CODE", "该卡密不属于此兑换页面")
                if claimed.rowcount != 1:
                    await self._redeemer(session, redeemer_kind, canonical_id)
                    if row.status == "redeemed" and row.redeemed_kind == redeemer_kind and row.redeemed_account_id == canonical_id:
                        return await self._redemption_result(session, row, idempotent=True)
                    raise CommerceError("CDK_UNAVAILABLE", "卡密已使用、已作废或已过期")
                if row.purpose == "balance" and redeemer_kind == "agent" and canonical_id == str(row.owner_agent_id):
                    raise CommerceError("CDK_SELF_REDEMPTION", "不能兑换自己导入的余额卡密")
                if redeemer_kind == "agent":
                    # Cross-owner redemptions acquire account locks in the
                    # same order, preventing a payer/recipient deadlock.
                    await session.execute(select(Account.id).where(Account.id.in_(
                        [row.owner_agent_id, int(canonical_id)]
                    )).order_by(Account.id).with_for_update())
                await self._owner(session, row.owner_agent_id, lock=True)
                target = await self._redeemer(session, redeemer_kind, canonical_id)
                from app.services.cdk_scope import require_downstream_recipient
                await require_downstream_recipient(session, row.owner_agent_id, redeemer_kind, canonical_id)
                if row.purpose == "balance":
                    await agent_commerce_service._adjust_wallet(session, agent_id=row.owner_agent_id,
                        amount=-row.balance_amount, ledger_type="external_cdk_debit",
                        idempotency_key=f"external-cdk:{row.id}:debit", reference_type="imported_cdk",
                        reference_id=row.id, description="外部卡密兑换扣款")
                    if redeemer_kind == "agent":
                        credit_key = f"external-cdk:{row.id}:credit"
                        await agent_commerce_service._adjust_wallet(session, agent_id=target.id,
                            amount=row.balance_amount, ledger_type="external_cdk_credit",
                            idempotency_key=credit_key, reference_type="imported_cdk",
                            reference_id=row.id, description="外部卡密兑换入账")
                        # _adjust_wallet atomically creates the debt repayment
                        # entry for funded credits.  Read that immutable entry
                        # instead of inspecting the already-reduced wallet or
                        # attempting a second repayment here.
                        debt_entry = await session.scalar(select(WalletLedger).where(
                            WalletLedger.idempotency_key == f"{credit_key}:debt-repayment"
                        ))
                        repayment = max(0, -int(debt_entry.amount or 0)) if debt_entry else 0
                        row.debt_offset_amount = repayment
                    else:
                        wallet = await session.scalar(select(CustomerWallet).where(CustomerWallet.customer_id == target.id))
                        if wallet is None:
                            wallet = CustomerWallet(customer_id=target.id, balance=0)
                            session.add(wallet)
                            await session.flush()
                        await session.execute(update(CustomerWallet).where(CustomerWallet.id == wallet.id).values(balance=CustomerWallet.balance + row.balance_amount, version=CustomerWallet.version + 1, updated_at=now))
                        await session.refresh(wallet)
                        session.add(CustomerWalletLedger(wallet_id=wallet.id, customer_id=target.id,
                            amount=row.balance_amount, balance_before=wallet.balance - row.balance_amount,
                            balance_after=wallet.balance, ledger_type="external_cdk_credit",
                            idempotency_key=f"external-cdk:{row.id}:credit", reference_type="imported_cdk", reference_id=str(row.id)))
                    row.debit_amount = row.balance_amount
                else:
                    product = await session.scalar(select(CardProduct).where(CardProduct.id == row.product_id).with_for_update())
                    self._validate_product(product)
                    purchased = await agent_commerce_service._purchase_once(session,
                        agent_id=row.owner_agent_id, product_id=row.product_id, quantity=row.quantity,
                        idempotency_key=f"external-cdk:{row.id}:product", max_depth=None, use_pickup_price=True)
                    # The existing reports deduplicate by fingerprint. Two
                    # external codes for the same SKU are distinct purchases;
                    # the CDK claim and order key still guarantee real retries.
                    purchased["order"].request_fingerprint = hashlib.sha256(
                        f"imported-cdk:{row.id}:{purchased['order'].request_fingerprint}".encode()
                    ).hexdigest()
                    if str(getattr(product, "product_type", "") or "").lower() == "manual":
                        order_item = await session.scalar(select(AgentOrderItem).where(
                            AgentOrderItem.order_id == purchased["order"].id,
                        ).order_by(AgentOrderItem.id).limit(1))
                        if order_item is not None:
                            inventory = list((await session.scalars(select(ManualInventoryItem).where(
                                ManualInventoryItem.product_id == row.product_id,
                                ManualInventoryItem.status == "in_stock",
                            ).limit(row.quantity))).all())
                            for inventory_item in inventory:
                                inventory_item.status = "reserved"
                                inventory_item.order_item_id = order_item.id
                                inventory_item.reserved_at = now
                    row.order_id = purchased["order"].id
                    row.debit_amount = purchased["order"].total_amount
                row.status = "redeemed"
                row.redeemed_kind = redeemer_kind
                row.redeemed_account_id = canonical_id
                row.redeemed_at = now
                await session.flush()
                from app.services.commerce_v3 import commerce_v3
                await commerce_v3.qualify_topup(session, row, source="imported_cdk")
                result = await self._redemption_result(session, row, idempotent=False)
            return result
        except CommerceError as exc:
            return self._failure(exc.code, exc.message)
        except (TypeError, ValueError):
            await session.rollback()
            return self._failure("INVALID_REDEEMER", "兑换账号或卡密参数无效")
        except IntegrityError:
            await session.rollback()
            return self._failure("CDK_REDEMPTION_CONFLICT", "兑换请求冲突，请重试查询结果")


imported_cdk_service = ImportedCdkService()
