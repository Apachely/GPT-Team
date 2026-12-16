"""Identify explicit upstream throttling without changing account state."""

def is_rate_limited(result):
    try:
        status = int(result.get("status_code") or result.get("http_status") or 0)
    except (TypeError, ValueError):
        status = 0
    return not result.get("success") and (
        status == 429 or str(result.get("error_code") or "").lower() in
        {"rate_limit_exceeded", "too_many_requests", "requests_limit_reached"}
    )
