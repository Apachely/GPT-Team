"""Serve uploaded logos once instead of embedding them in every page response."""
import base64
from functools import lru_cache
import hashlib
import re

DEFAULT_LOGO = "/static/brand/black-cat-logo.png"


@lru_cache(maxsize=4)
def _uploaded_logo(value):
    match = re.fullmatch(r"data:image/(png|jpe?g|gif|webp);base64,([A-Za-z0-9+/=\s]+)", value, re.I)
    if not match:
        return None
    try:
        body = base64.b64decode(re.sub(r"\s+", "", match[2]), validate=True)
    except ValueError:
        return None
    if not body:
        return None
    media = "image/" + ("jpeg" if match[1].lower() == "jpg" else match[1].lower())
    digest = hashlib.sha256(media.encode() + b"\0" + body).hexdigest()
    return digest, media, body


def site_logo_asset(value):
    if not isinstance(value, str) or len(value) > 2_000_000:
        return None
    return _uploaded_logo(value) if value.lower().startswith("data:image/") else None


def site_logo_url(value):
    asset = site_logo_asset(value)
    if asset:
        return "/site-assets/logo/" + asset[0]
    if (isinstance(value, str) and value.startswith("/static/brand/")
            and not any(part in value for part in ("..", "\\", "?", "#", "%"))
            and not any(ord(char) <= 32 for char in value)):
        return value
    return DEFAULT_LOGO
