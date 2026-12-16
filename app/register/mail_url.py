"""通过单账号 HTTPS 收码地址读取邮箱验证码。"""
from __future__ import annotations

import base64
import html
import ipaddress
import json
import re
import socket
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, unquote, urljoin, urlparse, urlunparse

import requests


MAX_URL_LENGTH = 4096
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_DISCOVERY_SCRIPTS = 4
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 0.4

_CERTIFICATE_VERIFICATION_MARKERS = (
    "certificate verify failed",
    "certificate_verify_failed",
    "hostname mismatch",
    "self signed certificate",
    "self-signed certificate",
    "unable to get local issuer certificate",
    "unable to get issuer certificate",
    "unable to verify the first certificate",
    "certificate has expired",
    "certificate is not yet valid",
    "certificate revoked",
    "certificate has been revoked",
    "unknown ca",
    "unknown_ca",
)

_TRANSIENT_TLS_MARKERS = (
    "handshake operation timed out",
    "handshake timed out",
    "tls handshake timeout",
    "ssl handshake timeout",
    "the read operation timed out",
    "unexpected eof while reading",
    "eof occurred in violation of protocol",
    "connection reset by peer",
    "connection was forcibly closed by the remote host",
    "winerror 10054",
)

_SCRIPT_SRC_RE = re.compile(
    r'''<script[^>]+src\s*=\s*["']([^"']+)["']''', re.IGNORECASE,
)
_API_PATH_RE = re.compile(
    r'''(/[A-Za-z0-9_./-]{0,80}(?:messages|mails?|inbox|letters|pickup|codes?)[A-Za-z0-9_./-]{0,40})["'`]''',
    re.IGNORECASE,
)
_API_PATH_SKIP = (
    "email-decode", "cloudflare", "cdn-cgi", "sentry", "analytics",
    "/static/", "/assets/", ".js", ".css", ".map", ".png", ".svg",
)


def _exception_chain_text(exc: BaseException) -> str:
    """只用于分类，不把可能包含收码 URL 的原始异常公开。"""
    parts: list[str] = []
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(parts) < 8:
        seen.add(id(current))
        parts.append(str(current).lower())
        current = current.__cause__ or current.__context__
    return " ".join(parts)


def _is_certificate_verification_error(detail: str) -> bool:
    return any(marker in detail for marker in _CERTIFICATE_VERIFICATION_MARKERS)


def _is_transient_tls_error(detail: str) -> bool:
    return any(marker in detail for marker in _TRANSIENT_TLS_MARKERS)


def _mailbox_connection_error(exc: requests.RequestException) -> str:
    """把网络异常转换为不包含收码地址和邮箱的可操作提示。"""
    detail = _exception_chain_text(exc)
    if "winerror 10013" in detail or "permission denied" in detail:
        return "收码服务网络访问被系统阻止，请检查防火墙或以正常网络权限重启 WebUI"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "收码服务代理连接失败，请检查系统代理或网络线路"
    if _is_certificate_verification_error(detail):
        return "收码服务 HTTPS 证书校验失败"
    if isinstance(exc, requests.exceptions.SSLError):
        if _is_transient_tls_error(detail):
            return "收码服务 TLS 握手超时，请稍后重试或检查网络线路"
        return "收码服务 TLS 连接失败，请稍后重试或检查网络线路"
    if isinstance(exc, requests.exceptions.Timeout):
        return "收码服务连接超时，请检查网络后重试"
    if any(marker in detail for marker in (
        "name resolution", "getaddrinfo failed", "nodename nor servname",
    )):
        return "收码服务域名解析失败"
    if any(marker in detail for marker in (
        "connection refused", "failed to establish a new connection",
    )):
        return "收码服务拒绝连接或暂时不可达"
    return "收码服务暂时无法连接，请检查网络后重试"


def _is_retryable_connection_error(exc: requests.RequestException) -> bool:
    detail = _exception_chain_text(exc)
    if "winerror 10013" in detail or "permission denied" in detail:
        return False
    if _is_certificate_verification_error(detail):
        return False
    if isinstance(exc, requests.exceptions.ProxyError):
        return False
    if isinstance(exc, requests.exceptions.SSLError):
        return _is_transient_tls_error(detail)
    return isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))


