"""Build the user's CPA/Sub2API import envelopes without changing ownership.

Workspace access credentials and OAuth refresh credentials may be stored in
separate sections. Exports keep the selected workspace and retain real tokens;
this module never requests, creates, or substitutes account credentials.
"""
import base64
import json
import os
import re
import secrets
import shutil
import tempfile
from datetime import datetime, timezone
from typing import Any


class AssetExportError(ValueError):
    """A credential document cannot be exported safely or completely."""


_TOKEN_FIELDS = ("access_token", "refresh_token", "id_token")
_INTERNAL_PLANS = {"team_standard", "team_premium"}
_AUTH_CLAIM = "https://api.openai.com/auth"
_PROFILE_CLAIM = "https://api.openai.com/profile"
_DEFAULT_MODEL_MAPPING = {
    model: model for model in (
        "gpt-5.2", "gpt-5.3-codex", "gpt-5.4", "gpt-5.4-mini", "gpt-5.5",
        "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-image-2",
    )
}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _decode_jwt_payload(token: str) -> dict:
    # Decoding is only a local consistency check, not signature verification.
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return {}
        value = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError, UnicodeError):
        return {}


def _auth_section(token: str) -> dict:
    value = _decode_jwt_payload(token).get(_AUTH_CLAIM)
    return value if isinstance(value, dict) else {}


def _organization_id_from_token(token: str) -> str:
    """Read the organization bound to the exact token being exported.

    Stored payloads may retain an organization from before a re-login. The
    token claim is authoritative for downstream API requests and must win.
    """
    auth = _auth_section(token)
    value = _text(auth.get("poid") or auth.get("organization_id") or auth.get("org_id"))
    if value:
        return value
    claims = _decode_jwt_payload(token)
    organizations = auth.get("organizations") or claims.get("organizations")
    if isinstance(organizations, list):
        for item in organizations:
            if isinstance(item, dict):
                value = _text(item.get("id") or item.get("organization_id"))
                if value:
                    return value
    return ""


def _token_email(token: str) -> str:
    claims = _decode_jwt_payload(token)
    profile = claims.get(_PROFILE_CLAIM)
    return _text(claims.get("email") or (profile.get("email") if isinstance(profile, dict) else ""))


def _utc_z(value: Any) -> str:
    if not value:
        return ""
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            dt = datetime.fromtimestamp(value, timezone.utc)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def _epoch(value: Any) -> int:
    normalized = _utc_z(value)
    return int(datetime.fromisoformat(normalized.replace("Z", "+00:00")).timestamp()) if normalized else 0


def _slug(email: str) -> str:
    return re.sub(r"[^A-Za-z0-9@._-]", "_", email).strip("._-")[:120] or "unknown"


def _token(value: Any) -> str:
    # Tokens are opaque bytes represented as strings. Test for blank values,
    # but never rewrite a stored credential while formatting its export.
    return value if isinstance(value, str) and value.strip() else ""


def _audience_client(token: str) -> str:
    audience = _decode_jwt_payload(token).get("aud")
    if isinstance(audience, str):
        return _text(audience)
    if isinstance(audience, list):
        values = {_text(value) for value in audience} - {""}
        if len(values) == 1:
            return values.pop()
    return ""


def _check_source_identity(source: dict, email: str) -> None:
    identities = [_text(source.get("email"))]
    identities.extend(_token_email(_token(source.get(key))) for key in ("access_token", "id_token"))
    if any(value and value.casefold() != email.casefold() for value in identities):
        raise AssetExportError("成品凭据的账号归属不一致，未导出文件")


