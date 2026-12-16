"""Reusable download authority for one card's existing JSON delivery."""
import hashlib
import secrets
import time
from datetime import timedelta

from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import select

from app.config import settings
from app.models import (AgentCodeAllocation, AgentOrder, AgentOrderItem, AssetReservation,
                        CardProduct, CredentialAsset, CredentialDeliveryRecord, RedemptionCode)
from app.utils.time_utils import get_now, to_app_timezone_iso

PROOF_PREFIX = "rd2."
DOWNLOAD_TTL_SECONDS = 24 * 60 * 60


def _serializer():
    return URLSafeSerializer(settings.effective_session_secret_key, salt="json-delivery-redownload-v2")


def _binding(record):
    return hashlib.sha256(record.delivery_token_hash.encode()).hexdigest()


def issue_proof(record):
    expires = int(time.time()) + DOWNLOAD_TTL_SECONDS
    token = PROOF_PREFIX + _serializer().dumps({"v": 2, "delivery": record.id,
        "code": record.redemption_code_id, "asset": record.asset_id, "binding": _binding(record),
        "exp": expires, "nonce": secrets.token_hex(8)})
    return token, to_app_timezone_iso(get_now() + timedelta(seconds=DOWNLOAD_TTL_SECONDS))


def _claims(token, *, allow_expired=False):
    try:
        claims = _serializer().loads(token[len(PROOF_PREFIX):])
        if not isinstance(claims, dict) or claims.get("v") != 2:
            return None
        if any(type(claims.get(key)) is not int or claims[key] <= 0 for key in ("delivery", "code", "asset", "exp")):
            return None
        if not allow_expired and claims["exp"] <= time.time():
            return None
        if not isinstance(claims.get("binding"), str):
            return None
        return claims
    except (BadSignature, ValueError, TypeError):
        return None


async def token_record(db, token, *, allow_expired=False):
    """Resolve only authenticated, exact bindings; also used for denial audit."""
    token = str(token or "").strip()
    if not token or len(token) > 2048:
        return None
    if token.startswith(PROOF_PREFIX):
        claims = _claims(token, allow_expired=allow_expired)
        if claims is None:
            return None
        record = await db.get(CredentialDeliveryRecord, claims["delivery"], populate_existing=True)
        if (record is None or record.redemption_code_id != claims["code"] or record.asset_id != claims["asset"]
                or not secrets.compare_digest(_binding(record), claims["binding"])):
            return None
        return record
    from app.services.json_delivery import _token_hash
    record = await db.scalar(select(CredentialDeliveryRecord).where(
        CredentialDeliveryRecord.delivery_token_hash == _token_hash(token)).execution_options(populate_existing=True))
    if record is None or (not allow_expired and record.delivery_token_expires_at <= get_now()):
        return None
    return record


async def resolve_record(db, record):
    if record is None or record.status not in {"pending", "delivered"} or record.revoked_at:
        raise HTTPException(404, "下载入口无效、已撤销或已过期")
    code = await db.get(RedemptionCode, record.redemption_code_id, populate_existing=True)
    if not code or code.delivery_mode_snapshot != "json" or code.status not in {"used", "warranty_active"}:
        raise HTTPException(409, "该卡密没有有效的 JSON 交付记录")
    deadline = code.absolute_expires_at or code.valid_until_at
    if deadline and deadline <= get_now():
        raise HTTPException(409, "该卡密订单已到期，不能下载 JSON")
    asset = await db.get(CredentialAsset, record.asset_id, populate_existing=True)
    if not asset or asset.status != "delivered" or asset.reserved_code_id not in (None, code.id):
        raise HTTPException(409, "原交付账号已不可用，请联系售后")
    reservations = (await db.scalars(select(AssetReservation).where(
        AssetReservation.redemption_code_id == code.id, AssetReservation.status == "consumed"))).all()
    if any(row.asset_id != asset.id for row in reservations):
        raise HTTPException(409, "原交付账号关联异常，请联系售后")
    other = await db.scalar(select(CredentialDeliveryRecord.id).where(
        CredentialDeliveryRecord.asset_id == asset.id, CredentialDeliveryRecord.id != record.id,
        CredentialDeliveryRecord.status.in_(("pending", "delivered"))).limit(1))
    if other is not None:
        raise HTTPException(409, "原交付账号关联异常，请联系售后")
    allocation = await db.scalar(select(AgentCodeAllocation).where(AgentCodeAllocation.redemption_code_id == code.id))
    order_id = record.order_id
    if allocation:
        if allocation.status not in {"allocated", "redeemed"}:
            raise HTTPException(409, "该卡密已退款或撤销，不能下载 JSON")
        item = await db.get(AgentOrderItem, allocation.order_item_id, populate_existing=True)
        if not item or (order_id is not None and order_id != item.order_id):
            raise HTTPException(409, "订单关联异常，请联系售后")
        order_id = item.order_id
    if order_id:
        order = await db.get(AgentOrder, order_id, populate_existing=True)
        if (not order or order.status not in {"paid", "completed"}
                or (order.refunded_amount and order.refunded_amount >= order.total_amount)):
            raise HTTPException(409, "订单已退款、取消或尚未支付，不能下载 JSON")
    return record, code, asset


