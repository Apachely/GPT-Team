from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

from curl_cffi import requests as curl_requests

from app.register._codex_auth_helpers import HemailEmailProvider, Mailbox, decode_jwt_payload, make_trace_headers

AUTH_BASE = "https://auth.openai.com"
DEFAULT_CHAT_WEB_CLIENT_ID = "app_X8zY6vW2pQ9tR3dE7nK1jL5gH"
DEFAULT_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
DEFAULT_CODEX_REDIRECT_URI = "http://localhost:1455/auth/callback"
DEFAULT_CODEX_SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/148.0.0.0 Safari/537.36"
)

LogFn = Callable[[str, str], None]


def default_logger(message: str, level: str = "info") -> None:
    _ = level
    print(message)


def _short_response_text(response: Any, limit: int = 500) -> str:
    text = str(getattr(response, "text", "") or "").strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def safe_email_filename(email: str) -> str:
    email = str(email or "").strip()
    if not email:
        return "unknown_email"
    return re.sub(r'[<>:"/\\|?*]', "_", email)


def build_playwright_proxy(proxy: str) -> Optional[dict[str, str]]:
    proxy = str(proxy or "").strip()
    if not proxy:
        return None
    match = re.match(r"^(https?://)([^:@]+):([^@]+)@([^:]+):(\d+)$", proxy)
    if match:
        return {
            "server": f"{match.group(1)}{match.group(4)}:{match.group(5)}",
            "username": match.group(2),
            "password": match.group(3),
        }
    return {"server": proxy}


def extract_sentinel(
    user_agent: str,
    chat_web_client_id: str,
    proxy: str = "",
    use_proxy: bool = False,
) -> dict[str, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("缺少 playwright，请先安装并执行 playwright install chromium") from exc

    with sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if use_proxy:
            pw_proxy = build_playwright_proxy(proxy)
            if pw_proxy:
                launch_kwargs["proxy"] = pw_proxy
        browser = p.chromium.launch(
            **launch_kwargs,
        )
        context_kwargs: dict[str, Any] = {
            "user_agent": user_agent,
            "viewport": {"width": 1280, "height": 800},
            "locale": "en-US",
            "timezone_id": "America/New_York",
            "ignore_https_errors": True,
        }
        ctx = browser.new_context(**context_kwargs)
        page = ctx.new_page()

        device_id = str(uuid.uuid4())
        state = secrets.token_urlsafe(32)
        scope = "openid email profile offline_access model.request model.read organization.read organization.write"
        auth_url = (
            f"{AUTH_BASE}/api/accounts/authorize"
            f"?client_id={chat_web_client_id}"
            f"&scope={quote(scope)}"
            f"&response_type=code"
            f"&redirect_uri={quote('https://chatgpt.com/api/auth/callback/openai')}"
            f"&audience={quote('https://api.openai.com/v1')}"
            f"&device_id={device_id}"
            f"&prompt=login"
            f"&screen_hint=signup"
            f"&state={state}"
        )

        try:
            page.goto(auth_url, wait_until="domcontentloaded", timeout=120000)
        except Exception:
            page.goto(auth_url, wait_until="commit", timeout=120000)

        loaded = False
        for _ in range(30):
            time.sleep(2)
            loaded = bool(page.evaluate("() => typeof window.SentinelSDK !== 'undefined'"))
            if loaded:
                break
        if not loaded:
            browser.close()
            raise RuntimeError("SentinelSDK 未加载成功")

        page.evaluate("() => SentinelSDK.init()")
        time.sleep(2)

        did = str(page.evaluate("() => document.cookie.match(/oai-did=([^;]+)/)?.[1] || ''") or "").strip()
        if not did:
            browser.close()
            raise RuntimeError("未获取到 oai-did")

        sentinel_token = page.evaluate(
            """(did) => SentinelSDK.token().then(raw => {
                const parsed = JSON.parse(raw);
                parsed.id = did;
                parsed.flow = 'username_password_create';
                return JSON.stringify(parsed);
            })""",
            did,
        )
        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in ctx.cookies())
        browser.close()
        return {
            "sentinel_token": str(sentinel_token),
            "cookie_str": cookie_str,
            "oai_did": did,
        }


def build_session_from_sentinel(sd: dict[str, str], proxy: str = "", use_proxy: bool = False):
    session = curl_requests.Session()
    if use_proxy and proxy:
        session.proxies = {"http": proxy, "https": proxy}
    auth_prefixes = (
        "oai-login-csrf",
        "oai-did",
        "oai-client-auth",
        "auth-session",
        "auth_provider",
        "login_session",
        "unified_session",
        "rg_context",
        "iss_context",
    )
    for pair in str(sd.get("cookie_str") or "").split("; "):
        if "=" not in pair:
            continue
        key, value = pair.split("=", 1)
        if not any(key.startswith(prefix) for prefix in auth_prefixes):
            session.cookies.set(key, value, domain=".openai.com")
    return session


