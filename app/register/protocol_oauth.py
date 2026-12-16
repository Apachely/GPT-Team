"""Codex OAuth via HTTP protocol flow (no browser).

Adapts the reference implementation from the zip to work inside the
team-manage container.  Imported by engine.py after browser registration
completes to obtain the refresh_token without re-running a browser.

Public entry point
------------------
    result = await run_protocol_oauth(
        email=job["email"],
        password=password,          # may be empty for passwordless accounts
        verification_url=job["verification_url"],
        cfg=cfg,
        proxy=proxy,
        event=events,               # _JobEvents callable
    )
    # result keys: refresh_token, oauth_access_token, id_token,
    #              oauth_account_id, oauth_status ("completed"|"pending"),
    #              oauth_error (str), phone (str), sms_verified (str)
"""

from __future__ import annotations

class SessionExpiredError(Exception):
    """add-phone session (ck) is unrecoverable; caller should retry with a fresh login."""
    pass

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Mailbox adapter: wraps URLMailboxProvider so protocol code can call
# wait_for_code() / get_latest_code() synchronously (protocol flow is sync).
# ---------------------------------------------------------------------------

class _MailboxAdapter:
    """Wraps URLMailboxProvider for the sync protocol email provider interface.

    codex_protocol._wait_email_code calls get_latest_email_message(provider, mailbox),
    which calls provider.get_latest_message(mailbox) and expects a dict with at least
    an "id" key and a code/text/html field.  We wrap URLMailboxProvider._load() to
    return that shape.

    URLMailboxProvider.wait_for_otp() is also synchronous (requests under the hood),
    so all calls here are safe to make in a thread-pool executor.
    """

    name = "url_mailbox"

    def __init__(self, mail_provider, email: str = ""):
        self._mp = mail_provider
        self._email = email
        self._last_raw: str = ""

    def create_mailbox(self, username: str = ""):
        raise NotImplementedError("mailbox already created")

    def get_latest_message(self, mailbox) -> Optional[dict]:
        """Called repeatedly by codex_protocol._wait_email_code via get_latest_email_message().

        Returns a dict with 'id', 'code' so _extract_email_code_from_message() can find the OTP.
        The 'id' must change when a new email arrives, so _wait_email_code's
        baseline_id != latest_id check fires.  We use URLMailboxProvider._load() + MD5 as id.
        """
        try:
            from app.register.mail_url import extract_otp_candidates
            import hashlib
            raw = self._mp._load()
            if not raw:
                return {"id": "", "code": "", "text": ""}
            # This is only a change detector for the mailbox payload, never a
            # credential or integrity token.  Mark it explicitly so security
            # scanners do not treat the non-adversarial digest as a weak auth
            # primitive.
            msg_id = hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()
            codes = extract_otp_candidates(raw)
            # Filter out codes already seen (stale registration OTPs)
            seen = getattr(self._mp, '_seen_codes', set())
            new_codes = [c for c in codes if c not in seen]
            code = new_codes[0] if new_codes else (codes[0] if codes else "")
            return {"id": msg_id, "code": code, "text": raw}
        except Exception as exc:
            logger.debug("_MailboxAdapter.get_latest_message failed: %s", exc)
            return None

    def wait_for_code(self, mailbox, timeout_ms: int = 120000,
                      excluded_codes=None) -> Optional[str]:
        """Fallback: direct poll via URLMailboxProvider.wait_for_otp()."""
        import time
        timeout_sec = max(60, int(timeout_ms / 1000))
        try:
            if hasattr(self._mp, 'prime'):
                self._mp.prime()
            code = self._mp.wait_for_otp(
                self._email,
                timeout=timeout_sec,
                issued_after=time.time() - 10,
            )
            return str(code).strip() if code else None
        except Exception as exc:
            logger.warning("_MailboxAdapter.wait_for_code failed: %s", exc)
            return None

    def get_latest_code(self, mailbox) -> Optional[str]:
        msg = self.get_latest_message(mailbox)
        return str(msg.get("code") or "").strip() or None if msg else None


class _SimpleMailbox:
    """Minimal mailbox object expected by protocol code."""
    def __init__(self, address: str, public_token: str = ""):
        self.address = address
        self.public_token = public_token
        self.base_email = address
        self.token = public_token
        self.provider = "url_mailbox"


