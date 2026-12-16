"""Read-only, allowlisted task summaries. Never serialize credential values."""
import json
from urllib.parse import urlsplit

from sqlalchemy import Text, cast, func, select

from app.models import ProvisioningBatch
from app.register.models import RegisteredAccount
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now, to_app_timezone_iso


def verification_metadata(job):
    now = get_now()
    available = bool(job.email_otp_encrypted and job.email_otp_expires_at and job.email_otp_expires_at > now)
    return {
        "available": available,
        "received_at": to_app_timezone_iso(job.email_otp_received_at),
        "expires_at": to_app_timezone_iso(job.email_otp_expires_at),
        "expires_in_seconds": max(0, int((job.email_otp_expires_at - now).total_seconds())) if available else 0,
    }


def _enum(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _number(value, lower, upper):
    return value if type(value) is int and lower <= value <= upper else None


def snapshot_summary(raw):
    result = {"state": "missing", "proxy_mode": None, "proxy_source_host": None,
              "proxy_endpoint_state": "not_recorded", "profile_state": "not_recorded"}
    if not raw:
        return result
    try:
        values = json.loads(encryption_service.decrypt_token(raw))
        if not isinstance(values, dict):
            raise ValueError("Invalid snapshot")
    except Exception:
        result["state"] = "unreadable"
        return result
    result.update(state="recorded", executor=_enum(values.get("executor"), {"unconfigured", "browser"}),
                  concurrency=_number(values.get("concurrency"), 1, 20),
                  email_timeout=_number(values.get("email_timeout"), 30, 900),
                  max_attempts=_number(values.get("max_attempts"), 1, 10),
                  retry_delay=_number(values.get("retry_delay"), 5, 3600),
                  proxy_mode=_enum(values.get("proxy_mode"), {"direct", "static", "dynamic"}))
    source = values.get("dynamic_proxy_url") if result["proxy_mode"] == "dynamic" else values.get("proxy_url")
    if isinstance(source, str):
        try:
            parsed = urlsplit(source)
            host = parsed.hostname
            if host and len(host) <= 253 and not any(c.isspace() for c in host):
                result["proxy_source_host"] = host
        except ValueError:
            pass
    # A saved endpoint or pool is configuration, not evidence of the actual exit.
    if result["proxy_mode"] == "static":
        result["proxy_configured"] = bool(values.get("proxy_url") or values.get("proxy_pool"))
    else:
        result["proxy_configured"] = bool(source) if result["proxy_mode"] == "dynamic" else False
    return result


async def summary(db, job):
    flags = {name: (func.length(cast(getattr(RegisteredAccount, name), Text)) > 0).label(name)
             for name in ("access_token", "session_token", "oauth_access_token", "refresh_token", "id_token", "chatgpt_password")}
    row = (await db.execute(select(RegisteredAccount.id, RegisteredAccount.password_set,
        RegisteredAccount.oauth_status, RegisteredAccount.sms_verified, RegisteredAccount.join_status,
        RegisteredAccount.created_at, RegisteredAccount.updated_at, RegisteredAccount.asset_id,
        *flags.values()).where(RegisteredAccount.source_job_id == job.id).order_by(RegisteredAccount.id).limit(1))).mappings().first()
    account = None
    if row:
        account = {key: row[key] for key in ("id", "password_set", "oauth_status", "sms_verified", "join_status", "asset_id")}
        account.update(credentials={key: bool(row[key]) for key in flags if key != "chatgpt_password"},
                       password_recorded=bool(row["chatgpt_password"]),
                       created_at=to_app_timezone_iso(row["created_at"]), updated_at=to_app_timezone_iso(row["updated_at"]))
    batch = await db.get(ProvisioningBatch, job.execution_batch_id) if job.execution_batch_id else None
    return {
        "account": account,
        "snapshot": snapshot_summary(job.runtime_config_encrypted),
        "batch": {key: getattr(batch, key) for key in ("id", "quantity", "goal", "mode", "concurrency", "start_interval")} if batch else None,
        "attempt_count": job.attempt_count,
        "max_attempts": job.max_attempts,
    }
