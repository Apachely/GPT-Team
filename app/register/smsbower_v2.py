"""SMSBower 接码服务客户端（兼容 Hero-SMS 调用接口）."""
from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests as _std_requests
_requests = _std_requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://smsbower.page/stubs/handler_api.php"

STATUS_READY = 1
STATUS_CANCEL = 8
STATUS_RESEND = 3
STATUS_FINISH = 6

POLL_INTERVAL_SEC = 3.0
PROVIDER_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "smsbower_provider_state.json"
_LAST_NUMBER_META: dict[str, str] = {}

def _build_http_session(proxy: str = "") -> _std_requests.Session:
    session = _std_requests.Session()
    try:
        session.trust_env = False
    except Exception:
        pass
    normalized = str(proxy or "").strip()
    if normalized.startswith("socks5://"):
        normalized = "socks5h://" + normalized[len("socks5://") :]
    try:
        if normalized:
            session.proxies = {"http": normalized, "https": normalized}
        else:
            session.proxies = {"http": "", "https": ""}
    except Exception:
        pass
    return session


_HTTP_SESSION = _build_http_session()

class SmsBowerError(RuntimeError):
    pass


def set_proxy(proxy: str = "") -> None:
    global _HTTP_SESSION
    old_session = _HTTP_SESSION
    _HTTP_SESSION = _build_http_session(proxy)
    try:
        old_session.close()
    except Exception:
        pass


def _provider_key(service_code: str, country_id: int) -> str:
    return f"{service_code}:{country_id}"