# ---------------------------------------------------------------------------
# Country candidate list builder from production config
# ---------------------------------------------------------------------------

def _build_country_candidates(cfg) -> list[tuple[int, str, float]]:
    """Convert sms_offers from production config to (country_id, name, price) list."""
    try:
        from app.register.sms_provider import SMS_COUNTRY_NAMES_CN  # type: ignore
    except ImportError:
        SMS_COUNTRY_NAMES_CN = {}

    # Use sms_offers if configured, otherwise fall back to sms_country
    offers = getattr(cfg, "sms_offers", None) or []
    max_price = float(getattr(cfg, "sms_max_price", 0.1) or 0.1)

    if offers:
        candidates = []
        seen_countries: set[str] = set()
        for offer in offers:
            cid = str(getattr(offer, "country", "") or (offer.get("country") if isinstance(offer, dict) else "")).strip()
            if not cid.isdigit():
                continue
            if cid in seen_countries:
                # Duplicate region entries in sms_offers would otherwise be
                # tried twice and inflate the apparent region count.
                continue
            seen_countries.add(cid)
            offer_price = float(getattr(offer, "max_price", max_price) or max_price)
            name = SMS_COUNTRY_NAMES_CN.get(cid, f"country_{cid}")
            candidates.append((int(cid), name, offer_price))
        if candidates:
            return candidates

    # Fallback: just the configured sms_country
    country = str(getattr(cfg, "sms_country", "52") or "52").strip()
    if not country.isdigit():
        country = "52"
    name = SMS_COUNTRY_NAMES_CN.get(country, f"country_{country}")
    return [(int(country), name, max_price)]


# ---------------------------------------------------------------------------
# Set up smsbower_v2 with the right API key and base URL
# ---------------------------------------------------------------------------

def _configure_smsbower(cfg) -> None:
    import app.register.smsbower_v2 as smsbower  # type: ignore
    from app.services.encryption import encryption_service

    api_key = ""
    try:
        raw = getattr(cfg, "sms_api_key", "") or ""
        if raw and raw.startswith("gAAAAA"):
            try:
                api_key = encryption_service.decrypt_token(raw)
            except Exception:
                api_key = raw
    except Exception:
        pass

    base_url = str(getattr(cfg, "sms_base_url", "") or "").strip()
    if not base_url:
        base_url = smsbower.DEFAULT_BASE_URL

    smsbower._HTTP_SESSION = smsbower._build_http_session()


# ---------------------------------------------------------------------------
# add-phone handler
# ---------------------------------------------------------------------------
#
# Rules from operator experience with the live OpenAI flow:
#
#   1. No SMS on the first wait -> refund immediately.  A number that misses
#      the first code will not deliver on a resend either.
#   2. Before submitting a different number the server-side authorization step
#      must be put back on add-phone by really loading the add-phone page and
#      following redirects.  Retrying on the stale step returns 400
#      invalid_auth_step.
#   3. If the number itself is refused, rotate straight to the next number -
#      no waiting, no resend.
#   4. Some countries never deliver for this service; once a country's attempt
#      budget is spent, move on to the next configured country.
#   5. A refused number costs nothing (it is refunded), so keep rotating within
#      the same region up to _ATTEMPTS_PER_COUNTRY numbers before giving up on
#      that region.

AUTH_BASE = "https://auth.openai.com"
ADD_PHONE_URL = "https://auth.openai.com/add-phone"
SESSION_DUMP_URL = "https://auth.openai.com/api/accounts/client_auth_session_dump"
# Numbers tried per region before switching regions.  A refused/fraud-flagged
# number is refunded immediately, so a larger budget here costs nothing and
# raises the chance of finding a clean number in a working region.
_ATTEMPTS_PER_COUNTRY = 10

# codex_protocol._follow_continue_for_code detects the add-phone step from a
# redirect Location without ever loading that page (allow_redirects=False), so
# the server-side authorization step is still parked one hop earlier.  The
# handler must load the real add-phone URL itself - both before the first
# submission and again before every retry.  We capture that URL here.
PHONE_VERIFICATION_URL = f"{AUTH_BASE}/phone-verification"


