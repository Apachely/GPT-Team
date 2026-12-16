"""Python port of the OpenAI auth flows used by openai-auth.

This module currently covers:
- the 8-step registration flow
- existing-account email+password login
- workspace/consent -> authorization code -> token exchange
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import quopri
import random
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional, Protocol
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import requests

try:
    from curl_cffi.requests import Session as CurlSession
except ImportError:
    CurlSession = None

AUTH_BASE = "https://auth.openai.com"
PLATFORM_BASE = "https://platform.openai.com"
PLATFORM_OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
PLATFORM_OAUTH_REDIRECT_URI = f"{PLATFORM_BASE}/auth/callback"
PLATFORM_OAUTH_AUDIENCE = "https://api.openai.com/v1"
PLATFORM_AUTH0_CLIENT = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
PLATFORM_OAUTH_SCOPE = "openid profile email offline_access"

CODEX_OAUTH_CLIENT_ID = os.getenv("OPENAI_CODEX_CLIENT_ID", "app_EMoamEEZ73f0CkXaXp7hrann")
CODEX_OAUTH_REDIRECT_URI = os.getenv("OPENAI_CODEX_REDIRECT_URI", "http://localhost:1455/auth/callback")
CODEX_OAUTH_SCOPE = "openid profile email offline_access api.connectors.read api.connectors.invoke"

OAI_LANGUAGE = "id-ID"
OAI_CLIENT_BUILD_NUMBER = "6325146"
OAI_CLIENT_VERSION = "prod-4987068829830ddc3ae6683bd4e633f61b79dec9"
DEFAULT_TIMEOUT = 30

HEMAIL_API_BASE = "https://hemail.hansaes.workers.dev/api/external"
HEMAIL_LUCKYOUS_BASE = "https://mails.luckyous.com/api/v1/openapi/email/token"

UA_PROFILE = {
    "uastr": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/147.0.0.0 Safari/537.36"
    ),
    "secoa": '"Google Chrome";v="147", "Not.A/Brand";v="8", "Chromium";v="147"',
    "sec_ch_ua_full_version_list": (
        '"Google Chrome";v="147.0.0.0", "Not.A/Brand";v="8.0.0.0", "Chromium";v="147.0.0.0"'
    ),
    "sec-ch-ua-platform": "Windows",
}

FIRST_NAMES = ["James", "Robert", "John", "Michael", "David", "Mary", "Emma", "Olivia"]
LAST_NAMES = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller"]

LogFn = Callable[[str, str], None]


class EmailProviderProtocol(Protocol):
    name: str

    def create_mailbox(self, username: str = "") -> Mailbox:
        ...

    def wait_for_code(
        self,
        mailbox: Mailbox,
        timeout_ms: int = 30000,
        excluded_codes: Optional[set[str]] = None,
    ) -> Optional[str]:
        ...

    def get_latest_code(self, mailbox: Mailbox) -> Optional[str]:
        ...


@dataclass
class Mailbox:
    address: str
    public_token: str = ""
    base_email: str = ""
    token: str = ""
    provider: str = ""


@dataclass
class RegisterResult:
    email: str
    password: str
    access_token: str
    refresh_token: str
    id_token: str
    id_token_payload: dict[str, Any]
    access_token_payload: dict[str, Any]
    header_metadata: dict[str, str]
    created_at: str
    mailbox: Mailbox


@dataclass
class OAuthClientConfig:
    client_id: str
    redirect_uri: str
    scope: str
    audience: str = ""


def default_logger(message: str, level: str = "info") -> None:
    _ = level
    print(message)


def platform_oauth_config() -> OAuthClientConfig:
    return OAuthClientConfig(
        client_id=PLATFORM_OAUTH_CLIENT_ID,
        redirect_uri=PLATFORM_OAUTH_REDIRECT_URI,
        scope=PLATFORM_OAUTH_SCOPE,
        audience=PLATFORM_OAUTH_AUDIENCE,
    )


def codex_oauth_config(
    client_id: str = CODEX_OAUTH_CLIENT_ID,
    redirect_uri: str = CODEX_OAUTH_REDIRECT_URI,
    scope: str = CODEX_OAUTH_SCOPE,
) -> OAuthClientConfig:
    return OAuthClientConfig(client_id=client_id, redirect_uri=redirect_uri, scope=scope)


def random_token_urlsafe(bytes_len: int = 32) -> str:
    return base64.urlsafe_b64encode(os.urandom(bytes_len)).decode().rstrip("=")


def generate_pkce() -> tuple[str, str]:
    verifier = random_token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def random_password(length: int = 16) -> str:
    upper = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    lower = "abcdefghijklmnopqrstuvwxyz"
    digits = "0123456789"
    specials = "!@#$%"
    all_chars = upper + lower + digits + specials
    parts = [
        random.choice(upper),
        random.choice(lower),
        random.choice(digits),
        random.choice(specials),
    ]
    for _ in range(len(parts), length):
        parts.append(random.choice(all_chars))
    random.shuffle(parts)
    return "".join(parts)


def random_name() -> tuple[str, str]:
    return random.choice(FIRST_NAMES), random.choice(LAST_NAMES)


def random_birthdate() -> str:
    year = 1996 + random.randint(0, 10)
    month = 1 + random.randint(0, 11)
    day = 1 + random.randint(0, 27)
    return f"{year:04d}-{month:02d}-{day:02d}"


def decode_jwt_payload(token: str) -> dict[str, Any]:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode()).decode("utf-8"))
    except Exception:
        return {}


def oai_headers() -> dict[str, str]:
    return {
        "oai-language": OAI_LANGUAGE,
        "oai-client-build-number": OAI_CLIENT_BUILD_NUMBER,
        "oai-client-version": OAI_CLIENT_VERSION,
    }


def make_trace_headers() -> dict[str, str]:
    trace_id = str(int.from_bytes(os.urandom(8), "big"))
    parent_id = str(int.from_bytes(os.urandom(8), "big"))
    return {
        "traceparent": f"00-{uuid.uuid4().hex}-{parent_id.zfill(16)}-01",
        "tracestate": "dd=s:1;o:rum",
        "x-datadog-origin": "rum",
        "x-datadog-parent-id": parent_id,
        "x-datadog-sampling-priority": "1",
        "x-datadog-trace-id": trace_id,
    }


def build_common_headers() -> dict[str, str]:
    return {
        "accept": "application/json",
        "accept-language": "id",
        "content-type": "application/json",
        "origin": AUTH_BASE,
        "priority": "u=1, i",
        "user-agent": UA_PROFILE["uastr"],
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
        **oai_headers(),
    }


def build_navigate_headers() -> dict[str, str]:
    return {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "accept-language": "id",
        "user-agent": UA_PROFILE["uastr"],
        "sec-ch-ua": UA_PROFILE["secoa"],
        "sec-ch-ua-arch": '"x86_64"',
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version-list": UA_PROFILE["sec_ch_ua_full_version_list"],
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-model": '""',
        "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
        "sec-ch-ua-platform-version": '"10.0.0"',
        "sec-fetch-dest": "document",
        "sec-fetch-mode": "navigate",
        "sec-fetch-site": "same-origin",
        "sec-fetch-user": "?1",
        "upgrade-insecure-requests": "1",
        **oai_headers(),
    }


def extract_oauth_callback_params(url: str) -> Optional[dict[str, str]]:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        code = (query.get("code") or [None])[0]
        if not code:
            return None
        return {
            "code": code,
            "state": (query.get("state") or [""])[0],
            "scope": (query.get("scope") or [""])[0],
        }
    except Exception:
        return None


def try_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return {}


def _delay(min_ms: int, max_ms: int, factor: float) -> None:
    if factor <= 0:
        return
    low = min_ms * factor / 1000.0
    high = max_ms * factor / 1000.0
    time.sleep(random.uniform(low, high))


def _fnv1a32(text: str) -> str:
    h = 2166136261
    for ch in text:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 2246822507) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 3266489909) & 0xFFFFFFFF
    h ^= h >> 16
    return format(h & 0xFFFFFFFF, "08x")


class SentinelTokenGenerator:
    MAX_ATTEMPTS = 500000
    ERROR_PREFIX = "wQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D"

    def __init__(self, device_id: str, user_agent: str):
        self.device_id = device_id
        self.user_agent = user_agent
        self.sid = str(uuid.uuid4())

    def _config(self) -> list[Any]:
        perf_now = 1000 + random.random() * 49000
        vendors = [
            "vendorSub-undefined",
            "plugins-undefined",
            "mimeTypes-undefined",
            "hardwareConcurrency-undefined",
        ]
        nav_props = ["location", "implementation", "URL", "documentURI", "compatMode"]
        types = ["Object", "Function", "Array", "Number", "parseFloat", "undefined"]
        utc_value = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        return [
            "1920x1080",
            utc_value,
            4294705152,
            random.random(),
            self.user_agent,
            "https://sentinel.openai.com/sentinel/20260124ceb8/sdk.js",
            None,
            None,
            "en-US",
            random.random(),
            random.choice(vendors),
            random.choice(nav_props),
            random.choice(types),
            perf_now,
            self.sid,
            "",
            random.choice([4, 8, 12, 16]),
            int(time.time() * 1000 - perf_now),
        ]

    @staticmethod
    def _b64(data: Any) -> str:
        return base64.b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()

    def generate_requirements_token(self) -> str:
        data = self._config()
        data[3] = 1
        data[9] = round(5 + random.random() * 45)
        return "gAAAAAC" + self._b64(data)

    def generate_token(self, seed: str, difficulty: str) -> str:
        t0 = int(time.time() * 1000)
        data = self._config()
        diff_str = str(difficulty or "0")
        for i in range(self.MAX_ATTEMPTS):
            data[3] = i
            data[9] = round(int(time.time() * 1000) - t0)
            payload = self._b64(data)
            if _fnv1a32(seed + payload)[: len(diff_str)] <= diff_str:
                return "gAAAAAB" + payload + "~S"
        return "gAAAAAB" + self.ERROR_PREFIX + self._b64(None)


class HemailEmailProvider:
    name = "hemail"

    def __init__(
        self,
        api_key: str,
        api_base: str = HEMAIL_API_BASE,
        proxy: str = "",
        timeout: int = 15,
        log: Optional[LogFn] = None,
    ):
        self.api_key = api_key
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.log = log or default_logger
        self.session = create_http_session(proxy)

    def create_mailbox(self, username: str = "") -> Mailbox:
        body: dict[str, str] = {}
        if username:
            body["aliasLocalPart"] = username
        url = f"{self.api_base}/mailboxes"
        alias_text = username or "(auto)"
        self.log(
            f"[hemail] create mailbox request alias={alias_text} timeout={self.timeout}s url={url}",
            "info",
        )
        started_at = time.time()
        try:
            resp = self.session.post(
                url,
                headers={"x-api-key": self.api_key, "content-type": "application/json"},
                json=body,
                timeout=self.timeout,
            )
        except Exception as exc:
            elapsed_ms = int((time.time() - started_at) * 1000)
            self.log(
                f"[hemail] create mailbox exception after {elapsed_ms}ms: {type(exc).__name__}: {exc}",
                "warn",
            )
            raise
        elapsed_ms = int((time.time() - started_at) * 1000)
        data = try_json(resp.text)
        if resp.status_code != 200 or not data.get("ok") or not (data.get("mailbox") or {}).get("aliasEmail"):
            self.log(
                f"[hemail] create mailbox failed status={resp.status_code} elapsed={elapsed_ms}ms body={resp.text[:300]}",
                "warn",
            )
            raise RuntimeError(f"hemail 创建邮箱失败: HTTP {resp.status_code} {resp.text[:300]}")
        mailbox = data["mailbox"]
        self.log(
            f"[hemail] create mailbox ok status={resp.status_code} elapsed={elapsed_ms}ms email={str(mailbox.get('aliasEmail') or '').strip()}",
            "success",
        )
        return Mailbox(
            address=str(mailbox.get("aliasEmail") or "").strip(),
            public_token=str(mailbox.get("publicToken") or "").strip(),
            provider=self.name,
        )

    def wait_for_code(
        self,
        mailbox: Mailbox,
        timeout_ms: int = 30000,
        excluded_codes: Optional[set[str]] = None,
    ) -> Optional[str]:
        if not mailbox.public_token:
            raise RuntimeError("mailbox 缺少 public_token")
        excluded = {str(code).strip() for code in (excluded_codes or set()) if str(code).strip()}
        deadline = time.time() + timeout_ms / 1000.0
        try:
            code = self._fetch_code(mailbox.public_token)
            if code and code not in excluded:
                return code
        except Exception:
            pass
        while time.time() < deadline:
            try:
                code = self._fetch_code(mailbox.public_token)
                if code and code not in excluded:
                    return code
            except Exception:
                pass
            time.sleep(3)
        return None

    def get_latest_code(self, mailbox: Mailbox) -> Optional[str]:
        if not mailbox.public_token:
            raise RuntimeError("mailbox 缺少 public_token")
        return self._fetch_code(mailbox.public_token)

    def get_latest_message(self, mailbox: Mailbox) -> Optional[dict[str, Any]]:
        if not mailbox.public_token:
            raise RuntimeError("mailbox 缺少 public_token")
        try:
            resp = self.session.get(
                f"{self.api_base}/mailboxes/{mailbox.public_token}/messages/latest-code",
                headers={"x-api-key": self.api_key, "accept": "application/json"},
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return None
            data = try_json(resp.text)
            message = (data.get("message") or {}) if isinstance(data, dict) else {}
            return message if isinstance(message, dict) else None
        except Exception:
            return None

    def _fetch_code(self, public_token: str) -> Optional[str]:
        try:
            resp = self.session.get(
                f"{HEMAIL_LUCKYOUS_BASE}/{public_token}/code",
                headers={"accept": "application/json"},
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                data = try_json(resp.text)
                verification = (((data.get("data") or {}).get("verification_code")) or "").strip()
                if verification:
                    return verification
                mail = (data.get("data") or {}).get("mail") or {}
                for text in [mail.get("body_text"), mail.get("body_html")]:
                    code = extract_verification_code(text or "")
                    if code:
                        return code
        except Exception:
            pass

        resp = self.session.get(
            f"{self.api_base}/mailboxes/{public_token}/messages/latest-code",
            headers={"x-api-key": self.api_key, "accept": "application/json"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            return None
        data = try_json(resp.text)
        code = (((data.get("message") or {}).get("verificationCode")) or "").strip()
        return code or None


class LocalEmailProvider:
    name = "local"
    max_aliases = 4

    def __init__(
        self,
        email_file: str,
        proxy: str = "",
        timeout: int = 15,
        log: Optional[LogFn] = None,
    ):
        self.email_file = os.path.abspath(email_file)
        self.timeout = timeout
        self.log = log or default_logger
        self.session = requests.Session()
        try:
            self.session.trust_env = False
        except Exception:
            pass
        if proxy:
            normalized = proxy
            if proxy.startswith("socks5://"):
                normalized = "socks5h://" + proxy[len("socks5://") :]
            self.session.proxies = {"http": normalized, "https": normalized}
        else:
            self.session.proxies = {"http": "", "https": ""}
        self.cursor = 0
        self.entries: list[dict[str, Any]] = []
        self.state_file = self._build_state_file_path(self.email_file)
        self._load_entries()

    @staticmethod
    def _build_state_file_path(email_file: str) -> str:
        root, ext = os.path.splitext(email_file)
        if ext.lower() == ".txt":
            return f"{root}.state.json"
        return f"{email_file}.state.json"

    def _load_entries(self) -> None:
        if not os.path.exists(self.email_file):
            raise RuntimeError(f"local 邮箱文件不存在: {self.email_file}")

        persisted: dict[str, int] = {}
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    state = json.load(f)
                if isinstance(state, dict):
                    persisted = {
                        str(key).strip(): int(value or 0)
                        for key, value in state.items()
                        if str(key).strip()
                    }
            except Exception:
                persisted = {}

        with open(self.email_file, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f.read().splitlines() if line.strip()]

        for line in lines:
            idx = line.rfind("----")
            if idx < 0:
                self.log(f"[local] 跳过无效行: {line[:80]}", "warn")
                continue

            base_email = line[:idx].strip()
            token = line[idx + 4 :].strip()
            if not base_email or not token or "@" not in base_email:
                self.log(f"[local] 跳过无效邮箱记录: {line[:80]}", "warn")
                continue

            local_part, domain = base_email.rsplit("@", 1)
            self.entries.append(
                {
                    "base_email": base_email,
                    "local_part": local_part,
                    "domain": domain,
                    "token": token,
                    "alias_count": max(0, int(persisted.get(base_email, 0))),
                }
            )

        used = sum(1 for entry in self.entries if int(entry["alias_count"]) >= self.max_aliases)
        available = max(0, len(self.entries) - used)
        self.log(
            f"[local] 已加载 {len(self.entries)} 个邮箱: available={available} exhausted={used} file={self.email_file}",
            "info",
        )

    def _save_state(self) -> None:
        payload = {str(entry["base_email"]): int(entry["alias_count"]) for entry in self.entries}
        with open(self.state_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    def create_mailbox(self, username: str = "") -> Mailbox:
        _ = username
        if not self.entries:
            raise RuntimeError(f"local 邮箱池为空: {self.email_file}")

        total = len(self.entries)
        for offset in range(total):
            idx = (self.cursor + offset) % total
            entry = self.entries[idx]
            if int(entry["alias_count"]) >= self.max_aliases:
                continue

            entry["alias_count"] = int(entry["alias_count"]) + 1
            self.cursor = (idx + 1) % total
            suffix = (
                str(entry["local_part"])
                if int(entry["alias_count"]) == 1
                else f"{entry['local_part']}{entry['alias_count']}"
            )
            alias_email = f"{entry['local_part']}+{suffix}@{entry['domain']}"
            self._save_state()
            self.log(
                f"[local] mailbox #{entry['alias_count']}/{self.max_aliases}: {alias_email} (base: {entry['base_email']})",
                "success",
            )
            return Mailbox(
                address=alias_email,
                base_email=str(entry["base_email"]),
                token=str(entry["token"]),
                provider=self.name,
            )

        raise RuntimeError(f"local 邮箱池已耗尽（每个基础邮箱最多 {self.max_aliases} 个别名）: {self.email_file}")

    def get_latest_message(self, mailbox: Mailbox) -> Optional[dict[str, Any]]:
        token = str(mailbox.token or "").strip()
        if not token:
            raise RuntimeError("local mailbox 缺少 token")
        last_error = None
        resp = None
        for attempt in range(1, 4):
            try:
                resp = self.session.get(
                    f"{HEMAIL_LUCKYOUS_BASE}/{token}/code",
                    headers={"accept": "application/json"},
                    timeout=self.timeout,
                )
                break
            except Exception as exc:
                last_error = exc
                self.log(f"[local] Luckyous poll error attempt={attempt}/3: {type(exc).__name__}: {exc}", "warn")
                if attempt < 3:
                    time.sleep(1)
        if resp is None:
            if last_error is not None:
                raise last_error
            return None
        if resp.status_code != 200:
            self.log(f"[local] Luckyous poll non-200: {resp.status_code}", "warn")
            return None

        data = try_json(resp.text)
        payload = (data.get("data") or {}) if isinstance(data, dict) else {}
        mail = (payload.get("mail") or {}) if isinstance(payload, dict) else {}
        code = str(payload.get("verification_code") or "").strip()
        if not code:
            code = self._extract_code_from_mail(mail)
        if not code:
            return None

        received_at = str(mail.get("received_at") or "").strip()
        source = "verification_code" if str(payload.get("verification_code") or "").strip() else "body_fallback"
        self.log(
            f"[local] Luckyous code ok source={source} received_at={received_at or 'n/a'} subject={str(mail.get('subject') or '').strip()[:80]}",
            "info",
        )
        return {
            "id": str(mail.get("message_id") or "").strip(),
            "receivedAt": received_at,
            "received_at": received_at,
            "verificationCode": code,
            "codeSource": source,
            "subject": str(mail.get("subject") or "").strip(),
            "sender": str(mail.get("from") or "").strip(),
        }

    @staticmethod
    def _decode_mail_text(text: str) -> str:
        raw = str(text or "")
        if not raw:
            return ""
        try:
            decoded = quopri.decodestring(raw.encode("utf-8", errors="ignore"))
            for encoding in ("utf-8", "latin-1"):
                try:
                    return decoded.decode(encoding, errors="ignore")
                except Exception:
                    continue
        except Exception:
            pass
        return raw

    def _extract_code_from_mail(self, mail: dict[str, Any]) -> str:
        body_text = str(mail.get("body_text") or "")
        body_html = str(mail.get("body_html") or "")
        candidates = [
            self._decode_mail_text(body_text),
            body_text,
            self._decode_mail_text(body_html),
            body_html,
        ]
        for content in candidates:
            code = extract_verification_code(content)
            if code:
                return code
        return ""

    @staticmethod
    def _is_message_fresh(message: dict[str, Any], max_age_sec: int = 120) -> bool:
        received_at = str(message.get("receivedAt") or message.get("received_at") or "").strip()
        if not received_at:
            return True
        try:
            received_dt = datetime.strptime(received_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except Exception:
            return True
        return time.time() - received_dt.timestamp() <= max_age_sec

    def get_latest_code(self, mailbox: Mailbox) -> Optional[str]:
        message = self.get_latest_message(mailbox)
        if not message or not self._is_message_fresh(message):
            return None
        code = str(message.get("verificationCode") or "").strip()
        return code or None

    def wait_for_code(
        self,
        mailbox: Mailbox,
        timeout_ms: int = 60000,
        excluded_codes: Optional[set[str]] = None,
    ) -> Optional[str]:
        token = str(mailbox.token or "").strip()
        if not token:
            raise RuntimeError("local mailbox 缺少 token")

        excluded = {str(code).strip() for code in (excluded_codes or set()) if str(code).strip()}
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            try:
                message = self.get_latest_message(mailbox) or {}
                code = str(message.get("verificationCode") or "").strip()
                if code and code not in excluded and self._is_message_fresh(message):
                    return code
            except Exception:
                pass
            time.sleep(3)

        # Last-chance fetch for codes that arrived around the polling deadline.
        try:
            message = self.get_latest_message(mailbox) or {}
            code = str(message.get("verificationCode") or "").strip()
            if code and code not in excluded and self._is_message_fresh(message):
                return code
        except Exception:
            pass
        return None


def extract_verification_code(text: str) -> Optional[str]:
    if not text:
        return None
    idx = text.find("Masukkan kode")
    if idx >= 0:
        match = re.search(r"\b(\d{6})\b", text[idx : idx + 2000])
        if match:
            return match.group(1).strip()
    styled = re.search(r"font-size:\s*24px[\s\S]{0,500}?\b(\d{6})\b", text, flags=re.I)
    if styled:
        return styled.group(1).strip()
    all_matches = re.findall(r"\b(\d{6})\b", text)
    if all_matches:
        candidates = [x for x in all_matches if 100000 < int(x) < 999999]
        if len(candidates) >= 3:
            return candidates[2].strip()
        if candidates:
            return candidates[0].strip()
    return None


def create_http_session(proxy: str = "") -> Any:
    if CurlSession is not None:
        session = CurlSession(impersonate="chrome136")
    else:
        session = requests.Session()
    try:
        session.trust_env = False
    except Exception:
        pass
    if proxy:
        normalized = proxy
        if proxy.startswith("socks5://"):
            normalized = "socks5h://" + proxy[len("socks5://") :]
        session.proxies = {"http": normalized, "https": normalized}
    else:
        session.proxies = {"http": "", "https": ""}
    return session


class OpenAIAuthClient:
    def __init__(
        self,
        email_provider: EmailProviderProtocol,
        proxy: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        insecure: bool = True,
        log: Optional[LogFn] = None,
        delay_factor: float = 1.0,
    ):
        self.email_provider = email_provider
        self.proxy = proxy.strip()
        self.timeout = timeout
        self.insecure = insecure
        self.log = log or default_logger
        self.delay_factor = delay_factor
        self.session = create_http_session(self.proxy)
        self.device_id = str(uuid.uuid4())
        self.code_verifier = ""
        self.last_password = ""
        self._configure_tls()

    def _configure_tls(self) -> None:
        try:
            self.session.verify = not self.insecure
        except Exception:
            pass

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def request_with_retry(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[dict[str, str]] = None,
        body: Optional[str] = None,
        follow_redirects: bool = False,
        retries: int = 3,
    ) -> tuple[int, dict[str, str], str, str]:
        last_error = ""
        for attempt in range(max(1, retries)):
            try:
                resp = self.session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    data=body,
                    timeout=self.timeout,
                    allow_redirects=follow_redirects,
                )
                return (
                    resp.status_code,
                    {k.lower(): v for k, v in resp.headers.items()},
                    resp.text,
                    resp.url,
                )
            except Exception as exc:
                last_error = str(exc)
                if attempt < retries - 1:
                    time.sleep(1)
        raise RuntimeError(last_error or "request_failed")

    def _json_headers(self, referer: str) -> dict[str, str]:
        headers = build_common_headers()
        headers["referer"] = referer
        headers["oai-device-id"] = self.device_id
        headers.update(make_trace_headers())
        return headers

    def _nav_headers(self, referer: str) -> dict[str, str]:
        headers = build_navigate_headers()
        if referer:
            headers["referer"] = referer
        return headers

    def account_header_metadata(self) -> dict[str, str]:
        return {
            "user-agent": UA_PROFILE["uastr"],
            "sec-ch-ua": UA_PROFILE["secoa"],
            "sec-ch-ua-full-version-list": UA_PROFILE["sec_ch_ua_full_version_list"],
            "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
            **oai_headers(),
        }

    def build_sentinel_token(self, flow: str) -> str:
        generator = SentinelTokenGenerator(self.device_id, UA_PROFILE["uastr"])
        req_body = json.dumps(
            {"p": generator.generate_requirements_token(), "id": self.device_id, "flow": flow},
            separators=(",", ":"),
        )
        headers = {
            "content-type": "text/plain;charset=UTF-8",
            "referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html",
            "origin": "https://sentinel.openai.com",
            "user-agent": UA_PROFILE["uastr"],
            "sec-ch-ua": UA_PROFILE["secoa"],
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
            **oai_headers(),
        }
        status, _, text, _ = self.request_with_retry(
            "https://sentinel.openai.com/backend-api/sentinel/req",
            method="POST",
            headers=headers,
            body=req_body,
            follow_redirects=False,
        )
        data = try_json(text)
        if status != 200 or not (data.get("token") or "").strip():
            raise RuntimeError(f"sentinel_req_failed_{status}")
        pow_info = data.get("proofofwork") or {}
        if pow_info.get("required") and pow_info.get("seed"):
            p_value = generator.generate_token(str(pow_info.get("seed")), str(pow_info.get("difficulty") or "0"))
        else:
            p_value = generator.generate_requirements_token()
        return json.dumps(
            {"p": p_value, "t": "", "c": str(data.get("token")).strip(), "id": self.device_id, "flow": flow},
            separators=(",", ":"),
        )

    def begin_oauth_login(
        self,
        email: str,
        oauth: OAuthClientConfig,
        prompt: str = "login",
    ) -> None:
        self.session.cookies.set("oai-did", self.device_id, domain=".auth.openai.com")
        self.session.cookies.set("oai-did", self.device_id, domain="auth.openai.com")
        code_verifier, code_challenge = generate_pkce()
        self.code_verifier = code_verifier
        params = {
            "client_id": oauth.client_id,
            "scope": oauth.scope,
            "response_type": "code",
            "redirect_uri": oauth.redirect_uri,
            "prompt": prompt,
            "state": random_token_urlsafe(16),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "codex_cli_simplified_flow": "true",
            "id_token_add_organizations": "true",
            "originator": "codex_cli_rs",
        }
        status, _, _, _ = self.request_with_retry(
            f"{AUTH_BASE}/oauth/authorize?{urlencode(params)}",
            method="GET",
            headers=self._nav_headers(""),
            follow_redirects=True,
        )
        if status != 200:
            raise RuntimeError(f"oauth_authorize_http_{status}")
        status, _, _, _ = self.request_with_retry(
            f"{AUTH_BASE}/log-in",
            method="GET",
            headers=self._nav_headers(f"{AUTH_BASE}/"),
            follow_redirects=True,
        )
        if status != 200:
            raise RuntimeError(f"log_in_page_http_{status}")

    def authorize_continue(self, username_kind: str, username_value: str) -> dict[str, Any]:
        headers = self._json_headers(f"{AUTH_BASE}/log-in")
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/authorize/continue",
            method="POST",
            headers=headers,
            body=json.dumps(
                {"username": {"kind": username_kind, "value": username_value}},
                separators=(",", ":"),
            ),
        )
        data = try_json(body)
        if status != 200:
            raise RuntimeError(f"authorize_continue_http_{status}: {json.dumps(data, ensure_ascii=False)}")
        return data if isinstance(data, dict) else {}

    def get_client_auth_session_dump(self) -> dict[str, Any]:
        headers = self._json_headers(f"{AUTH_BASE}/log-in")
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/client_auth_session_dump",
            method="GET",
            headers=headers,
        )
        data = try_json(body)
        if status != 200:
            raise RuntimeError(f"client_auth_session_dump_http_{status}: {json.dumps(data, ensure_ascii=False)}")
        return data if isinstance(data, dict) else {}

    def verify_password(self, password: str) -> dict[str, Any]:
        headers = self._json_headers(f"{AUTH_BASE}/log-in/password")
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/password/verify",
            method="POST",
            headers=headers,
            body=json.dumps({"password": password}, separators=(",", ":")),
        )
        data = try_json(body)
        if status != 200:
            raise RuntimeError(f"password_verify_http_{status}: {json.dumps(data, ensure_ascii=False)}")
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _page_type(data: dict[str, Any]) -> str:
        page = data.get("page") or {}
        if isinstance(page, dict):
            return str(page.get("type") or "").strip()
        return ""

    @staticmethod
    def _continue_url(data: dict[str, Any]) -> str:
        return str(data.get("continue_url") or "").strip()

    @staticmethod
    def _needs_email_otp(page_type: str, continue_url: str) -> bool:
        page_type = page_type.strip().lower()
        lowered = continue_url.strip().lower()
        if page_type in {"email_otp", "email_verification", "verify_email"}:
            return True
        return any(
            token in lowered
            for token in ("/email-verification", "/email-otp", "/verify-email", "email_verification", "email-otp")
        )

    def wait_for_fresh_email_code(self, mailbox: Mailbox, timeout_ms: int = 90000) -> str:
        baseline = set()
        try:
            existing = self.email_provider.get_latest_code(mailbox)
            if existing:
                baseline.add(existing)
        except Exception:
            pass
        code = self.email_provider.wait_for_code(mailbox, timeout_ms, excluded_codes=baseline)
        if not code:
            raise RuntimeError("等待邮箱登录验证码超时")
        return code

    def _is_local_email_provider(self) -> bool:
        return str(getattr(self.email_provider, "name", "") or "").strip().lower() == "local"

    def _register_otp_wait_ms(self) -> int:
        # Luckyous-backed aliases often receive OpenAI OTP slightly later than hemail.
        return 180000 if self._is_local_email_provider() else 60000

    def platform_authorize(self, email: str) -> None:
        self.session.cookies.set("oai-did", self.device_id, domain=".auth.openai.com")
        self.session.cookies.set("oai-did", self.device_id, domain="auth.openai.com")
        code_verifier, code_challenge = generate_pkce()
        self.code_verifier = code_verifier
        params = {
            "issuer": AUTH_BASE,
            "client_id": PLATFORM_OAUTH_CLIENT_ID,
            "audience": PLATFORM_OAUTH_AUDIENCE,
            "redirect_uri": PLATFORM_OAUTH_REDIRECT_URI,
            "device_id": self.device_id,
            "screen_hint": "login_or_signup",
            "max_age": "0",
            "login_hint": email,
            "scope": "openid profile email offline_access",
            "response_type": "code",
            "response_mode": "query",
            "state": random_token_urlsafe(32),
            "nonce": random_token_urlsafe(32),
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "auth0Client": PLATFORM_AUTH0_CLIENT,
        }
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/authorize?{urlencode(params)}",
            method="GET",
            headers=self._nav_headers(f"{PLATFORM_BASE}/"),
            follow_redirects=True,
        )
        if status != 200:
            data = try_json(body)
            error = data.get("error") or {}
            detail = ""
            if isinstance(error, dict) and error.get("code"):
                detail = f": {error.get('code')} - {error.get('message')}"
            if self.proxy and status == 403:
                raise RuntimeError(f"proxy_authorize_rejected: platform_authorize_http_403{detail}")
            raise RuntimeError(f"platform_authorize_http_{status}{detail}: {body[:300]}")

    def register_user(self, email: str, password: str) -> None:
        headers = self._json_headers(f"{AUTH_BASE}/create-account/password")
        headers["openai-sentinel-token"] = self.build_sentinel_token("username_password_create")
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/user/register",
            method="POST",
            headers=headers,
            body=json.dumps({"username": email, "password": password}, separators=(",", ":")),
        )
        if status != 200:
            data = try_json(body)
            if isinstance(data, dict) and data.get("message") == "Failed to create account. Please try again.":
                raise RuntimeError("注册失败: 邮箱域名很可能因滥用被封禁，请更换邮箱域名")
            raise RuntimeError(f"user_register_http_{status}: {json.dumps(data, ensure_ascii=False)}")

    def send_otp(self) -> None:
        _delay(5000, 10000, self.delay_factor)
        status, _, _, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/email-otp/send",
            method="GET",
            headers=self._nav_headers(f"{AUTH_BASE}/create-account/password"),
            follow_redirects=True,
        )
        if status not in (200, 302):
            raise RuntimeError(f"send_otp_http_{status}")

    def resend_and_wait(self, mailbox: Mailbox, timeout_ms: Optional[int] = None) -> Optional[str]:
        effective_timeout_ms = int(timeout_ms or self._register_otp_wait_ms())
        self.send_otp()
        _delay(2000, 5000, self.delay_factor)
        self.log(f"  验证码已重发，等待新码 (timeout={effective_timeout_ms // 1000}s)...", "info")
        return self.email_provider.wait_for_code(mailbox, effective_timeout_ms)

    def validate_otp(self, code: str) -> dict[str, Any]:
        _delay(20000, 35000, self.delay_factor)
        headers = build_common_headers()
        headers["referer"] = f"{AUTH_BASE}/email-verification"
        headers["oai-device-id"] = self.device_id
        headers.update(make_trace_headers())
        body = json.dumps({"code": code}, separators=(",", ":"))
        status, _, text, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/email-otp/validate",
            method="POST",
            headers=headers,
            body=body,
        )
        data = try_json(text)
        if status != 200:
            headers["openai-sentinel-token"] = self.build_sentinel_token("authorize_continue")
            status, _, text, _ = self.request_with_retry(
                f"{AUTH_BASE}/api/accounts/email-otp/validate",
                method="POST",
                headers=headers,
                body=body,
            )
            data = try_json(text)
        if status != 200:
            raise RuntimeError(f"validate_otp_http_{status}")
        return data if isinstance(data, dict) else {}

    def create_account(self, name: str, birthdate: str) -> str:
        _delay(15000, 25000, self.delay_factor)
        headers = self._json_headers(f"{AUTH_BASE}/about-you")
        headers["openai-sentinel-token"] = self.build_sentinel_token("oauth_create_account")
        status, _, body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/create_account",
            method="POST",
            headers=headers,
            body=json.dumps({"name": name, "birthdate": birthdate}, separators=(",", ":")),
        )
        if status not in (200, 302):
            data = try_json(body)
            error = (data.get("error") or {}) if isinstance(data, dict) else {}
            if isinstance(error, dict) and error.get("code") == "user_already_exists":
                raise RuntimeError(f"该邮箱已注册: {str(error.get('message') or '').strip()}")
            if isinstance(data, dict) and "Failed to create account" in str(data.get("message") or ""):
                raise RuntimeError("创建账号失败: 邮箱域名很可能因滥用被封禁")
            raise RuntimeError(f"create_account_http_{status}: {json.dumps(data, ensure_ascii=False)}")
        data = try_json(body)
        return str((data.get("continue_url") if isinstance(data, dict) else "") or "").strip()

    @staticmethod
    def extract_workspace_ids_from_html(html: str) -> list[str]:
        if not html:
            return []
        seen: set[str] = set()

        def push(value: str) -> None:
            value = str(value or "").strip()
            if not value or len(value) < 6 or len(value) > 128:
                return
            if not re.match(r"^[a-z0-9][a-z0-9:_-]*$", value, flags=re.I):
                return
            if re.match(r"^(inbox|junkemail|deleteditems|all|personal|default|home)$", value, flags=re.I):
                return
            seen.add(value)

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
                for match in re.finditer(r'"id"\s*:\s*"([^"]+)"', nested, flags=re.I):
                    push(match.group(1))
            except Exception:
                pass
        return list(seen)

    def _decode_session_cookie_payload(self) -> dict[str, Any]:
        raw = self.session.cookies.get("oai-client-auth-session", domain=".auth.openai.com") or self.session.cookies.get(
            "oai-client-auth-session"
        )
        if not raw:
            return {}
        try:
            first_part = raw.split(".")[0]
            first_part += "=" * ((4 - len(first_part) % 4) % 4)
            return json.loads(base64.urlsafe_b64decode(first_part.encode()).decode("utf-8"))
        except Exception:
            return {}

    def extract_callback_from_consent_flow(self, consent_url: str) -> Optional[dict[str, str]]:
        current_url = urljoin(AUTH_BASE, consent_url) if consent_url.startswith("/") else consent_url
        callback = extract_oauth_callback_params(current_url)
        if callback:
            return callback
        for _ in range(10):
            status, headers, body, final_url = self.request_with_retry(
                current_url,
                method="GET",
                headers=build_navigate_headers(),
                follow_redirects=False,
            )
            callback = extract_oauth_callback_params(final_url) or extract_oauth_callback_params(headers.get("location", ""))
            if callback:
                return callback
            location = (headers.get("location") or "").strip()
            if status not in (301, 302, 303, 307, 308) or not location:
                break
            current_url = urljoin(current_url, location)

        status, _, html, _ = self.request_with_retry(
            consent_url if consent_url.startswith("http") else urljoin(AUTH_BASE, consent_url),
            method="GET",
            headers=build_navigate_headers(),
            follow_redirects=False,
        )
        _ = status
        workspace_ids = self.extract_workspace_ids_from_html(html)
        workspace_id = workspace_ids[0] if workspace_ids else ""

        cookie_payload = self._decode_session_cookie_payload()
        if not workspace_id:
            workspaces = cookie_payload.get("workspaces") or []
            if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], dict):
                workspace_id = str(workspaces[0].get("id") or "").strip()

        if not workspace_id:
            return None

        ws_headers = build_common_headers()
        ws_headers["referer"] = consent_url
        ws_headers["oai-device-id"] = self.device_id
        ws_headers.update(make_trace_headers())
        ws_status, ws_resp_headers, ws_body, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/workspace/select",
            method="POST",
            headers=ws_headers,
            body=json.dumps({"workspace_id": workspace_id}, separators=(",", ":")),
            follow_redirects=False,
        )
        _ = ws_status
        callback = extract_oauth_callback_params(ws_resp_headers.get("location", ""))
        if callback:
            return callback

        ws_data = try_json(ws_body)
        orgs = (((ws_data.get("data") or {}).get("orgs")) if isinstance(ws_data, dict) else None) or []
        if not isinstance(orgs, list) or not orgs:
            return None
        first_org = orgs[0] if isinstance(orgs[0], dict) else {}
        org_id = str(first_org.get("id") or "").strip()
        projects = first_org.get("projects") or []
        project_id = ""
        if isinstance(projects, list) and projects and isinstance(projects[0], dict):
            project_id = str(projects[0].get("id") or "").strip()
        if not org_id:
            return None

        org_headers = build_common_headers()
        org_headers["referer"] = str((ws_data.get("continue_url") if isinstance(ws_data, dict) else "") or consent_url)
        org_headers["oai-device-id"] = self.device_id
        org_headers.update(make_trace_headers())
        org_body: dict[str, str] = {"org_id": org_id}
        if project_id:
            org_body["project_id"] = project_id
        _, org_resp_headers, _, _ = self.request_with_retry(
            f"{AUTH_BASE}/api/accounts/organization/select",
            method="POST",
            headers=org_headers,
            body=json.dumps(org_body, separators=(",", ":")),
            follow_redirects=False,
        )
        return extract_oauth_callback_params(org_resp_headers.get("location", ""))

    def exchange_tokens(
        self,
        code_verifier: str,
        consent_url: str,
        client_id: str = PLATFORM_OAUTH_CLIENT_ID,
        redirect_uri: str = PLATFORM_OAUTH_REDIRECT_URI,
    ) -> Optional[dict[str, str]]:
        callback = self.extract_callback_from_consent_flow(consent_url)
        if not callback or not callback.get("code"):
            return None
        token_session = create_http_session(self.proxy)
        try:
            try:
                token_session.verify = not self.insecure
            except Exception:
                pass
            body = urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": callback["code"],
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "code_verifier": code_verifier,
                }
            )
            resp = token_session.post(
                f"{AUTH_BASE}/oauth/token",
                headers={
                    "content-type": "application/x-www-form-urlencoded",
                    "user-agent": UA_PROFILE["uastr"],
                    "sec-ch-ua": UA_PROFILE["secoa"],
                    "sec-ch-ua-platform": f'"{UA_PROFILE["sec-ch-ua-platform"]}"',
                    **oai_headers(),
                },
                data=body,
                timeout=60,
            )
            data = try_json(resp.text)
            if resp.status_code != 200 or not data.get("access_token") or not data.get("refresh_token") or not data.get("id_token"):
                return None
            payload = decode_jwt_payload(str(data.get("id_token") or ""))
            return {
                "email": str(payload.get("email") or "").strip(),
                "access_token": str(data.get("access_token") or "").strip(),
                "refresh_token": str(data.get("refresh_token") or "").strip(),
                "id_token": str(data.get("id_token") or "").strip(),
            }
        finally:
            try:
                token_session.close()
            except Exception:
                pass

    def login_with_email_password(
        self,
        email: str,
        password: str,
        mailbox: Optional[Mailbox] = None,
        oauth: Optional[OAuthClientConfig] = None,
        otp_timeout_ms: int = 90000,
    ) -> dict[str, Any]:
        oauth = oauth or codex_oauth_config()
        self.begin_oauth_login(email, oauth, prompt="login")
        self.authorize_continue("email", email)
        self.get_client_auth_session_dump()

        password_result = self.verify_password(password)
        page_type = self._page_type(password_result)
        continue_url = self._continue_url(password_result)

        if self._needs_email_otp(page_type, continue_url):
            if mailbox is None:
                raise RuntimeError("该账号登录需要邮箱验证码，但未提供 mailbox")
            code = self.wait_for_fresh_email_code(mailbox, timeout_ms=otp_timeout_ms)
            otp_result = self.validate_otp(code)
            continue_url = self._continue_url(otp_result) or continue_url

        if not continue_url:
            continue_url = f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent"

        if not self.code_verifier:
            raise RuntimeError("PKCE code_verifier 缺失")
        tokens = self.exchange_tokens(
            self.code_verifier,
            continue_url,
            client_id=oauth.client_id,
            redirect_uri=oauth.redirect_uri,
        )
        if not tokens:
            raise RuntimeError("token换取失败")
        return {
            "email": tokens["email"],
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "id_token": tokens["id_token"],
            "page_type": page_type,
            "continue_url": continue_url,
            "id_token_payload": decode_jwt_payload(tokens["id_token"]),
            "access_token_payload": decode_jwt_payload(tokens["access_token"]),
        }

    def get_cookies(self) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        jar = getattr(self.session, "cookies", None)
        if jar is None:
            return items

        try:
            for cookie in jar:
                if hasattr(cookie, "name") and hasattr(cookie, "value"):
                    items.append(
                        {
                            "name": str(cookie.name),
                            "value": str(cookie.value),
                            "domain": str(getattr(cookie, "domain", "") or ""),
                        }
                    )
                elif isinstance(cookie, str):
                    value = ""
                    domain = ""
                    try:
                        value = str(jar.get(cookie) or "")
                    except Exception:
                        value = ""
                    items.append({"name": cookie, "value": value, "domain": domain})
        except Exception:
            # Fallback for cookie jars with dict-like APIs only.
            try:
                for name, value in jar.items():
                    items.append({"name": str(name), "value": str(value), "domain": ""})
            except Exception:
                pass
        return items

    def register(self) -> RegisterResult:
        self.log("[1/8] 创建邮箱...", "info")
        mailbox = self.email_provider.create_mailbox()
        if not mailbox.address:
            raise RuntimeError("邮箱服务未返回 address")
        self.log(f"  邮箱: {mailbox.address}", "success")

        password = random_password()
        self.last_password = password
        first_name, last_name = random_name()

        self.log("[2/8] Platform Authorize (初始化授权会话)...", "info")
        self.platform_authorize(mailbox.address)
        self.log("  Authorize 完成", "success")

        self.log("[3/8] 提交注册...", "info")
        self.register_user(mailbox.address, password)
        self.log("  注册提交完成", "success")

        self.log("[4/8] 发送验证码...", "info")
        self.send_otp()
        self.log("  验证码已发送", "success")

        self.log("[5/8] 等待邮箱验证码...", "info")
        register_otp_wait_ms = self._register_otp_wait_ms()
        self.log(f"  自动轮询 Luckyous/邮箱验证码 (timeout={register_otp_wait_ms // 1000}s)...", "info")
        code = self.email_provider.wait_for_code(mailbox, register_otp_wait_ms)
        if not code:
            self.log("  首次等待无结果，重发验证码...", "warn")
            code = self.resend_and_wait(mailbox, timeout_ms=register_otp_wait_ms)
        if not code:
            raise RuntimeError("等待注册验证码超时")
        self.log(f"  验证码: {code}", "success")

        self.log("[6/8] 校验验证码...", "info")
        validated = False
        for _ in range(2):
            try:
                self.validate_otp(code)
                validated = True
                break
            except Exception as exc:
                message = str(exc)
                if re.search(r"expired|invalid|wrong|incorrect", message, flags=re.I):
                    self.log("  验证码无效或已过期，重发重试...", "warn")
                    code = self.resend_and_wait(mailbox, timeout_ms=register_otp_wait_ms)
                    if not code:
                        raise RuntimeError("等待注册验证码超时（重试）")
                    self.log(f"  新验证码: {code}", "success")
                else:
                    raise
        if not validated:
            raise RuntimeError("验证码校验失败（重试已用完）")
        self.log("  验证码校验通过", "success")

        self.log(f"[7/8] 创建账号资料 ({first_name} {last_name})...", "info")
        continue_url = self.create_account(f"{first_name} {last_name}", random_birthdate())
        self.log("  账号资料创建完成", "success")

        self.log("[8/8] 换取 Token (通过 consent 流程)...", "info")
        if not self.code_verifier:
            raise RuntimeError("PKCE code_verifier 缺失")
        tokens = self.exchange_tokens(self.code_verifier, continue_url or f"{AUTH_BASE}/sign-in-with-chatgpt/codex/consent")
        if not tokens:
            raise RuntimeError("token换取失败")
        self.log("  Token 换取成功", "success")

        return RegisterResult(
            email=tokens["email"],
            password=password,
            access_token=tokens["access_token"],
            refresh_token=tokens["refresh_token"],
            id_token=tokens["id_token"],
            id_token_payload=decode_jwt_payload(tokens["id_token"]),
            access_token_payload=decode_jwt_payload(tokens["access_token"]),
            header_metadata=self.account_header_metadata(),
            created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            mailbox=mailbox,
        )