def get_latest_email_message(provider: Any, mailbox: Mailbox) -> Optional[dict[str, Any]]:
    getter = getattr(provider, "get_latest_message", None)
    if callable(getter):
        try:
            message = getter(mailbox)
            return message if isinstance(message, dict) else None
        except Exception:
            return None
    if not mailbox.public_token:
        return None
    try:
        resp = provider.session.get(
            f"{provider.api_base}/mailboxes/{mailbox.public_token}/messages/latest-code",
            headers={"x-api-key": provider.api_key, "accept": "application/json"},
            timeout=provider.timeout,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        message = (data.get("message") or {}) if isinstance(data, dict) else {}
        return message if isinstance(message, dict) else None
    except Exception:
        return None


def wait_for_email_code_after(
    provider: Any,
    mailbox: Mailbox,
    baseline_message: Optional[dict[str, Any]],
    timeout_sec: int,
    not_before_utc: Optional[datetime] = None,
) -> tuple[str, dict[str, Any]]:
    baseline_id = str((baseline_message or {}).get("id") or "").strip()
    baseline_received_at = str((baseline_message or {}).get("receivedAt") or "").strip()
    deadline = time.time() + timeout_sec
    latest_seen = baseline_message or {}
    while time.time() < deadline:
        message = get_latest_email_message(provider, mailbox) or {}
        latest_seen = message or latest_seen
        code = str(message.get("verificationCode") or "").strip()
        message_id = str(message.get("id") or "").strip()
        received_at = str(message.get("receivedAt") or "").strip()
        received_dt = None
        if received_at:
            try:
                received_dt = datetime.strptime(received_at, "%Y-%m-%d %H:%M:%S")
            except Exception:
                received_dt = None
        is_new_message = False
        if code:
            if not baseline_id and not baseline_received_at:
                if not_before_utc is None:
                    is_new_message = True
                elif received_dt is not None and received_dt >= not_before_utc:
                    is_new_message = True
            elif message_id and message_id != baseline_id:
                is_new_message = True
            elif received_at and received_at != baseline_received_at:
                is_new_message = True
        if is_new_message and code:
            return code, message
        time.sleep(3)
    raise RuntimeError(
        "等待邮箱验证码超时"
        + (f" latest_receivedAt={latest_seen.get('receivedAt')}" if latest_seen else "")
    )


def _extract_auth_code_from_text(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""

    patterns = (
        r"[?&]code=([^&\"'<>\\s]+)",
        r"\"code\"\s*:\s*\"([^\"]+)\"",
        r"'code'\s*:\s*'([^']+)'",
    )
    for pattern in patterns:
        match = re.search(pattern, raw)
        if match:
            return str(match.group(1) or "").strip()
    return ""


def _extract_auth_code_from_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    return str((parse_qs(parsed.query).get("code") or [None])[0] or "").strip()


def _extract_auth_code_from_response(response: Any) -> str:
    if response is None:
        return ""

    location = str(getattr(response, "headers", {}).get("Location", "") or "").strip()
    code = _extract_auth_code_from_url(location)
    if code:
        return code

    response_url = str(getattr(response, "url", "") or "").strip()
    code = _extract_auth_code_from_url(response_url)
    if code:
        return code

    return _extract_auth_code_from_text(str(getattr(response, "text", "") or ""))


def _extract_workspace_ids_from_html(html: str) -> list[str]:
    if not html:
        return []

    seen: set[str] = set()

    def push(value: str) -> None:
        raw = str(value or "").strip()
        if not raw or len(raw) < 6 or len(raw) > 128:
            return
        if not re.match(r"^[a-z0-9][a-z0-9:_-]*$", raw, flags=re.I):
            return
        if re.match(r"^(inbox|junkemail|deleteditems|all|personal|default|home)$", raw, flags=re.I):
            return
        seen.add(raw)

    for match in re.finditer(r'"id"\s*:\s*"([^"]+)"[\s\S]{0,220}"kind"\s*:\s*"([^"]+)"', html, flags=re.I):
        push(match.group(1))
    for match in re.finditer(r'"workspace(?:_id|Id)?"\s*:\s*"([^"]+)"', html, flags=re.I):
        push(match.group(1))
    for match in re.finditer(r'data-workspace-id=["\']([^"\']+)["\']', html, flags=re.I):
        push(match.group(1))

    next_data = re.search(r'<script id="__NEXT_DATA__"[^>]*>([\s\S]*?)</script>', html, flags=re.I)
    if next_data:
        try:
            nested = json.dumps(json.loads(next_data.group(1)))
        except Exception:
            nested = ""
        if nested:
            for match in re.finditer(r'"id"\s*:\s*"([^"]+)"', nested, flags=re.I):
                push(match.group(1))

    return list(seen)


def _extract_oauth2_auth_url_from_text(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""

    normalized = raw.replace("\\/", "/").replace("&amp;", "&")

    match = re.search(r'(https://auth\.openai\.com/api/oauth/oauth2/auth\?[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        return str(match.group(1) or "").strip()

    match = re.search(r'(/api/oauth/oauth2/auth\?[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        relative = str(match.group(1) or "").strip()
        return urljoin(AUTH_BASE, relative)

    return ""


def _extract_consent_challenge_url_from_text(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""

    normalized = raw.replace("\\/", "/").replace("&amp;", "&")

    match = re.search(r'(https://auth\.openai\.com/api/accounts/consent\?consent_challenge=[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        return str(match.group(1) or "").strip()

    match = re.search(r'(/api/accounts/consent\?consent_challenge=[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        relative = str(match.group(1) or "").strip()
        return urljoin(AUTH_BASE, relative)

    return ""


def _extract_login_challenge_url_from_text(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""

    normalized = raw.replace("\\/", "/").replace("&amp;", "&")

    match = re.search(r'(https://auth\.openai\.com/api/accounts/login\?login_challenge=[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        return str(match.group(1) or "").strip()

    match = re.search(r'(/api/accounts/login\?login_challenge=[^"\'<>\s]+)', normalized, flags=re.I)
    if match:
        relative = str(match.group(1) or "").strip()
        return urljoin(AUTH_BASE, relative)

    return ""


def _decode_auth_session_cookie_payload(session: Any) -> dict[str, Any]:
    cookies = getattr(session, "cookies", None)
    if cookies is None:
        return {}

    raw = ""
    getter = getattr(cookies, "get", None)
    if callable(getter):
        try:
            raw = str(getter("oai-client-auth-session", domain=".auth.openai.com") or "")
        except TypeError:
            raw = ""
        except Exception:
            raw = ""
        if not raw:
            try:
                raw = str(getter("oai-client-auth-session") or "")
            except Exception:
                raw = ""
    if not raw:
        return {}

    try:
        first_part = raw.split(".")[0]
        first_part += "=" * ((4 - len(first_part) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(first_part.encode()).decode("utf-8"))
    except Exception:
        return {}


def _follow_consent_redirects_for_code(
    session: Any,
    browser_h: dict[str, str],
    api_h: dict[str, str],
    next_url: str,
    logger: LogFn,
    add_phone_handler: Optional[AddPhoneHandler],
) -> tuple[str, Any, str]:
    auth_code = ""
    seen_urls: set[str] = set()
    request_url = next_url
    last_response = None
    add_phone_handled = False
    last_effective_url = str(next_url or "").strip()

    for _ in range(8):
        if not request_url:
            break
        last_effective_url = str(request_url or "").strip()
        logger(f"consent_follow request_url={request_url[:200]}", "debug")
        last_response = session.get(
            request_url,
            headers=browser_h,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        auth_code = _extract_auth_code_from_response(last_response)
        if auth_code:
            logger("consent_follow 已从响应中提取到 auth code", "debug")
            break

        if _is_add_phone_redirect(last_response):
            if add_phone_handler is None:
                raise RuntimeError(
                    "auth.openai.com/add-phone 需要绑定手机号，但未提供 add_phone_handler"
                )
            if add_phone_handled:
                raise RuntimeError("add-phone 处理失败：循环重定向")
            logger("检测到 add-phone 重定向，调用手机号绑定流程", "info")
            new_continue_url = add_phone_handler(session, api_h)
            if getattr(add_phone_handler, "_stop_after_success", False):
                raise AddPhoneReuseReady(new_continue_url)
            add_phone_handled = True
            seen_urls.clear()
            request_url = new_continue_url or next_url
            last_effective_url = str(request_url or "").strip()
            continue

        location = str(getattr(last_response, "headers", {}).get("Location", "") or "").strip()
        logger(
            "consent_follow response: "
            f"status={getattr(last_response, 'status_code', 'n/a')} "
            f"url={str(getattr(last_response, 'url', '') or '')[:200] or 'n/a'} "
            f"location={location[:200] or 'n/a'}",
            "debug",
        )
        if not location or location in seen_urls:
            request_url = ""
            break
        seen_urls.add(location)
        request_url = location

    if last_response is not None:
        response_url = str(getattr(last_response, "url", "") or "").strip()
        if response_url:
            last_effective_url = response_url
    return auth_code, last_response, last_effective_url


def _extract_auth_code_via_consent_selection(
    session: Any,
    browser_h: dict[str, str],
    api_h: dict[str, str],
    consent_url: str,
    oauth_context: Optional[dict[str, str]] = None,
    logger: Optional[LogFn] = None,
) -> str:
    log_fn = logger or default_logger
    consent_target = urljoin(AUTH_BASE, consent_url) if consent_url.startswith("/") else consent_url
    log_fn(f"consent_selection target={consent_target[:200]}", "debug")
    response = session.get(
        consent_target,
        headers=browser_h,
        impersonate="chrome",
        allow_redirects=False,
        timeout=30,
    )
    auth_code = _extract_auth_code_from_response(response)
    if auth_code:
        log_fn("consent_selection 已直接提取到 auth code", "debug")
        return auth_code

    response_text = str(getattr(response, "text", "") or "")
    oauth2_auth_url = _extract_oauth2_auth_url_from_text(response_text)
    if oauth2_auth_url:
        log_fn(f"consent_selection 命中 oauth2/auth 链接: {oauth2_auth_url[:200]}", "debug")
        oauth_resp = session.get(
            oauth2_auth_url,
            headers=browser_h,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        auth_code = _extract_auth_code_from_response(oauth_resp)
        if auth_code:
            log_fn("consent_selection 通过 oauth2/auth 提取到 auth code", "debug")
            return auth_code
        oauth_location = str(getattr(oauth_resp, "headers", {}).get("Location", "") or "").strip()
        log_fn(
            "consent_selection oauth2/auth response: "
            f"status={oauth_resp.status_code} "
            f"location={oauth_location[:200] or 'n/a'}",
            "debug",
        )

    consent_data_url = ""
    if consent_target.startswith(f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent"):
        consent_data_url = f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent.data?_routes=SIGN_IN_WITH_CHATGPT_CODEX_CONSENT"
    if consent_data_url:
        log_fn(f"consent_selection 请求 consent.data: {consent_data_url}", "debug")
        consent_data_resp = session.get(
            consent_data_url,
            headers=browser_h,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        consent_data_text = str(getattr(consent_data_resp, "text", "") or "")
        log_fn(
            "consent_selection consent.data response: "
            f"status={getattr(consent_data_resp, 'status_code', 'n/a')} "
            f"body={_short_response_text(consent_data_resp) or 'n/a'}",
            "debug",
        )
        oauth2_auth_url = _extract_oauth2_auth_url_from_text(consent_data_text)
        if oauth2_auth_url:
            log_fn(f"consent_selection consent.data 命中 oauth2/auth: {oauth2_auth_url[:200]}", "debug")
            oauth_resp = session.get(
                oauth2_auth_url,
                headers=browser_h,
                impersonate="chrome",
                allow_redirects=False,
                timeout=30,
            )
            auth_code = _extract_auth_code_from_response(oauth_resp)
            if auth_code:
                log_fn("consent_selection 通过 consent.data/oauth2/auth 提取到 auth code", "debug")
                return auth_code
            oauth_location = str(getattr(oauth_resp, "headers", {}).get("Location", "") or "").strip()
            log_fn(
                "consent_selection consent.data oauth2/auth response: "
                f"status={oauth_resp.status_code} "
                f"location={oauth_location[:200] or 'n/a'}",
                "debug",
            )

        consent_challenge_url = _extract_consent_challenge_url_from_text(consent_data_text)
        if consent_challenge_url:
            log_fn(f"consent_selection consent.data 命中 consent_challenge: {consent_challenge_url[:200]}", "debug")
            consent_challenge_resp = session.get(
                consent_challenge_url,
                headers=browser_h,
                impersonate="chrome",
                allow_redirects=False,
                timeout=30,
            )
            auth_code = _extract_auth_code_from_response(consent_challenge_resp)
            if auth_code:
                log_fn("consent_selection 通过 consent_challenge 直接提取到 auth code", "debug")
                return auth_code
            consent_location = str(getattr(consent_challenge_resp, "headers", {}).get("Location", "") or "").strip()
            oauth2_auth_url = (
                _extract_oauth2_auth_url_from_text(consent_location)
                or _extract_oauth2_auth_url_from_text(str(getattr(consent_challenge_resp, "text", "") or ""))
            )
            if oauth2_auth_url:
                log_fn(f"consent_selection consent_challenge 命中 oauth2/auth: {oauth2_auth_url[:200]}", "debug")
                oauth_resp = session.get(
                    oauth2_auth_url,
                    headers=browser_h,
                    impersonate="chrome",
                    allow_redirects=False,
                    timeout=30,
                )
                auth_code = _extract_auth_code_from_response(oauth_resp)
                if auth_code:
                    log_fn("consent_selection 通过 consent_challenge/oauth2_auth 提取到 auth code", "debug")
                    return auth_code

    if consent_target.startswith(f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent"):
        oauth_ctx = dict(oauth_context or {})
        reauth_params = {
            "client_id": str(oauth_ctx.get("client_id") or DEFAULT_CODEX_CLIENT_ID),
            "code_challenge": str(oauth_ctx.get("code_challenge") or ""),
            "code_challenge_method": str(oauth_ctx.get("code_challenge_method") or "S256"),
            "codex_cli_simplified_flow": str(oauth_ctx.get("codex_cli_simplified_flow") or "true"),
            "id_token_add_organizations": str(oauth_ctx.get("id_token_add_organizations") or "true"),
            "originator": str(oauth_ctx.get("originator") or "codex_cli_rs"),
            "redirect_uri": str(oauth_ctx.get("redirect_uri") or DEFAULT_CODEX_REDIRECT_URI),
            "response_type": str(oauth_ctx.get("response_type") or "code"),
            "scope": str(oauth_ctx.get("scope") or DEFAULT_CODEX_SCOPE),
            "state": str(oauth_ctx.get("state") or ""),
        }
        reauth_params = {k: v for k, v in reauth_params.items() if str(v or "").strip()}
        reauth_url = f"{AUTH_BASE}/api/oauth/oauth2/auth?{urlencode(reauth_params)}"
        log_fn(f"consent_selection 主动探测 reauth: {reauth_url}", "debug")
        reauth_resp = session.get(
            reauth_url,
            headers=browser_h,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        reauth_location = str(getattr(reauth_resp, "headers", {}).get("Location", "") or "").strip()
        log_fn(
            "consent_selection reauth response: "
            f"status={getattr(reauth_resp, 'status_code', 'n/a')} "
            f"location={reauth_location[:200] or 'n/a'} "
            f"body={_short_response_text(reauth_resp) or 'n/a'}",
            "debug",
        )
        consent_challenge_url = _extract_consent_challenge_url_from_text(reauth_location) or _extract_consent_challenge_url_from_text(
            str(getattr(reauth_resp, "text", "") or "")
        )
        login_challenge_url = _extract_login_challenge_url_from_text(reauth_location) or _extract_login_challenge_url_from_text(
            str(getattr(reauth_resp, "text", "") or "")
        )
        if login_challenge_url:
            log_fn(f"consent_selection reauth 命中 login_challenge: {login_challenge_url[:200]}", "debug")
            login_challenge_resp = session.get(
                login_challenge_url,
                headers=browser_h,
                impersonate="chrome",
                allow_redirects=False,
                timeout=30,
            )
            login_location = str(getattr(login_challenge_resp, "headers", {}).get("Location", "") or "").strip()
            log_fn(
                "consent_selection login_challenge response: "
                f"status={getattr(login_challenge_resp, 'status_code', 'n/a')} "
                f"location={login_location[:200] or 'n/a'} "
                f"body={_short_response_text(login_challenge_resp) or 'n/a'}",
                "debug",
            )
            consent_challenge_url = _extract_consent_challenge_url_from_text(login_location) or _extract_consent_challenge_url_from_text(
                str(getattr(login_challenge_resp, "text", "") or "")
            )
        if consent_challenge_url:
            log_fn(f"consent_selection reauth 命中 consent_challenge: {consent_challenge_url[:200]}", "debug")
            consent_challenge_resp = session.get(
                consent_challenge_url,
                headers=browser_h,
                impersonate="chrome",
                allow_redirects=False,
                timeout=30,
            )
            consent_location = str(getattr(consent_challenge_resp, "headers", {}).get("Location", "") or "").strip()
            oauth2_auth_url = (
                _extract_oauth2_auth_url_from_text(consent_location)
                or _extract_oauth2_auth_url_from_text(str(getattr(consent_challenge_resp, "text", "") or ""))
            )
            if oauth2_auth_url:
                log_fn(f"consent_selection reauth/consent_challenge 命中 oauth2/auth: {oauth2_auth_url[:200]}", "debug")
                oauth_resp = session.get(
                    oauth2_auth_url,
                    headers=browser_h,
                    impersonate="chrome",
                    allow_redirects=False,
                    timeout=30,
                )
                auth_code = _extract_auth_code_from_response(oauth_resp)
                if auth_code:
                    log_fn("consent_selection 通过 reauth/consent_challenge/oauth2_auth 提取到 auth code", "debug")
                    return auth_code

    html = response_text
    workspace_ids = _extract_workspace_ids_from_html(html)
    workspace_id = workspace_ids[0] if workspace_ids else ""

    if not workspace_id:
        cookie_payload = _decode_auth_session_cookie_payload(session)
        workspaces = cookie_payload.get("workspaces") or []
        if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], dict):
            workspace_id = str(workspaces[0].get("id") or "").strip()

    if not workspace_id:
        log_fn("consent_selection 未找到 workspace_id", "debug")
        return ""

    workspace_resp = session.post(
        f"{AUTH_BASE}/api/accounts/workspace/select",
        json={"workspace_id": workspace_id},
        headers=api_h,
        impersonate="chrome",
        timeout=30,
    )
    auth_code = _extract_auth_code_from_response(workspace_resp)
    if auth_code:
        log_fn("consent_selection 通过 workspace/select 提取到 auth code", "debug")
        return auth_code
    if workspace_resp.status_code != 200:
        log_fn(
            f"consent_selection workspace/select failed status={workspace_resp.status_code}",
            "debug",
        )
        return ""

    workspace_payload = workspace_resp.json() if hasattr(workspace_resp, "json") else {}
    continue_url = str((workspace_payload or {}).get("continue_url") or consent_target).strip()
    orgs = (((workspace_payload or {}).get("data") or {}).get("orgs") or [])
    if not isinstance(orgs, list) or not orgs:
        log_fn("consent_selection workspace/select 未返回 orgs", "debug")
        return ""

    first_org = orgs[0] if isinstance(orgs[0], dict) else {}
    org_id = str(first_org.get("id") or "").strip()
    if not org_id:
        log_fn("consent_selection 未找到 org_id", "debug")
        return ""

    org_body: dict[str, str] = {"org_id": org_id}
    projects = first_org.get("projects") or []
    if isinstance(projects, list) and projects and isinstance(projects[0], dict):
        project_id = str(projects[0].get("id") or "").strip()
        if project_id:
            org_body["project_id"] = project_id

    org_headers = dict(api_h)
    org_headers["Referer"] = continue_url or consent_target
    org_resp = session.post(
        f"{AUTH_BASE}/api/accounts/organization/select",
        json=org_body,
        headers=org_headers,
        impersonate="chrome",
        timeout=30,
    )
    log_fn(
        f"consent_selection organization/select status={org_resp.status_code}",
        "debug",
    )
    auth_code = _extract_auth_code_from_response(org_resp)
    if auth_code:
        return auth_code

    oauth2_auth_url = _extract_auth_code_from_url(str(getattr(org_resp, "headers", {}).get("Location", "") or ""))
    _ = oauth2_auth_url
    org_text_oauth_url = _extract_oauth2_auth_url_from_text(
        str(getattr(org_resp, "headers", {}).get("Location", "") or "")
        + "\n"
        + str(getattr(org_resp, "text", "") or "")
    )
    if org_text_oauth_url:
        log_fn(f"consent_selection organization/select 命中 oauth2/auth: {org_text_oauth_url[:200]}", "debug")
        oauth_resp = session.get(
            org_text_oauth_url,
            headers=browser_h,
            impersonate="chrome",
            allow_redirects=False,
            timeout=30,
        )
        return _extract_auth_code_from_response(oauth_resp)
    return ""


def _needs_email_otp(page_type: str, continue_url: str) -> bool:
    normalized_page_type = str(page_type or "").strip().lower()
    lowered_url = str(continue_url or "").strip().lower()
    if normalized_page_type in {"email_otp", "email_otp_verification", "email_verification"}:
        return True
    return any(token in lowered_url for token in ("email-verification", "email-otp"))


def _is_password_page(page_type: str, continue_url: str) -> bool:
    normalized_page_type = str(page_type or "").strip().lower()
    lowered_url = str(continue_url or "").strip().lower()
    return normalized_page_type in {"login_password", "password"} or "/log-in/password" in lowered_url


def _post_add_phone_send_code(
    session: Any,
    phone: str,
    api_h: dict[str, str],
    channel: str = "",
) -> dict[str, Any]:
    # add-phone/send 不带 openai-sentinel-token（HAR 验证）
    # channel 只在显式指定时提交，与前端 add-phone 页面一致：
    #   body = {phone_number, ...(channel ? {channel} : {})}
    # 不传时服务端按国家默认通道选择（部分国家默认 whatsapp）。
    phone_headers = {
        k: v for k, v in api_h.items()
        if k.lower() not in ("openai-sentinel-token", "openai-sentinel-so-token")
    }
    phone_headers["Referer"] = f"{AUTH_BASE}/add-phone"
    payload = {"phone_number": phone}
    if str(channel or "").strip():
        payload["channel"] = str(channel).strip()
    r = session.post(
        f"{AUTH_BASE}/api/accounts/add-phone/send",
        json=payload,
        headers=phone_headers,
        impersonate="chrome124",
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"add-phone/send failed [{r.status_code}]: {r.text[:300]}")
    return r.json()


def _post_add_phone_verify(
    session: Any,
    code: str,
    api_h: dict[str, str],
) -> dict[str, Any]:
    # phone-otp/validate 不带 openai-sentinel-token（HAR 验证）
    phone_headers = {
        k: v for k, v in api_h.items()
        if k.lower() not in ("openai-sentinel-token", "openai-sentinel-so-token")
    }
    phone_headers["Referer"] = f"{AUTH_BASE}/phone-verification"
    r = session.post(
        f"{AUTH_BASE}/api/accounts/phone-otp/validate",
        json={"code": code},
        headers=phone_headers,
        impersonate="chrome124",
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"phone-otp/validate failed [{r.status_code}]: {r.text[:300]}")
    return r.json()


def _is_add_phone_redirect(response: Any) -> bool:
    if response is None:
        return False
    location = str(getattr(response, "headers", {}).get("Location", "") or "").strip().lower()
    response_url = str(getattr(response, "url", "") or "").strip().lower()
    return "add-phone" in location or "add-phone" in response_url


AddPhoneHandler = Callable[[Any, dict[str, str]], str]
ManualEmailCodeHandler = Callable[[str], str]


class AddPhoneReuseReady(RuntimeError):
    def __init__(self, continue_url: str):
        super().__init__("add_phone_reuse_ready")
        self.continue_url = str(continue_url or "").strip()


def login_with_codex_oauth(
    email: str,
    password: str,
    mailbox: Optional[Mailbox],
    email_provider: Optional[Any] = None,
    prefer_email_otp: bool = False,
    proxy: str = "",
    use_proxy: bool = True,
    otp_timeout_sec: int = 90,
    user_agent: str = DEFAULT_USER_AGENT,
    codex_client_id: str = DEFAULT_CODEX_CLIENT_ID,
    redirect_uri: str = DEFAULT_CODEX_REDIRECT_URI,
    scope: str = DEFAULT_CODEX_SCOPE,
    chat_web_client_id: str = DEFAULT_CHAT_WEB_CLIENT_ID,
    log: Optional[LogFn] = None,
    add_phone_handler: Optional[AddPhoneHandler] = None,
    manual_email_code_handler: Optional[ManualEmailCodeHandler] = None,
) -> dict[str, Any]:
    logger = log or default_logger
    last_invalid_state_error = ""
    last_token_exchange_error = ""
    for attempt in range(2):
        if attempt > 0:
            retry_reason = last_invalid_state_error or last_token_exchange_error or "会话已失效"
            logger(f"重新初始化 sentinel 与登录会话后重试: {retry_reason}", "warn")
        sd = extract_sentinel(
            user_agent=user_agent,
            chat_web_client_id=chat_web_client_id,
            proxy=proxy,
            use_proxy=use_proxy,
        )
        session = build_session_from_sentinel(sd, proxy=proxy, use_proxy=use_proxy)
        try:
            api_h = {
                "User-Agent": user_agent,
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "Content-Type": "application/json",
                "Origin": AUTH_BASE,
                "openai-sentinel-token": str(sd["sentinel_token"]),
                "oai-device-id": str(sd.get("oai_did") or ""),
            }
            api_h.update(make_trace_headers())
            browser_h = {**api_h, "Accept": "text/html,application/xhtml+xml"}

            code_verifier = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
            code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).decode().rstrip("=")
            state = secrets.token_urlsafe(16)
            oauth_url = (
                f"{AUTH_BASE}/oauth/authorize"
                f"?client_id={codex_client_id}&scope={quote(scope)}&response_type=code"
                f"&redirect_uri={quote(redirect_uri)}&prompt=login&state={state}"
                f"&code_challenge={code_challenge}&code_challenge_method=S256"
                f"&codex_cli_simplified_flow=true&id_token_add_organizations=true"
                f"&originator=codex_vscode"
            )

            session.get(oauth_url, headers=browser_h, impersonate="chrome", allow_redirects=True, timeout=30)
            session.get(f"{AUTH_BASE}/log-in", headers=browser_h, impersonate="chrome", allow_redirects=True, timeout=30)

            baseline_message_before_authorize = {}
            if mailbox is not None and email_provider is not None:
                baseline_message_before_authorize = get_latest_email_message(email_provider, mailbox) or {}

            authorize_requested_at_utc = datetime.utcnow()
            authorize_headers = {
                **api_h,
                "Referer": f"{AUTH_BASE}/log-in",
            }
            r = session.post(
                f"{AUTH_BASE}/api/accounts/authorize/continue",
                json={"username": {"kind": "email", "value": email}},
                headers=authorize_headers,
                impersonate="chrome",
                timeout=30,
            )
            if r.status_code != 200:
                response_text = str(getattr(r, "text", "") or "")
                lowered_response = response_text.lower()
                if (
                    attempt == 0
                    and r.status_code == 409
                    and "invalid_state" in lowered_response
                ):
                    last_invalid_state_error = f"authorize/continue failed [{r.status_code}]: {response_text[:300]}"
                    continue
                raise RuntimeError(f"authorize/continue failed [{r.status_code}]: {response_text[:300]}")
            payload = r.json()
            page_type = str((payload.get("page") or {}).get("type") or "").strip()
            next_url = str(payload.get("continue_url") or "").strip()

            session.get(
                f"{AUTH_BASE}/api/accounts/client_auth_session_dump",
                headers=api_h,
                impersonate="chrome",
                timeout=30,
            )

            selected_flow = "authorize_continue"
            baseline_message = baseline_message_before_authorize or {}
            otp_requested_at_utc = authorize_requested_at_utc
            need_email_otp = _needs_email_otp(page_type, next_url)
            logger(f"{selected_flow} page_type={page_type or 'n/a'}", "debug")
            logger(f"continue_url={next_url[:180] or 'n/a'}", "debug")

            if prefer_email_otp and not need_email_otp and _is_password_page(page_type, next_url):
                baseline_message_before_passwordless = {}
                if mailbox is not None and email_provider is not None:
                    baseline_message_before_passwordless = get_latest_email_message(email_provider, mailbox) or {}

                otp_requested_at_utc = datetime.utcnow()
                passwordless_headers = {
                    **api_h,
                    "Referer": next_url or f"{AUTH_BASE}/log-in/password",
                }
                r = session.post(
                    f"{AUTH_BASE}/api/accounts/passwordless/send-otp",
                    data="",
                    headers=passwordless_headers,
                    impersonate="chrome",
                    timeout=30,
                )
                if r.status_code == 200:
                    selected_flow = "passwordless"
                    baseline_message = baseline_message_before_passwordless or {}
                    need_email_otp = True
                    page_type = "email_verification"
                    logger("login_password -> passwordless/send-otp", "debug")
                    session.get(
                        f"{AUTH_BASE}/api/accounts/client_auth_session_dump",
                        headers=api_h,
                        impersonate="chrome",
                        timeout=30,
                    )
                else:
                    logger(
                        f"passwordless/send-otp failed [{r.status_code}] body={_short_response_text(r) or 'n/a'}，回退到 password/verify",
                        "debug",
                    )

            if not need_email_otp:
                if prefer_email_otp:
                    logger("未进入邮箱 OTP 流程，回退到 password/verify", "debug")
                if not str(password or "").strip():
                    raise RuntimeError("当前登录流程仍需要密码，但未提供密码")

                baseline_message_before_password = {}
                if mailbox is not None and email_provider is not None:
                    baseline_message_before_password = get_latest_email_message(email_provider, mailbox) or {}

                otp_requested_at_utc = datetime.utcnow()
                r = session.post(
                    f"{AUTH_BASE}/api/accounts/password/verify",
                    json={"password": password},
                    headers=api_h,
                    impersonate="chrome",
                    timeout=30,
                )
                if r.status_code != 200:
                    raise RuntimeError(f"password/verify failed [{r.status_code}]: {r.text[:300]}")
                payload = r.json()
                next_url = str(payload.get("continue_url") or "").strip()
                page_type = str((payload.get("page") or {}).get("type") or "").strip()
                selected_flow = "password"
                baseline_message = baseline_message_before_password or {}
                need_email_otp = _needs_email_otp(page_type, next_url)
                logger(f"{selected_flow} page_type={page_type or 'n/a'}", "debug")
                logger(f"continue_url={next_url[:180] or 'n/a'}", "debug")

            logger(f"need_email_otp={need_email_otp}", "debug")

            email_code = ""
            if need_email_otp:
                if manual_email_code_handler is not None:
                    email_code = str(manual_email_code_handler(email)).strip()
                    email_message = {}
                    if not email_code:
                        raise RuntimeError("登录触发邮箱验证码，但未输入验证码")
                    logger("email OTP 使用手动输入", "debug")
                else:
                    if mailbox is None or email_provider is None:
                        raise RuntimeError("登录触发邮箱验证码，但 mailbox/public_token 不完整")
                    existing = str(baseline_message.get("verificationCode") or "").strip()
                    baseline_received_at = str(baseline_message.get("receivedAt") or "").strip()
                    logger(f"mailbox={mailbox.address}", "debug")
                    logger(f"baseline_code={existing or 'n/a'}", "debug")
                    logger(f"baseline_receivedAt={baseline_received_at or 'n/a'}", "debug")
                    email_code, email_message = wait_for_email_code_after(
                        email_provider,
                        mailbox,
                        baseline_message=baseline_message,
                        timeout_sec=otp_timeout_sec,
                        not_before_utc=otp_requested_at_utc,
                    )
                    logger(f"otp_receivedAt={str(email_message.get('receivedAt') or 'n/a')}", "debug")
                r = session.post(
                    f"{AUTH_BASE}/api/accounts/email-otp/validate",
                    json={"code": email_code},
                    headers=api_h,
                    impersonate="chrome",
                    timeout=30,
                )
                if r.status_code != 200:
                    raise RuntimeError(f"email-otp/validate failed [{r.status_code}]: {r.text[:300]}")
                payload = r.json()
                next_url = str(payload.get("continue_url") or next_url).strip()

            if not next_url:
                next_url = f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent"

            r = session.get(
                f"{AUTH_BASE}/api/accounts/client_auth_session_dump",
                headers=api_h,
                impersonate="chrome",
                timeout=30,
            )
            if r.status_code == 200:
                dump_payload = r.json()
                workspaces = ((dump_payload.get("client_auth_session") or {}).get("workspaces") or [])
                if workspaces:
                    workspace_id = str((workspaces[0] or {}).get("id") or "").strip()
                    if workspace_id:
                        workspace_headers = {
                            **api_h,
                            "Referer": next_url or f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent",
                        }
                        r = session.post(
                            f"{AUTH_BASE}/api/accounts/workspace/select",
                            json={"workspace_id": workspace_id},
                            headers=workspace_headers,
                            impersonate="chrome",
                            timeout=30,
                        )
                        if r.status_code == 200:
                            next_url = str((r.json() or {}).get("continue_url") or next_url).strip()

            auth_code, last_response, final_consent_url = _follow_consent_redirects_for_code(
                session=session,
                browser_h=browser_h,
                api_h=api_h,
                next_url=next_url,
                logger=logger,
                add_phone_handler=add_phone_handler,
            )
            if not auth_code:
                consent_target = str(final_consent_url or "").strip() or str(next_url or "").strip()
                logger(f"consent_selection fallback_url={consent_target[:200] or 'n/a'}", "debug")
                auth_code = _extract_auth_code_via_consent_selection(
                    session=session,
                    browser_h=browser_h,
                    api_h=api_h,
                consent_url=consent_target,
                oauth_context={
                    "client_id": codex_client_id,
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "codex_cli_simplified_flow": "true",
                    "id_token_add_organizations": "true",
                    "originator": "codex_vscode",
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": scope,
                    "state": state,
                },
                logger=logger,
            )

            if not auth_code:
                final_url = str(getattr(last_response, "url", "") or "").strip()
                final_location = str(getattr(last_response, "headers", {}).get("Location", "") or "").strip()
                raise RuntimeError(
                    "未从 consent redirect 取到 code"
                    + (f": url={final_url[:200]}" if final_url else "")
                    + (f" location={final_location[:200]}" if final_location else "")
                )

            body = urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": redirect_uri,
                    "client_id": codex_client_id,
                    "code_verifier": code_verifier,
                }
            )
            logger(
                "准备交换 oauth token: "
                f"auth_code_prefix={auth_code[:24] if auth_code else 'n/a'} "
                f"redirect_uri={redirect_uri} "
                f"code_verifier_len={len(code_verifier)}",
                "debug",
            )
            r = curl_requests.post(
                f"{AUTH_BASE}/oauth/token",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                impersonate="chrome",
                timeout=30,
                proxies={"http": proxy, "https": proxy} if use_proxy and proxy else None,
            )
            if r.status_code != 200:
                response_text = str(getattr(r, "text", "") or "")
                lowered_response = response_text.lower()
                if (
                    attempt == 0
                    and r.status_code == 401
                    and "token_expired" in lowered_response
                ):
                    last_token_exchange_error = f"oauth/token failed [{r.status_code}]: {response_text[:300]}"
                    continue
                raise RuntimeError(f"oauth/token failed [{r.status_code}]: {r.text[:300]}")
            tokens = r.json()
            return {
                "email": email,
                "login_flow": selected_flow,
                "page_type": page_type,
                "continue_url": next_url,
                "authorization_code": auth_code,
                "email_code": email_code,
                "access_token": str(tokens.get("access_token") or ""),
                "refresh_token": str(tokens.get("refresh_token") or ""),
                "id_token": str(tokens.get("id_token") or ""),
                "checked_at": datetime.now(timezone.utc).isoformat(),
            }
        except AddPhoneReuseReady as exc:
            return {
                "email": email,
                "login_flow": selected_flow,
                "page_type": page_type,
                "continue_url": exc.continue_url,
                "authorization_code": "",
                "email_code": email_code,
                "access_token": "",
                "refresh_token": "",
                "id_token": "",
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "reuse_ready": True,
            }
        finally:
            try:
                session.close()
            except Exception:
                pass

    if last_invalid_state_error:
        raise RuntimeError(last_invalid_state_error)
    if last_token_exchange_error:
        raise RuntimeError(last_token_exchange_error)
    raise RuntimeError("Codex OAuth 登录失败: 未知错误")


def save_codex_record(
    base_record: dict[str, Any],
    codex_payload: dict[str, Any],
    save_dir: str | Path,
) -> Path:
    access_token = str(codex_payload.get("access_token") or "")
    refresh_token = str(codex_payload.get("refresh_token") or "")
    id_token = str(codex_payload.get("id_token") or "")
    email = str(codex_payload.get("email") or "")
    checked_at = str(codex_payload.get("checked_at") or datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"))

    access_payload = decode_jwt_payload(access_token)
    id_payload = decode_jwt_payload(id_token)
    auth_payload = (id_payload.get("https://api.openai.com/auth") or {}) if isinstance(id_payload, dict) else {}
    if not isinstance(auth_payload, dict):
        auth_payload = {}

    account_id = str(
        auth_payload.get("chatgpt_account_id")
        or ((access_payload.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id") if isinstance(access_payload, dict) else "")
        or ((base_record.get("codex_oauth") or {}).get("account_id") if isinstance(base_record, dict) else "")
        or ""
    )

    expired = ""
    exp = access_payload.get("exp") if isinstance(access_payload, dict) else None
    try:
        if exp:
            expired = datetime.fromtimestamp(int(exp), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except Exception:
        expired = ""

    output = {
        "access_token": access_token,
        "account_id": account_id,
        "disabled": False,
        "email": email,
        "expired": expired,
        "id_token": id_token,
        "last_refresh": checked_at,
        "refresh_token": refresh_token,
        "type": "codex",
    }

    target_dir = Path(save_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    file_path = target_dir / f"{safe_email_filename(email)}.json"
    file_path.write_text(json.dumps(output, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return file_path