def _enter_otp_step(session, continue_url: str, log: Callable) -> bool:
    """Load the phone-verification page returned by add-phone/send.

    add-phone/send advances the authorization step to phone_otp_verification and
    hands back a continue_url.  Until that page is fetched the server rejects
    follow-up phone-otp calls (invalid_auth_step / invalid_state), so this must
    run right after a successful send.
    """
    target = str(continue_url or "").strip() or PHONE_VERIFICATION_URL
    try:
        resp = session.get(target, headers=_browser_like_headers(),
                           impersonate="chrome", allow_redirects=True, timeout=30)
        status = getattr(resp, "status_code", 0)
        if status != 200:
            log(f"[add_phone] 进入验证码步骤失败 status={status}")
            return False
        return True
    except Exception as exc:
        log(f"[add_phone] 进入验证码步骤异常: {type(exc).__name__}")
        return False


def _try_switch_to_sms(session, api_h: dict, phone: str, log: Callable) -> bool:
    """Attempt to move the pending phone challenge from WhatsApp onto SMS.

    OpenAI does not document this, and the reference implementation never tries
    it - it just blacklists the country.  We probe the candidate endpoints and
    payload shapes and log every response so the working one can be identified.
    Returns True only when the session dump afterwards reports a non-WhatsApp
    channel.
    """
    headers = {k: v for k, v in api_h.items()
               if k.lower() not in ("openai-sentinel-token", "openai-sentinel-so-token")}
    headers["Referer"] = PHONE_VERIFICATION_URL

    # session dump reports multi_channel_allowed=true, so a switch endpoint
    # exists.  We are on the phone_otp_verification step at this point, so the
    # candidates live under phone-otp / phone-verification, not add-phone.
    attempts = [
        ("phone-otp/send channel=sms", f"{AUTH_BASE}/api/accounts/phone-otp/send",
         {"channel": "sms"}),
        ("phone-otp/send phone_verification_channel=sms", f"{AUTH_BASE}/api/accounts/phone-otp/send",
         {"phone_verification_channel": "sms"}),
        ("phone-otp/resend", f"{AUTH_BASE}/api/accounts/phone-otp/resend", {}),
        ("phone-otp/switch-channel", f"{AUTH_BASE}/api/accounts/phone-otp/switch-channel",
         {"channel": "sms"}),
        ("phone-otp/channel", f"{AUTH_BASE}/api/accounts/phone-otp/channel",
         {"channel": "sms"}),
        ("add-phone/send channel=sms", f"{AUTH_BASE}/api/accounts/add-phone/send",
         {"phone_number": phone, "channel": "sms"}),
    ]

    for label, url, payload in attempts:
        try:
            resp = session.post(url, json=payload, headers=headers,
                                impersonate="chrome124", timeout=30)
            status = getattr(resp, "status_code", 0)
            body = str(getattr(resp, "text", "") or "")[:300]
            log(f"[switch_sms] {label} -> {status} {body}")
            if status != 200:
                continue
        except Exception as exc:
            log(f"[switch_sms] {label} -> 异常 {type(exc).__name__}")
            continue

        # Confirm the channel actually moved off WhatsApp.
        try:
            dump = session.get(SESSION_DUMP_URL, headers=api_h,
                               impersonate="chrome", timeout=30)
            info = (dump.json() or {}).get("client_auth_session") or {}
            channel = str(info.get("phone_verification_channel") or "").strip().lower()
            log(f"[switch_sms] 切换后通道={channel or '未知'}")
            if channel and channel != "whatsapp":
                return True
        except Exception:
            pass

    return False


def _browser_like_headers() -> dict[str, str]:
    """Document-navigation headers for loading auth.openai.com pages."""
    from app.register.openai_codex import DEFAULT_USER_AGENT
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": DEFAULT_USER_AGENT,
    }


