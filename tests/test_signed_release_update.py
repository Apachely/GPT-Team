import base64
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
import httpx
from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from app.dependencies.auth import get_principal
from app.middleware.csrf import CSRFMiddleware
from app.routes import system_update

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from release_trust import canonical, REPOSITORY, unpack_verified, verify_manifest, version_tuple


class SignedManifestTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        self.payload = {"schema": 1, "repository": REPOSITORY, "version": "3.9.0",
                        "archive": "team-manage.tar.gz", "size": 100, "sha256": "a" * 64}

    def envelope(self, payload):
        return {"payload": payload, "signature": base64.b64encode(self.key.sign(canonical(payload))).decode()}

    def test_signed_upgrade_allowed_but_same_version_and_downgrade_denied(self):
        self.assertEqual(verify_manifest(self.envelope(self.payload), self.public, "3.8.1"), self.payload)
        for version in ("3.9.0", "4.0.0"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                verify_manifest(self.envelope(self.payload), self.public, version)

    def test_tampering_and_wrong_source_are_denied(self):
        envelope = self.envelope(self.payload)
        envelope["payload"] = {**self.payload, "sha256": "b" * 64}
        with self.assertRaises(Exception):
            verify_manifest(envelope, self.public, "3.8.1")
        for changes in ({"repository": "attacker/repo"}, {"size": 1000000000},
                        {"archive": "../../bad"}, {"version": "3.9.0;reboot"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                verify_manifest(self.envelope({**self.payload, **changes}), self.public, "3.8.1")

    def test_versions_sort_numerically_not_release_api_order(self):
        self.assertGreater(version_tuple("v3.10.0"), version_tuple("3.9.9"))

    def test_archive_rejects_traversal_links_runtime_data_and_duplicates(self):
        for name, kind in (("../escape.py", "file"), ("/root/file.py", "file"),
                           ("app/link", "link"), ("data/live.db", "file"),
                           (".env", "file"), ("app/duplicate.py", "duplicate")):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                archive = Path(directory) / "release.tar.gz"
                with tarfile.open(archive, "w:gz") as tar:
                    item = tarfile.TarInfo(name)
                    if kind == "link":
                        item.type = tarfile.SYMTYPE
                        item.linkname = "/etc/passwd"
                        tar.addfile(item)
                    else:
                        item.size = 1
                        tar.addfile(item, io.BytesIO(b"x"))
                        if kind == "duplicate":
                            tar.addfile(item, io.BytesIO(b"x"))
                payload = {**self.payload, "size": archive.stat().st_size,
                           "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
                with self.assertRaises(ValueError):
                    unpack_verified(archive, Path(directory) / "extracted", payload)


class UpdateAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfigured_status_includes_version_and_bundled_notes(self):
        with patch.object(system_update.settings, "release_update_socket", ""):
            result = await system_update.status({"principal_id": 1})
        self.assertFalse(result["enabled"])
        self.assertTrue(result["current_version"])
        self.assertIsInstance(result["current_release"]["items"], list)
        self.assertEqual(result["rollback_versions"], [])

    async def test_status_preserves_update_history_and_backup_capabilities(self):
        remote = {"enabled": True, "current_version": "3.9.0",
                  "history": [{"id": "done", "status": "succeeded"}],
                  "rollback_versions": [{"id": "backup", "version": "3.8.2", "can_rollback": False}]}
        with patch.object(system_update, "control", AsyncMock(return_value=remote)):
            result = await system_update.status({"principal_id": 1})
        self.assertEqual(result["history"], remote["history"])
        self.assertEqual(result["rollback_versions"], remote["rollback_versions"])

    async def test_only_admin_session_can_check_and_apply(self):
        app = FastAPI()
        app.include_router(system_update.router)
        for role in ("agent", "customer", "super_admin"):
            async def principal():
                return {"principal_id": 1, "role": role}
            app.dependency_overrides[get_principal] = principal
            with patch.object(system_update, "control", AsyncMock(return_value={"success": True, "enabled": True})) as control:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                    response = await client.post("/admin/system-update/check")
                self.assertEqual(response.status_code, 200 if role == "super_admin" else 403)
                self.assertEqual(control.await_count, 1 if role == "super_admin" else 0)

    async def test_cookie_write_without_csrf_is_denied(self):
        app = FastAPI()
        app.include_router(system_update.router)
        app.add_middleware(CSRFMiddleware)
        app.add_middleware(SessionMiddleware, secret_key="test-only")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post("/admin/system-update/check", headers={"Origin": "https://attacker.invalid"})
        self.assertEqual(response.status_code, 403)
