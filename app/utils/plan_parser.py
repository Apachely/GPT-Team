"""Subscription metadata for display; never determines inventory seat grade."""
import re
import jwt


def normalize_plan(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", value):
        return None
    return {"team_standard":"team", "team_premium":"team"}.get(value, value)


def plan_from_token(token):
    if not isinstance(token, str) or token.count(".") != 2:
        return None
    try:
        claims = jwt.decode(token, options={"verify_signature":False,"verify_exp":False})
        auth = claims.get("https://api.openai.com/auth") or {}
        return normalize_plan(auth.get("chatgpt_plan_type"))
    except (jwt.InvalidTokenError, TypeError, AttributeError):
        return None
