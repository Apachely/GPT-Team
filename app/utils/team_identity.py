"""Helpers for separating real workspace identities from placeholders."""

PLACEHOLDER_ACCOUNT_IDS = frozenset({"", "default", "personal", "none", "null", "me", "self"})


def normalize_account_id(value):
    normalized = str(value or "").strip()
    return normalized or None


def is_usable_account_id(value):
    normalized = normalize_account_id(value)
    return normalized is not None and normalized.casefold() not in PLACEHOLDER_ACCOUNT_IDS
