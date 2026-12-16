"""Camoufox 无头浏览器注册/登录/换 token 引擎（唯一方案，无兜底无回退）。

- 每账号全新隔离上下文：随机指纹 + 独立代理 + 用完即销毁
- 指纹种子移植自本地 fingerprint.py（generate_fingerprint）
- 失败分级：强验证(CAPTCHA)直接失败由调用方释放邮箱；其他错误携带错误码
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import secrets
import string
import time
from urllib.parse import urlencode, urlparse, parse_qs

from camoufox.async_api import AsyncCamoufox

logger = logging.getLogger(__name__)

# ---------------- 错误定义 ----------------

ERROR_CODES = {
    "CAPTCHA_REQUIRED": "遇到需要人工处理的验证，任务需核对后继续",
    "EMAIL_EXISTS": "邮箱已注册",
    "TIMEOUT": "步骤超时",
    "NETWORK": "网络/代理不可用",
    "UNEXPECTED": "页面结构异常",
    "PHONE_FAILED": "手机验证失败",
    "SMS_UNAVAILABLE": "需要手机验证但未配置接码",
    "LOGIN_FAILED": "登录失败",
    "OAUTH_PENDING": "OAuth 授权尚未完成，需要继续处理",
    "OAUTH_REJECTED": "OAuth 授权未获通过",
    "OAUTH_TOKEN_MISSING": "授权响应未返回完整的 OAuth 凭据",
    "ACCOUNT_MISMATCH": "授权账号与当前账号不一致",
    "EMAIL_OTP_REQUIRED": "需要邮箱验证码，但未配置该账号的收码来源",
}


class BrowserError(Exception):
    """带错误码的引擎异常；错误码用于任务/邮箱的状态归类。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or ERROR_CODES.get(code, code))
        self.code = code


# ---------------- 常量 ----------------

CHATGPT_CALLBACK = "https://chatgpt.com/api/auth/callback/openai"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_REDIRECT_URI = "http://localhost:1455/auth/callback"
CODEX_SCOPE = "openid email profile offline_access"

_PASSWORD_CHARS = string.ascii_letters + string.digits + "!@#$%^&*"
_FULL_NAMES = ["Aiden Carter", "Mia Thompson", "Noah Bennett", "Luna Martinez", "Ethan Park",
               "Sofia Rossi", "Liam Chen", "Ava Novak", "Lucas Silva", "Emma Weber",
               "Oliver Kim", "Isabella Moreau", "Daniel Okafor", "Chloe Laurent", "Henry Zhao"]
_TIMEZONES = ["Asia/Shanghai", "Asia/Bangkok", "Asia/Tokyo", "Asia/Singapore",
              "Europe/Berlin", "America/New_York", "Australia/Sydney", "Europe/London"]
_LOCALES = ["en-US", "en-GB", "zh-CN", "ja-JP", "th-TH", "de-DE", "fr-FR", "ko-KR"]
_OS_MAP = {"windows": "windows", "mac": "macos", "macos": "macos", "linux": "linux", "ios": "macos"}

_EMAIL_EXISTS_MARKERS = (
    "already registered", "already has an account", "邮箱已注册", "账号已存在",
    "already been used", "email already",
)
_CAPTCHA_IFRAME_MARKERS = ("challenges.cloudflare.com", "turnstile")
_PHONE_INPUT_MARKERS = ('input[name="phone"]', 'input[name="phone_number"]',
                        'input[autocomplete="tel"]', 'input[autocomplete="tel-national"]')
_OTP_INPUT_MARKERS = ('input[name="code"]', 'input[autocomplete="one-time-code"]', 'input[name="otp"]',
    'input[inputmode="numeric"]:not([name="age"]):not([name="phone"]):not([name="phone_number"])', 'input[maxlength="1"]')
_EMAIL_INPUT_MARKERS = ('input[type="email"]', 'input[name="email"]',
                        'input[autocomplete="email"]', 'input[autocomplete="username"]')


def random_password(length: int = 16) -> str:
    return "".join(secrets.choice(_PASSWORD_CHARS) for _ in range(length))


