"""Versioned consent at card verification, scoped to the signed browser session."""
import hashlib
import json
import time

from fastapi import HTTPException

from app.utils.redaction import fingerprint

VERSION = "redemption-terms-v4"
SESSION_KEY = "redemption_terms"
MAX_AGE = 30 * 60
NOTICE = [
    "请您确认：邮箱为您本人所有，非购买、租借或代领，可正常收信和接受邀请；邮箱及 OpenAI 账号均未被封禁、停用或限制。",
    "邮箱填错不予更改或重发；正常质保换绑不受影响。",
    "请您确认并同意：Team 母号封禁、停用或失效造成的服务中断，不予退款。",
    "严禁网络安全滥用、入侵、攻击、恶意程序、诈骗、侵犯隐私等违规使用。一经发现，将销毁相关卡密并终止服务。",
    "邮箱不限后缀，须正常显示；最近使用满 10 天且无有效绑定可再兑换。每次绑定仅可手动重发 1 次邀请，请勿重复提交。",
    "开启清理后，无邮箱、无有效卡密绑定或已到期成员将自动清退。",
    "JSON 交付成品账号凭证，不升级其他邮箱；勿公开或转发。",
    "原有质保和售后约定不变。不同意请取消；确认版本、时间及请求将留存。",
]


def notice_hash():
    return hashlib.sha256(json.dumps(NOTICE, ensure_ascii=False).encode()).hexdigest()


def preview():
    return {
        "version": VERSION, "notice_hash": notice_hash(), "notice": NOTICE,
        "title": "兑换前须知", "kicker": "服务条款", "confirm_label": "我同意",
        "confirmation_mode": "button",
    }


def acknowledge(request, code, version, accepted):
    if version != VERSION or accepted is not True:
        raise HTTPException(409, "请先阅读条款并点击“我同意”后再验证卡密")
    request.session[SESSION_KEY] = {
        "code": fingerprint(code, purpose="redemption-terms"),
        "version": VERSION, "notice_hash": notice_hash(), "at": int(time.time()),
        "method": "button",
    }


def require_verified(request, code):
    consent = request.scope.get("session", {}).get(SESSION_KEY)
    if not isinstance(consent, dict):
        consent = {}
    timestamp = consent.get("at")
    if (consent.get("code") != fingerprint(code, purpose="redemption-terms")
            or consent.get("version") != VERSION or consent.get("notice_hash") != notice_hash()
            or type(timestamp) is not int or not 0 <= time.time() - timestamp <= MAX_AGE):
        raise HTTPException(409, "请先阅读并确认条款，重新验证本次卡密")