def normalize_export_payload(payload: dict) -> dict:
    """Read top-level fields first and fill gaps from the same stored account.

    Nested OAuth account IDs may identify a personal workspace. They must never
    replace the selected workspace ID or access token. When a source contributes
    a token, every available email in that source must match the exported account.
    """
    if not isinstance(payload, dict):
        raise AssetExportError("成品 JSON 必须是对象")
    if "accounts" in payload:
        accounts = payload["accounts"]
        if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise AssetExportError("单个成品导出必须对应唯一账号")
        payload = accounts[0]
    sources = [payload]
    for key in ("tokens", "credentials", "oauth"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for source in tuple(sources[1:]):
        nested = source.get("oauth")
        if isinstance(nested, dict):
            sources.append(nested)

    def first(*keys):
        for source in sources:
            for key in keys:
                value = _text(source.get(key))
                if value:
                    return value
        return ""

    tokens, used_sources, token_sources = {}, [], {}
    for key in _TOKEN_FIELDS:
        for source in sources:
            value = _token(source.get(key))
            if value:
                tokens[key] = value
                token_sources[key] = source
                if not any(source is used for used in used_sources):
                    used_sources.append(source)
                break
    missing = [key for key in _TOKEN_FIELDS if not tokens.get(key)]
    if missing:
        raise AssetExportError("成品凭据不完整，缺少：" + "、".join(missing) + "；请先补全授权后下载")
    email = first("email") or _token_email(tokens["access_token"]) or _token_email(tokens["id_token"])
    if not email or "@" not in email:
        raise AssetExportError("成品缺少可核对的账号邮箱，请先修复")
    for source in used_sources:
        _check_source_identity(source, email)
    known_users = {
        _text(auth.get("chatgpt_user_id") or auth.get("user_id"))
        for source in used_sources for key in ("access_token", "id_token")
        if (auth := _auth_section(_text(source.get(key))))
    } - {""}
    if len(known_users) > 1:
        raise AssetExportError("成品凭据的用户编号不一致，未导出文件")

    auth = _auth_section(tokens["access_token"])
    access_account_id = _text(auth.get("chatgpt_account_id"))
    # Top-level explicit workspace identity always wins over nested OAuth IDs.
    bound_ids = [_text(payload.get(key)) for key in ("workspace_account_id", "chatgpt_account_id", "account_id")]
    access_source = token_sources["access_token"]
    if access_source is not payload:
        bound_ids.extend(_text(access_source.get(key)) for key in ("workspace_account_id", "chatgpt_account_id", "account_id"))
    bound_ids = [value for value in bound_ids if value]
    if len(set(bound_ids)) > 1:
        raise AssetExportError("成品绑定的工作区编号不一致，未导出文件")
    account_id = next(iter(bound_ids), "") or access_account_id or first("workspace_account_id", "chatgpt_account_id", "account_id")
    if account_id and access_account_id and account_id != access_account_id:
        raise AssetExportError("访问凭据与成品绑定的工作区不一致，未导出文件")
    if not account_id:
        raise AssetExportError("成品缺少工作区编号，请先核对后下载")

    user_id = _text(auth.get("chatgpt_user_id") or auth.get("user_id"))
    explicit_user = first("chatgpt_user_id")
    if user_id and explicit_user and user_id != explicit_user:
        raise AssetExportError("成品凭据的用户编号不一致，未导出文件")
    user_id = user_id or explicit_user
    declared_plan = first("plan_type", "chatgpt_plan_type")
    actual_plan = _text(auth.get("chatgpt_plan_type"))
    # Internal seat labels are not provider plan types. Do not invent "team"
    # when the selected access token supplies no actual plan information.
    plan_type = actual_plan or (declared_plan if declared_plan not in _INTERNAL_PLANS else "")
    if not plan_type:
        raise AssetExportError("成品缺少真实账号套餐信息，请先核对后下载")
    exp = _decode_jwt_payload(tokens["access_token"]).get("exp")
    expires_at = _utc_z(exp)
    if not expires_at:
        for source in sources:
            expires_at = _utc_z(source.get("expired") or source.get("expires_at"))
            if expires_at:
                break
    if not expires_at:
        raise AssetExportError("成品缺少有效的凭据到期时间，请先核对后下载")
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    last_refresh = first("last_refresh") or extra.get("last_refresh")

    # A selected workspace AT can be issued to a different client than its
    # account's OAuth RT. Read the client belonging to that exact RT first.
    refresh_sources = [source for source in sources if _token(source.get("refresh_token")) == tokens["refresh_token"]]
    for source in refresh_sources:
        _check_source_identity(source, email)
    explicit_clients = {_text(source.get("client_id")) for source in refresh_sources} - {""}
    if len(explicit_clients) > 1:
        raise AssetExportError("刷新凭据的 OAuth 客户端编号不一致，未导出文件")
    client_id = next(iter(explicit_clients), "")
    client_id = client_id or _audience_client(tokens["id_token"])
    if not client_id:
        for source in refresh_sources:
            client_id = _audience_client(_token(source.get("id_token")))
            if client_id:
                break
    if not client_id:
        # Nested OAuth sources are more specific than a top-level workspace AT.
        for source in reversed(refresh_sources):
            client_id = _text(_decode_jwt_payload(_token(source.get("access_token"))).get("client_id"))
            if client_id:
                break
    client_id = client_id or _text(_decode_jwt_payload(tokens["access_token"]).get("client_id"))

    # Organization IDs are not workspace/account IDs. Nested personal OAuth
    # metadata must not replace metadata from the selected workspace.
    token_organization_id = _organization_id_from_token(tokens["access_token"]) or _organization_id_from_token(tokens["id_token"])
    organization_id = token_organization_id or _text(payload.get("organization_id")) or _text(access_source.get("organization_id"))
    model_mapping = next((source.get("model_mapping") for source in sources if isinstance(source.get("model_mapping"), dict)), None)
    if not model_mapping or not all(isinstance(key, str) and key and isinstance(value, str) and value for key, value in model_mapping.items()):
        model_mapping = _DEFAULT_MODEL_MAPPING
    return {
        **tokens, "email": email, "account_id": account_id,
        "chatgpt_account_id": account_id, "chatgpt_user_id": user_id,
        "plan_type": plan_type, "expired": expires_at, "expires_at": _epoch(expires_at),
        "last_refresh": _utc_z(last_refresh),
        "client_id": client_id, "organization_id": organization_id,
        "model_mapping": dict(model_mapping), "name": first("name") or email,
    }


def _cpa(normalized: dict) -> dict:
    # The user confirmed that both new files use this batch import envelope,
    # including the one named CPA. Do not fall back to the old flat format.
    return {"exported_at": _utc_z(datetime.now(timezone.utc)), "proxies": [],
            "accounts": [_sub2api_account(normalized)]}


def build_cpa_document(payload: dict) -> dict:
    """Return the latest user-confirmed CPA envelope for exactly one account."""
    return _cpa(normalize_export_payload(payload))


def _sub2api_account(normalized: dict) -> dict:
    email = normalized["email"]
    return {
        "name": normalized["name"], "platform": "openai", "type": "oauth",
        "plan_type": normalized["plan_type"], "auto_pause_on_expired": True,
        "concurrency": 100, "priority": 1, "rate_multiplier": 1,
        "credentials": {
            "access_token": normalized["access_token"], "refresh_token": normalized["refresh_token"],
            "id_token": normalized["id_token"], "chatgpt_account_id": normalized["account_id"],
            "chatgpt_user_id": normalized["chatgpt_user_id"], "email": email,
            "client_id": normalized["client_id"], "organization_id": normalized["organization_id"],
            "token_type": "Bearer", "model_mapping": dict(normalized["model_mapping"]),
            # This is the AT lifetime, never a licence/seat expiry. The latter
            # must not be exported as account-level expires_at/auto-pause time.
            "expires_at": normalized["expires_at"],
            "plan_type": normalized["plan_type"],
        },
        "extra": {"email": email, "openai_oauth_responses_websockets_v2_enabled": False,
                  "openai_oauth_responses_websockets_v2_mode": "off", "privacy_mode": "training_off"},
    }


def build_sub2api_account(payload: dict) -> dict:
    """Keep the reference Sub2API structure and retain OAuth refresh tokens."""
    return _sub2api_account(normalize_export_payload(payload))


def build_sub2api_document(payloads: list[dict]) -> dict:
    return {"exported_at": _utc_z(datetime.now(timezone.utc)), "proxies": [],
            "accounts": [build_sub2api_account(payload) for payload in payloads]}


def cpa_filename(email: str) -> str:
    return f"{_slug(email)}.codex.cpa.json"


def sub2api_filename() -> str:
    return f"sub2api-{datetime.now(timezone.utc):%Y-%m-%d_%H-%M-%S-%f}-{secrets.token_hex(6)}.json"


def _private_directory(path: str) -> None:
    if os.path.islink(path):
        raise AssetExportError("导出目录不能是符号链接")
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def _atomic_json(path: str, document: dict) -> None:
    """Replace complete bytes in the same directory; never expose partial JSON."""
    fd, temporary = tempfile.mkstemp(prefix=".export-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_cpa_file(payload: dict, export_dir: str) -> str:
    document = build_cpa_document(payload)
    email = document["accounts"][0]["credentials"]["email"]
    _private_directory(export_dir)
    directory = os.path.join(export_dir, _slug(email))
    _private_directory(directory)
    path = os.path.join(directory, cpa_filename(email))
    _atomic_json(path, document)
    return path


def save_sub2api_file(payloads: list[dict], export_dir: str) -> str:
    document = build_sub2api_document(payloads)
    _private_directory(export_dir)
    path = os.path.join(export_dir, sub2api_filename())
    _atomic_json(path, document)
    return path


def save_export_pair(payload: dict, export_dir: str) -> dict[str, str]:
    """Publish a complete pair in a unique generation directory.

    Both files are built from one normalized account. A failed write leaves no
    visible partial pair, and concurrent saves never replace another generation.
    """
    normalized = normalize_export_payload(payload)
    cpa = _cpa(normalized)
    sub = {"exported_at": _utc_z(datetime.now(timezone.utc)), "proxies": [],
           "accounts": [_sub2api_account(normalized)]}
    _private_directory(export_dir)
    account_dir = os.path.join(export_dir, _slug(normalized["email"]))
    _private_directory(account_dir)
    generation = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}-{secrets.token_hex(8)}"
    final_dir = os.path.join(account_dir, generation)
    staging = tempfile.mkdtemp(prefix=".pending-", dir=account_dir)
    names = {"cpa": cpa_filename(normalized["email"]), "sub2api": sub2api_filename()}
    try:
        _atomic_json(os.path.join(staging, names["cpa"]), cpa)
        _atomic_json(os.path.join(staging, names["sub2api"]), sub)
        os.rename(staging, final_dir)
    finally:
        if os.path.exists(staging):
            shutil.rmtree(staging)
    return {key: os.path.join(final_dir, name) for key, name in names.items()}


DEFAULT_EXPORT_DIR = "/app/data/exports"
