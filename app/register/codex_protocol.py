from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets
import uuid
import random
import re
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.parse import urlparse, parse_qs, urljoin
import time
import traceback

from curl_cffi import requests as curl_requests

from app.register._codex_auth_helpers import Mailbox, decode_jwt_payload, make_trace_headers
from app.register._codex_auth_helpers import SentinelTokenGenerator, UA_PROFILE
from app.register.openai_codex import AUTH_BASE, DEFAULT_CODEX_CLIENT_ID, DEFAULT_CODEX_REDIRECT_URI, DEFAULT_CODEX_SCOPE, DEFAULT_USER_AGENT, _extract_auth_code_from_response, default_logger, get_latest_email_message
from app.register.smsbower_v2 import SmsActivation, get_affordable_providers, get_cheapest_provider, get_last_number_meta, get_number

SMSBOWER_API_KEY = ""
SMSBOWER_BASE_URL = "https://smsbower.page/stubs/handler_api.php"
SERVICE_CODE = "dr"
WHATSAPP_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "smsbower_whatsapp_countries.json"
FRAUD_PHONE_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "smsbower_fraud_phones.json"

LogFn = Callable[[str, str], None]
AddPhoneHandler = Callable[[Any, dict[str, str]], str]


class _FirstFormParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.form_found = False
        self.form_depth = 0
        self.action_url = ""
        self.method = "POST"
        self.values: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = {str(k).lower(): ("" if v is None else str(v)) for k, v in attrs}
        if tag.lower() == "form" and not self.form_found:
            self.form_found = True
            self.form_depth = 1
            self.method = (attrs_map.get("method") or "POST").upper()
            self.action_url = _resolve_relative_url(self.base_url, attrs_map.get("action") or self.base_url)
            return
        if not self.form_found or self.form_depth <= 0:
            return
        if tag.lower() == "form":
            self.form_depth += 1
            return
        if tag.lower() == "input":
            name = attrs_map.get("name", "")
            if not name or "disabled" in attrs_map:
                return
            input_type = attrs_map.get("type", "").lower()
            if input_type in {"checkbox", "radio"} and "checked" not in attrs_map:
                return
            self.values.append((name, attrs_map.get("value", "")))
        elif tag.lower() == "button":
            name = attrs_map.get("name", "")
            if name and "disabled" not in attrs_map:
                self.values.append((name, attrs_map.get("value", "")))

    def handle_endtag(self, tag: str) -> None:
        if not self.form_found or self.form_depth <= 0:
            return
        if tag.lower() == "form":
            self.form_depth -= 1


def _is_retryable_network_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    markers = [
        "sslerror",
        "curl:",
        "connection was aborted",
        "connection reset",
        "recv failure",
        "timed out",
        "timeout",
        "temporarily unavailable",
        "connection aborted",
        "connection closed",
        "connection error",
        "network",
    ]
    return any(marker in text for marker in markers)


def _call_with_retry(
    func: Callable[[], Any],
    log: LogFn,
    label: str,
    *,
    max_attempts: int = 3,
    sleep_seconds: float = 2.0,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return func()
        except RuntimeError:
            raise
        except Exception as exc:
            last_exc = exc
            if not _is_retryable_network_error(exc) or attempt >= max_attempts:
                raise
            log(f"{label} 网络异常，准备重试 ({attempt}/{max_attempts}): {type(exc).__name__}: {exc}", "warn")
            time.sleep(sleep_seconds)
    if last_exc:
        raise last_exc
    raise RuntimeError(f"{label} 重试失败")


def _summarize_runtime_error(reason: str) -> str:
    text = str(reason or "").strip()
    lowered = text.lower()
    if "fraud_guard" in lowered or "suspicious behavior" in lowered:
        return "手机号可疑行为"
    if "whatsapp" in lowered:
        return "命中 WhatsApp 通道"
    if "timeout" in lowered:
        return "请求超时"
    if "invalid_state" in lowered:
        return "登录会话失效"
    if "login_failed" in lowered:
        return "邮箱验证码校验失败"
    return text


def _b64url_sha256(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).decode().rstrip("=")


def _new_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    return verifier, _b64url_sha256(verifier)


def build_protocol_session(proxy: str = "", use_proxy: bool = False):
    session = curl_requests.Session()
    if use_proxy and proxy:
        session.proxies = {"http": proxy, "https": proxy}
    device_id = str(uuid.uuid4())
    try:
        session.cookies.set("oai-did", device_id, domain=".auth.openai.com")
        session.cookies.set("oai-did", device_id, domain="auth.openai.com")
    except Exception:
        pass
    try:
        setattr(session, "_protocol_device_id", device_id)
    except Exception:
        pass
    try:
        session.headers["x-protocol-device-id"] = device_id
    except Exception:
        pass
    return session


def _browser_headers() -> dict[str, str]:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": DEFAULT_USER_AGENT,
    }


def _api_headers(referer: str = "") -> dict[str, str]:
    return _api_headers_for_device("", referer)


def _api_headers_for_device(device_id: str, referer: str = "", sentinel_flow: str = "") -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": AUTH_BASE,
        "User-Agent": UA_PROFILE["uastr"],
        "sec-ch-ua": UA_PROFILE["secoa"],
        "sec-ch-ua-arch": '"x86_64"',
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version-list": UA_PROFILE["sec_ch_ua_full_version_list"],
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-model": '""',
        "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
        "sec-ch-ua-platform-version": '"10.0.0"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "priority": "u=1, i",
    }
    headers.update(make_trace_headers())
    if device_id:
        headers["oai-device-id"] = device_id
    if referer:
        headers["Referer"] = referer
    if sentinel_flow and device_id:
        headers["openai-sentinel-token"] = _build_sentinel_token(device_id, sentinel_flow)
    return headers


