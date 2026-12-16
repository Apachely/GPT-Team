"""Versioned, single-use acknowledgments bound to the server's current subject."""
import hashlib
import json
import secrets

from fastapi import HTTPException
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models import CustomerActionReceipt
from app.services.download_audit import client_metadata
from app.utils.time_utils import get_now

VERSION = "2026-09-07-v2"
WARRANTY_NOTICE = "仅标注有质保且仍在质保期内的账号享受质保；Free 账号封禁、有效期到期及 Team 母号异常不在质保范围内。"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def serializer():
    return URLSafeTimedSerializer(settings.effective_session_secret_key, salt="customer-confirmation-v1")


def notice(subject):
    action = subject["action"]
    email = subject.get("email") or "由系统分配的成品账号"
    product = subject.get("product_name") or "Team 套餐"
    if action == "repair_json":
        return [f"请确认本次处理账号为 {email}，对应 {product}，订单记录 {subject.get('order_no') or '卡密直接交付'}。",
            "本次仅刷新原账号的 JSON 凭据，不更换账号、不续期、不重新消费卡密，也不改变原订单及售后约定。",
            "正在执行的任务会继续处理；已有未下载且有效的结果将直接取回，不重复执行刷新。",
            "系统记录本次卡密核对、确认、刷新结果和下载的时间、来源 IP 与客户端信息。"]
    first = (f"请确认 {email} 是本次兑换 {product} 的账号。兑换成功后不可自行更换邮箱；填写错误造成的影响由提交人承担。"
             if action == "redeem_invite" else
             f"本次领取 {product} 的成品 JSON，账号为 {email}。这不是给您其他邮箱升级套餐，请核对本次交付账号。"
             if action == "redeem_json" else
             f"请确认下载账号 {email} 的 JSON 文件。文件包含登录凭据，请妥善保管，不要公开转发。")
    lines = [first,
        WARRANTY_NOTICE,
        "如购买时的商品或订单已明确提供相关质保，以购买时的明确约定为准；本次确认不取消已有质保。",
        "系统将记录确认内容、时间、来源 IP 和浏览器信息；下载另记录次数及发送结果。"]
    if action == "redeem_invite":
        lines.insert(1, "邮箱最近使用记录满10天且无有效绑定后可再次兑换；未完成的任务不能重复提交。")
    if action == "json_download":
        lines.insert(1, "下载入口有效期内可重复下载这张卡密原先领取的账号 JSON；入口过期后可重新输入原卡密取回。每次下载需重新确认，账号和订单有效期不变。")
    elif action.endswith("download"):
        lines.insert(1, "下载入口为限时一次性使用；确认后即申请发送文件，请勿重复点击。")
    return lines


def preview(subject):
    lines = notice(subject)
    token = serializer().dumps({"subject":digest(subject),"notice":digest(lines),"version":VERSION,"nonce":secrets.token_hex(16)})
    if subject["action"] == "repair_json":
        return {"subject":subject,"notice":lines,"notice_version":VERSION,"confirmation_token":token,
                "expires_in":600,"title":"确认订单与账号","confirm_label":"确认并刷新 JSON"}
    return {"subject":subject,"notice":lines,"notice_version":VERSION,"confirmation_token":token,
            "expires_in":600,"title":"兑换前确认" if subject["action"].startswith("redeem_") else "下载前确认",
            "confirm_label":"确认并兑换" if subject["action"].startswith("redeem_") else "确认并下载"}


def validate(subject, token, accepted):
    try:
        claim = serializer().loads(str(token or ""), max_age=600)
        if accepted is not True or not isinstance(claim, dict) or claim.get("version") != VERSION or claim.get("subject") != digest(subject) or claim.get("notice") != digest(notice(subject)):
            raise ValueError
        if not isinstance(claim.get("nonce"), str) or len(claim["nonce"]) != 32:
            raise ValueError
    except (BadSignature, ValueError, TypeError):
        raise HTTPException(409, "请重新阅读并确认当前账号及提示内容") from None
    return claim


async def accept(db, request, subject, token, accepted, *, commit=True):
    claim = validate(subject, token, accepted)
    receipt = CustomerActionReceipt(nonce=claim["nonce"],action=subject["action"],subject_json=canonical(subject),
        notice_version=VERSION,notice_hash=digest(notice(subject)),notice_text="\n".join(notice(subject)),
        email=subject.get("email"),redemption_code_id=subject.get("redemption_code_id"),asset_id=subject.get("asset_id"),
        delivery_id=subject.get("delivery_id"),repair_job_id=subject.get("repair_job_id"),**client_metadata(request))
    db.add(receipt)
    try:
        if commit:
            await db.commit()
        else:
            await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "本次确认已提交，请勿重复操作；请核对处理结果") from None
    return receipt.id


async def finish(db, receipt_id, outcome, message=None):
    await db.execute(update(CustomerActionReceipt).where(CustomerActionReceipt.id==receipt_id).values(
        outcome=outcome,message=message,completed_at=get_now()))
    await db.commit()
