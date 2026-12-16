"""Validate a single mailbox before any invitation side effects."""
from typing import Annotated

from email_validator import EmailNotValidError, validate_email
from pydantic import BeforeValidator

INVALID_EMAIL_MESSAGE = "邮箱格式不正确，请填写单个完整邮箱（例如 name@example.com），邮箱后缀不限"


def normalize_invite_email(value: str) -> str:
    if not isinstance(value, str) or any(char in value for char in ("\r", "\n", "\x00")):
        raise ValueError(INVALID_EMAIL_MESSAGE)
    try:
        mailbox = validate_email(
            value.strip(), check_deliverability=False, strict=True,
            allow_display_name=False, allow_quoted_local=False, allow_domain_literal=False,
        )
    except EmailNotValidError:
        raise ValueError(INVALID_EMAIL_MESSAGE) from None
    return mailbox.normalized.lower()


InviteEmail = Annotated[str, BeforeValidator(normalize_invite_email)]
