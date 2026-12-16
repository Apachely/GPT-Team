"""
ChatGPT API 服务
用于调用 ChatGPT 后端 API,实现 Team 成员管理功能
"""
import asyncio
import base64
import hashlib
import json
import logging
import random
import secrets
from urllib.parse import urlencode, urlparse
from typing import Optional, Dict, Any, List
from app.services.http_session import ResponsiveAsyncSession as AsyncSession
from app.config import settings
from app.services.settings import settings_service
from sqlalchemy.ext.asyncio import AsyncSession as DBAsyncSession
from app.utils.jwt_parser import JWTParser
from app.utils.proxy import build_curl_cffi_proxies

logger = logging.getLogger(__name__)


class ChatGPTService:
    """ChatGPT API 服务类"""

    BASE_URL = "https://chatgpt.com/backend-api"

    # 重试配置
    MAX_RETRIES = 3
    RETRY_DELAYS = [1, 2, 4]  # 指数退避: 1s, 2s, 4s

    def __init__(self):
        """初始化 ChatGPT API 服务"""
        self.jwt_parser = JWTParser()
        # 会话池：按标识符（如 Email 或 TeamID）隔离，防止身份泄漏并提高 CF 稳定性
        self._sessions: Dict[str, AsyncSession] = {}
        self.proxy: Optional[str] = None

    async def _get_proxy_config(self, db_session: DBAsyncSession) -> Optional[str]:
        """
        获取代理配置
        """
        proxy_config = await settings_service.get_proxy_config(db_session)
        if proxy_config["enabled"] and proxy_config["proxy"]:
            return proxy_config["proxy"]
        return None

    async def _create_session(self, db_session: DBAsyncSession) -> AsyncSession:
        """
        创建 HTTP 会话
        """
        proxy = await self._get_proxy_config(db_session)

        proxies = build_curl_cffi_proxies(proxy)
        if proxies:
            normalized_proxy = proxies["all"]

            try:
                parsed_proxy = urlparse(normalized_proxy)
                proxy_scheme = parsed_proxy.scheme or "unknown"
                proxy_host = parsed_proxy.hostname or ""
                proxy_port = parsed_proxy.port
                logger.info(
                    "创建 ChatGPT 会话代理: scheme=%s host=%s port=%s via=all/http/https",
                    proxy_scheme,
                    proxy_host,
                    proxy_port,
                )
            except Exception:
                logger.info("创建 ChatGPT 会话代理: %s", normalized_proxy)
        else:
            logger.info("创建 ChatGPT 会话代理: disabled")

        # 使用 chrome110 指纹，这是 curl_cffi 中绕过 CF 最稳定的版本之一
        session = AsyncSession(
            impersonate="chrome110",
            proxies=proxies,
            timeout=30,
            # Certificate verification is enabled by default.  The only
            # supported override is the explicit UPSTREAM_TLS_VERIFY setting;
            # production must keep it enabled because these requests carry
            # Team/OAuth credentials and responses.
            verify=settings.upstream_tls_verify,
        )
        return session

    async def _get_session(self, db_session: DBAsyncSession, identifier: str) -> AsyncSession:
        """
        根据标识符获取或创建持久会话
        """
        if identifier not in self._sessions:
            logger.info(f"为标识符 {identifier} 创建新会话")
            self._sessions[identifier] = await self._create_session(db_session)
        return self._sessions[identifier]

    async def _make_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_data: Optional[Dict[str, Any]] = None,
        db_session: Optional[DBAsyncSession] = None,
        identifier: str = "default",
        max_retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        发送 HTTP 请求 (使用持久化隔离会话，提高 CF 通过率并防止污染)
        """
        # 尝试从 Header 或 Token 自动提取标识符，确保身份绝对隔离
        if identifier == "default":
            # 优先从账号 ID 识别，这对 Team 邀请等操作最重要
            acc_id = headers.get("chatgpt-account-id")
            if acc_id:
                identifier = f"acc_{acc_id}"
            # 其次从 Token 解析邮箱
            elif "Authorization" in headers:
                token = headers["Authorization"].replace("Bearer ", "")
                email = self.jwt_parser.extract_email(token)
                if email:
                    identifier = email

        session = await self._get_session(db_session, identifier)
        
        # 补全基础浏览器请求头
        base_headers = {
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://chatgpt.com/",
            "Origin": "https://chatgpt.com",
            "Connection": "keep-alive"
        }
        # 合并请求头，不要轻易覆盖 User-Agent 以免破坏 impersonate 的指纹
        for k, v in base_headers.items():
            if k not in headers:
                headers[k] = v

        attempts = self.MAX_RETRIES if max_retries is None else max(1, min(int(max_retries), self.MAX_RETRIES))
        for attempt in range(attempts):
            try:
                # 随机微小延迟，模拟真实用户行为
                if attempt > 0:
                    delay = self.RETRY_DELAYS[attempt-1] + random.uniform(0.5, 1.5)
                    await asyncio.sleep(delay)

                logger.info(f"[{identifier}] 发送请求: {method} {url} (尝试 {attempt + 1})")

                if method == "GET":
                    response = await session.get(url, headers=headers)
                elif method == "POST":
                    response = await session.post(url, headers=headers, json=json_data)
                elif method == "PATCH":
                    response = await session.patch(url, headers=headers, json=json_data)
                elif method == "DELETE":
                    response = await session.delete(url, headers=headers, json=json_data)
                else:
                    raise ValueError(f"不支持的 HTTP 方法: {method}")

                status_code = response.status_code
                logger.info("[%s] %s 响应状态码: %s", identifier, method, status_code)

                if 200 <= status_code < 300:
                    try:
                        data = response.json()
                    except Exception:
                        data = {}
                    return {"success": True, "status_code": status_code, "data": data, "error": None}

                if 400 <= status_code < 500:
                    error_msg = response.text
                    error_code = None
                    try:
                        error_data = response.json()
                        detail = error_data.get("detail", error_msg)
                        # 确保 error_msg 是字符串，避免前端显示 [object Object]
                        error_msg = str(detail) if not isinstance(detail, str) else detail
                        if isinstance(error_data, dict):
                            error_info = error_data.get("error")
                            detail_info = error_data.get("detail")
                            error_code = (
                                error_info.get("code") if isinstance(error_info, dict) else
                                error_info if isinstance(error_info, str) else None
                            ) or (detail_info.get("code") if isinstance(detail_info, dict) else None) or error_data.get("code")
                    except Exception:
                        pass
                    
                    if error_code == "token_invalidated" or "token_invalidated" in str(error_msg).lower():
                        logger.warning(f"检测到 Token 失效，清理会话缓存: {identifier}")
                        await self.clear_session(identifier)
                    
                    logger.warning(f"客户端错误 {status_code}: {error_msg}")
                    return {"success": False, "status_code": status_code, "error": error_msg,
                            "error_code": error_code, "retry_after": (getattr(response, "headers", None) or {}).get("Retry-After")}

                if status_code >= 500:
                    if attempt < attempts - 1:
                        continue
                    return {"success": False, "status_code": status_code, "error": f"服务器错误 {status_code}"}

            except Exception as e:
                logger.error(f"请求异常: {e}")
                if attempt < attempts - 1:
                    continue
                return {"success": False, "status_code": 0, "error": str(e)}

        return {"success": False, "status_code": 0, "error": "未知错误"}

    async def send_invite(
        self,
        access_token: str,
        account_id: str,
        email: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        seat_type: Optional[str] = None,
        resend: bool = False,
    ) -> Dict[str, Any]:
        """发送 Team 邀请。``resend=True`` 时请求官方重发已有邀请的邮件。"""
        from app.utils.invite_email import normalize_invite_email
        try:
            email = normalize_invite_email(email)
        except ValueError as exc:
            return {"success": False, "status_code": 422, "error_code": "invalid_email", "error": str(exc)}
        from app.utils.team_identity import is_usable_account_id
        if not is_usable_account_id(account_id):
            return {"success": False, "status_code": 422, "error": "工作区身份无效，未发送邀请"}
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        provider_seat_type = str(seat_type or "default").strip().lower()
        provider_seat_type = {
            "standard": "default",
            "premium": "prolite",
        }.get(provider_seat_type, provider_seat_type or "default")
        json_data = {
            "email_addresses": [email],
            "role": "standard-user",
            "resend_emails": bool(resend),
            "seat_type": provider_seat_type,
        }
        logger.info("[%s] 邀请席位类型: %s (resend=%s)", identifier, provider_seat_type, bool(resend))
        from app.services.multi_account_warranty import external_member_guard
        from app.services.invite_serialization import serialize_invite
        async with serialize_invite(account_id):
            async with external_member_guard(db_session, account_id, email, action="invite") as lease:
                result = await self._make_request("POST", url, headers, json_data, db_session, identifier, max_retries=1)
                await lease.resolve(result)
                return result

    async def get_seat_type_counts(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
    ) -> Dict[str, Any]:
        """读取工作区席位类型计数和官方总席位上限。"""
        url = f"{self.BASE_URL}/accounts/{account_id}/users/seat_type_counts"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
        }
        result = await self._make_request(
            "GET", url, headers, db_session=db_session, identifier=identifier
        )
        if not result.get("success"):
            return {
                "success": False,
                "seat_type_counts": {},
                "maximum_seats": None,
                "seats_entitled": None,
                "error": result.get("error", "读取席位信息失败"),
                "error_code": result.get("error_code"),
                "status_code": result.get("status_code"),
            }
        data = result.get("data") or {}
        counts = data.get("seat_type_counts")
        from app.utils.seat_parser import extract_seats_entitled
        seats_entitled = extract_seats_entitled(data)
        return {
            "success": True,
            "seat_type_counts": counts if isinstance(counts, dict) else {},
            "maximum_seats": data.get("maximum_seats"),
            "seats_entitled": seats_entitled,
            "error": None,
        }

    async def get_usage_limits(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
    ) -> Dict[str, Any]:
        """Read provider usage windows (for display only; never gates invites)."""
        url = f"{self.BASE_URL}/wham/usage"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
        }
        if not account_id:
            headers.pop("chatgpt-account-id", None)
        result = await self._make_request(
            "GET", url, headers, db_session=db_session, identifier=identifier
        )
        if not result.get("success"):
            return {
                "success": False,
                "usage_limits": [],
                "error": result.get("error", "读取额度信息失败"),
            }
        from app.utils.quota_parser import extract_usage_limit_windows

        data = result.get("data") or {}
        return {
            "success": True,
            "usage_limits": extract_usage_limit_windows(data),
            "plan_type": data.get("plan_type"),
            "error": None,
        }

    async def get_subscription_seats(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
    ) -> Dict[str, Any]:
        """Read actual paid/assigned seat pools from the provider subscription."""
        url = f"{self.BASE_URL}/subscriptions?account_id={account_id}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
        }
        result = await self._make_request(
            "GET", url, headers, db_session=db_session, identifier=identifier
        )
        if not result.get("success"):
            return {
                "success": False,
                "seats_entitled": None,
                "seat_capacity": {},
                "assigned": {},
                "error": result.get("error", "读取订阅席位失败"),
            }
        data = result.get("data") or {}
        capacity = {}
        for item in data.get("seat_capacity") or []:
            if not isinstance(item, dict):
                continue
            seat_type = str(item.get("type") or "").strip().lower()
            if not seat_type:
                continue
            normalized = {}
            for key in ("paid", "held", "available", "renewal_requested", "pending_unoccupied_removal"):
                try:
                    normalized[key] = max(0, int(item.get(key) or 0))
                except (TypeError, ValueError):
                    normalized[key] = 0
            capacity[seat_type] = normalized
        assigned = {}
        for key, value in (data.get("assigned") or {}).items():
            try:
                assigned[str(key).strip().lower()] = max(0, int(value or 0))
            except (TypeError, ValueError):
                continue
        try:
            seats_entitled = max(0, int(data.get("seats_entitled") or 0)) or None
        except (TypeError, ValueError):
            seats_entitled = None
        return {
            "success": True,
            "seats_entitled": seats_entitled,
            "seats_in_use": data.get("seats_in_use"),
            "seat_capacity": capacity,
            "assigned": assigned,
            "billing_period": data.get("billing_period"),
            "error": None,
        }

    async def preview_single_seat_cost(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        seat_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Preview exactly one extra seat without changing the subscription.

        The legacy GET ignores seat_type. Typed quotes use the billing client's
        POST preview and verify both echoed seat-quantity vectors.
        """
        normalized_seat_type = str(seat_type or "").strip().lower()
        provider_seat_type = {
            "standard": "default",
            "default": "default",
            "premium": "prolite",
            "prolite": "prolite",
        }.get(normalized_seat_type) if normalized_seat_type else None
        if normalized_seat_type and provider_seat_type is None:
            return {"success": False, "error_code": "invalid_seat_type"}
        if provider_seat_type:
            return await self._preview_typed_seat_cost(
                access_token, account_id, db_session, provider_seat_type
            )

        target = 3
        for _ in range(3):
            query = urlencode({
                "account_id": account_id,
                "updated_seats": target,
            })
            result = await self._make_request(
                "GET", f"{self.BASE_URL}/subscriptions/update/preview?{query}",
                {"Authorization": f"Bearer {access_token}", "chatgpt-account-id": account_id},
                db_session=db_session,
                identifier=f"seat-price:{account_id}:{provider_seat_type}",
                max_retries=1,
            )
            if not result.get("success"):
                result["seat_type"] = normalized_seat_type
                result["provider_seat_type"] = provider_seat_type
                return result
            data = result.get("data")
            returned_type = data.get("seat_type") if isinstance(data, dict) else None
            if returned_type is not None and provider_seat_type and returned_type != provider_seat_type:
                return {"success": False, "error_code": "seat_type_mismatch"}
            type_verified = bool(provider_seat_type and returned_type == provider_seat_type)
            current = data.get("current_seat_quantity") if isinstance(data, dict) else None
            try:
                seats = int(current)
            except (ValueError, TypeError, OverflowError):
                seats = 0
            if isinstance(current, bool) or seats < (0 if type_verified else 1) or str(seats) != str(current).strip():
                return {
                    "success": False,
                    "error_code": "invalid_seat_quantity",
                    "seat_type": normalized_seat_type,
                    "provider_seat_type": provider_seat_type,
                }
            if target == seats + 1:
                return {
                    "success": True,
                    "data": data,
                    "current_seats": seats,
                    "updated_seats": target,
                    "seat_type": normalized_seat_type or None,
                    "provider_seat_type": provider_seat_type,
                    "provider_seat_type_verified": type_verified,
                }
            target = seats + 1
        return {
            "success": False,
            "error_code": "seat_quantity_changed",
            "seat_type": normalized_seat_type,
            "provider_seat_type": provider_seat_type,
        }

    async def _preview_typed_seat_cost(self, access_token, account_id, db_session, seat_type):
        headers = {"Authorization": f"Bearer {access_token}", "chatgpt-account-id": account_id}
        identifier = f"seat-price:{account_id}:{seat_type}"
        subscription = await self._make_request(
            "GET", f"{self.BASE_URL}/subscriptions?{urlencode({'account_id': account_id})}",
            dict(headers), db_session=db_session, identifier=identifier, max_retries=1,
        )
        if not subscription.get("success"):
            return subscription

        def quantities(rows, type_key, count_key):
            if not isinstance(rows, list):
                return None
            values = {}
            for row in rows:
                if not isinstance(row, dict):
                    return None
                kind, count = row.get(type_key), row.get(count_key)
                if (not isinstance(kind, str) or kind in values
                        or type(count) is not int or not 0 <= count <= 1_000_000):
                    return None
                values[kind] = count
            if not all(kind in values for kind in ("default", "prolite")):
                return None
            # Unknown paid types must not be silently changed by a preview.
            if any(count for kind, count in values.items() if kind not in ("default", "prolite")):
                return None
            return {kind: values[kind] for kind in ("default", "prolite")}

        details = subscription.get("data")
        details = details if isinstance(details, dict) else {}
        current = quantities(details.get("seat_capacity"), "type", "paid")
        if current is None:
            return {"success": False, "error_code": "invalid_seat_quantity"}
        target = {kind: count + int(kind == seat_type) for kind, count in current.items()}
        # This endpoint only previews; never call /subscriptions/update here.
        result = await self._make_request(
            "POST", f"{self.BASE_URL}/subscriptions/update/preview",
            dict(headers), json_data={
                "account_id": account_id,
                "updated_seat_quantities": [
                    {"seat_type": kind, "quantity": count} for kind, count in target.items()
                ],
            }, db_session=db_session, identifier=identifier, max_retries=1,
        )
        if not result.get("success"):
            return result
        data = result.get("data")
        data = data if isinstance(data, dict) else {}
        before = data.get("current_recurring")
        after = data.get("proposed_recurring")
        if not isinstance(before, dict) or not isinstance(after, dict):
            return {"success": False, "error_code": "seat_type_unverified"}
        if quantities(before.get("seat_quantities"), "seat_type", "quantity") != current:
            return {"success": False, "error_code": "seat_quantity_changed"}
        if (quantities(after.get("seat_quantities"), "seat_type", "quantity") != target
                or data.get("change_effective_at") != "now"):
            return {"success": False, "error_code": "seat_type_mismatch"}
        return {
            "success": True,
            "data": {**data, "renewal_date": details.get("active_until")},
            "current_seats": current[seat_type], "updated_seats": target[seat_type],
            "seat_type": "standard" if seat_type == "default" else "premium",
            "provider_seat_type": seat_type, "provider_seat_type_verified": True,
        }

    async def get_members(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """获取 Team 成员列表"""
        all_members = []
        offset = 0
        limit = 50
        while True:
            url = f"{self.BASE_URL}/accounts/{account_id}/users?limit={limit}&offset={offset}"
            headers = {"Authorization": f"Bearer {access_token}"}
            result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier)
            if not result["success"]:
                return {
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": result["error"],
                    "error_code": result.get("error_code"),
                    "status_code": result.get("status_code"),
                }
            data = result["data"]
            items = data.get("items", [])
            total = data.get("total", 0)
            all_members.extend(items)
            if len(all_members) >= total:
                break
            offset += limit
        return {"success": True, "members": all_members, "total": len(all_members), "error": None}

    async def get_invites(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """获取 Team 邀请列表"""
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier)
        if not result["success"]:
            return {
                "success": False,
                "items": [],
                "total": 0,
                "error": result["error"],
                "error_code": result.get("error_code"),
                "status_code": result.get("status_code"),
            }
        data = result["data"]
        items = data.get("items", [])
        return {"success": True, "items": items, "total": len(items), "error": None}

    async def delete_invite(
        self,
        access_token: str,
        account_id: str,
        email: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        allow_protected: bool = False,
        cleanup_verified: bool = False,
    ) -> Dict[str, Any]:
        """撤回邀请"""
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        json_data = {"email_address": email}
        if cleanup_verified:
            # Internal authorization cleanup has checked the complete roster
            # and current grants while holding the shared Team mutex.
            return await self._make_request("DELETE", url, headers, json_data,
                db_session, identifier, max_retries=1)
        from app.services.multi_account_warranty import external_member_guard
        async with external_member_guard(db_session, account_id, email, action="remove", allow_protected=allow_protected) as lease:
            result = await self._make_request("DELETE", url, headers, json_data, db_session, identifier, max_retries=1)
            await lease.resolve(result)
            return result

    async def delete_member(
        self,
        access_token: str,
        account_id: str,
        user_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        email: Optional[str] = None,
        cleanup_verified: bool = False,
    ) -> Dict[str, Any]:
        """删除成员"""
        url = f"{self.BASE_URL}/accounts/{account_id}/users/{user_id}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        # 成员 ID 是官方不可变主键。匿名成员可能没有邮箱，此时允许
        # 受控的管理员/自动清退流程仅凭 user_id 删除；有邮箱时仍使用
        # 原有成员操作保护锁。
        if not email or cleanup_verified:
            return await self._make_request("DELETE", url, headers, db_session=db_session,
                identifier=identifier, max_retries=1)
        from app.services.multi_account_warranty import external_member_guard
        async with external_member_guard(db_session, account_id, email, action="remove") as lease:
            result = await self._make_request("DELETE", url, headers, db_session=db_session, identifier=identifier, max_retries=1)
            await lease.resolve(result)
            return result

    async def update_member_seat_type(
        self,
        access_token: str,
        account_id: str,
        user_id: str,
        seat_type: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
    ) -> Dict[str, Any]:
        """Assign an official seat type to an existing workspace member."""
        normalized = str(seat_type or "default").strip().lower()
        if normalized not in {"default", "prolite"}:
            return {"success": False, "error": "不支持的官方席位类型"}
        url = f"{self.BASE_URL}/accounts/{account_id}/users/{user_id}"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
        }
        return await self._make_request(
            "PATCH",
            url,
            headers,
            {"seat_type": normalized},
            db_session,
            identifier,
        )

    async def toggle_beta_feature(
        self,
        access_token: str,
        account_id: str,
        feature: str,
        value: bool,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """开启或关闭 Beta 功能"""
        url = f"{self.BASE_URL}/accounts/{account_id}/beta_features"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
            "oai-language": "zh-CN",
            "sec-ch-ua-platform": '"Windows"'
        }
        json_data = {"feature": feature, "value": value}
        return await self._make_request("POST", url, headers, json_data, db_session, identifier)

    async def get_account_info(
        self,
        access_token: str,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """获取账户和订阅信息"""
        url = f"{self.BASE_URL}/accounts/check/v4-2023-04-27"
        headers = {"Authorization": f"Bearer {access_token}"}
        result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier)
        if not result["success"]:
            return {
                "success": False,
                "accounts": [],
                "error": result["error"],
                "error_code": result.get("error_code"),
                "status_code": result.get("status_code"),
            }
        
        data = result["data"]
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            return {"success": False, "accounts": [], "error": "账号接口响应格式不完整，暂无法核验",
                    "error_code": "invalid_account_response", "status_code": result.get("status_code", 200)}
        accounts_data = data.get("accounts", {})
        team_accounts = []
        for aid, info in accounts_data.items():
            account = info.get("account", {})
            entitlement = info.get("entitlement", {})
            plan_type = str(account.get("plan_type") or "").strip().lower()
            is_team_workspace = bool(account.get("subscription_seat_pools_enabled")) or (
                plan_type == "team"
                or "business" in plan_type
                or "enterprise" in plan_type
            )
            if is_team_workspace:
                # 尝试解析真实席位上限（候选 key 递归扫描，命中与否都打印原始数据便于排查）
                from app.utils.seat_parser import extract_seat_limit, extract_seats_entitled
                from app.utils.quota_parser import extract_usage_limit_windows

                max_seats = extract_seat_limit(account) or extract_seat_limit(entitlement)
                seats_entitled = extract_seats_entitled(entitlement) or extract_seats_entitled(account)
                usage_limits = extract_usage_limit_windows(entitlement) or extract_usage_limit_windows(account)
                logger.info(
                    "Team 账号 %s (%s) 席位信息: max_seats=%s\naccount=%s\nentitlement=%s",
                    aid,
                    account.get("name", ""),
                    max_seats,
                    json.dumps(account, ensure_ascii=False, default=str)[:2000],
                    json.dumps(entitlement, ensure_ascii=False, default=str)[:2000],
                )
                team_accounts.append({
                    "account_id": aid,
                    "organization_id": account.get("organization_id", ""),
                    "name": account.get("name", ""),
                    "plan_type": plan_type or "team",
                    "account_user_role": account.get("account_user_role", ""),
                    "subscription_plan": entitlement.get("subscription_plan", ""),
                    "expires_at": entitlement.get("expires_at", ""),
                    "renews_at": entitlement.get("renews_at"),
                    "has_active_subscription": entitlement.get("has_active_subscription", False),
                    "is_deactivated": bool(
                        account.get("is_deactivated")
                        or entitlement.get("is_deactivated")
                        or entitlement.get("deactivated")
                    ),
                    "eligible_for_reactivation": bool(
                        account.get("eligible_for_reactivation")
                        or entitlement.get("eligible_for_reactivation")
                    ),
                    "is_delinquent": bool(
                        account.get("is_delinquent")
                        or entitlement.get("is_delinquent")
                    ),
                    "max_seats": max_seats,
                    "seats_entitled": seats_entitled,
                    "usage_limits": usage_limits,
                    "seat_meta": {
                        "account": account,
                        "entitlement": entitlement,
                    },
                })
        return {"success": True, "accounts": team_accounts, "error": None}

    async def get_account_settings(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """获取账户设置信息 (包含 beta_settings)"""
        url = f"{self.BASE_URL}/accounts/{account_id}/settings"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        return await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier)

    async def refresh_access_token_with_session_token(
        self,
        session_token: str,
        db_session: DBAsyncSession,
        account_id: Optional[str] = None,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """使用 session_token 刷新 AT (使用标识符隔离会话)"""
        url = "https://chatgpt.com/api/auth/session"
        if account_id:
            url += f"?exchange_workspace_token=true&workspace_id={account_id}&reason=setCurrentAccount"
            
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Cookie": f"__Secure-next-auth.session-token={session_token}"
        }
        
        # 对于刷新请求，如果未提供 identifier，我们使用 session_token 的前 8 位作为临时隔离
        if identifier == "default":
            identifier = f"st_{session_token[:8]}"

        session = await self._get_session(db_session, identifier)
        try:
            # 手动合并基础头
            headers["Referer"] = "https://chatgpt.com/"
            headers["Connection"] = "keep-alive"
            
            response = await session.get(url, headers=headers)
            if response.status_code == 200:
                try:
                    data = response.json()
                except Exception:
                    return {"success": False, "error": "无法解析会话 JSON 响应"}
                
                at = data.get("accessToken")
                st = data.get("sessionToken")
                id_token = data.get("idToken") or data.get("id_token")
                if at:
                    return {
                        "success": True,
                        "access_token": at,
                        "session_token": st,
                        "id_token": id_token,
                    }
                
                # 如果 200 但没有 token，可能是被拦截或格式变了
                error_msg = str(data.get("detail") or data.get("error") or "响应中未包含 accessToken")
                return {"success": False, "error": error_msg}
            else:
                error_text = response.text
                try:
                    error_data = response.json()
                    error_msg = error_data.get("detail") or error_data.get("error") or error_text
                    if not isinstance(error_msg, str):
                        error_msg = str(error_msg)
                except:
                    error_msg = error_text
                return {"success": False, "status_code": response.status_code, "error": error_msg}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def refresh_access_token_with_refresh_token(
        self,
        refresh_token: str,
        client_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default"
    ) -> Dict[str, Any]:
        """使用 refresh_token 刷新 AT（兼容多端点/多请求格式）。"""
        if identifier == "default":
            identifier = f"rt_{refresh_token[:8]}"

        # 方案 1：当前主流程（JSON + auth.openai.com）
        primary_url = "https://auth.openai.com/oauth/token"
        primary_payload = {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "redirect_uri": "com.openai.sora://auth.openai.com/android/com.openai.sora/callback",
            "refresh_token": refresh_token
        }
        if client_id == "app_EMoamEEZ73f0CkXaXp7hrann":
            primary_payload.pop("redirect_uri",None)
        primary_headers = {"Content-Type": "application/json"}

        result = await self._make_request(
            "POST", primary_url, primary_headers, primary_payload, db_session, identifier
        )
        if result["success"]:
            data = result.get("data", {})
            return {
                "success": True,
                "access_token": data.get("access_token"),
                "id_token": data.get("id_token"),
                "refresh_token": data.get("refresh_token"),
                "data": data
            }

        if client_id == "app_EMoamEEZ73f0CkXaXp7hrann":
            return {"success":False,"error":"OAuth 刷新凭据未通过校验","error_code":result.get("error_code"),"status_code":result.get("status_code")}

        # 方案 2：回退到 auth0.openai.com + x-www-form-urlencoded
        # 某些 OAuth 客户端（尤其是 app_xxx）在该端点成功率更高。
        fallback_url = "https://auth0.openai.com/oauth/token"
        fallback_form = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
            "scope": "openid profile email offline_access"
        }
        fallback_headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json"
        }

        session = await self._get_session(db_session, identifier)
        try:
            response = await session.post(fallback_url, headers=fallback_headers, data=fallback_form)
            if 200 <= response.status_code < 300:
                data = response.json()
                return {
                    "success": True,
                    "access_token": data.get("access_token"),
                    "id_token": data.get("id_token"),
                    "refresh_token": data.get("refresh_token"),
                    "data": data
                }

            # 带上主流程失败信息，便于排查 client_id / rt 不匹配等问题
            fallback_error = response.text
            try:
                fallback_json = response.json()
                detail = fallback_json.get("error_description") or fallback_json.get("error") or fallback_error
                fallback_error = str(detail)
            except Exception:
                pass

            return {
                "success": False,
                "error": (
                    f"refresh_token 刷新失败。primary={result.get('error')} ; "
                    f"fallback_status={response.status_code} fallback_error={fallback_error}"
                ),
                "status_code": response.status_code,
                "error_code": result.get("error_code")
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"refresh_token 刷新异常: {e}; primary={result.get('error')}",
                "error_code": result.get("error_code")
            }

    def create_oauth_authorize_url(
        self,
        client_id: str,
        redirect_uri: str,
        scope: str = "openid email profile offline_access",
        audience: Optional[str] = None,
        codex_cli_simplified_flow: bool = True,
        id_token_add_organizations: bool = True,
    ) -> Dict[str, str]:
        """生成 OpenAI OAuth 授权链接（PKCE）。"""
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("utf-8")).digest()
        ).decode("utf-8").rstrip("=")
        state = secrets.token_urlsafe(24)

        query_dict = {
            "client_id": client_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "login",
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": state,
            "codex_cli_simplified_flow": str(codex_cli_simplified_flow).lower(),
            "id_token_add_organizations": str(id_token_add_organizations).lower(),
        }
        if audience:
            query_dict["audience"] = audience

        query = urlencode(query_dict)
        return {
            "authorize_url": f"https://auth.openai.com/oauth/authorize?{query}",
            "code_verifier": verifier,
            "state": state,
        }

    async def exchange_oauth_code(
        self,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        db_session: DBAsyncSession,
        identifier: str = "oauth_exchange"
    ) -> Dict[str, Any]:
        """用 OAuth code 兑换 access_token / refresh_token。"""
        url = "https://auth.openai.com/oauth/token"
        payload = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        headers = {"Content-Type": "application/json"}

        result = await self._make_request("POST", url, headers, payload, db_session, identifier)
        if not result["success"]:
            return {
                "success": False,
                "error": f"code 换 token 失败: {result.get('error', '未知错误')}"
            }

        data = result.get("data", {})
        return {
            "success": True,
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "id_token": data.get("id_token"),
            "data": data,
        }

    async def clear_session(self, identifier: Optional[str] = None):
        """清理指定身份的会话，若不提供则清理所有"""
        if identifier:
            session = self._sessions.pop(identifier, None)
            if session is not None:
                try:
                    await session.close()
                except:
                    pass
        else:
            await self.close()

    async def close(self):
        """关闭所有会话"""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            try:
                await session.close()
            except:
                pass


# 创建全局实例
chatgpt_service = ChatGPTService()
