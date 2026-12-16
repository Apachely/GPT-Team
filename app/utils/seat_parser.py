"""
席位上限解析工具

从 OpenAI 账号接口返回的数据 / id_token claims 中解析"真实最大席位"。

OpenAI 各版本字段名不固定，采用"候选 key 大小写不敏感、递归扫描"策略：
- 账号接口：account / entitlement 对象里找 limits 相关字段
- id_token：organizations[*].limits（OAuth 授权时带 id_token_add_organizations=true）

解析不到时返回 None，由调用方回退默认席位（default_team_max_members）。
命中时打印 INFO 日志（含命中的 key 与值），便于在 OpenAI 字段变化时排查并补充候选 key。
"""
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 候选 key（统一小写比较）
SEAT_LIMIT_KEY_CANDIDATES = (
    "max_seats",
    "max_seat_count",
    "max_chatgpt_team_seats",
    "max_team_seats",
    "chatgpt_team_seats",
    "team_seats",
    "seat_limit",
    "seat_count",
    "seats",
)

SEATS_ENTITLED_KEY = "seats_entitled"


def _coerce_int(value: Any) -> Optional[int]:
    """把 int / 数字字符串转成正整数；布尔值与无法转成整数的值返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, (float, str)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if num.is_integer() and num > 0:
            return int(num)
    return None


def _search(data: Any, depth: int, max_depth: int, path: tuple) -> Optional[int]:
    if data is None or depth > max_depth:
        return None
    if isinstance(data, dict):
        for key, value in data.items():
            key_lower = str(key).lower()
            if key_lower in SEAT_LIMIT_KEY_CANDIDATES:
                num = _coerce_int(value)
                if num is not None:
                    logger.info(
                        "解析到真实席位上限: %s=%s (路径: %s)",
                        key, value, ".".join(path + (str(key),)) or "-",
                    )
                    return num
            hit = _search(value, depth + 1, max_depth, path + (str(key),))
            if hit is not None:
                return hit
    elif isinstance(data, (list, tuple)):
        for index, item in enumerate(data):
            hit = _search(item, depth + 1, max_depth, path + (f"[{index}]",))
            if hit is not None:
                return hit
    return None


def extract_seat_limit(data: Any, max_depth: int = 6) -> Optional[int]:
    """在任意嵌套的 dict/list 中递归查找候选 key，返回第一个命中的正整数席位上限。

    Args:
        data: OpenAI 返回的 account / entitlement / id_token payload 等任意结构
        max_depth: 递归深度上限，防止极端嵌套结构拖慢请求

    Returns:
        命中的席位上限；未命中返回 None
    """
    return _search(data, 0, max_depth, ())


def extract_seats_entitled(data: Any, max_depth: int = 8) -> Optional[int]:
    """Extract the provider's plan-entitled seat count without deriving it locally."""
    def search(value: Any, depth: int, path: tuple) -> Optional[int]:
        if value is None or depth > max_depth:
            return None
        if isinstance(value, dict):
            for key, nested in value.items():
                if str(key).strip().lower() == SEATS_ENTITLED_KEY:
                    num = _coerce_int(nested)
                    if num is not None:
                        logger.info(
                            "解析到官方可使用席位: %s=%s (路径: %s)",
                            key, nested, ".".join(path + (str(key),)) or "-",
                        )
                        return num
                hit = search(nested, depth + 1, path + (str(key),))
                if hit is not None:
                    return hit
        elif isinstance(value, (list, tuple)):
            for index, nested in enumerate(value):
                hit = search(nested, depth + 1, path + (f"[{index}]",))
                if hit is not None:
                    return hit
        return None

    return search(data, 0, ())


def extract_max_seats_from_id_token(id_token: Optional[str]) -> Optional[int]:
    """从 OAuth id_token 的 claims 中解析席位上限。

    优先扫描 organizations[*].limits（ChatGPT OAuth id_token 携带 organizations，
    每个 org 的 limits 里含席位相关字段）；扫描不到再对整 payload 递归扫描一次。
    """
    if not id_token:
        return None
    try:
        import jwt as pyjwt

        payload = pyjwt.decode(
            id_token,
            options={"verify_signature": False, "verify_exp": False},
        )
    except Exception as e:
        logger.warning(f"id_token 解析失败，无法提取席位上限: {e}")
        return None

    if not isinstance(payload, dict):
        return None

    organizations = payload.get("organizations")
    if isinstance(organizations, list) and organizations:
        hit = extract_seat_limit(organizations)
        if hit is not None:
            return hit

    # 兜底：整 payload 递归
    return extract_seat_limit(payload)