def _build_sentinel_token(device_id: str, flow: str) -> str:
    generator = SentinelTokenGenerator(device_id, UA_PROFILE["uastr"])
    initial_payload = json.dumps(
        {
            "p": generator.generate_requirements_token(),
            "id": device_id,
            "flow": flow,
        },
        separators=(",", ":"),
    )
    session = curl_requests.Session()
    headers = {
        "content-type": "text/plain;charset=UTF-8",
        "referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html",
        "origin": "https://sentinel.openai.com",
        "user-agent": UA_PROFILE["uastr"],
        "sec-ch-ua": UA_PROFILE["secoa"],
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
    }
    try:
        resp = session.post(
            "https://sentinel.openai.com/backend-api/sentinel/req",
            headers=headers,
            data=initial_payload,
            impersonate="chrome",
            timeout=30,
        )
        payload = resp.json() if hasattr(resp, "json") else {}
    except Exception:
        payload = {}
    token_value = str((payload or {}).get("token") or "").strip()
    pow_info = (payload or {}).get("proofofwork") or {}
    if token_value:
        if pow_info.get("required") and pow_info.get("seed"):
            proof = generator.generate_token(str(pow_info.get("seed")), str(pow_info.get("difficulty") or "0"))
        else:
            proof = generator.generate_requirements_token()
        return json.dumps(
            {
                "p": proof,
                "t": "",
                "c": token_value,
                "id": device_id,
                "flow": flow,
            },
            separators=(",", ":"),
        )
    return json.dumps(
        {
            "p": generator.generate_requirements_token(),
            "t": "",
            "c": "protocol-fallback",
            "id": device_id,
            "flow": flow,
        },
        separators=(",", ":"),
    )


def _extract_email_code_from_message(message: dict[str, Any]) -> str:
    for key in ("verificationCode", "code", "otp"):
        value = str(message.get(key) or "").strip()
        if value:
            return value
    for key in ("subject", "text", "html", "body"):
        value = str(message.get(key) or "")
        import re

        match = re.search(r"\b(\d{6})\b", value)
        if match:
            return str(match.group(1))
    return ""


def _wait_email_code(
    email: str,
    mailbox: Optional[Mailbox],
    email_provider: Any,
    manual_email_code_handler: Optional[Callable[[str], str]],
    otp_timeout_sec: int,
) -> str:
    if callable(manual_email_code_handler):
        code = str(manual_email_code_handler(email) or "").strip()
        if not code:
            raise RuntimeError("手动输入的邮箱验证码为空")
        return code

    if email_provider is None or mailbox is None:
        raise RuntimeError("登录触发邮箱验证码，但 mailbox/public_token 不完整")
    baseline = get_latest_email_message(email_provider, mailbox) or {}
    baseline_id = str(baseline.get("id") or "").strip()
    deadline = datetime.now(timezone.utc).timestamp() + otp_timeout_sec
    latest = baseline
    while datetime.now(timezone.utc).timestamp() < deadline:
        latest = get_latest_email_message(email_provider, mailbox) or latest
        latest_id = str((latest or {}).get("id") or "").strip()
        resolved = _extract_email_code_from_message(latest or {})
        if resolved and (not baseline_id or latest_id != baseline_id):
            return resolved
    raise RuntimeError("等待邮箱验证码超时")