def _b64url_no_pad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _pkce_pair() -> tuple[str, str]:
    import hashlib
    verifier = _b64url_no_pad(secrets.token_bytes(64))
    challenge = _b64url_no_pad(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def _decode_jwt_payload(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def web_session_cookie(cookies):
    for name in ('__Secure-next-auth.session-token','next-auth.session-token','__Secure-authjs.session-token','authjs.session-token'):
        exact=[row.get('value') for row in cookies if row.get('name')==name and row.get('value')]
        if len(exact)==1:return exact[0]
        parts={}
        for row in cookies:
            suffix=str(row.get('name','')).removeprefix(name+'.')
            if str(row.get('name','')).startswith(name+'.') and suffix.isdigit():
                index=int(suffix)
                if index in parts:return ''
                parts[index]=row.get('value') or ''
        if parts and sorted(parts)==list(range(len(parts))) and all(parts.values()):
            return ''.join(parts[index] for index in range(len(parts)))
    return ''


def oauth_callback_code(url: str, expected_state: str) -> str:
    try:
        callback, expected = urlparse(url), urlparse(CODEX_REDIRECT_URI)
        origin_path = (callback.scheme, callback.hostname, callback.port, callback.path)
    except ValueError as exc:
        raise BrowserError("UNEXPECTED", "RT 授权回调地址不正确") from exc
    if callback.username or callback.password or callback.fragment:
        raise BrowserError("UNEXPECTED", "RT 授权回调地址不正确")
    if origin_path != (expected.scheme, expected.hostname, expected.port, expected.path):
        raise BrowserError("UNEXPECTED", "RT 授权尚未完成，未到达回调地址")
    values = parse_qs(callback.query, keep_blank_values=True)
    states, codes = values.get("state", []), values.get("code", [])
    if len(states) != 1 or not secrets.compare_digest(states[0], expected_state):
        raise BrowserError("UNEXPECTED", "RT 授权回调校验失败")
    if values.get("error") or len(codes) != 1 or not codes[0]:
        raise BrowserError("UNEXPECTED", "RT 授权未返回有效授权码")
    return codes[0]


def _fingerprint_os(fp: dict) -> str:
    ua = str(fp.get("user_agent") or "").lower()
    if "windows" in ua:
        return "windows"
    if "mac os" in ua or "macintosh" in ua:
        return "macos"
    return "linux"


def _fingerprint_locale(fp: dict, country_code: str = "") -> str:
    accept = str(fp.get("accept_language") or fp.get("lang") or "")
    if accept:
        return accept.split(",")[0].split(";")[0].strip() or "en-US"
    if country_code:
        cc = country_code.upper()
        return {"TH": "th-TH", "JP": "ja-JP", "SG": "en-SG", "US": "en-US", "DE": "de-DE"}.get(cc, "en-US")
    return random.choice(_LOCALES)


def _fingerprint_screen(fp: dict) -> str:
    screen = str(fp.get("screen") or fp.get("screen_resolution") or "")
    if screen and re.match(r"^\d+x\d+$", screen):
        return screen
    return random.choice(["1280x720", "1366x768", "1440x900", "1536x864", "1920x1080"])


# ---------------- 引擎 ----------------

class BrowserEngine:
    """每账号一个 BrowserEngine 实例：一个全新 Camoufox 上下文。"""

    def __init__(self, *, proxy: str | None = None, fingerprint: dict | None = None,
                 event=None, debug_dir: str | None = None, otp_sink=None, email_timeout=None):
        self.proxy = proxy or None
        self.fp = fingerprint or {}
        self.event = event or (lambda msg: None)
        self.debug_dir = debug_dir
        self.otp_sink = otp_sink
        self.sms_state = "none"
        self.phone_number = ""
        self.email_timeout = email_timeout
        self._sms_executor = None
        self._email_challenge_at = None

    # ---------- 基础 ----------

    def _launch_kwargs(self) -> dict:
        fp = self.fp
        kwargs = dict(
            headless=True,
            humanize=True,               # 拟人化鼠标/输入
            block_webrtc=True,           # 防 WebRTC IP 泄漏
            disable_coop=True,           # 允许跨源 iframe（Turnstile 复选框）正常交互
        )
        if self.proxy:
            from app.services.runtime_proxy import browser_proxy
            kwargs["proxy"] = browser_proxy(self.proxy)
        os_name = _fingerprint_os(fp)
        kwargs["os"] = os_name
        # UA 由 camoufox/browserforge 按 os 自动生成（与本地指纹库同源），不另传
        locale = _fingerprint_locale(fp)
        kwargs["locale"] = locale
        # timezone/screen 由 camoufox 指纹生成按 os/locale 自动配套（不传硬约束，
        # 避免 browserforge 无解失败；每上下文仍独立随机，反关联性不变）
        self.event(f"指纹: os={os_name} locale={locale} proxy={'on' if self.proxy else 'direct'}")
        return kwargs

    async def _screenshot(self, browser_ctx, page, name: str) -> None:
        if not self.debug_dir:
            return
        try:
            import os
            os.makedirs(self.debug_dir, exist_ok=True)
            path = f"{self.debug_dir}/{name}_{int(time.time())}.png"
            await page.screenshot(path=path)
            # 截图已保存磁盘（供排障），不再往前台事件流打路径噪声
        except Exception as e:
            logger.warning("screenshot failed: %s", e)

    async def _human_type(self, page, locator, text: str) -> None:
        """逐字符随机间隔输入（拟人化）。"""
        await locator.click()
        for ch in text:
            await locator.type(ch)
            await asyncio.sleep(random.uniform(0.03, 0.12))
        await asyncio.sleep(random.uniform(0.15, 0.5))

    async def _click_first(self, page, selectors: list[str], timeout: float = 15.0) -> bool:
        """按序尝试定位并点击；全部失败抛 BrowserError(UNEXPECTED)。"""
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                await loc.wait_for(state="visible", timeout=timeout * 1000)
                await loc.click()
                return True
            except Exception:
                continue
        raise BrowserError("UNEXPECTED", f"找不到可点击元素: {selectors}")

    async def _wait_for_any(self, page, selectors: list[str], timeout: float = 15.0):
        """等待多个选择器中任意一个可见，返回该 locator。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for sel in selectors:
                loc = page.locator(sel).first
                try:
                    if await loc.is_visible():
                        return loc
                except Exception:
                    continue
            await asyncio.sleep(1.0)
        return None

    async def _visible_first(self, page, selectors):
        for selector in selectors:
            locator = page.locator(selector).first
            if await locator.is_visible():
                return locator
        return None

    async def _sms_call(self, callback):
        # A cancelled thread cannot be stopped while it is renting a number.
        # Finish that bounded request before the caller releases the activation.
        from concurrent.futures import ThreadPoolExecutor
        # The provider's reentrant verification lock must be acquired/released
        # on the same thread throughout rent, receive, confirm and cleanup.
        if self._sms_executor is None:
            self._sms_executor = ThreadPoolExecutor(max_workers=1,thread_name_prefix="sms-flow")
        task = asyncio.get_running_loop().run_in_executor(self._sms_executor,callback)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except Exception:
                pass
            raise

    def _close_sms_executor(self):
        if self._sms_executor is not None:
            self._sms_executor.shutdown(wait=False)
            self._sms_executor = None

    async def _dump_state(self, page, name: str) -> None:
        """保存页面文本快照（URL/标题/正文/输入框），便于无图环境排障。"""
        try:
            import os
            os.makedirs(self.debug_dir or "/app/data/register_debug", exist_ok=True)
            base = (self.debug_dir or "/app/data/register_debug")
            path = f"{base}/{name}_{int(time.time())}.txt"
            parsed = urlparse(page.url or "")
            url = f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"
            title = ""
            text = ""
            inputs = ""
            try:
                title = await page.title()
            except Exception:
                pass
            try:
                text = (await page.locator("body").inner_text(timeout=3000))[:1200]
            except Exception:
                pass
            try:
                inputs = str(await page.locator("input").evaluate_all(
                    "els => els.map(e => e.type + '|' + (e.name || '') + '|' + (e.autocomplete || ''))"))
            except Exception:
                pass
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"URL: {url}\nTITLE: {title}\nINPUTS: {inputs}\nTEXT:\n{text}\n")
                cookies=await page.context.cookies('https://chatgpt.com')
                f.write('COOKIE_NAMES: '+json.dumps([row.get('name') for row in cookies])+'\n')
            # 快照已保存磁盘（供排障），不再往前台事件流打路径噪声
        except Exception as e:
            logger.warning("dump_state failed: %s", e)

    async def _check_captcha(self, page, wait: float = 25.0) -> None:
        """检查 Turnstile 强验证：等待自动通过；仍存在则抛 CAPTCHA_REQUIRED。"""
        deadline = time.time() + wait
        while time.time() < deadline:
            frame = None
            try:
                for f in page.frames:
                    src = f.url or ""
                    if any(m in src for m in _CAPTCHA_IFRAME_MARKERS):
                        frame = f
                        break
            except Exception:
                pass
            if frame is None:
                return
            await asyncio.sleep(2.0)
        raise BrowserError("CAPTCHA_REQUIRED")

    async def _check_email_exists(self, page) -> None:
        try:
            text = (await page.locator("body").inner_text(timeout=3000)) or ""
        except Exception:
            return
        low = text.lower()
        if any(m in low for m in _EMAIL_EXISTS_MARKERS):
            raise BrowserError("EMAIL_EXISTS")

    # ---------- 收验证码 ----------

    async def _prepare_mailbox(self, mail_provider):
        prime = getattr(mail_provider, "prime", None)
        if not callable(prime):
            return
        self.event("检查邮箱收码来源，标记历史验证码")
        try:
            await asyncio.wait_for(asyncio.to_thread(prime), timeout=30)
        except Exception:
            raise BrowserError("EMAIL_OTP_REQUIRED", "邮箱收码来源预检查未完成，尚未发送新验证码；请检查收码服务") from None
        self.event("邮箱收码来源可用，历史验证码已排除")

    async def _check_login_error(self, page):
        alert = await self._visible_first(page, ('[role="alert"]', '[data-testid="error-message"]'))
        if alert:
            text = (await alert.inner_text()).lower()
            if re.search(r"(invalid|incorrect|expired|wrong).{0,30}code|code.{0,30}(invalid|incorrect|expired)|验证码.{0,8}(错误|无效|过期)", text):
                raise BrowserError("EMAIL_OTP_REJECTED", "上游拒绝了邮箱验证码，未取得登录会话；请核对本次邮件后重试")
            if any(marker in text for marker in ("account has been deactivated", "account is deactivated", "account has been suspended")):
                raise BrowserError("LOGIN_FAILED", "上游提示账号已停用，未继续授权")

    async def _wait_email_otp(self, page, mail_provider, email: str, timeout: float) -> str:
        """等待邮箱验证码输入框出现 → 从收码源取码 → 返回 code。"""
        if mail_provider is None:
            raise BrowserError("EMAIL_OTP_REQUIRED")
        timeout = self.email_timeout or timeout
        self.event("等待邮箱验证码输入页")
        box = await self._wait_for_any(page, _OTP_INPUT_MARKERS, timeout=timeout)
        if box is None:
            raise BrowserError("TIMEOUT", "等待验证码输入框超时")
        code = ""
        self.event("验证码输入页已出现，正在读取邮箱收码源")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                remaining=max(1,int(deadline-time.time()))
                code = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: mail_provider.wait_for_otp(email, timeout=remaining, issued_after=self._email_challenge_at))
            except Exception:
                code = ""
            if code:
                if self.otp_sink:
                    await self.otp_sink(str(code).strip())
                return str(code).strip()
            await asyncio.sleep(2.0)
        raise BrowserError("TIMEOUT", "等待邮箱验证码超时")

    async def _fill_otp(self, page, code: str) -> None:
        code = str(code).strip()
        boxes = page.locator('input[maxlength="1"]')
        try:
            count = await boxes.count()
        except Exception:
            count = 0
        if count >= 4:  # 分格输入
            for i, ch in enumerate(code):
                if i >= count:
                    break
                await boxes.nth(i).fill(ch)
                await asyncio.sleep(random.uniform(0.05, 0.15))
        else:
            loc = await self._wait_for_any(page, _OTP_INPUT_MARKERS, timeout=10)
            if loc is None:
                raise BrowserError("UNEXPECTED", "找不到验证码输入框")
            await self._human_type(page, loc, code)

    async def _handle_phone_verify(self, page, sms_controller) -> str:
        """Submit only when a phone challenge exists; OAuth confirms acceptance."""
        inp = await self._wait_for_any(page, _PHONE_INPUT_MARKERS, timeout=15)
        if inp is None:
            self.event("当前步骤未检测到手机验证页")
            return "none"
        self.sms_state = "pending"
        self.event("触发手机验证")
        if sms_controller is None:
            raise BrowserError("SMS_UNAVAILABLE")
        self.event("请求手机验证号码")
        phone = await self._sms_call(sms_controller.get_phone)
        if not phone:
            raise BrowserError("PHONE_FAILED", "接码平台未返回号码")
        self.phone_number = str(phone)
        await self._human_type(page, inp, str(phone))
        await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                       "button:has-text('Send code')", "button:has-text('发送')"])
        await self._check_captcha(page, wait=15)
        if await self._wait_for_any(page, _OTP_INPUT_MARKERS, timeout=20) is None:
            raise BrowserError("PHONE_FAILED", "手机号提交后未进入验证码页面，手机验证未通过")
        self.event("手机号码已提交，等待短信验证码")
        wait_seconds = int(getattr(sms_controller,"config",{}).get("sms_timeout",180))
        self.event(f"等待平台返回短信（最长 {wait_seconds} 秒）")
        code = await self._sms_call(lambda: sms_controller.get_code(timeout=wait_seconds))
        if not code:
            raise BrowserError("PHONE_FAILED", "未收到短信验证码")
        await self._fill_otp(page, str(code))
        await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                       "button:has-text('Verify')"])
        self.event("手机验证码已提交")
        self.sms_state = "submitted"
        return "submitted"

    # ---------- Token 提取 ----------

    async def _session_ready(self,page,email):
        cookies=await page.context.cookies('https://chatgpt.com')
        if web_session_cookie(cookies):return True
        try:
            response=await page.request.get('https://chatgpt.com/api/auth/session',timeout=10000)
            if not response.ok:return False
            data=await response.json()
        except Exception:return False
        if not isinstance(data,dict) or not data.get('accessToken'):return False
        actual=str((data.get('user') or {}).get('email') or '').strip().lower()
        if actual!=str(email).strip().lower():
            raise BrowserError('ACCOUNT_MISMATCH','会话接口返回的账号与任务邮箱不一致')
        self.event('会话接口已确认当前账号登录，不依赖单个 Cookie 名称')
        return True

    async def _extract_tokens(self, page, *, require_token: bool = True, authorize: bool = True,
                              email: str = "", password: str = "", mail_provider=None, sms_controller=None) -> dict:
        """从已登录上下文提取 session_token / access_token / id_token / refresh_token。"""
        result: dict = {}
        self.event("开始读取会话凭据")
        # 1. session cookie
        cookies = await page.context.cookies("https://chatgpt.com")
        result['session_token']=web_session_cookie(cookies)
        self.event("ST 会话凭据已取得" if result.get("session_token") else "ST 会话凭据尚未取得")
        # 2. /api/auth/session
        try:
            resp = await page.request.get("https://chatgpt.com/api/auth/session", timeout=20000)
            data = await resp.json()
            if data:
                result["access_token"] = data.get("accessToken") or ""
                result["id_token"] = data.get("idToken") or ""
                result["expires_at"] = data.get("expires") or ""
                user = data.get("user") or {}
                result["email"] = user.get("email") or ""
                result["name"] = user.get("name") or ""
        except Exception as e:
            logger.warning("auth/session fetch failed: %s", e)
        self.event("AT 访问凭据已取得" if result.get("access_token") else "AT 访问凭据尚未取得")
        if email and result.get("email", "").strip().lower() != email.strip().lower():
            raise BrowserError("ACCOUNT_MISMATCH", "网页登录会话不属于当前账号，凭据未保存")
        # 3. refresh_token：Codex OAuth（同浏览器上下文内完成，DNS/TLS 均走代理）
        if authorize and (result.get("session_token") or result.get("access_token")):
            self.event("开始 OAuth 授权，尝试获取 RT")
            try:
                oauth = await self._obtain_refresh_token(page, email=email or result.get("email", ""),
                    password=password, mail_provider=mail_provider, sms_controller=sms_controller)
                result.update(oauth)
                result["oauth_status"] = "completed"
                self.event("RT 已取得，等待写入账号库")
            except Exception as e:
                result["oauth_status"] = "pending"
                result["oauth_error_code"] = e.code if isinstance(e, BrowserError) else "OAUTH_PENDING"
                result["oauth_error"] = str(e) if isinstance(e, BrowserError) else "OAuth 请求未完成，请核对后继续授权"
                self.event(result["oauth_error"])
        result["sms_verified"] = self.sms_state
        result["phone"] = self.phone_number
        # 4. id_token claims
        claims = _decode_jwt_payload(result.get("id_token") or "")
        auth = claims.get("https://api.openai.com/auth") or {}
        result["account_id"] = (auth.get("chatgpt_account_id") or auth.get("account_id") or "").strip()
        result["chatgpt_account_id"] = (auth.get("chatgpt_account_id") or claims.get("chatgpt_account_id") or "").strip()
        result["organization_id"] = (claims.get("https://api.openai.com/profile") or {}).get("org_id") or claims.get("pod") or ""
        if require_token and not result.get("access_token"):
            raise BrowserError("UNEXPECTED", "未取得 access_token（登录可能未完成）")
        return result

    async def _oauth_code(self, page, callback, state, *, email, password, mail_provider, sms_controller):
        deadline = time.monotonic() + 300
        handled = set()
        unknown_since = None
        while time.monotonic() < deadline:
            url = callback.get("url") or page.url or ""
            parsed = urlparse(url)
            if parsed.hostname == "localhost":
                code = oauth_callback_code(url, state)
                if self.sms_state == "submitted":
                    self.sms_state = "done"
                    self.event("手机验证后已到达有效授权回调")
                    if sms_controller:
                        await self._sms_call(sms_controller.report_success)
                return code
            if parsed.scheme != "https" or parsed.hostname not in {"auth.openai.com", "chatgpt.com"}:
                raise BrowserError("OAUTH_PENDING", "OAuth 进入需要人工处理的登录页面")
            await self._check_captcha(page, wait=10)
            alert = await self._visible_first(page, ('[role="alert"]', '[data-testid="error-message"]'))
            if alert and (await alert.inner_text()).strip():
                raise BrowserError("OAUTH_REJECTED", "授权页面返回错误，当前步骤未通过")
            phone = await self._visible_first(page, _PHONE_INPUT_MARKERS)
            if phone:
                if self.sms_state not in {"submitted", "done"}:
                    await self._handle_phone_verify(page, sms_controller)
                unknown_since = None
                await asyncio.sleep(1)
                continue
            kind, locator = None, None
            for name, selectors in (
                ("email", _EMAIL_INPUT_MARKERS),
                ("password", ('input[type="password"]',)),
                ("email_otp", ('input[autocomplete="one-time-code"]', 'input[name="code"]', 'input[maxlength="1"]')),
            ):
                locator = await self._visible_first(page, selectors)
                if locator:
                    kind = name
                    break
            if kind == "email_otp" and self.sms_state == "submitted":
                # The SMS code was already submitted. Never feed email OTP into it.
                await asyncio.sleep(1)
                continue
            key = (parsed.path, kind)
            if kind and key not in handled:
                handled.add(key)
                unknown_since = None
                if kind == "email":
                    self.event("OAuth 要求确认登录邮箱")
                    await locator.fill(email)
                    self._email_challenge_at = time.time()
                elif kind == "password":
                    if not password:
                        raise BrowserError("OAUTH_PENDING", "OAuth 要求密码，当前账号未保存可用密码")
                    self.event("OAuth 要求密码登录")
                    await locator.fill(password)
                else:
                    self.event("OAuth 要求邮箱验证")
                    code = await self._wait_email_otp(page, mail_provider, email, timeout=120)
                    await self._fill_otp(page, code)
                await self._click_first(page, ['button[type="submit"]'])
                await asyncio.sleep(1)
                continue
            if "consent" in parsed.path and (parsed.path, "consent") not in handled:
                consent = await self._visible_first(page, (
                    'button[name="intent"][value="authorize"]', "button:has-text('Allow')",
                    "button:has-text('Authorize')", "button:has-text('Continue')",
                    "button:has-text('允许')", "button:has-text('授权')", "button:has-text('继续')"))
                if consent:
                    handled.add((parsed.path, "consent"))
                    self.event("提交 OAuth 授权确认")
                    await consent.click()
                    unknown_since = None
                    await asyncio.sleep(1)
                    continue
            unknown_since = unknown_since or time.monotonic()
            if time.monotonic() - unknown_since > 20:
                raise BrowserError("OAUTH_PENDING", "OAuth 尚未返回授权回调，当前页面需人工核对")
            await asyncio.sleep(1)
        raise BrowserError("OAUTH_PENDING", "OAuth 授权等待超时，账号保留待授权")

    async def _obtain_refresh_token(self, page, *, email: str = "", password: str = "",
                                     mail_provider=None, sms_controller=None) -> dict:
        """Complete one PKCE transaction and retain its coherent OAuth bundle."""
        verifier, challenge = _pkce_pair()
        state = _b64url_no_pad(secrets.token_bytes(24))
        params = {
            "client_id": CODEX_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": CODEX_REDIRECT_URI,
            "scope": CODEX_SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
        }
        auth_url = f"https://auth.openai.com/oauth/authorize?{urlencode(params)}"
        callback = {}
        async def receive(route):
            callback["url"] = route.request.url
            await route.fulfill(status=200, content_type="text/plain", body="Authorization response received.")
        pattern = CODEX_REDIRECT_URI + "?*"
        await page.route(pattern, receive)
        try:
            self.event("打开 OAuth 授权入口（最长等待 45 秒）")
            try:
                await page.goto(auth_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                if not callback and not (page.url or "").startswith("https://auth.openai.com/"):
                    raise BrowserError("OAUTH_PENDING", "OAuth 授权页面未成功打开")
            self.event("OAuth 页面已响应，检查登录、手机验证及授权确认步骤")
            code = await self._oauth_code(page, callback, state, email=email, password=password,
                mail_provider=mail_provider, sms_controller=sms_controller)
            self.event("OAuth 回调校验通过，正在交换凭据")
            resp = await page.request.post(
                "https://auth.openai.com/oauth/token",
                form={
                    "grant_type": "authorization_code",
                    "client_id": CODEX_CLIENT_ID,
                    "code": code,
                    "redirect_uri": CODEX_REDIRECT_URI,
                    "code_verifier": verifier,
                },
                timeout=30000,
            )
            if not resp.ok:
                raise BrowserError("OAUTH_REJECTED", "OAuth 凭据交换未成功，原凭据未覆盖")
            data = await resp.json()
            self.event("凭据交换接口已响应，校验 AT、RT、ID 和账号归属")
            if not isinstance(data, dict) or any(not isinstance(data.get(key), str) or not data[key].strip()
                                                 for key in ("access_token", "refresh_token", "id_token")):
                raise BrowserError("OAUTH_TOKEN_MISSING")
            claims = _decode_jwt_payload(data["id_token"])
            audience = claims.get("aud")
            audiences = audience if isinstance(audience, list) else [audience]
            # These claims come directly from the fixed HTTPS token endpoint in
            # this PKCE transaction, never from an uploaded token or page text.
            if (not email or claims.get("email", "").strip().lower() != email.strip().lower()
                or CODEX_CLIENT_ID not in audiences or claims.get("iss", "").rstrip("/") != "https://auth.openai.com"
                or not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= time.time()):
                raise BrowserError("ACCOUNT_MISMATCH", "OAuth 返回的账号或凭据归属不匹配，结果未保存")
            auth = claims.get("https://api.openai.com/auth") or {}
            return {"oauth_access_token": data["access_token"], "refresh_token": data["refresh_token"],
                    "id_token": data["id_token"], "oauth_account_id": auth.get("chatgpt_account_id") or ""}
        finally:
            await page.unroute(pattern, receive)

    # ---------- 注册 ----------

    async def _enter_auth(self, page, email: str, *, screen_hint: str) -> None:
        """经 chatgpt.com NextAuth 入口进入 auth.openai.com 授权页（与协议版同源）。

        POST /api/auth/csrf → POST /api/auth/signin/openai → goto 返回的 authorize URL。
        """
        self.event("请求登录入口的安全校验参数（最长等待 20 秒）")
        csrf = ""
        for _csrf_attempt in range(3):
            try:
                resp = await page.request.get("https://chatgpt.com/api/auth/csrf", timeout=20000)
                csrf = ((await resp.json()) or {}).get("csrfToken") or ""
            except Exception:
                csrf = ""
            if csrf:
                break
            await asyncio.sleep(2.0 + _csrf_attempt)
        if not csrf:
            try:
                csrf = await page.locator('input[name="csrfToken"]').first.get_attribute("value")
            except Exception:
                csrf = ""
        if not csrf:
            raise BrowserError("UNEXPECTED", "未取得 NextAuth csrfToken")
        self.event("安全校验参数已取得，请求登录授权地址")
        signin_url = ("https://chatgpt.com/api/auth/signin/openai?prompt=login"
                      f"&screen_hint={screen_hint}&ext-oai-did={_b64url_no_pad(secrets.token_bytes(16))}"
                      f"&auth_session_logging_id={secrets.token_hex(16)}"
                      "&ext-passkey-client-capabilities=1111")
        auth_url = ""
        last_signin_error = ""
        for _signin_attempt in range(3):
            try:
                resp = await page.request.post(
                    signin_url,
                    form={"csrfToken": csrf, "callbackUrl": "https://chatgpt.com/", "json": "true"},
                    timeout=30000,
                )
                auth_url = ((await resp.json()) or {}).get("url") or ""
            except Exception as e:
                last_signin_error = str(e)
                auth_url = ""
            if auth_url:
                break
            await asyncio.sleep(2.0 + _signin_attempt)
        if not auth_url:
            raise BrowserError("UNEXPECTED",
                               f"signin/openai 失败: {last_signin_error or '未返回授权地址'}") from None
        self.event("授权地址已取得，打开登录表单（最长等待 60 秒）")
        # 导航到授权页；NS_BINDING_ABORTED / frame detached 等是页面自身重定向
        # 或代理连接抖动导致的瞬时竞态，同一 URL 重试两次（非策略切换）
        _transient = ("NS_BINDING_ABORTED", "frame was detached", "socket hang up",
                      "NS_ERROR_", "net::ERR_", "Target page, context or browser has been closed")
        for _attempt in range(3):
            try:
                await page.goto(auth_url, wait_until="commit", timeout=60000)
                break
            except Exception as e:
                text = str(e)
                if not any(token in text for token in _transient) or _attempt == 2:
                    raise BrowserError("UNEXPECTED", f"授权页导航异常: {e}") from e
                await asyncio.sleep(3.0 + _attempt * 2.0)
        await asyncio.sleep(random.uniform(1.5, 3.0))
        await self._check_captcha(page, wait=30)
        self.event("登录授权页面已打开")

    async def _open_home(self, page):
        self.event("打开 ChatGPT 首页，等待服务器响应（最长 60 秒）")
        started = time.monotonic()
        navigation = asyncio.create_task(page.goto("https://chatgpt.com/", wait_until="commit", timeout=60000))
        try:
            while not navigation.done():
                done, _ = await asyncio.wait({navigation}, timeout=10)
                if not done:
                    self.event(f"首页仍在等待响应，已等待 {int(time.monotonic()-started)} 秒")
            response = await navigation
            if response is not None and response.status >= 400:
                raise BrowserError("HOME_UNAVAILABLE", f"ChatGPT 首页返回 HTTP {response.status}，尚未进入登录或 OAuth")
            self.event("首页已响应，继续请求登录入口")
        except BrowserError:
            raise
        except Exception as exc:
            # 瞬时连接抖动：整体重试一次后再判失败
            if not getattr(self, "_home_retried", False):
                self._home_retried = True
                self.event("首页连接未完成，3 秒后重试")
                await asyncio.sleep(3.0)
                navigation2 = asyncio.create_task(page.goto("https://chatgpt.com/", wait_until="commit", timeout=60000))
                try:
                    response = await navigation2
                except Exception as retry_exc:
                    raise BrowserError("HOME_UNAVAILABLE", "ChatGPT 首页连接未完成，尚未进入登录、手机验证或 OAuth；请检查服务器到上游的连接") from retry_exc
                finally:
                    if not navigation2.done():
                        navigation2.cancel()
                        await asyncio.gather(navigation2, return_exceptions=True)
                if response is not None and response.status >= 400:
                    raise BrowserError("HOME_UNAVAILABLE", f"ChatGPT 首页返回 HTTP {response.status}，尚未进入登录或 OAuth")
                self.event("首页已响应，继续请求登录入口")
            else:
                raise BrowserError("HOME_UNAVAILABLE", "ChatGPT 首页连接未完成，尚未进入登录、手机验证或 OAuth；请检查服务器到上游的连接") from exc
        finally:
            if not navigation.done():
                navigation.cancel()
                await asyncio.gather(navigation, return_exceptions=True)

    async def register(self, email: str, password: str, mail_provider, sms_controller=None,
                       *, timeout: float = 600, authorize: bool = True) -> dict:
        """浏览器注册新账号，返回 token 字典。失败抛 BrowserError。"""
        self.event("开始浏览器注册")
        await self._prepare_mailbox(mail_provider)
        async with AsyncCamoufox(**self._launch_kwargs()) as browser:
            page = await browser.new_page()
            try:
                self.event("浏览器已启动，打开注册入口")
                await self._open_home(page)
                await asyncio.sleep(random.uniform(1.0, 2.0))
                await self._enter_auth(page, email, screen_hint="signup")
                self.event("注册入口已打开，定位邮箱输入框")

                # 注册页邮箱输入（auth.openai.com 标准表单）
                email_input = await self._wait_for_any(page, _EMAIL_INPUT_MARKERS, timeout=25)
                if email_input is None:
                    await self._dump_state(page, "register_email_missing")
                    raise BrowserError("UNEXPECTED", "找不到邮箱输入框")
                await self._human_type(page, email_input, email)
                self.event("邮箱已填写，提交注册请求")
                await self._check_captcha(page, wait=20)
                self._email_challenge_at = time.time()
                await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                               "button:has-text('继续')"])

                # 邮箱已存在检测（已有账号会出密码登录而非注册）
                await self._check_email_exists(page)

                # OpenAI 注册顺序：邮箱 → 验证码 → 密码
                # 1) 邮箱验证码（/email-verification，先发码再设密码）
                code = await self._wait_email_otp(page, mail_provider, email, timeout=180)
                self.event("已收到邮箱验证码")
                await self._fill_otp(page, code)
                self.event("邮箱验证码已填写，提交验证")
                await self._check_captcha(page, wait=20)
                await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                               "button:has-text('验证')"])

                # 年龄/姓名页（/about-you，新账号必填；react-aria label 拦截点击，用 fill）
                age_input = await self._wait_for_any(page, ['input[name="age"]'], timeout=15)
                if age_input is not None:
                    self.event("进入资料页面，填写资料")
                    name_input = await self._wait_for_any(page, ['input[name="name"]'], timeout=10)
                    if name_input is not None:
                        await name_input.fill(random.choice(_FULL_NAMES))
                        await asyncio.sleep(random.uniform(0.2, 0.5))
                    await age_input.fill(str(random.randint(21, 40)))
                    await asyncio.sleep(random.uniform(0.2, 0.5))
                    clicked = await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')"])
                    self.event("资料提交按钮已点击" if clicked else "未找到资料提交按钮")

                # 2) 密码表单（可选：OpenAI 可能免密注册，出现才填）
                password_set = False
                pwd_input = await self._wait_for_any(page, ['input[type="password"]'], timeout=15)
                if pwd_input is not None:
                    self.event("出现密码设置页面")
                    await self._human_type(page, pwd_input, password)
                    password_set = True
                    await self._check_captcha(page, wait=20)
                    clicked = await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                                   "button:has-text('创建')", "button:has-text('Sign up')"])
                    self.event("密码提交按钮已点击" if clicked else "未找到密码提交按钮")
                else:
                    self.event("未出现密码步骤（免密注册），继续")
                tokens_password_set = password_set

                # A registration challenge is separate from a later OAuth challenge.
                self.event("检查是否出现手机验证步骤")
                await self._handle_phone_verify(page, sms_controller)

                # Do not invent an account result when no authenticated session exists.
                deadline = time.time() + 120
                self.event("等待登录会话建立")
                got_session = False
                dismissed_welcome = False
                while time.time() < deadline:
                    # A new account lands on a welcome overlay ("You're all set"
                    # + Continue).  While it is open /api/auth/session is not
                    # ready yet, which used to look like "注册后未取得会话" even
                    # though the account had been created successfully.
                    if not dismissed_welcome:
                        try:
                            if await self._click_first(page, [
                                "button:has-text('Continue')",
                                "button:has-text('继续')",
                                "button:has-text('Get started')",
                            ], timeout=2.0):
                                dismissed_welcome = True
                                self.event("已关闭新账号欢迎弹窗，继续检测会话")
                                await asyncio.sleep(1.5)
                        except Exception:
                            pass
                    try:
                        if await self._session_ready(page,email):
                            got_session = True
                            self.event("已检测到登录会话")
                            break
                    except Exception:
                        pass
                    await self._check_captcha(page, wait=10)
                    await asyncio.sleep(2.0)
                if not got_session:
                    await self._dump_state(page, "register_no_session")
                    raise BrowserError("TIMEOUT", "注册后未取得会话")

                tokens = await self._extract_tokens(page, require_token=True, authorize=authorize, email=email,
                    password=password if tokens_password_set else "", mail_provider=mail_provider,
                    sms_controller=sms_controller)
                tokens["email"] = email
                tokens["password"] = password
                tokens["password_set"] = tokens_password_set
                sms_state = tokens["sms_verified"]
                sms_label = {"none":"本次未检测到手机验证", "pending":"手机验证待处理", "submitted":"手机验证码已提交待确认", "done":"手机验证后授权回调已确认"}.get(sms_state,sms_state)
                self.event(f"账号会话已取得（密码步骤: {'有' if tokens_password_set else '未出现'}；{sms_label}）")
                return tokens
            except BrowserError:
                await self._screenshot(browser, page, "register_fail")
                await self._dump_state(page, "register_fail")
                raise
            except Exception as e:
                await self._screenshot(browser, page, "register_error")
                await self._dump_state(page, "register_error")
                raise BrowserError("UNEXPECTED", f"注册异常: {e}") from e
            finally:
                if sms_controller:
                    await self._sms_call(sms_controller.cleanup)
                self._close_sms_executor()

    # ---------- 登录（401 修复 / 加队复用） ----------

    async def login(self, email: str, password: str, mail_provider=None, sms_controller=None,
                    *, timeout: float = 420, authorize: bool = False) -> dict:
        """浏览器登录已有账号，返回 token 字典。"""
        self.event("启动浏览器，登录已有账号")
        await self._prepare_mailbox(mail_provider)
        async with AsyncCamoufox(**self._launch_kwargs()) as browser:
            page = await browser.new_page()
            try:
                self.event("浏览器已启动")
                await self._open_home(page)
                await asyncio.sleep(random.uniform(1.0, 2.0))
                await self._enter_auth(page, email, screen_hint="login_or_signup")
                self.event("定位登录邮箱输入框（最长等待 25 秒）")
                email_input = await self._wait_for_any(page, _EMAIL_INPUT_MARKERS, timeout=25)
                if email_input is None:
                    await self._dump_state(page, "login_email_missing")
                    raise BrowserError("UNEXPECTED", "找不到邮箱输入框")
                await self._human_type(page, email_input, email)
                self.event("登录邮箱已填写，提交登录请求")
                self._email_challenge_at = time.time()
                await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                               "button:has-text('继续')"])
                pwd_input = await self._wait_for_any(page, ['input[type="password"]'], timeout=12)
                if pwd_input is not None:
                    if not password:
                        raise BrowserError("LOGIN_FAILED", "上游要求密码，但当前账号未保存可用密码；未提交空密码")
                    self.event("登录要求密码，填写并提交")
                    await self._human_type(page, pwd_input, password)
                    await self._click_first(page, ['button[type="submit"]', "button:has-text('Continue')",
                                                   "button:has-text('Log in')", "button:has-text('登录')"])
                else:
                    self.event("未出现密码步骤，继续检查登录会话及验证要求")

                self.event("登录表单已提交，等待会话并检查邮箱及手机验证要求")
                deadline = time.monotonic() + 150
                got_session = False
                email_submitted = False
                wait_started = time.monotonic()
                next_progress = wait_started + 10
                while time.monotonic() < deadline:
                    if await self._session_ready(page,email):
                        got_session = True
                        self.event("登录会话已建立")
                        break
                    await self._check_captcha(page, wait=10)
                    await self._check_login_error(page)
                    if await self._visible_first(page, _PHONE_INPUT_MARKERS):
                        if self.sms_state != "submitted":
                            await self._handle_phone_verify(page, sms_controller)
                    elif not email_submitted and self.sms_state != "submitted" and await self._visible_first(page, _OTP_INPUT_MARKERS):
                        code = await self._wait_email_otp(page, mail_provider, email, timeout=120)
                        self.event("已收到登录邮箱验证码，填写并提交验证")
                        await self._fill_otp(page, code)
                        self.event("邮箱验证码已填写，提交验证表单")
                        await self._click_first(page, ['button[type="submit"]'])
                        email_submitted = True
                        self.event("邮箱验证码已提交，等待登录回调")
                    if time.monotonic() >= next_progress:
                        # 打印当前页面 URL 和 session 接口返回状态，方便判断卡在哪一步
                        try:
                            cur_url = str(page.url or "").split("?")[0]
                            # 快速探测 session 接口（3 秒超时）
                            try:
                                sr = await page.request.get(
                                    "https://chatgpt.com/api/auth/session", timeout=3000)
                                sess_hint = f"session={sr.status}"
                                if sr.status == 200:
                                    try:
                                        sd = await sr.json()
                                        sess_hint = "session=200 at=" + ("yes" if sd.get("accessToken") else "no")
                                    except Exception:
                                        pass
                            except Exception as _se:
                                sess_hint = f"session=timeout({type(_se).__name__})"
                        except Exception:
                            cur_url, sess_hint = "unknown", "session=unknown"
                        self.event(
                            f"等待登录回调，已等待 {int(time.monotonic()-wait_started)} 秒 "
                            f"| url={cur_url} | {sess_hint}"
                        )
                        next_progress = time.monotonic() + 10
                    await asyncio.sleep(1)
                if not got_session:
                    # 在放弃前打一次页面状态快照，方便排查
                    try:
                        cur_url = str(page.url or "")
                        self.event(f"登录超时，最后页面: {cur_url.split('?')[0]}")
                    except Exception:
                        pass
                    raise BrowserError("LOGIN_FAILED", "登录后未取得会话（150 秒内 session 接口未返回 accessToken）")

                tokens = await self._extract_tokens(page, authorize=authorize, email=email, password=password,
                    mail_provider=mail_provider, sms_controller=sms_controller)
                tokens["email"] = email
                tokens["password"] = password
                self.event("登录成功")
                return tokens
            except BrowserError:
                await self._screenshot(browser, page, "login_fail")
                await self._dump_state(page, "login_fail")
                raise
            except Exception as e:
                await self._screenshot(browser, page, "login_error")
                raise BrowserError("UNEXPECTED", f"登录异常: {e}") from e
            finally:
                if sms_controller:
                    await self._sms_call(sms_controller.cleanup)
                self._close_sms_executor()

    # ---------- 兼容旧入口：补授权，按 OAuth 的实际要求处理手机 ----------

    async def add_phone(self, email: str, password: str, mail_provider, sms_controller,
                        *, timeout: float = 420) -> dict:
        """Return the authorization result, never a phone-only success."""
        self.event("开始补授权 / 获取 RT")
        return await asyncio.wait_for(self.login(email, password, mail_provider, sms_controller,
                                                timeout=timeout, authorize=True), timeout=timeout)

    # ---------- 加入工作区（M3，独立功能使用） ----------

    async def accept_team_invite(self, invite_url: str, *, timeout: float = 300) -> dict:
        """用已登录上下文接受团队邀请并切到该工作区，返回 workspace 信息。"""
        self.event(f"接受团队邀请: {invite_url}")
        async with AsyncCamoufox(**self._launch_kwargs()) as browser:
            page = await browser.new_page()
            try:
                await page.goto(invite_url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(2.0)
                await self._check_captcha(page, wait=20)
                # 若落到登录页则说明会话失效（调用方应先 401 修复）
                if await page.locator('input[type="email"]').count() and "chatgpt.com" not in page.url:
                    raise BrowserError("LOGIN_FAILED", "接受邀请时需要登录")
                await self._click_first(page, ["button:has-text('Accept')", "button:has-text('接受')",
                                               "button:has-text('Join')", "button:has-text('加入')"])
                await asyncio.sleep(3.0)
                await self._check_captcha(page, wait=20)
                tokens = await self._extract_tokens(page)
                return tokens
            except BrowserError:
                await self._screenshot(browser, page, "invite_fail")
                raise
            except Exception as e:
                await self._screenshot(browser, page, "invite_error")
                raise BrowserError("UNEXPECTED", f"接受邀请异常: {e}") from e
