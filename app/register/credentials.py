"""Keep web sessions, OAuth credentials and their completion states separate."""
from app.utils.redaction import redact
from app.utils.time_utils import get_now


def oauth_complete(tokens):
    return tokens.get("oauth_status") == "completed" and all(
        isinstance(tokens.get(key), str) and bool(tokens[key].strip())
        for key in ("refresh_token", "oauth_access_token", "id_token")
    )


def apply_credentials(account, tokens):
    # 会话凭据（浏览器/协议注册得到的 AT/ST）始终保存，与 OAuth 结果无关
    for key in ("access_token", "session_token", "device_id"):
        if isinstance(tokens.get(key), str) and tokens[key].strip():
            setattr(account, key, tokens[key])
    complete = oauth_complete(tokens)
    if not complete:
        # 未拿到完整凭据：只记录真实失败原因，不进入凭据保存/归属校验，
        # 避免把“会话错配/限流/超时”误报成账号归属不匹配。
        account.oauth_status = "pending"
        account.oauth_error = redact(str(tokens.get("oauth_error") or "账号已保存，OAuth 未完成；请在账号库补授权"))[:512]
        account.oauth_checked_at = get_now()
        sms_state = tokens.get("sms_verified")
        if sms_state in {"pending", "submitted", "done", "failed"}:
            account.sms_verified = sms_state
        if isinstance(tokens.get("phone"), str) and tokens["phone"].strip():
            account.phone_number = tokens["phone"].strip()
        return False
    # 只有拿到完整凭据才做账号归属校验；真实串号仍被拒绝，不允许绕过
    if str(tokens.get("email") or "").strip().lower() != account.email.strip().lower():
        raise ValueError("账号归属不匹配，凭据未保存")
    for key in ("refresh_token", "oauth_access_token", "id_token", "oauth_account_id"):
        setattr(account, key, tokens.get(key) or None)
    account.oauth_status = "completed"
    account.oauth_error = None
    account.oauth_checked_at = get_now()
    sms_state = tokens.get("sms_verified")
    if sms_state in {"pending", "submitted", "done", "failed"}:
        account.sms_verified = sms_state
    elif sms_state == "none" and account.sms_verified != "done":
        account.sms_verified = "not_required"
    if isinstance(tokens.get("phone"), str) and tokens["phone"].strip():
        account.phone_number = tokens["phone"].strip()
    return True