async def resolve_download(db, token):
    return await resolve_record(db, await token_record(db, token))


async def require_delivery_owner(db, record, code, request, download_token=None):
    if download_token:
        existing = await token_record(db, download_token)
        if existing is not None and existing.id == record.id:
            return
        raise HTTPException(403, "原下载凭据无效、已过期或不属于此交付")
    if request is None or not request.scope.get("session"):
        raise HTTPException(401, "重新下载需要订单所属账号登录或有效的原下载凭据，请联系购卡渠道")
    from app.dependencies.auth import get_principal, require_admin
    principal = await get_principal(request, db)
    if principal.get("role") == "super_admin":
        await require_admin(request, db)
        return
    if principal.get("role") == "agent":
        order_id = record.order_id
        if order_id is None:
            allocation = await db.scalar(select(AgentCodeAllocation).where(
                AgentCodeAllocation.redemption_code_id == code.id))
            item = await db.get(AgentOrderItem, allocation.order_item_id) if allocation else None
            order_id = item.order_id if item else None
        order = await db.get(AgentOrder, order_id) if order_id is not None else None
        if order is not None and order.agent_id == principal.get("principal_id"):
            return
    raise HTTPException(403, "当前账号无权重新下载此订单")


async def for_code(db, raw_code, *, request=None, download_token=None):
    """Read an already claimed card; never reserve, redeem, or change its token."""
    value = str(raw_code or "").strip()
    code = await db.scalar(select(RedemptionCode).where(RedemptionCode.code == value).execution_options(populate_existing=True))
    if code is None or code.delivery_mode_snapshot != "json":
        return None
    record = await db.scalar(select(CredentialDeliveryRecord).where(
        CredentialDeliveryRecord.redemption_code_id == code.id).execution_options(populate_existing=True))
    if record is None and code.status not in {"used", "warranty_active"}:
        return None
    record, code, asset = await resolve_record(db, record)
    await require_delivery_owner(db, record, code, request, download_token)
    product = await db.get(CardProduct, code.product_id) if code.product_id else None
    token, expiry = issue_proof(record)
    return {"success": True, "valid": True, "redownload": True, "delivery_mode": "json", "teams": [],
        "download_url": "/redeem/delivery/" + token, "download_expires_at": expiry,
        "code_valid_until": to_app_timezone_iso(code.absolute_expires_at or code.valid_until_at),
        "message": "已找到这张卡密原先领取的账号，可再次下载 JSON",
        "product": {"id": product.id, "name": product.name, "sku": product.sku,
            "valid_hours_after_redeem": product.valid_hours_after_redeem,
            "has_warranty": bool(product.has_warranty), "warranty_hours": product.warranty_hours} if product else None,
        "asset_preview": {"email": asset.email_normalized, "seat_type": asset.seat_type, "schema_version": asset.schema_version}}