def _load_whatsapp_country_state() -> set[int]:
    try:
        if WHATSAPP_STATE_PATH.exists():
            data = json.loads(WHATSAPP_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {int(item) for item in data if str(item).isdigit()}
    except Exception:
        pass
    return set()


def _save_whatsapp_country_state(country_ids: set[int]) -> None:
    WHATSAPP_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    WHATSAPP_STATE_PATH.write_text(
        json.dumps(sorted(country_ids), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def remember_whatsapp_country(country_id: int) -> None:
    current = _load_whatsapp_country_state()
    current.add(int(country_id))
    _save_whatsapp_country_state(current)


def _load_fraud_phone_state() -> set[str]:
    try:
        if FRAUD_PHONE_STATE_PATH.exists():
            data = json.loads(FRAUD_PHONE_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {str(item).strip() for item in data if str(item).strip()}
    except Exception:
        pass
    return set()


def _save_fraud_phone_state(phones: set[str]) -> None:
    FRAUD_PHONE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    FRAUD_PHONE_STATE_PATH.write_text(
        json.dumps(sorted(phones), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def remember_fraud_phone(phone: str) -> None:
    normalized = str(phone or "").strip()
    if not normalized:
        return
    current = _load_fraud_phone_state()
    current.add(normalized)
    _save_fraud_phone_state(current)


def pick_random_affordable_provider(
    providers: list[dict[str, Any]],
    max_price: float,
) -> dict[str, Any] | None:
    filtered = []
    for item in providers:
        try:
            price = float(item.get("price") or -1)
            count = int(item.get("count") or 0)
        except Exception:
            continue
        if price < 0 or count <= 0:
            continue
        if max_price > 0 and price > max_price:
            continue
        filtered.append(item)
    if not filtered:
        return None
    return random.choice(filtered)


def should_retry_same_country_forever(countries: list[tuple[int, str, float]]) -> bool:
    return len(countries) == 1


def should_rotate_provider_after_attempts(number_attempt: int, max_numbers_per_country: int) -> bool:
    return int(number_attempt) >= int(max_numbers_per_country)


def build_protocol_add_phone_handler(
    countries: list[tuple[int, str, float]],
    log: LogFn,
    max_price: float,
    max_numbers_per_country: int = 3,
):
    attempts: list[dict[str, Any]] = []
    whatsapp_blocked = _load_whatsapp_country_state()
    fraud_phone_blocked = _load_fraud_phone_state()
    retry_same_country_forever = should_retry_same_country_forever(countries)

    def handler(session, api_h: dict[str, str]) -> str:
        handler._attempts = attempts
        while True:
            for country_id, country_name, candidate_price in countries:
                if int(country_id) in whatsapp_blocked:
                    log(f"[add_phone] 跳过已标记 WhatsApp 国家: {country_name}(id={country_id})", "info")
                    attempts.append(
                        {
                            "country_id": country_id,
                        "country_name": country_name,
                        "candidate_price": candidate_price,
                        "status": "whatsapp_country_blocked",
                    }
                    )
                    continue

                provider_id, provider_price, _count, provider_err = get_cheapest_provider(
                    SERVICE_CODE, country_id, SMSBOWER_BASE_URL, SMSBOWER_API_KEY
                )
                if not provider_id:
                    attempts.append(
                        {
                            "country_id": country_id,
                            "country_name": country_name,
                            "candidate_price": candidate_price,
                            "status": "provider_unavailable",
                            "reason": provider_err,
                        }
                    )
                    continue

                affordable_providers, _ = get_affordable_providers(
                    SERVICE_CODE,
                    country_id,
                    SMSBOWER_BASE_URL,
                    SMSBOWER_API_KEY,
                    max_price,
                )
                provider_candidates = affordable_providers or [{"provider_id": provider_id, "price": provider_price, "count": 0}]
                while True:
                    attempted_provider_ids: set[str] = set()
                    if not provider_candidates:
                        break
                    while len(attempted_provider_ids) < len(provider_candidates):
                        provider = pick_random_affordable_provider(
                            [item for item in provider_candidates if str(item.get("provider_id") or "") not in attempted_provider_ids],
                            max_price,
                        )
                        if not provider:
                            break
                        selected_provider_id = str(provider.get("provider_id") or "").strip()
                        selected_provider_price = float(provider.get("price") or 0.0)
                        attempted_provider_ids.add(selected_provider_id)
                        log(
                            f"[smsbower] {country_name}: provider={selected_provider_id}  price=${selected_provider_price:.4f}  count={int(provider.get('count') or 0)}",
                            "info",
                        )
                        for number_attempt in range(1, max_numbers_per_country + 1):
                            log(f"[smsbower] 获取号码... ({number_attempt}/{max_numbers_per_country})", "info")
                            activation_id, phone, err = get_number(
                                service_code=SERVICE_CODE,
                                country_id=country_id,
                                base_url=SMSBOWER_BASE_URL,
                                api_key=SMSBOWER_API_KEY,
                                max_price=max_price,
                                provider_ids=selected_provider_id,
                                log=lambda *_args, **_kwargs: None,
                            )
                            if not activation_id or not phone:
                                log(f"[smsbower] 获取号码失败: {err}", "warn")
                                attempts.append(
                                    {
                                        "country_id": country_id,
                                        "country_name": country_name,
                                        "candidate_price": candidate_price,
                                        "provider_id": selected_provider_id,
                                        "provider_price": selected_provider_price,
                                        "status": "get_number_failed",
                                        "reason": err,
                                    }
                                )
                                if should_rotate_provider_after_attempts(number_attempt, max_numbers_per_country):
                                    break
                                continue

                            if not phone.startswith("+"):
                                phone = "+" + phone
                            if phone in fraud_phone_blocked:
                                log(f"[add_phone] 跳过已标记 fraud_guard 黑名单号码: {phone}", "warn")
                                attempts.append(
                                    {
                                        "country_id": country_id,
                                        "country_name": country_name,
                                        "candidate_price": candidate_price,
                                        "provider_id": selected_provider_id,
                                        "provider_price": selected_provider_price,
                                        "activation_id": activation_id,
                                        "phone": phone,
                                        "status": "fraud_phone_blocked",
                                    }
                                )
                                activation = SmsActivation(
                                    activation_id=activation_id,
                                    phone=phone,
                                    country_id=country_id,
                                    base_url=SMSBOWER_BASE_URL,
                                    api_key=SMSBOWER_API_KEY,
                                    service_code=SERVICE_CODE,
                                    provider_id=selected_provider_id,
                                    log=log,
                                )
                                activation.cancel_activation()
                                continue
                            log(f"[smsbower] [OK] 获取到号码: {phone}", "info")
                            log(f"[smsbower]   activation_id={activation_id}", "info")

                            activation = SmsActivation(
                                activation_id=activation_id,
                                phone=phone,
                                country_id=country_id,
                                base_url=SMSBOWER_BASE_URL,
                                api_key=SMSBOWER_API_KEY,
                                service_code=SERVICE_CODE,
                                provider_id=selected_provider_id,
                                log=log,
                            )
                            send_resp = session.post if False else None
                            _ = send_resp
                            from app.register.openai_codex import _post_add_phone_send_code, _post_add_phone_verify

                            try:
                                log("[add_phone] POST /api/accounts/add-phone/send", "info")
                                log(f"[add_phone]   phone_number = {phone}", "info")
                                t0 = time.time()
                                response = _call_with_retry(
                                    lambda: _post_add_phone_send_code(session, phone, api_h),
                                    log,
                                    "[add_phone] send",
                                )
                                elapsed = (time.time() - t0) * 1000
                                log(f"[add_phone] [OK] send 成功 ({elapsed:.0f}ms)", "info")
                                log(f"[add_phone]   响应: {json.dumps(response, ensure_ascii=False)}", "info")

                                log("[add_phone] GET /api/accounts/client_auth_session_dump", "info")
                                dump_resp = session.get(
                                    f"{AUTH_BASE}/api/accounts/client_auth_session_dump",
                                    headers=api_h,
                                    impersonate="chrome",
                                    timeout=30,
                                )
                                dump_payload = dump_resp.json() if dump_resp.status_code == 200 and hasattr(dump_resp, "json") else {}
                                log(f"[add_phone] client_auth_session_dump status={dump_resp.status_code}", "info")
                                log(f"[add_phone]   响应: {json.dumps(dump_payload, ensure_ascii=False)}", "info")
                                channel = str(((dump_payload or {}).get("client_auth_session") or {}).get("phone_verification_channel") or "").strip().lower()
                                if channel == "whatsapp":
                                    log(f"[add_phone] [FAIL] 当前国家命中 WhatsApp 通道，加入黑名单并跳过: {country_name}(id={country_id})", "warn")
                                    remember_whatsapp_country(country_id)
                                    whatsapp_blocked.add(int(country_id))
                                    attempts.append(
                                        {
                                            "country_id": country_id,
                                            "country_name": country_name,
                                            "candidate_price": candidate_price,
                                            "provider_id": selected_provider_id,
                                            "provider_price": selected_provider_price,
                                            "activation_id": activation_id,
                                            "phone": phone,
                                            "status": "whatsapp_channel",
                                        }
                                    )
                                    activation.cancel_activation()
                                    break

                                log("[add_phone] 轮询 smsbower 验证码 (timeout=60s)...", "info")
                                t0 = time.time()
                                sms_code = activation.wait_code(
                                    timeout_sec=60,
                                    label=f"add_phone/{country_name}",
                                    resend_interval_sec=20,
                                )
                                elapsed = time.time() - t0
                                if not sms_code:
                                    log(f"[add_phone] [FAIL] 接码超时 ({elapsed:.0f}s)，取消并切换", "warn")
                                    activation.cancel_activation()
                                    attempts.append(
                                        {
                                            "country_id": country_id,
                                            "country_name": country_name,
                                            "candidate_price": candidate_price,
                                            "provider_id": selected_provider_id,
                                            "provider_price": selected_provider_price,
                                            "activation_id": activation_id,
                                            "phone": phone,
                                            "status": "sms_timeout",
                                        }
                                    )
                                    continue

                                log(f"[add_phone] [OK] 收到验证码: {sms_code} (等待 {elapsed:.0f}s)", "info")
                                log("[add_phone] POST /api/accounts/phone-otp/validate", "info")
                                log(f"[add_phone]   code = {sms_code}", "info")
                                t0 = time.time()
                                verify_resp = _call_with_retry(
                                    lambda: _post_add_phone_verify(session, sms_code, api_h),
                                    log,
                                    "[add_phone] validate",
                                )
                                elapsed = (time.time() - t0) * 1000
                                log(f"[add_phone] [OK] validate 成功 ({elapsed:.0f}ms)", "info")
                                log(f"[add_phone]   响应: {json.dumps(verify_resp, ensure_ascii=False)}", "info")

                                continue_url = str(verify_resp.get("continue_url") or "").strip()
                                if not continue_url:
                                    log("[add_phone] [FAIL] validate 响应无 continue_url，取消并切换", "warn")
                                    activation.cancel_activation()
                                    continue
                            except RuntimeError as exc:
                                reason = str(exc)
                                summary = _summarize_runtime_error(reason)
                                log(f"[add_phone] [FAIL] RuntimeError: {summary}", "warn")
                                if summary != reason:
                                    log(f"[add_phone] [debug] RuntimeError detail: {reason}", "debug")
                                attempts.append(
                                    {
                                        "country_id": country_id,
                                        "country_name": country_name,
                                        "candidate_price": candidate_price,
                                        "provider_id": selected_provider_id,
                                        "provider_price": selected_provider_price,
                                        "activation_id": activation_id,
                                        "phone": phone,
                                        "status": "runtime_error",
                                        "reason": reason,
                                    }
                                )
                                activation.cancel_activation()
                                if "fraud_guard" in reason.lower():
                                    remember_fraud_phone(phone)
                                    fraud_phone_blocked.add(phone)
                                    log(f"[add_phone] [warn] 号码命中 fraud_guard，加入黑名单: {phone}", "warn")
                                    log(f"[add_phone] [warn] 当前号码触发 fraud_guard，保留国家 {country_name}，尝试该国家下一个号码", "warn")
                                    if should_rotate_provider_after_attempts(number_attempt, max_numbers_per_country):
                                        break
                                    continue
                                if should_rotate_provider_after_attempts(number_attempt, max_numbers_per_country):
                                    break
                                continue
                            except Exception as exc:
                                log(f"[add_phone] [FAIL] {type(exc).__name__}: {exc}", "warn")
                                log(f"[add_phone]   {traceback.format_exc()}", "debug")
                                activation.cancel_activation()
                                if should_rotate_provider_after_attempts(number_attempt, max_numbers_per_country):
                                    break
                                continue

                            meta = get_last_number_meta()
                            attempts.append(
                                {
                                    "country_id": country_id,
                                    "country_name": country_name,
                                    "candidate_price": candidate_price,
                                    "provider_id": meta.get("provider_id") or selected_provider_id,
                                    "provider_price": meta.get("provider_price") or str(selected_provider_price),
                                    "activation_id": activation_id,
                                    "phone": phone,
                                    "status": "success",
                                }
                            )
                            handler.last_phone_session = {
                                "activation_id": activation_id,
                                "phone": phone,
                                "country_id": country_id,
                                "country_name": country_name,
                                "used_codes": sorted(getattr(activation, "used_codes", set()) or []),
                            }
                            return continue_url
                        log(f"[smsbower] {country_name}: 当前供应商 {selected_provider_id} 已尝试 {max_numbers_per_country} 次，切换下一个供应商", "info")

                    if len(attempted_provider_ids) >= len(provider_candidates):
                        log(f"[smsbower] {country_name}: 所有可用供应商都已轮询完，重新随机一轮继续", "info")

            if not retry_same_country_forever:
                break
            log("[add_phone] 单国家模式，继续在当前国家内无限重试", "info")

        raise RuntimeError("协议版 add_phone 已耗尽所有国家/provider 组合")

    return handler


def _follow_continue_for_code(
    session: Any,
    browser_headers: dict[str, str],
    api_headers: dict[str, str],
    continue_url: str,
    add_phone_handler: Optional[AddPhoneHandler],
    log: LogFn,
    oauth_state: str = "",
    preferred_workspace_id: str = "",
) -> str:
    resp = session.get(continue_url, headers=browser_headers, impersonate="chrome", allow_redirects=False, timeout=30)
    code = _extract_auth_code_from_response(resp)
    if code:
        return code

    location = str(getattr(resp, "headers", {}).get("Location", "") or "").strip()
    if "add-phone" in (location or continue_url):
        if add_phone_handler is None:
            raise RuntimeError("auth.openai.com/add-phone 需要绑定手机号，但未提供 add_phone_handler")
        # Hand the real add-phone URL (with its query params) to the handler so
        # it can load that page and advance the server-side authorization step;
        # the GET above used allow_redirects=False and never loaded it.
        try:
            add_phone_handler._pending_url = location or continue_url
        except Exception:
            pass
        next_url = add_phone_handler(session, api_headers)
        code = _confirm_consent_and_extract_code(
            session,
            browser_headers,
            api_headers,
            next_url,
            log,
            oauth_state=oauth_state,
            preferred_workspace_id=preferred_workspace_id,
        )
        if code:
            return code
        raise RuntimeError("add_phone 后未提取到 auth code")

    code = _finalize_oauth_flow(
        session,
        browser_headers,
        api_headers,
        continue_url,
        log,
        oauth_state,
    )
    if code:
        return code
    raise RuntimeError(f"未能从 consent 流程提取 auth code: {location or continue_url}")


def _finalize_oauth_flow(
    session: Any,
    browser_headers: dict[str, str],
    api_headers: dict[str, str],
    continue_url: str,
    log: LogFn,
    oauth_state: str,
    preferred_workspace_id: str = "",
) -> str:
    target = str(continue_url or "").strip()
    if _is_oauth_callback_url(target):
        parsed = urlparse(target)
        return str(parse_qs(parsed.query).get("code", [""])[0] or "")
    lowered = target.lower()
    if "consent" in lowered:
        return _confirm_consent_and_extract_code(
            session,
            browser_headers,
            api_headers,
            target,
            log,
            oauth_state=oauth_state,
            preferred_workspace_id=preferred_workspace_id,
        )
    if target:
        code = _follow_oauth_redirect_chain(
            session,
            browser_headers,
            target,
            AUTH_BASE,
            log=log,
        )
        if code:
            return code
    return _resume_and_capture_callback(session, browser_headers, oauth_state)


def _confirm_consent_and_extract_code(
    session: Any,
    browser_headers: dict[str, str],
    api_headers: dict[str, str],
    consent_url: str,
    log: LogFn,
    oauth_state: str = "",
    preferred_workspace_id: str = "",
) -> str:
    consent_target = str(consent_url or "").strip()
    if not consent_target:
        return _resume_and_capture_callback(session, browser_headers, oauth_state)

    log(f"protocol consent target={consent_target}", "debug")
    page_resp = session.get(
        consent_target,
        headers=browser_headers,
        impersonate="chrome",
        allow_redirects=True,
        timeout=30,
    )
    direct_code = _capture_code_from_response_result(
        session, browser_headers, page_resp, consent_target, log
    )
    if direct_code:
        return direct_code

    page_text = str(getattr(page_resp, "text", "") or "")
    submit_resp = _submit_consent_form(session, browser_headers, page_text, consent_target)
    if submit_resp is not None:
        submit_code = _capture_code_from_response_result(
            session, browser_headers, submit_resp, consent_target, log
        )
        if submit_code:
            return submit_code

    workspace_id = _extract_consent_workspace_id(page_text)
    preferred = str(preferred_workspace_id or "").strip()
    if preferred and workspace_id and preferred != workspace_id:
        # 目标是加入的团队工作区：consent 默认选中的可能是个人工作区，
        # 显式切换到目标团队，保证授权产出的 RT/AT 绑定团队工作区。
        log(f"protocol consent 切换工作区 {workspace_id[:12]} -> {preferred[:12]}", "debug")
        workspace_id = preferred
    if workspace_id:
        log(f"protocol consent workspace_id={workspace_id}", "debug")

    consent_data_url = ""
    if consent_target.startswith(f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent"):
        consent_data_url = f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent.data?_routes=SIGN_IN_WITH_CHATGPT_CODEX_CONSENT"
    if consent_data_url:
        log(f"protocol consent data={consent_data_url}", "debug")
        data_resp = session.get(
            consent_data_url,
            headers=browser_headers,
            impersonate="chrome",
            allow_redirects=True,
            timeout=30,
        )
        data_code = _capture_code_from_response_result(
            session, browser_headers, data_resp, consent_target, log
        )
        if data_code:
            return data_code
        data_text = str(getattr(data_resp, "text", "") or "")
        if not workspace_id:
            workspace_id = _extract_consent_workspace_id(data_text)
            if workspace_id:
                log(f"protocol consent workspace_id from data={workspace_id}", "debug")

    if workspace_id:
        ws_resp = _select_consent_workspace(
            session,
            api_headers,
            consent_target,
            workspace_id,
        )
        log("protocol consent workspace/select submitted", "debug")
        ws_code = _capture_code_from_response_result(
            session, browser_headers, ws_resp, consent_target, log
        )
        if ws_code:
            return ws_code

        ws_payload = ws_resp.json() if hasattr(ws_resp, "json") else {}
        orgs = (((ws_payload or {}).get("data") or {}).get("orgs") or [])
        if isinstance(orgs, list) and orgs and isinstance(orgs[0], dict):
            first_org = orgs[0]
            org_body: dict[str, str] = {"org_id": str(first_org.get("id") or "").strip()}
            projects = first_org.get("projects") or []
            if isinstance(projects, list) and projects and isinstance(projects[0], dict):
                project_id = str(projects[0].get("id") or "").strip()
                if project_id:
                    org_body["project_id"] = project_id
            org_headers = dict(api_headers)
            org_headers["Referer"] = str((ws_payload or {}).get("continue_url") or consent_target).strip()
            org_resp = session.post(
                f"{AUTH_BASE}/api/accounts/organization/select",
                json=org_body,
                headers=org_headers,
                impersonate="chrome",
                allow_redirects=False,
                timeout=30,
            )
            log("protocol consent organization/select submitted", "debug")
            org_code = _capture_code_from_response_result(
                session, browser_headers, org_resp, org_headers["Referer"], log
            )
            if org_code:
                return org_code
    page_state = _extract_state_from_text(page_text) or oauth_state
    return _resume_and_capture_callback(session, browser_headers, page_state)


def _capture_code_from_response_result(
    session: Any,
    browser_headers: dict[str, str],
    response: Any,
    referer: str,
    log: LogFn,
) -> str:
    direct = _extract_auth_code_from_response(response)
    if direct:
        return direct
    for candidate in _extract_oauth_progress_candidates(response):
        code = _follow_oauth_redirect_chain(session, browser_headers, candidate, referer, log=log)
        if code:
            return code
    return ""


def _parse_auth_api_envelope(body: str) -> dict[str, Any]:
    envelope: dict[str, Any] = {"continue_url": "", "page": {"type": "unknown", "payload": {"url": ""}}}
    raw = str(body or "")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            envelope.update(parsed)
            page = envelope.setdefault("page", {})
            if not isinstance(page, dict):
                envelope["page"] = {"type": "unknown", "payload": {"url": ""}}
            envelope["page"].setdefault("type", "unknown")
            payload = envelope["page"].setdefault("payload", {})
            if not isinstance(payload, dict):
                envelope["page"]["payload"] = {"url": ""}
            envelope["page"]["payload"].setdefault("url", "")
            envelope.setdefault("continue_url", "")
            return envelope
    except Exception:
        pass
    lowered = raw.lower()
    if "login_password" in raw:
        envelope["page"]["type"] = "login_password"
    elif "email_otp_verification" in raw:
        envelope["page"]["type"] = "email_otp_verification"
    elif "sign_in_with_chatgpt_codex_consent" in raw:
        envelope["page"]["type"] = "sign_in_with_chatgpt_codex_consent"
    elif "workspace" in lowered:
        envelope["page"]["type"] = "workspace"
    return envelope


def _extract_callback_url_from_envelope(step: dict[str, Any]) -> str:
    page = step.get("page") if isinstance(step, dict) else {}
    payload = page.get("payload") if isinstance(page, dict) else {}
    for candidate in [payload.get("url"), step.get("continue_url")]:
        candidate = str(candidate or "").strip()
        if _is_oauth_callback_url(candidate):
            return candidate
    return ""


def _extract_oauth_progress_candidates(response: Any) -> list[str]:
    if response is None:
        return []
    final_url = str(getattr(response, "url", "") or "").strip()
    location = str(getattr(response, "headers", {}).get("Location", "") or "").strip()
    body = str(getattr(response, "text", "") or "")
    candidates: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        candidate = _resolve_relative_url(final_url, candidate).strip()
        if not candidate or candidate in seen:
            return
        seen.add(candidate)
        candidates.append(candidate)

    add(location)
    add(final_url)

    step = _parse_auth_api_envelope(body)
    page = step.get("page") if isinstance(step, dict) else {}
    payload = page.get("payload") if isinstance(page, dict) else {}
    add(str(payload.get("url") or "").replace("\\/", "/"))
    add(str(step.get("continue_url") or "").replace("\\/", "/"))

    body_for_search = body.replace("\\/", "/")
    for match in re.findall(r'https://auth\.openai\.com/(?:api/oauth/oauth2/auth|api/accounts/consent)[^"\'\s<]+', body_for_search, flags=re.I):
        add(match)
    for match in re.findall(r'/(?:api/oauth/oauth2/auth|api/accounts/consent)[^"\'\s<]+', body_for_search, flags=re.I):
        add(match)
    return [
        item for item in candidates
        if "/api/oauth/oauth2/auth" in item or "/api/accounts/consent" in item or _is_oauth_callback_url(item)
    ]


def _resolve_relative_url(base_url: str, ref: str) -> str:
    if not str(ref or "").strip():
        return str(base_url or "").strip()
    try:
        return urljoin(base_url, ref)
    except Exception:
        return str(ref or "").strip()


def _is_oauth_callback_url(raw: str) -> bool:
    try:
        parsed = urlparse(str(raw or "").strip())
    except Exception:
        return False
    if not parsed.scheme or not parsed.netloc:
        return False
    query = parse_qs(parsed.query)
    return bool(query.get("code") and query.get("state"))


def _extract_callback_url_from_http_result(response: Any) -> str:
    if response is None:
        return ""
    for candidate in [
        str(getattr(response, "headers", {}).get("Location", "") or "").strip(),
        str(getattr(response, "url", "") or "").strip(),
    ]:
        if _is_oauth_callback_url(candidate):
            return candidate
    step = _parse_auth_api_envelope(str(getattr(response, "text", "") or ""))
    return _extract_callback_url_from_envelope(step)


def _extract_state_from_text(raw: str) -> str:
    match = re.search(r'[?&]state=([^&"\'<>\s]+)', raw)
    if match:
        return match.group(1)
    match = re.search(r'name=["\']state["\'][^>]*value=["\']([^"\']+)["\']', raw, flags=re.I)
    if match:
        return match.group(1)
    return ""


def _extract_consent_workspace_id(raw_html: str) -> str:
    raw_html = str(raw_html or "")
    if not raw_html.strip():
        return ""
    form = _extract_first_html_form(raw_html, f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent")
    if form:
        for key, value in form["values"]:
            if key == "workspace_id" and str(value or "").strip():
                return str(value).strip()
    lowered = raw_html.lower()
    idx = lowered.find("workspaces")
    if idx < 0:
        return ""
    segment = raw_html[idx: idx + 2048]
    match = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", segment)
    if match:
        return str(match.group(0))
    quoted_id = re.search(r'"id"\s*:\s*"([^"]+)"', segment)
    if quoted_id:
        return str(quoted_id.group(1) or "").strip()
    return ""


def _resume_and_capture_callback(
    session: Any,
    browser_headers: dict[str, str],
    oauth_state: str,
    max_hops: int = 8,
) -> str:
    state = str(oauth_state or "").strip()
    if not state:
        return ""
    current_url = f"https://auth0.openai.com/authorize/resume?state={state}"
    for _ in range(max_hops):
        resp = session.get(
            current_url,
            headers={**browser_headers, "Referer": "https://auth0.openai.com"},
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        code = _extract_auth_code_from_response(resp)
        if code:
            return code
        location = str(getattr(resp, "headers", {}).get("Location", "") or "").strip()
        next_state = _extract_state_from_text(location)
        if next_state:
            current_url = f"https://auth0.openai.com/authorize/resume?state={next_state}"
            continue
        break
    return ""


def _select_consent_workspace(
    session: Any,
    api_headers: dict[str, str],
    referer: str,
    workspace_id: str,
) -> Any:
    headers = dict(api_headers)
    if referer:
        headers["Referer"] = referer
    return session.post(
        f"{AUTH_BASE}/api/accounts/workspace/select",
        json={"workspace_id": workspace_id},
        headers=headers,
        impersonate="chrome",
        timeout=30,
    )


def _follow_oauth_redirect_chain(
    session: Any,
    browser_headers: dict[str, str],
    start_url: str,
    referer: str = "",
    max_hops: int = 8,
    log: Optional[LogFn] = None,
) -> str:
    current_url = str(start_url or "").strip()
    current_referer = str(referer or "").strip()
    visited: set[str] = set()
    for _ in range(max_hops):
        if _is_oauth_callback_url(current_url):
            parsed = urlparse(current_url)
            return str(parse_qs(parsed.query).get("code", [""])[0] or "")
        if not current_url or current_url in visited:
            break
        visited.add(current_url)
        resp = session.get(
            current_url,
            headers={**browser_headers, **({"Referer": current_referer} if current_referer else {})},
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        callback_url = _extract_callback_url_from_http_result(resp)
        if callback_url:
            parsed = urlparse(callback_url)
            return str(parse_qs(parsed.query).get("code", [""])[0] or "")
        step = _parse_auth_api_envelope(str(getattr(resp, "text", "") or ""))
        callback_url = _extract_callback_url_from_envelope(step)
        if callback_url:
            parsed = urlparse(callback_url)
            return str(parse_qs(parsed.query).get("code", [""])[0] or "")
        code = _extract_auth_code_from_response(resp)
        if code:
            return code
        next_url = _resolve_relative_url(str(getattr(resp, "url", "") or current_url), str(getattr(resp, "headers", {}).get("Location", "") or "").strip())
        if not next_url or next_url == current_url:
            next_url = _resolve_relative_url(str(getattr(resp, "url", "") or current_url), str((step.get("page") or {}).get("payload", {}).get("url") or ""))
        if not next_url or next_url == current_url:
            next_url = _resolve_relative_url(str(getattr(resp, "url", "") or current_url), str(step.get("continue_url") or ""))
        if log and next_url and next_url != current_url:
            log(f"protocol follow oauth -> {next_url}", "debug")
        if not next_url or next_url == current_url:
            break
        current_referer = current_url
        current_url = next_url
    return ""


def _extract_continue_url_from_body(body: str) -> str:
    match = re.search(r'"continue_url"\s*:\s*"([^"]+)"', str(body or ""))
    if match:
        return match.group(1).replace("\\/", "/")
    payload_url = re.search(r'"payload"\s*:\s*\{[^{}]*"url"\s*:\s*"([^"]+)"', str(body or ""))
    if payload_url:
        return payload_url.group(1).replace("\\/", "/")
    return ""


def _extract_callback_code_from_response(response: Any) -> str:
    return _extract_auth_code_from_response(response)


def _extract_first_html_form(raw_html: str, base_url: str) -> dict[str, Any] | None:
    parser = _FirstFormParser(base_url)
    try:
        parser.feed(raw_html or "")
    except Exception:
        return None
    if not parser.form_found:
        return None
    return {
        "action_url": parser.action_url or base_url,
        "method": parser.method or "POST",
        "values": list(parser.values),
    }


def _submit_consent_form(
    session: Any,
    browser_headers: dict[str, str],
    html: str,
    consent_url: str,
) -> Any | None:
    form = _extract_first_html_form(html, consent_url)
    if not form:
        return None
    action = str(form.get("action_url") or consent_url).strip() or consent_url
    method = str(form.get("method") or "POST").strip().upper() or "POST"
    payload_list = list(form.get("values") or [])
    payload = [(str(name or "").strip(), str(value or "").strip()) for name, value in payload_list]
    headers = dict(browser_headers)
    headers["Referer"] = consent_url
    if method == "GET":
        query = urlencode(payload)
        target = action if not query else (action + ("&" if "?" in action else "?") + query)
        return session.get(
            target,
            headers=headers,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    parsed_origin = urlparse(action)
    if parsed_origin.scheme and parsed_origin.netloc:
        headers["Origin"] = f"{parsed_origin.scheme}://{parsed_origin.netloc}"
    return session.post(
        action,
        data=payload,
        headers=headers,
        impersonate="chrome",
        allow_redirects=False,
        timeout=30,
    )


def _open_page(session: Any, url: str, referer: str = "") -> None:
    headers = _browser_headers()
    if referer:
        headers["Referer"] = referer
    session.get(url, headers=headers, impersonate="chrome", allow_redirects=True, timeout=30)


def _send_email_otp(session: Any, log: LogFn) -> None:
    _ = session
    log("protocol email otp 默认不额外补发，沿用 passwordless/send-otp 单次触发", "debug")


def login_with_codex_oauth_protocol(
    *,
    email: str,
    password: str = "",
    mailbox: Optional[Mailbox] = None,
    email_provider: Any = None,
    prefer_email_otp: bool = True,
    proxy: str = "",
    use_proxy: bool = False,
    otp_timeout_sec: int = 120,
    add_phone_handler: Optional[AddPhoneHandler] = None,
    manual_email_code_handler: Optional[Callable[[str], str]] = None,
    log: LogFn = default_logger,
    codex_client_id: str = DEFAULT_CODEX_CLIENT_ID,
    redirect_uri: str = DEFAULT_CODEX_REDIRECT_URI,
    scope: str = DEFAULT_CODEX_SCOPE,
    preferred_workspace_id: str = "",
) -> dict[str, Any]:
    session = build_protocol_session(proxy=proxy, use_proxy=use_proxy)
    device_id = str(getattr(session, "_protocol_device_id", "") or "")
    if not device_id:
        try:
            device_id = str((session.headers or {}).get("x-protocol-device-id") or "")
        except Exception:
            device_id = ""
    if not device_id:
        device_id = str(uuid.uuid4())
    browser_headers = _browser_headers()

    code_verifier, code_challenge = _new_pkce_pair()
    state = secrets.token_urlsafe(24)
    oauth_url = (
        f"{AUTH_BASE}/oauth/authorize?"
        + urlencode(
            {
                "client_id": codex_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": scope,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "state": state,
                "originator": "codex_vscode",
                "codex_cli_simplified_flow": "true",
                "id_token_add_organizations": "true",
                "prompt": "login",
                "login_hint": email,
            }
        )
    )
    session.get(oauth_url, headers=browser_headers, impersonate="chrome", allow_redirects=True, timeout=30)
    session.get(f"{AUTH_BASE}/log-in", headers=browser_headers, impersonate="chrome", allow_redirects=True, timeout=30)

    authorize_headers = _api_headers_for_device(device_id, f"{AUTH_BASE}/log-in", "authorize_continue")
    authorize_payload = {
        "username": {
            "kind": "email",
            "value": email,
        },
    }
    authorize_resp = session.post(
        f"{AUTH_BASE}/api/accounts/authorize/continue",
        headers=authorize_headers,
        json=authorize_payload,
        impersonate="chrome",
        timeout=30,
    )
    if authorize_resp.status_code >= 400:
        raise RuntimeError(f"authorize/continue failed [{authorize_resp.status_code}]: {authorize_resp.text[:300]}")
    step = authorize_resp.json()
    page_type = str(((step or {}).get("page") or {}).get("type") or "").strip()
    continue_url = str((step or {}).get("continue_url") or "").strip()
    log(f"protocol authorize_continue page_type={page_type}", "debug")
    log(f"protocol continue_url={continue_url}", "debug")

    if page_type == "login_password" and not prefer_email_otp and password:
        verify_resp = session.post(
            f"{AUTH_BASE}/api/accounts/password/verify",
            headers=_api_headers_for_device(device_id, continue_url or f"{AUTH_BASE}/log-in/password", "password_verify"),
            json={"password": password},
            impersonate="chrome",
            timeout=30,
        )
        if verify_resp.status_code >= 400:
            raise RuntimeError(f"password/verify failed [{verify_resp.status_code}]: {verify_resp.text[:300]}")
        step = verify_resp.json()
        page_type = str(((step or {}).get("page") or {}).get("type") or "").strip()
        continue_url = str((step or {}).get("continue_url") or "").strip()
    elif page_type == "login_password":
        _open_page(session, continue_url or f"{AUTH_BASE}/log-in/password", f"{AUTH_BASE}/log-in")
        send_resp = session.post(
            f"{AUTH_BASE}/api/accounts/passwordless/send-otp",
            headers=_api_headers_for_device(device_id, continue_url or f"{AUTH_BASE}/log-in/password"),
            json={},
            impersonate="chrome",
            timeout=30,
        )
        if send_resp.status_code >= 400:
            raise RuntimeError(f"passwordless/send-otp failed [{send_resp.status_code}]: {send_resp.text[:300]}")
        page_type = "email_otp_verification"
        continue_url = f"{AUTH_BASE}/mfa-challenge/email-otp"

    if page_type not in {"email_verification", "email_otp_verification"}:
        raise RuntimeError(f"协议版暂未覆盖登录页面类型: {page_type or 'unknown'}")

    _open_page(session, continue_url or f"{AUTH_BASE}/mfa-challenge/email-otp", f"{AUTH_BASE}/log-in/password")
    _send_email_otp(session, log)

    email_code = _wait_email_code(
        email=email,
        mailbox=mailbox,
        email_provider=email_provider,
        manual_email_code_handler=manual_email_code_handler,
        otp_timeout_sec=otp_timeout_sec,
    )
    otp_resp = session.post(
        f"{AUTH_BASE}/api/accounts/email-otp/validate",
        headers=_api_headers_for_device(device_id, continue_url or f"{AUTH_BASE}/mfa-challenge/email-otp"),
        json={"code": email_code},
        impersonate="chrome",
        timeout=30,
    )
    if otp_resp.status_code >= 400:
        raise RuntimeError(f"email-otp/validate failed [{otp_resp.status_code}]: {otp_resp.text[:300]}")
    otp_step = otp_resp.json()
    consent_url = str((otp_step or {}).get("continue_url") or "").strip()
    auth_code = _follow_continue_for_code(
        session,
        browser_headers,
        _api_headers(consent_url),
        consent_url,
        add_phone_handler,
        log,
        oauth_state=state,
    )

    token_resp = session.post(
        f"{AUTH_BASE}/oauth/token",
        headers=_api_headers(AUTH_BASE),
        json={
            "grant_type": "authorization_code",
            "client_id": codex_client_id,
            "redirect_uri": redirect_uri,
            "code": auth_code,
            "code_verifier": code_verifier,
        },
        impersonate="chrome",
        timeout=30,
    )
    if token_resp.status_code >= 400:
        raise RuntimeError(f"oauth/token failed [{token_resp.status_code}]: {token_resp.text[:300]}")
    token_data = token_resp.json()

    access_token = str(token_data.get("access_token") or "")
    refresh_token = str(token_data.get("refresh_token") or "")
    id_token = str(token_data.get("id_token") or "")
    checked_at = datetime.now(timezone.utc).isoformat()
    return {
        "login_flow": "protocol_email_otp" if prefer_email_otp or not password else "protocol_password",
        "email": email,
        "authorization_code": auth_code,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": id_token,
        "id_token_payload": decode_jwt_payload(id_token),
        "access_token_payload": decode_jwt_payload(access_token),
        "checked_at": checked_at,
    }