def _load_provider_state() -> dict[str, Any]:
    try:
        if PROVIDER_STATE_PATH.exists():
            data = json.loads(PROVIDER_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_provider_state(state: dict[str, Any]) -> None:
    PROVIDER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROVIDER_STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_preferred_provider(service_code: str, country_id: int) -> str:
    state = _load_provider_state()
    value = state.get(_provider_key(service_code, country_id))
    return str(value or "").strip()


def remember_successful_provider(service_code: str, country_id: int, provider_id: str) -> None:
    provider = str(provider_id or "").strip()
    if not provider:
        return
    state = _load_provider_state()
    state[_provider_key(service_code, country_id)] = provider
    _save_provider_state(state)


def get_last_number_meta() -> dict[str, str]:
    return dict(_LAST_NUMBER_META)


def get_balance(base_url: str, api_key: str) -> float:
    """Query the SMS platform balance (ACCESS_BALANCE); 0.0 when unavailable."""
    if not api_key:
        return 0.0
    try:
        ok, code, data = _request(base_url, api_key, "getBalance")
        text = str(code if ok else "").strip()
        if not text.startswith("ACCESS_BALANCE:"):
            text = str(data or "").strip()
        if text.startswith("ACCESS_BALANCE:"):
            return float(text.split(":", 1)[1])
    except Exception:
        pass
    return 0.0


def normalize_base_url(base_url: str) -> str:
    raw = str(base_url or "").strip()
    if not raw:
        return DEFAULT_BASE_URL

    parsed = urlsplit(raw)
    host = (parsed.netloc or parsed.path).lower().strip("/")
    path = parsed.path if parsed.netloc else ""

    if host in {"smsbower.page", "www.smsbower.page", "smsbower.online", "www.smsbower.online", "smsbower.org", "www.smsbower.org"}:
        normalized_path = path.rstrip("/")
        if normalized_path in {"", "/api", "/stubs", "/en/api", "/cn/api"}:
            return DEFAULT_BASE_URL

    return raw


def _request(
    base_url: str,
    api_key: str,
    action: str,
    params: Optional[dict] = None,
    timeout: int = 25,
) -> tuple[bool, str, Any]:
    if not api_key:
        return False, "NO_KEY", None

    query = {"action": action, "api_key": api_key}
    if params:
        for k, v in params.items():
            if v is not None and str(v).strip():
                query[k] = v

    try:
        resp = _http_get(normalize_base_url(base_url), query, timeout)
    except Exception as e:
        return False, f"REQUEST_ERROR:{e}", None

    code = resp.status_code
    text = resp.text.strip()
    try:
        data = resp.json()
    except Exception:
        data = None

    if not (200 <= code < 300):
        return False, text or f"HTTP {code}", data
    return True, text, data


def _http_get(url: str, query: dict[str, Any], timeout: int):
    return _HTTP_SESSION.get(url, params=query, timeout=timeout)


def set_status(base_url: str, api_key: str, activation_id: str, status: int) -> str:
    if not activation_id:
        return ""
    _, text, _ = _request(base_url, api_key, "setStatus", {"id": activation_id, "status": status}, timeout=20)
    return str(text or "")


def get_price(
    service_code: str,
    country_id: int,
    base_url: str,
    api_key: str,
) -> tuple[float, int, str]:
    ok, text, data = _request(
        base_url,
        api_key,
        "getPrices",
        {"service": service_code, "country": country_id},
        timeout=20,
    )
    if not ok:
        return -1.0, 0, str(text or "getPrices failed")

    if isinstance(data, dict):
        country_data = data.get(str(country_id)) or data.get(country_id) or {}
        if isinstance(country_data, dict):
            service_data = country_data.get(service_code) or {}
            if isinstance(service_data, dict):
                try:
                    cost = float(service_data.get("cost") or -1)
                except Exception:
                    cost = -1.0
                try:
                    count = int(service_data.get("count") or 0)
                except Exception:
                    count = 0
                if cost >= 0:
                    return cost, count, ""

    return -1.0, 0, str(text or "无法解析价格")


def get_prices_v3(
    service_code: str,
    country_id: int,
    base_url: str,
    api_key: str,
) -> tuple[dict[str, dict[str, Any]], str]:
    ok, text, data = _request(
        base_url,
        api_key,
        "getPricesV3",
        {"service": service_code, "country": country_id},
        timeout=20,
    )
    if not ok:
        return {}, str(text or "getPricesV3 failed")

    if isinstance(data, dict):
        country_data = data.get(str(country_id)) or data.get(country_id) or {}
        if isinstance(country_data, dict):
            service_data = country_data.get(service_code) or {}
            if isinstance(service_data, dict):
                return service_data, ""

    return {}, str(text or "无法解析 pricesV3")


def get_cheapest_provider(
    service_code: str,
    country_id: int,
    base_url: str,
    api_key: str,
) -> tuple[str, float, int, str]:
    providers, err = get_prices_v3(service_code, country_id, base_url, api_key)
    if not providers:
        return "", -1.0, 0, err or "no providers"

    best_provider_id = ""
    best_price = -1.0
    best_count = 0

    for provider_id, payload in providers.items():
        if not isinstance(payload, dict):
            continue
        try:
            price = float(payload.get("price") or -1)
        except Exception:
            price = -1.0
        try:
            count = int(payload.get("count") or 0)
        except Exception:
            count = 0
        if price < 0 or count <= 0:
            continue
        if best_price < 0 or price < best_price:
            best_provider_id = str(payload.get("provider_id") or provider_id)
            best_price = price
            best_count = count

    if not best_provider_id:
        return "", -1.0, 0, "no available provider"
    return best_provider_id, best_price, best_count, ""


def get_affordable_providers(
    service_code: str,
    country_id: int,
    base_url: str,
    api_key: str,
    price_limit: float,
) -> tuple[list[dict[str, Any]], str]:
    providers, err = get_prices_v3(service_code, country_id, base_url, api_key)
    if not providers:
        return [], err or "no providers"

    candidates: list[dict[str, Any]] = []
    for provider_id, payload in providers.items():
        if not isinstance(payload, dict):
            continue
        try:
            price = float(payload.get("price") or -1)
        except Exception:
            price = -1.0
        try:
            count = int(payload.get("count") or 0)
        except Exception:
            count = 0
        if price < 0 or count <= 0:
            continue
        if price_limit > 0 and price > price_limit:
            continue
        candidates.append(
            {
                "provider_id": str(payload.get("provider_id") or provider_id),
                "price": price,
                "count": count,
            }
        )

    candidates.sort(key=lambda item: (float(item["price"]), -int(item["count"])))
    return candidates, ""


def get_number(
    service_code: str,
    country_id: int,
    base_url: str,
    api_key: str,
    max_price: float = 10.0,
    choose_cheapest: bool = False,
    provider_ids: str = "",
    min_price: float = 0.0,
    fix_price: float = 0.0,
    preferred_price_limit: float = 0.008,
    prefer_last_success_provider: bool = False,
    log: Callable[[str], None] = logger.info,
) -> tuple[str, str, str]:
    global _LAST_NUMBER_META
    _LAST_NUMBER_META = {}

    effective_price = max_price
    effective_provider_ids = str(provider_ids or "").strip()
    selected_provider_id = ""
    selected_provider_price = ""

    if choose_cheapest:
        provider_id, cost, count, err = get_cheapest_provider(service_code, country_id, base_url, api_key)
        if cost > 0 and provider_id:
            effective_price = cost
            effective_provider_ids = provider_id
            selected_provider_id = provider_id
            selected_provider_price = str(cost)
            log(
                f"[smsbower] 使用当前最低价 provider: "
                f"service={service_code} country={country_id} provider_id={provider_id} cost={cost} count={count}"
            )
        else:
            log(f"[smsbower] 获取最低价失败，回退到 max_price={max_price}: {err}")
    elif not effective_provider_ids:
        candidates, err = get_affordable_providers(
            service_code=service_code,
            country_id=country_id,
            base_url=base_url,
            api_key=api_key,
            price_limit=preferred_price_limit,
        )
        if candidates:
            preferred_candidate = None
            if prefer_last_success_provider:
                preferred_provider = get_preferred_provider(service_code, country_id)
                preferred_candidate = next(
                    (item for item in candidates if str(item["provider_id"]) == preferred_provider),
                    None,
                )
            selected = preferred_candidate or random.choice(candidates)
            selected_provider_id = str(selected["provider_id"])
            selected_provider_price = str(selected["price"])
            effective_provider_ids = selected_provider_id
            effective_price = max(effective_price, float(selected["price"]))
            if preferred_candidate:
                log(
                    f"[smsbower] 复用上次成功 provider: "
                    f"service={service_code} country={country_id} provider_id={selected_provider_id} "
                    f"price={selected['price']} count={selected['count']}"
                )
            else:
                log(
                    f"[smsbower] 在 <= {preferred_price_limit} 的 provider 中随机选择: "
                    f"service={service_code} country={country_id} provider_id={selected_provider_id} "
                    f"price={selected['price']} count={selected['count']} candidates={len(candidates)}"
                )
        elif err:
            log(f"[smsbower] 获取低价 provider 失败，回退默认取号: {err}")

    ok, text, data = _request(
        base_url,
        api_key,
        "getNumberV2",
        {
            "service": service_code,
            "country": country_id,
            "maxPrice": effective_price,
            "providerIds": effective_provider_ids,
            "minPrice": min_price if min_price > 0 else None,
            "fixPrice": fix_price if fix_price > 0 else None,
        },
        timeout=30,
    )

    if not ok:
        return "", "", str(text or "getNumber failed")

    line = str(text or "").strip()
    if line.upper().startswith("ACCESS_NUMBER:"):
        parts = line.split(":", 2)
        if len(parts) >= 3:
            activation_id = parts[1].strip()
            phone = parts[2].strip()
            _LAST_NUMBER_META = {
                "provider_id": selected_provider_id,
                "provider_price": selected_provider_price,
                "service_code": str(service_code),
                "country_id": str(country_id),
            }
            return activation_id, phone, ""

    if isinstance(data, dict):
        activation_id = str(data.get("activationId") or data.get("id") or "")
        phone = str(data.get("phoneNumber") or data.get("phone") or "")
        if not selected_provider_id:
            selected_provider_id = str(data.get("providerId") or data.get("provider_id") or "")
        if not selected_provider_price:
            selected_provider_price = str(data.get("price") or data.get("cost") or "")
        if activation_id and phone:
            _LAST_NUMBER_META = {
                "provider_id": selected_provider_id,
                "provider_price": selected_provider_price,
                "service_code": str(service_code),
                "country_id": str(country_id),
            }
            return activation_id, phone, ""

    return "", "", line or "无法解析号码"


class SmsActivation:
    def __init__(
        self,
        activation_id: str,
        phone: str,
        country_id: int,
        base_url: str,
        api_key: str,
        service_code: str = "",
        provider_id: str = "",
        used_codes: Optional[set[str]] = None,
        log: Callable[[str], None] = logger.info,
    ):
        self.activation_id = activation_id
        self.phone = phone
        self.country_id = country_id
        self.base_url = base_url
        self.api_key = api_key
        self.service_code = str(service_code or "").strip()
        self.provider_id = str(provider_id or "").strip()
        self.log = log
        self.used_codes: set[str] = set(used_codes or set())
        self.last_seen_code: str = ""

    def wait_code(
        self,
        timeout_sec: int = 300,
        label: str = "",
        max_resends: int = 3,
        resend_interval_sec: int = 30,
    ) -> str:
        start = time.time()
        last_resend = start
        resend_count = 0

        while time.time() - start < timeout_sec:
            ok, text, data = _request(
                self.base_url,
                self.api_key,
                "getStatus",
                {"id": self.activation_id},
                timeout=20,
            )
            if not ok:
                time.sleep(POLL_INTERVAL_SEC)
                continue

            line = str(text or "").strip()
            code = ""
            if line.upper().startswith("STATUS_OK:"):
                code = line.split(":", 1)[1].strip()
            elif isinstance(data, dict):
                code = str(data.get("code") or data.get("sms") or "")

            if code:
                self.last_seen_code = code
                if code not in self.used_codes:
                    self.used_codes.add(code)
                    if self.service_code and self.provider_id:
                        remember_successful_provider(self.service_code, self.country_id, self.provider_id)
                    return code

            elapsed = time.time() - last_resend
            if resend_count < max_resends:
                if elapsed >= resend_interval_sec:
                    resend_count += 1
                    self.log(f"[{label}] 超过 {resend_interval_sec}s 未收到新码，请求第 {resend_count} 次重发")
                    set_status(self.base_url, self.api_key, self.activation_id, STATUS_RESEND)
                    last_resend = time.time()
            elif elapsed >= resend_interval_sec and resend_count == max_resends:
                self.log(f"[{label}] 已达到最大重发次数 ({max_resends})，停止重发")
                resend_count += 1

            time.sleep(POLL_INTERVAL_SEC)

        return ""

    def cancel_activation(self) -> str:
        if self.activation_id:
            text = set_status(self.base_url, self.api_key, self.activation_id, STATUS_CANCEL)
            self.log(f"[smsbower] 取消激活 {self.activation_id} -> {str(text or '')[:80]}")
            return str(text or "")
        return ""

    def release(self) -> None:
        if self.activation_id:
            set_status(self.base_url, self.api_key, self.activation_id, STATUS_FINISH)
            self.log(f"[smsbower] 完成激活 {self.activation_id}")