def validate_mailbox_url(value: str, email: str, *, resolve_host: bool = False) -> str:
    """校验收码 URL；禁止本机/内网目标，并拦截明确绑定到其他邮箱的地址。"""
    url = str(value or "").strip()
    normalized_email = str(email or "").strip().lower()
    if not url or len(url) > MAX_URL_LENGTH:
        raise ValueError("收码 URL 为空或过长")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("收码 URL 必须是完整的 HTTPS 地址")
    if parsed.username or parsed.password:
        raise ValueError("收码 URL 不允许使用 URL 用户名或密码")
    if parsed.fragment:
        # 部分 iCloud 中转页把只供页面 JavaScript 使用的邮箱和取件 key 放在
        # fragment 中。fragment 不会进入 HTTP 请求，仅接受明确的 email+key
        # 形态，其他片段继续拒绝，避免把普通前端路由误当成收码凭据。
        fragment = dict(parse_qsl(parsed.fragment, keep_blank_values=False))
        fragment_email = next(
            (str(v).strip().lower() for v in fragment.values() if "@" in str(v)),
            "",
        )
        fragment_key = next(
            (
                str(v).strip()
                for k, v in fragment.items()
                if str(k).lower() in {"key", "token", "access_key", "accesskey", "k"}
            ),
            "",
        )
        if not fragment_email or not fragment_key or len(fragment_key) > 2048:
            raise ValueError("收码 URL 包含不支持的片段标识")
        if normalized_email and fragment_email != normalized_email:
            raise ValueError("收码 URL 与该邮箱不匹配")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("收码 URL 不允许访问本机或局域网地址")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise ValueError("收码 URL 不允许访问本机或局域网地址")
    decoded_url = unquote(url).lower()
    if normalized_email and "@" in decoded_url and normalized_email not in decoded_url:
        raise ValueError("收码 URL 与该邮箱不匹配")

    if resolve_host:
        try:
            addresses = {
                item[4][0]
                for item in socket.getaddrinfo(
                    host,
                    parsed.port or 443,
                    type=socket.SOCK_STREAM,
                )
            }
        except OSError as exc:
            raise RuntimeError("收码服务域名解析失败") from exc
        if not addresses:
            raise RuntimeError("收码服务域名没有可用地址")
        for address in addresses:
            try:
                if not ipaddress.ip_address(address).is_global:
                    raise RuntimeError("收码服务解析到了本机或局域网地址")
            except ValueError as exc:
                raise RuntimeError("收码服务返回了无效网络地址") from exc
    return url


def _fragment_credentials(value: str, fallback_email: str) -> tuple[str, str]:
    parsed = urlparse(str(value or ""))
    params = dict(parse_qsl(parsed.fragment, keep_blank_values=False))
    email = next(
        (str(v).strip().lower() for v in params.values() if "@" in str(v)),
        str(fallback_email or "").strip().lower(),
    )
    key = next(
        (
            str(v).strip()
            for k, v in params.items()
            if str(k).lower() in {"key", "token", "access_key", "accesskey", "k"}
        ),
        "",
    )
    return email, key


def discover_mailbox_api_paths(raw: str) -> list[str]:
    """从中转页或同源脚本中提取只读取件接口路径。"""
    found: list[str] = []
    for match in _API_PATH_RE.finditer(str(raw or "")):
        path = "/" + match.group(1).strip("/")
        if any(marker in path.lower() for marker in _API_PATH_SKIP):
            continue
        if path not in found:
            found.append(path)
    found.sort(key=lambda item: (0 if "/api/" in item.lower() else 1, len(item)))
    return found


def _looks_like_mail_api_payload(raw: str) -> bool:
    """确认响应具有收件箱 JSON 结构；允许当前消息列表为空。"""
    try:
        payload = json.loads(str(raw or ""))
    except (TypeError, ValueError):
        return False
    if isinstance(payload, list):
        return True
    if not isinstance(payload, dict):
        return False
    for key in ("messages", "mails", "inbox", "letters", "items", "results"):
        if isinstance(payload.get(key), list):
            return True
    data = payload.get("data")
    if isinstance(data, dict):
        return any(
            isinstance(data.get(key), list)
            for key in ("messages", "mails", "inbox", "letters", "items", "results")
        )
    return False


def _decode_data_uri(value: str) -> str:
    """有限解码 JSON 中常见的 data:text/html 邮件正文。"""
    text = str(value or "")
    if not text.lower().startswith("data:") or "," not in text:
        return text
    header, payload = text.split(",", 1)
    try:
        if ";base64" in header.lower():
            raw = base64.b64decode(payload, validate=False)
        else:
            raw = unquote(payload).encode("utf-8")
    except Exception:
        return text
    if len(raw) > MAX_RESPONSE_BYTES:
        return ""
    return raw.decode("utf-8", errors="replace")


def _flatten_payload(value: Any, *, key: str = "") -> list[str]:
    out: list[str] = []
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            out.extend(_flatten_payload(child_value, key=str(child_key)))
    elif isinstance(value, list):
        for child in value:
            out.extend(_flatten_payload(child, key=key))
    elif value is not None:
        text = _decode_data_uri(str(value))
        out.append(f"{key}: {text}" if key else text)
    return out


