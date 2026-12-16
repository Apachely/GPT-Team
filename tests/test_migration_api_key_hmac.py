"""Migration HMAC compatibility uses only synthetic keys and in-memory SQLite."""
from __future__ import annotations

import json
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Account, ApiKey, Setting
import app.register.models  # Register cross-domain foreign-key targets before create_all.
from app.services.api_keys import (
    ApiKeyError, ApiKeyIpDeniedError, ApiKeyService, MIGRATION_API_KEY_HMAC_SETTING,
)
from app.services.encryption import encryption_service
from app.utils.time_utils import get_now


class MigrationApiKeyHmacTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.current = ApiKeyService("fixture-current-hmac-secret")
        self.legacy = ApiKeyService("fixture-legacy-hmac-secret")
        self.raw = "tmk_fixture_legacy-raw-key"
        self.owner = Account(
            id=101, agent_uuid="fixture-owner-uuid", username="fixture-owner",
            email="fixture-owner@example.test", password_hash="unused-fixture-hash",
            role="super_admin", status="active",
        )
        self.key = ApiKey(
            id=201, owner_account_id=self.owner.id, key_prefix="fixture", name="Fixture",
            key_hash=self.legacy.digest(self.raw), scopes_json='["team.read"]', status="active",
        )
        self.db.add_all([self.owner, self.key])
        await self.db.commit()

    async def asyncTearDown(self):
        await self.db.close()
        await self.engine.dispose()

    def configuration(self):
        return {"version": 1, "sources": [{
            "source": "legacy-fixture", "secret": "fixture-legacy-hmac-secret",
            "bindings": [{"id": self.key.id, "key_hash": self.key.key_hash}],
        }]}

    async def save_configuration(self, payload=None, *, raw_value=None):
        row = await self.db.get(Setting, 301)
        if row is None:
            row = Setting(id=301, key=MIGRATION_API_KEY_HMAC_SETTING)
            self.db.add(row)
        row.value = raw_value if raw_value is not None else encryption_service.encrypt_token(json.dumps(
            self.configuration() if payload is None else payload,
        ))
        await self.db.commit()
        return row

    async def assert_invalid(self):
        with self.assertRaisesRegex(ApiKeyError, "API Key 无效"):
            await self.current.verify(self.db, self.raw, update_last_used=False)
        self.assertIsNone(self.key.last_used_at)

    async def test_bound_legacy_key_works_with_same_row_identity_and_scopes(self):
        await self.save_configuration()
        principal = await self.current.verify(self.db, f"  {self.raw}  ", update_last_used=False)
        self.assertEqual(principal.key_id, self.key.id)
        self.assertEqual(principal.agent_id, self.owner.id)
        self.assertTrue(principal.has_scope("team.read"))
        self.assertFalse(principal.has_scope("team.import"))
        self.assertIsNone(self.key.last_used_at)

    async def test_current_key_never_reads_migration_configuration(self):
        self.key.key_hash = self.current.digest(self.raw)
        await self.db.commit()
        await self.save_configuration(raw_value="broken-setting")
        with patch.object(self.current, "_find_migrated_key", new=AsyncMock(side_effect=AssertionError("fallback called"))):
            principal = await self.current.verify(self.db, self.raw, update_last_used=False)
        self.assertEqual(principal.key_id, self.key.id)

    async def test_absent_configuration_does_not_accept_legacy_hash(self):
        await self.assert_invalid()

    async def test_raw_key_must_match_even_with_valid_binding(self):
        await self.save_configuration()
        with self.assertRaisesRegex(ApiKeyError, "API Key 无效"):
            await self.current.verify(self.db, "tmk_fixture_other-key", update_last_used=False)

    async def test_legacy_secret_alone_without_binding_cannot_authorize(self):
        payload = self.configuration()
        payload["sources"][0]["bindings"] = []
        await self.save_configuration(payload)
        await self.assert_invalid()

    async def test_binding_must_match_database_id_and_hash(self):
        for change in ({"id": self.key.id + 1}, {"key_hash": "0" * 64}):
            with self.subTest(change=tuple(change)):
                payload = self.configuration()
                payload["sources"][0]["bindings"][0].update(change)
                await self.save_configuration(payload)
                await self.assert_invalid()

    async def test_changed_database_hash_invalidates_binding(self):
        await self.save_configuration()
        self.key.key_hash = self.legacy.digest("replacement-fixture-key")
        await self.db.commit()
        await self.assert_invalid()

    async def test_binding_removed_after_success_takes_effect_without_restart(self):
        await self.save_configuration()
        await self.current.verify(self.db, self.raw, update_last_used=False)
        payload = self.configuration()
        payload["sources"] = []
        await self.save_configuration(payload)
        await self.assert_invalid()

    async def test_malformed_or_unencrypted_configuration_fails_closed(self):
        for raw_value in ("not-ciphertext", json.dumps(self.configuration()), encryption_service.encrypt_token("not-json")):
            with self.subTest(format="invalid"):
                await self.save_configuration(raw_value=raw_value)
                await self.assert_invalid()
        for payload in ({"version": 2, "sources": []}, {"version": True, "sources": []}, {"version": 1, "sources": {}}, []):
            await self.save_configuration(payload)
            await self.assert_invalid()

    async def test_malformed_binding_is_not_coerced_into_valid_identity(self):
        for identifier in (True, str(self.key.id), 0, None):
            payload = self.configuration()
            payload["sources"][0]["bindings"][0]["id"] = identifier
            await self.save_configuration(payload)
            await self.assert_invalid()

    async def test_binding_cannot_select_different_key_with_same_source_secret(self):
        other = ApiKey(
            id=202, owner_account_id=self.owner.id, key_prefix="other", name="Other",
            key_hash=self.legacy.digest("fixture-unbound-key"), scopes_json='["team.import"]', status="active",
        )
        self.db.add(other)
        await self.db.commit()
        payload = self.configuration()
        payload["sources"][0]["bindings"][0]["id"] = other.id
        await self.save_configuration(payload)
        await self.assert_invalid()
        with self.assertRaisesRegex(ApiKeyError, "API Key 无效"):
            await self.current.verify(self.db, "fixture-unbound-key", update_last_used=False)

    async def test_revoked_legacy_key_stays_revoked(self):
        await self.save_configuration()
        self.key.revoked_at = get_now()
        await self.db.commit()
        with self.assertRaisesRegex(ApiKeyError, "已撤销"):
            await self.current.verify(self.db, self.raw)
        self.assertIsNone(self.key.last_used_at)

    async def test_inactive_key_stays_rejected(self):
        await self.save_configuration()
        self.key.status = "revoked"
        await self.db.commit()
        with self.assertRaisesRegex(ApiKeyError, "已撤销"):
            await self.current.verify(self.db, self.raw)

    async def test_expired_legacy_key_stays_expired(self):
        await self.save_configuration()
        self.key.expires_at = get_now() - timedelta(seconds=10)
        await self.db.commit()
        with self.assertRaisesRegex(ApiKeyError, "已过期"):
            await self.current.verify(self.db, self.raw)
        self.assertIsNone(self.key.last_used_at)

    async def test_inactive_owner_stays_rejected(self):
        await self.save_configuration()
        self.owner.status = "disabled"
        await self.db.commit()
        with self.assertRaisesRegex(ApiKeyError, "所属账号不可用"):
            await self.current.verify(self.db, self.raw)
        self.assertIsNone(self.key.last_used_at)

    async def test_unscoped_legacy_row_gains_no_implicit_privileges(self):
        await self.save_configuration()
        self.key.scopes_json = "[]"
        await self.db.commit()
        with self.assertRaisesRegex(ApiKeyError, "未配置 scope"):
            await self.current.verify(self.db, self.raw)

    async def test_ip_allowlist_applies_to_migrated_key(self):
        await self.save_configuration()
        self.key.ip_allowlist_json = '["192.0.2.0/24"]'
        await self.db.commit()
        with self.assertRaises(ApiKeyIpDeniedError):
            await self.current.verify(self.db, self.raw, client_ip="198.51.100.1")
        self.assertIsNone(self.key.last_used_at)
        principal = await self.current.verify(self.db, self.raw, client_ip="192.0.2.10")
        self.assertEqual(principal.key_id, self.key.id)
        self.assertIsNotNone(self.key.last_used_at)

    async def test_revoked_current_match_never_falls_back_to_legacy(self):
        await self.save_configuration()
        current_row = ApiKey(
            id=203, owner_account_id=self.owner.id, key_prefix="new", name="Current",
            key_hash=self.current.digest(self.raw), scopes_json='["team.read"]', status="revoked",
        )
        self.db.add(current_row)
        await self.db.commit()
        with patch.object(self.current, "_find_migrated_key", new=AsyncMock(side_effect=AssertionError("fallback called"))):
            with self.assertRaisesRegex(ApiKeyError, "已撤销"):
                await self.current.verify(self.db, self.raw)


if __name__ == "__main__":
    unittest.main()
