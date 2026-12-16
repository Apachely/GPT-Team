"""Authenticated storage for credentials that must be used again upstream."""
from sqlalchemy.types import Text, TypeDecorator

from app.services.encryption import encryption_service

PREFIX = "enc:v1:"


class EncryptedText(TypeDecorator):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None or value == "":
            return value
        return PREFIX + encryption_service.encrypt_token(str(value))

    def process_result_value(self, value, dialect):
        if value is None or not str(value).startswith(PREFIX):
            return value
        return encryption_service.decrypt_token(value[len(PREFIX):])