def _response_text(raw: str) -> str:
    text = str(raw or "")
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        text = "\n".join(_flatten_payload(parsed))
    text = re.sub(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return html.unescape(text)


def extract_otp_candidates(raw: str) -> list[str]:
    """提取与 OpenAI/验证码语境相关的六位验证码。"""
    text = _response_text(raw)
    candidates: list[str] = []
    context = (
        r"(?:openai|chatgpt|verification|verify|one[-\s]*time|"
        r"security\s*code|otp|验证码|驗證碼|校验码|code)"
    )
    patterns = (
        rf"{context}[^\d]{{0,100}}(?<!\d)(\d{{6}})(?!\d)",
        rf"(?<!\d)(\d{{6}})(?!\d)[^\w]{{0,100}}{context}",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE | re.DOTALL):
            code = match.group(1)
            if code not in candidates:
                candidates.append(code)
    if candidates:
        return candidates

    fallback = []
    for match in re.finditer(r"(?<![#\d])(\d{6})(?!\d)", text):
        code = match.group(1)
        if code not in fallback:
            fallback.append(code)
    return fallback if len(fallback) == 1 else []


class URLMailboxProvider:
    """轮询用户提供的单邮箱 HTTPS 页面或 JSON 接口。"""

    def __init__(
        self,
        email: str,
        inbox_url: str,
        *,
        request_get: Callable[..., Any] = requests.get,
        poll_interval: float = 3.0,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ):
        self.email = str(email or "").strip().lower()
        self.inbox_url = validate_mailbox_url(inbox_url, self.email)
        self.catch_all_domain = self.email.split("@", 1)[1]
        self.last_persona = None
        self._request_get = request_get
        self._poll_interval = max(0.1, float(poll_interval))
        self._retry_attempts = max(1, min(5, int(retry_attempts)))
        self._retry_delay = max(0.0, min(2.0, float(retry_delay)))
        self._seen_codes: set[str] = set()
        self._primed = False
        self._last_returned_code = ""
        self._last_returned_at = 0.0
        self._last_issued_after = 0.0
        self._api_source = ""

    def create_mailbox(self) -> str:
        # AuthFlow 在调用 create_mailbox 后才可能触发发码；在这里记录旧码，
        # 可保证 WebUI、CLI 和测试直接使用 Provider 时都不会吞掉本次新码。
        if not self._primed:
            self.prime()
        return self.email

    def _fetch(self, source_url: Optional[str] = None, *, headers: Optional[dict] = None) -> str:
        current = str(source_url or self.inbox_url)
        original = urlparse(self.inbox_url)
        for redirect_index in range(MAX_REDIRECTS + 1):
            validate_mailbox_url(current, self.email, resolve_host=True)
            redirect_target = ""
            for attempt in range(self._retry_attempts):
                response = None
                try:
                    request_url = urlunparse(urlparse(current)._replace(fragment=""))
                    response = self._request_get(
                        request_url,
                        headers=headers or {
                            "Accept": "application/json,text/html,text/plain;q=0.9,*/*;q=0.5",
                            "User-Agent": "Mozilla/5.0 URLMailbox/1.0",
                        },
                        timeout=(5, 12),
                        allow_redirects=False,
                        stream=True,
                    )
                    status = int(getattr(response, "status_code", 0) or 0)
                    if status in {301, 302, 303, 307, 308}:
                        if redirect_index >= MAX_REDIRECTS:
                            raise RuntimeError("收码服务重定向次数过多")
                        location = str(
                            getattr(response, "headers", {}).get("Location") or ""
                        )
                        target = urljoin(current, location)
                        parsed_target = urlparse(target)
                        if (
                            parsed_target.scheme != original.scheme
                            or parsed_target.hostname != original.hostname
                            or (parsed_target.port or 443) != (original.port or 443)
                        ):
                            raise RuntimeError("收码服务尝试跳转到其他站点，已停止")
                        redirect_target = target
                        break
                    # 部分收码服务用 204/404 表示“当前还没有邮件”。
                    if status in {204, 404}:
                        return ""
                    if status != 200:
                        raise RuntimeError(f"收码服务返回 HTTP {status or '未知'}")

                    chunks: list[bytes] = []
                    size = 0
                    for chunk in response.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_RESPONSE_BYTES:
                            raise RuntimeError("收码服务响应超过 2 MB 限制")
                        chunks.append(bytes(chunk))
                    encoding = str(getattr(response, "encoding", "") or "utf-8")
                    return b"".join(chunks).decode(encoding, errors="replace")
                except requests.RequestException as exc:
                    should_retry = (
                        attempt + 1 < self._retry_attempts
                        and _is_retryable_connection_error(exc)
                    )
                    if not should_retry:
                        # requests 异常常含完整 URL；不保留异常链，避免上层 traceback 泄露票据。
                        raise RuntimeError(_mailbox_connection_error(exc)) from None
                    time.sleep(self._retry_delay * (attempt + 1))
                finally:
                    close = getattr(response, "close", None)
                    if callable(close):
                        close()
            if redirect_target:
                current = redirect_target
                continue
            raise RuntimeError("收码服务请求未完成")
        raise RuntimeError("收码服务请求未完成")

    def _api_headers(self) -> dict:
        email, key = _fragment_credentials(self.inbox_url, self.email)
        headers = {
            "Accept": "application/json,text/plain,*/*;q=0.8",
            "User-Agent": "Mozilla/5.0 URLMailbox/1.0",
            "X-Mailbox-Email": email,
        }
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _candidate_api_urls(self, page: str) -> list[str]:
        """只跟进同源脚本，并从页面自报内容中发现只读取件接口。"""
        page_url = urlunparse(urlparse(self.inbox_url)._replace(fragment=""))
        origin = urlparse(page_url)
        texts = [str(page or "")]
        if not discover_mailbox_api_paths(page):
            for src in _SCRIPT_SRC_RE.findall(str(page or ""))[:MAX_DISCOVERY_SCRIPTS]:
                script_url = urljoin(page_url, src)
                parsed = urlparse(script_url)
                if (
                    parsed.scheme != origin.scheme
                    or parsed.hostname != origin.hostname
                    or (parsed.port or 443) != (origin.port or 443)
                ):
                    continue
                try:
                    texts.append(self._fetch(script_url))
                except RuntimeError:
                    continue

        base_dir = origin.path.rsplit("/", 1)[0]
        urls: list[str] = []
        for text in texts:
            for path in discover_mailbox_api_paths(text):
                variants = [path]
                if base_dir and not path.startswith(base_dir + "/"):
                    variants.append(base_dir.rstrip("/") + path)
                for variant in variants:
                    api_url = urlunparse((
                        origin.scheme, origin.netloc, variant, "",
                        urlencode({"limit": 50}), "",
                    ))
                    if api_url not in urls:
                        urls.append(api_url)
        return urls

    def _load(self) -> str:
        """先读原页面；空壳页则探测它自己公开的同源取件接口。"""
        if self._api_source:
            return self._fetch(self._api_source, headers=self._api_headers())

        page = self._fetch()
        if extract_otp_candidates(page):
            return page
        for api_url in self._candidate_api_urls(page):
            try:
                payload = self._fetch(api_url, headers=self._api_headers())
            except RuntimeError:
                continue
            # 出现验证码，或明确返回收件箱 JSON 结构（允许空列表）才锁定。
            # 这样空收件箱不会每轮重复下载 JS，普通无关接口也不会被误认。
            if extract_otp_candidates(payload) or _looks_like_mail_api_payload(payload):
                self._api_source = api_url
                return payload
        return page

    def prime(self) -> None:
        """登录发码前记录历史验证码，避免读取旧邮件。"""
        self._seen_codes.update(extract_otp_candidates(self._load()))
        self._primed = True

    def wait_for_otp(
        self,
        email_addr: str,
        timeout: int = 120,
        issued_after: Optional[float] = None,
    ) -> str:
        target_email = str(email_addr or "").strip().lower()
        if target_email != self.email:
            raise RuntimeError("收码邮箱与登录目标不一致")
        if not self._primed:
            self.prime()
        deadline = time.time() + max(5, int(timeout))
        try:
            issued_at = float(issued_after or 0)
        except (TypeError, ValueError):
            issued_at = 0.0
        reuse_allowed = bool(
            self._last_returned_code
            and issued_at > self._last_issued_after
            and time.time() - self._last_returned_at <= 60
        )
        reuse_after = time.time() + min(5.0, max(0.2, self._poll_interval * 2))
        while time.time() < deadline:
            candidates = extract_otp_candidates(self._load())
            for code in candidates:
                if code not in self._seen_codes:
                    self._seen_codes.add(code)
                    self._last_returned_code = code
                    self._last_returned_at = time.time()
                    self._last_issued_after = issued_at
                    return code
            # OpenAI 短时间 resend 可能沿用同一码。先给新码一个稳定窗口，
            # 若仍只有刚返回过的码，再允许当前新 challenge 复用一次。
            if (
                reuse_allowed
                and self._last_returned_code in candidates
                and time.time() >= reuse_after
            ):
                self._last_returned_at = time.time()
                self._last_issued_after = issued_at
                return self._last_returned_code
            time.sleep(self._poll_interval)
        raise TimeoutError(f"收码 URL 在 {max(5, int(timeout))} 秒内没有返回新验证码")