def _explain_send_error(raw: str) -> str:
    """Turn an add-phone/send error body into one readable Chinese reason."""
    text = str(raw or "")
    low = text.lower()
    if "suspicious behavior" in low or "fraud" in low:
        return "号码被风控标记（similar numbers flagged）"
    if "invalid_auth_step" in low:
        return "授权步骤已失效，需重新进入 add-phone"
    if "rate_limit" in low or "too many requests" in low:
        return "请求过于频繁，被限流"
    if "invalid_state" in low:
        return "登录会话已失效"
    if "invalid phone" in low or "invalid_phone" in low:
        return "号码被判定无效"
    if "unsupported" in low or "not supported" in low:
        return "该号码/地区不受支持"
    if "voip" in low:
        return "号码被识别为 VoIP"
    # Fall back to the API message field if present.
    try:
        import re as _re
        m = _re.search(r'"message"\s*:\s*"([^"]{0,160})"', text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return text[:120]


def _make_add_phone_handler(*, cp, countries, max_price: float,
                            sms_timeout: int, log: Callable, budget: Optional[dict] = None):
    """Build an add-phone handler that rotates numbers, then countries, once each.

    Unlike the reference implementation this never loops forever: each country
    gets _ATTEMPTS_PER_COUNTRY numbers, then the handler raises so the job fails
    cleanly instead of draining the SMS balance.
    """
    from app.register.smsbower_v2 import SmsActivation, get_number, get_last_number_meta, get_cheapest_provider
    _budget = budget if isinstance(budget, dict) else {"deadline": 0}

    def _enter_add_phone_step(session, pending_url: str, api_h: dict) -> bool:
        """Load the add-phone page so the server accepts an add-phone/send.

        Uses the real redirect target captured from the OAuth chain (it carries
        query parameters); redirects are followed because that GET is what
        advances the authorization step.  Required before the first submission
        and again before each retry.
        """
        target = str(pending_url or "").strip() or ADD_PHONE_URL
        try:
            resp = session.get(target, headers=_browser_like_headers(),
                               impersonate="chrome", allow_redirects=True, timeout=30)
            status = getattr(resp, "status_code", 0)
            if status != 200:
                log(f"[add_phone] 进入授权步骤失败 status={status}")
                return False
        except Exception as exc:
            log(f"[add_phone] 进入授权步骤异常: {type(exc).__name__}")
            return False
        # 页面 200 不代表会话真的停在 add-phone：用会话转储确认授权状态，
        # 状态不对立即结束会话，避免继续买号/提交。
        try:
            dump_resp = session.get(SESSION_DUMP_URL, headers=api_h,
                                    impersonate="chrome", timeout=30)
            dump = dump_resp.json() if getattr(dump_resp, "status_code", 0) == 200 else {}
            session_info = (dump or {}).get("client_auth_session") or {}
            if not isinstance(session_info, dict) or not session_info:
                log("[add_phone] 会话转储无有效授权状态，判定会话已失效")
                return False
            channel = str(session_info.get("phone_verification_channel") or "").strip().lower()
            log(f"[add_phone] 会话状态确认：channel={channel or '未知'} "
                f"fields={','.join(sorted(session_info.keys()))[:160]}")
        except Exception as exc:
            log(f"[add_phone] 会话转储读取失败: {type(exc).__name__}")
            return False
        return True

    def _channel_is_whatsapp(session, api_h) -> bool:
        try:
            resp = session.get(SESSION_DUMP_URL, headers=api_h,
                               impersonate="chrome", timeout=30)
            if getattr(resp, "status_code", 0) != 200:
                return False
            payload = resp.json()
            session_info = (payload or {}).get("client_auth_session") or {}
            channel = str(session_info.get("phone_verification_channel") or "").strip().lower()
            log(f"[add_phone] 验证通道={channel or '未知'}")
            return channel == "whatsapp"
        except Exception:
            return False

    h_state = {
        "attempts": 0,
        "max_attempts": max(1, _ATTEMPTS_PER_COUNTRY * len(countries)),
        "country_index": 0,
    }

    def handler(session, api_h: dict) -> str:
        """Try exactly ONE number per invocation.

        Any rejection / SMS timeout / verify failure abandons the current
        authorization session: after add-phone/send the server-side step moves
        to phone_otp_verification and cannot be reset back to add-phone, so
        retrying numbers on the same session always ends in invalid_auth_step.
        The caller re-runs the whole login flow (fresh session) and re-invokes
        this handler until the number budget is spent.
        """
        from app.register.openai_codex import (
            _post_add_phone_send_code,
            _post_add_phone_verify,
        )
        import time as _time

        while h_state["country_index"] < len(countries):
            country_id, country_name, _price = countries[h_state["country_index"]]
            # Rule 2: the add-phone step must be entered before submitting.
            if not _enter_add_phone_step(session, getattr(handler, "_pending_url", ""), api_h):
                raise SessionExpiredError("无法进入 add-phone 授权步骤，需重新登录")
            if _time.time() > _budget["deadline"]:
                raise RuntimeError("授权时间预算已耗尽，已停止接码")

            activation_id, phone, err = get_number(
                service_code=cp.SERVICE_CODE,
                country_id=country_id,
                base_url=cp.SMSBOWER_BASE_URL,
                api_key=cp.SMSBOWER_API_KEY,
                max_price=max_price,
                log=lambda *_a, **_k: None,
            )
            if not activation_id or not phone:
                # Rule 4: no stock in this country, try the next one.
                log(f"[add_phone] {country_name} 取号失败（{err or '无号码'}），换地区")
                h_state["country_index"] += 1
                continue
            if not phone.startswith("+"):
                phone = "+" + phone

            activation = SmsActivation(
                activation_id=activation_id, phone=phone, country_id=country_id,
                base_url=cp.SMSBOWER_BASE_URL, api_key=cp.SMSBOWER_API_KEY,
                service_code=cp.SERVICE_CODE, log=lambda *_a, **_k: None,
            )
            h_state["attempts"] += 1
            _meta = get_last_number_meta()
            _price = str(_meta.get("provider_price") or _meta.get("price") or "").strip()
            if not _price:
                _prices = h_state.setdefault("prices", {})
                if country_id not in _prices:
                    try:
                        _pid, _cost, _cnt, _perr = get_cheapest_provider(
                            cp.SERVICE_CODE, country_id, cp.SMSBOWER_BASE_URL, cp.SMSBOWER_API_KEY)
                        _prices[country_id] = str(_cost) if _cost and _cost > 0 else ""
                    except Exception:
                        _prices[country_id] = ""
                _price = _prices.get(country_id) or ""
            log(f"[add_phone] {country_name} 提交号码 {phone} "
                f"({h_state['attempts']}/{h_state['max_attempts']})"
                + (f" 单价 ${_price}" if _price else ""))

            try:
                # Request SMS explicitly.  The add-phone page submits
                # body = {phone_number, ...(channel ? {channel} : {})};
                # omitting channel lets the server pick the country default,
                # which is WhatsApp for several countries.
                send_resp = _post_add_phone_send_code(
                    session, phone, api_h, channel="sms")
                # send success moves the server-side step forward to
                # phone_otp_verification; the returned continue_url must be
                # loaded before any further phone-otp call, otherwise those
                # calls fail with invalid_auth_step / invalid_state.
                _enter_otp_step(session, str((send_resp or {}).get("continue_url") or ""), log)
            except Exception as exc:
                # Rule 3: number refused -> refund and force a fresh login.
                reason = _explain_send_error(str(exc))
                _refund = activation.cancel_activation()
                log(f"[add_phone] {phone} 被拒绝（{reason}），退款结果: {_refund[:80] or '无响应'}")
                if "fraud" in str(exc).lower() or "风控" in reason:
                    try:
                        cp.remember_fraud_phone(phone)
                    except Exception:
                        pass
                raise SessionExpiredError(f"号码被拒绝（{reason}），需重新登录后换号")

            # channel="sms" was requested above; if the server still put the
            # challenge on WhatsApp this country has no SMS route at all.
            if _channel_is_whatsapp(session, api_h):
                log(f"[add_phone] {country_name} 不支持短信通道，退款并换地区")
                activation.cancel_activation()
                try:
                    cp.remember_whatsapp_country(country_id)
                except Exception:
                    pass
                h_state["country_index"] += 1
                raise SessionExpiredError(f"{country_name} 无短信通道，需重新登录后换地区")

            if _time.time() > _budget["deadline"]:
                activation.cancel_activation()
                raise RuntimeError("授权时间预算已耗尽，已停止接码")
            # Rule 1: one wait only, no resend, refund on timeout.
            wait_seconds = max(30, min(int(sms_timeout), 90))
            log(f"[add_phone] {phone} 已发送短信，等待验证码（最长 {wait_seconds} 秒）")
            import time as _time
            _t0 = _time.time()
            code = activation.wait_code(
                timeout_sec=wait_seconds,
                label=f"add_phone/{country_name}",
                max_resends=0,
            )
            _elapsed = int(_time.time() - _t0)
            if not code:
                log(f"[add_phone] {phone} 等待 {_elapsed} 秒未收到短信，已退款")
                _refund = activation.cancel_activation()
                log(f"[add_phone] {phone} 退款结果: {_refund[:80] or '无响应'}")
                raise SessionExpiredError(f"{phone} 短信超时未收到验证码，需重新登录后换号")
            log(f"[add_phone] {phone} 已收到验证码（等待 {_elapsed} 秒），提交校验")

            try:
                verify = _post_add_phone_verify(session, code, api_h)
            except Exception as exc:
                reason_v = _explain_send_error(str(exc))
                log(f"[add_phone] {phone} 验证码校验失败（{reason_v}），已退款")
                activation.cancel_activation()
                raise SessionExpiredError(f"{phone} 验证码校验失败（{reason_v}），需重新登录后换号")

            continue_url = str((verify or {}).get("continue_url") or "").strip()
            if not continue_url:
                log("[add_phone] 校验响应缺少 continue_url，退款换号")
                activation.cancel_activation()
                raise SessionExpiredError(f"{phone} 校验响应缺少 continue_url，需重新登录后换号")

            activation.release()
            handler.verified_phone = phone
            log(f"[add_phone] 手机验证通过 {phone}（{country_name}）")
            return continue_url

        regions = "、".join(name for _cid, name, _p in countries) or "未配置"
        raise RuntimeError(
            f"手机验证失败：已尝试 {regions} 共 {h_state['max_attempts']} 个号码，均未通过。"
            "常见原因为号码被风控或该地区不支持短信通道，可在生产配置中调整接码地区。"
        )

    handler.state = h_state
    return handler


# ---------------------------------------------------------------------------
# Main entry point (async, runs protocol flow in thread pool)
# ---------------------------------------------------------------------------

async def run_protocol_oauth(
    *,
    email: str,
    password: str,
    verification_url: str,
    cfg,
    proxy: str = "",
    event: Optional[Callable] = None,
    prefer_email_otp: bool = False,
    preferred_workspace_id: str = "",
    use_sms: bool = True,
    otp_timeout_sec: int = 120,
) -> dict[str, Any]:
    """Run Codex OAuth via HTTP protocol flow.  Returns token dict."""

    # _run_sync executes in a worker thread, so the event callback (which does
    # asyncio.create_task) must be marshalled back onto the loop instead of
    # being invoked directly - calling it inline raises "no running event loop".
    _loop_ref: dict[str, Any] = {}

    def _log(msg: str, level: str = "info") -> None:
        logger.info("[protocol_oauth] %s", msg)
        if not callable(event):
            return
        text = f"[OAuth协议] {msg}"
        loop = _loop_ref.get("loop")
        if loop is None:
            event(text)
            return
        try:
            loop.call_soon_threadsafe(event, text)
        except Exception:
            pass

    def _run_sync() -> dict[str, Any]:
        # Import reference modules (paths fixed when copied into container)
        import app.register.codex_protocol as cp  # type: ignore
        from app.register.config import sms_config_dict
        from app.services.encryption import encryption_service

        if use_sms:
            # Reuse the platform's own config mapping so SmsBower and HeroSMS both
            # resolve their endpoint/service the same way the legacy provider does.
            sms_cfg = sms_config_dict(cfg, proxy=proxy or "") or {}
            if not sms_cfg:
                raise RuntimeError("接码平台未启用（sms_platform=disabled）")

            api_key = str(sms_cfg.get("sms_api_key") or "")
            if api_key and api_key.startswith("gAAAAA"):
                try:
                    api_key = encryption_service.decrypt_token(api_key)
                except Exception:
                    pass

            platform = str(getattr(cfg, "sms_platform", "") or "").strip().lower()
            cp.SMSBOWER_API_KEY = api_key
            cp.SMSBOWER_BASE_URL = str(sms_cfg.get("sms_base_url") or "").strip() or cp.SMSBOWER_BASE_URL
            cp.SERVICE_CODE = str(sms_cfg.get("sms_service") or "").strip() or cp.SERVICE_CODE
            _log(f"接码平台={platform or '未知'} service={cp.SERVICE_CODE} endpoint={cp.SMSBOWER_BASE_URL}")
            try:
                from app.register.smsbower_v2 import get_balance as _sms_balance
                _bal = _sms_balance(cp.SMSBOWER_BASE_URL, cp.SMSBOWER_API_KEY)
                if _bal > 0:
                    _log(f"接码余额: ${_bal:.2f}")
            except Exception:
                pass

            # Build country candidates
            candidates = _build_country_candidates(cfg)
            _log(f"国家候选: {[(c[0], c[1]) for c in candidates]}")

            # Build add_phone handler (custom; see _make_add_phone_handler)
            add_phone_handler = _make_add_phone_handler(
                cp=cp,
                countries=candidates,
                max_price=float(getattr(cfg, "sms_max_price", 0.1) or 0.1),
                sms_timeout=int(getattr(cfg, "sms_timeout", 180) or 180),
                log=_log,
                budget=_budget,
            )
        else:
            # 修复/重新授权场景：账号已完成注册与手机验证，重新授权 codex
            # 只需邮箱 OTP。不初始化接码；若上游强制 add-phone 则直接失败。
            add_phone_handler = None

        # Build mailbox / email provider for OTP.
        # We use manual_email_code_handler to bypass the complex baseline/id
        # comparison logic in _wait_email_code, and call wait_for_otp directly.
        from app.register.mail_url import URLMailboxProvider
        mail_provider = URLMailboxProvider(email, verification_url)
        # Prime to exclude stale registration codes
        if hasattr(mail_provider, 'prime'):
            mail_provider.prime()
        _otp_issued_after = [0.0]

        def _email_code_handler(email_addr: str) -> str:
            """Called by codex_protocol when email OTP is needed."""
            import time
            _otp_issued_after[0] = time.time() - 5  # mark when OTP was requested
            try:
                code = mail_provider.wait_for_otp(
                    email_addr,
                    timeout=120,
                    issued_after=_otp_issued_after[0],
                )
                if code and str(code).strip():
                    return str(code).strip()
            except Exception as exc:
                _log(f"等待邮箱验证码失败: {exc}")
            # 超时/失败：抛会话过期，触发全新登录让上游重新发送验证码
            raise SessionExpiredError("邮箱验证码未在时限内到达，重新登录以触发新验证码")

        mailbox = _SimpleMailbox(address=email, public_token=verification_url)
        email_provider = _MailboxAdapter(mail_provider, email)

        # Run the protocol login
        _state = getattr(add_phone_handler, "state", None) or {}
        _max_relogins = max(1, int(_state.get("max_attempts") or _ATTEMPTS_PER_COUNTRY))
        result = None
        for _relogin in range(1, _max_relogins + 1):
            try:
                result = cp.login_with_codex_oauth_protocol(
                    email=email,
                    password=password,
                    mailbox=mailbox,
                    email_provider=email_provider,
                    prefer_email_otp=prefer_email_otp,
                    proxy=proxy,
                    use_proxy=bool(proxy),
                    otp_timeout_sec=otp_timeout_sec,
                    add_phone_handler=add_phone_handler,
                    manual_email_code_handler=_email_code_handler,
                    log=_log,
                    preferred_workspace_id=preferred_workspace_id,
                )
                break
            except SessionExpiredError as exc:
                _log(f"号码验证失败，重新登录换号（第 {_relogin}/{_max_relogins} 次）：{exc}")
                continue
        if result is None:
            raise RuntimeError("手机验证失败：号码均被拒绝或超时，多次重新登录后仍未通过")

        # result has: email, access_token, refresh_token, id_token,
        #             login_flow, id_token_payload, access_token_payload
        has_rt = bool(result.get("refresh_token"))

        # apply_credentials() refuses to store anything unless tokens["email"]
        # matches the account, so the id_token claims (returned by the token
        # endpoint itself, hence trustworthy) must be surfaced here.
        claims = result.get("id_token_payload") or {}
        if not isinstance(claims, dict):
            claims = {}
        token_email = str(result.get("email") or claims.get("email") or "").strip()
        if not token_email and has_rt:
            from app.register._codex_auth_helpers import decode_jwt_payload
            token_email = str((decode_jwt_payload(result.get("id_token") or "")
                               or {}).get("email") or "").strip()

        # Guard: if the id_token contains an email that differs from the account
        # we are trying to authorise, the session was routed to a different account
        # (stale proxy session or server-side mis-routing).  Reject this result now
        # so the job retries with a fresh session rather than storing the wrong token.
        if token_email and token_email.lower() != email.lower():
            raise RuntimeError(
                f"OAuth session mismatch: id_token email={token_email!r} "
                f"does not match account email={email!r}; "
                "proxy may have residual session from another account, retrying"
            )

        auth_claims = claims.get("https://api.openai.com/auth") or {}
        if not isinstance(auth_claims, dict):
            auth_claims = {}

        phone = str(getattr(add_phone_handler, "verified_phone", "") or "")
        return {
            "email": token_email or email,
            "refresh_token": result.get("refresh_token", ""),
            "oauth_access_token": result.get("access_token", ""),
            "id_token": result.get("id_token", ""),
            "oauth_status": "completed" if has_rt else "pending",
            "oauth_error": "" if has_rt else "协议 OAuth 未返回 refresh_token",
            "phone": phone,
            "sms_verified": "done" if phone else "none",
            "oauth_account_id": str(auth_claims.get("chatgpt_account_id") or ""),
        }

    # get_running_loop, not get_event_loop: inside the engine's task context the
    # latter raises "no running event loop".
    loop = asyncio.get_running_loop()
    _loop_ref["loop"] = loop
    # 统一时间预算：登录/接码/等待共用；线程内自查自停，
    # 防止外层 wait_for 超时后后台线程仍在买号接码。
    # 注意：必须用 time.time()（墙钟），与线程内 handler 的 time.time() 一致；
    # loop.time() 是单调时钟，两者基准不同会导致预算立即判满。
    import time as _walltime
    _budget = {"deadline": _walltime.time() + 400}
    # 代理相关失败（残留会话导致归属不匹配、TLS 握手异常等）时换全新代理重试；
    # 429 限流不在此密集重试，标记 RATE_LIMITED 由任务层按间隔稍后重试。
    _transient = ("mismatch", "TLS connect error", "WRONG_VERSION_NUM", "socket hang up",
                  "NS_BINDING_ABORTED", "Connection reset", "SESSION_EXPIRED")
    _last_result = None
    for _attempt in range(1, 6):
        if _walltime.time() >= _budget["deadline"] - 30:
            _log("授权时间预算已不足，本次结束")
            break
        try:
            result = await loop.run_in_executor(None, _run_sync)
        except SessionExpiredError as exc:
            # Session died mid-flow; signal the engine to retry with a fresh login.
            logger.warning("protocol_oauth session expired for %s: %s", email, exc)
            result = {
                "email": email,
                "refresh_token": "",
                "oauth_access_token": "",
                "id_token": "",
                "oauth_status": "pending",
                "oauth_error": f"SESSION_EXPIRED: {exc}",
                "phone": "",
                "sms_verified": "none",
                "oauth_account_id": "",
            }
        except Exception as exc:
            logger.exception("protocol_oauth failed for %s", email)
            result = {
                "refresh_token": "",
                "oauth_access_token": "",
                "id_token": "",
                "oauth_status": "pending",
                "oauth_error": str(exc)[:300],
                "phone": "",
                "sms_verified": "none",
                "oauth_account_id": "",
            }
        _last_result = result
        _error = str(result.get("oauth_error") or "")
        if result.get("refresh_token") or _attempt == 5 or not any(t in _error for t in _transient):
            break
        if "429" in _error or "Too many requests" in _error:
            result["oauth_error"] = "RATE_LIMITED: " + _error[:260]
            _last_result = result
            _log("上游限流（429），本次结束，稍后由任务层重试")
            break
        if "mismatch" in _error:
            logger.warning("OAuth session mismatch for %s: %s", email, _error[:220])
        # 换 IP 前随机停顿，降低再次拿到同一批“脏 IP”的概率
        import random as _random
        await asyncio.sleep(_random.uniform(2.0, 6.0))
        try:
            from app.services.runtime_proxy import resolve_proxy
            proxy = await resolve_proxy(cfg, email, event=event)
        except Exception:
            break
        _log(f"代理相关失败（{_error[:120]}），已更换代理重试（第 {_attempt}/5 次）")
    _log(f"协议 OAuth 完成，has_rt={bool(_last_result.get('refresh_token'))}")
    return _last_result
