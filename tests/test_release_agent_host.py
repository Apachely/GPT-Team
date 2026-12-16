import base64
import importlib.util
import json
import io
from pathlib import Path
import socket
import ssl
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request
import sqlite3
from contextlib import closing

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from release_trust import canonical, REPOSITORY
if sys.platform != "win32":
    from release_agent import (GiteeAssetRedirect, GiteeTunnelHTTPSHandler, GiteeAddressHTTPSHandler,
                               InsufficientSpaceError, ReleaseAgent, failure_message)
    import fcntl


@unittest.skipIf(sys.platform == "win32", "Host agent is Linux-only")
class HostAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "evidence").mkdir()
        (self.root / "deployment.json").write_text(json.dumps({"version": "3.8.1"}))
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        self.agent = ReleaseAgent({"root": str(self.root), "socket": str(self.root / "run/control.sock"),
                                   "public_key": self.public})
        self.payload = {"schema": 1, "repository": REPOSITORY, "version": "3.10.0",
                        "archive": "team-manage.tar.gz", "size": 1234, "sha256": "a" * 64}
        self.envelope = {"payload": self.payload,
                         "signature": base64.b64encode(self.key.sign(canonical(self.payload))).decode()}

    def tearDown(self):
        self.temp.cleanup()

    def test_launch_preserves_production_persistent_mounts(self):
        with patch.object(self.agent, "run") as run:
            self.agent.launch("synthetic-image", "synthetic-app", None)
        args = run.call_args.args[0]
        mounts = [args[index + 1] for index, value in enumerate(args) if value == "-v"]
        self.assertIn(f"{self.root}/data:/app/data", mounts)
        self.assertIn(f"{self.root}/data/register-state:/app/app/data", mounts)
        self.assertIn(f"{self.root}/.env:/app/.env:ro", mounts)
        self.assertIn(f"{self.agent.control}:/run/team-update:ro", mounts)

    def test_gitee_specific_attachment_endpoint_and_semantic_sorting(self):
        seen = []
        def fetch(url, limit):
            seen.append(url)
            if "/attach_files/10/download" in url:
                return json.dumps(self.envelope).encode()
            if "/attach_files?" in url:
                return json.dumps([{"id": 10, "name": "team-manage-release.json"},
                                   {"id": 11, "name": "team-manage.tar.gz"}]).encode()
            return json.dumps([{"id": 1, "tag_name": "v3.9.0", "assets": []},
                               {"id": 2, "tag_name": "v3.10.0", "assets": []}]).encode()
        with patch.object(self.agent, "fetch", side_effect=fetch):
            result = self.agent.check()
        self.assertEqual(result["available"]["version"], "3.10.0")
        self.assertEqual(result["available"]["release_id"], 2)
        self.assertIn("/releases/2/attach_files/11/download", self.agent.release["url"])
        self.assertTrue(any("/releases/2/attach_files?" in url for url in seen))

    def test_network_error_clears_stale_release_and_remains_visible(self):
        self.agent.available = {"version": "9.0.0"}
        with patch.object(self.agent, "fetch", side_effect=urllib.error.URLError("fixture timeout")):
            with self.assertRaises(urllib.error.URLError):
                self.agent.check()
        state = self.agent.status()
        self.assertIsNone(state["available"])
        self.assertIsNotNone(state["check_error"])
        self.assertIsNotNone(state["checked_at"])

    def test_untrusted_url_never_reaches_network(self):
        for url in ("http://gitee.com/api/v5/", "https://evil.example/release",
                    "https://gitee.com@127.0.0.1/release",
                    "https://gitee.com/api/v5/repos/other/repo/releases"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.agent.fetch(url, 100)

    def test_gitee_cdn_handoff_strips_all_repository_credentials(self):
        source = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases/1/attach_files/2/download"
        request = urllib.request.Request(source, headers={
            "Authorization": "token synthetic-secret", "Cookie": "synthetic-cookie",
            "Referer": "https://gitee.com/private", "Proxy-Authorization": "synthetic-proxy",
        })
        request.add_unredirected_header("X-Private", "synthetic")
        target = ("https://foruda.gitee.com/attach_file/123/team-manage.tar.gz"
                  "?token=synthetic-cdn-signature&ts=123&attname=team-manage.tar.gz")
        redirect = GiteeAssetRedirect().redirect_request(request, None, 302, "", {}, target)
        self.assertEqual(redirect.full_url, target)
        self.assertEqual(redirect.get_method(), "GET")
        self.assertEqual(dict(redirect.header_items()), {
            "Accept": "application/octet-stream", "User-agent": "TeamManage-SignedUpdater"})
        self.assertEqual(redirect.unredirected_hdrs, {})
        with self.assertRaises(ValueError):
            GiteeAssetRedirect().redirect_request(redirect, None, 302, "", {}, target)
        with self.assertRaises(ValueError):
            self.agent.fetch(target, 100)

    def test_gitee_cdn_rejects_untrusted_redirects(self):
        source = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases/1/attach_files/2/download"
        target = ("https://foruda.gitee.com/attach_file/123/team-manage-release.json"
                  "?token=synthetic&ts=123&attname=team-manage-release.json")
        handler = GiteeAssetRedirect()
        rejected = (
            target.replace("https:", "http:"),
            target.replace("foruda.gitee.com", "evil.example"),
            target.replace("foruda.gitee.com", "foruda.gitee.com.evil.example"),
            target.replace("foruda.gitee.com", "user@foruda.gitee.com"),
            target.replace("foruda.gitee.com", "foruda.gitee.com:444"),
            target.replace("/attach_file/123/", "/attach_file/../"),
            target.replace("/attach_file/123/", "/attach_file/%2e%2e/"),
            target + "#fragment",
            target + "&token=duplicate",
            target + "&access_token=synthetic-repository-secret",
            target.replace("token=synthetic", "token="),
            target.replace("&ts=123", "&ts=not-a-timestamp"),
            target.replace("attname=team-manage-release.json", "attname=other.json"),
            target + "\n",
        )
        for url in rejected:
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(urllib.request.Request(source), None, 302, "", {}, url)
        for url in (source.replace("/download", ""), source.replace(REPOSITORY, "other/repo"),
                    source.replace("/releases/1/attach_files/2/download", "/releases"), source + "?q=1"):
            with self.subTest(source=url), self.assertRaises(ValueError):
                handler.redirect_request(urllib.request.Request(url), None, 302, "", {}, target)
        for code in (301, 303, 307, 308):
            with self.subTest(code=code), self.assertRaises(ValueError):
                handler.redirect_request(urllib.request.Request(source), None, code, "", {}, target)
        with self.assertRaises(ValueError):
            handler.redirect_request(urllib.request.Request(source, data=b"post"), None, 302, "", {}, target)

    def test_cdn_uses_direct_certificate_verified_https_not_gitee_tunnel(self):
        import ssl
        source = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases/1/attach_files/2/download"
        target = ("https://foruda.gitee.com/attach_file/123/team-manage.tar.gz"
                  "?token=synthetic&ts=123&attname=team-manage.tar.gz")
        request = GiteeAssetRedirect().redirect_request(
            urllib.request.Request(source), None, 302, "", {}, target)
        handler = GiteeTunnelHTTPSHandler(19443)
        with patch.object(handler, "do_open") as do_open:
            handler.https_open(request)
        factory = do_open.call_args.args[0]
        connection = factory("foruda.gitee.com", timeout=12)
        self.assertEqual(connection.host, "foruda.gitee.com")
        self.assertTrue(connection._context.check_hostname)
        self.assertEqual(connection._context.verify_mode, ssl.CERT_REQUIRED)

    def test_explicit_cdn_tunnel_preserves_cdn_hostname(self):
        import ssl
        source = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases/1/attach_files/2/download"
        target = ("https://foruda.gitee.com/attach_file/123/team-manage.tar.gz"
                  "?token=synthetic&ts=123&attname=team-manage.tar.gz")
        request = GiteeAssetRedirect().redirect_request(
            urllib.request.Request(source), None, 302, "", {}, target)
        handler = GiteeTunnelHTTPSHandler(19443, 19444)
        with patch.object(handler, "do_open") as do_open:
            handler.https_open(request)
        factory = do_open.call_args.args[0]
        connection = factory("foruda.gitee.com", timeout=12)
        self.assertTrue(connection._context.check_hostname)
        self.assertEqual(connection._context.verify_mode, ssl.CERT_REQUIRED)
        with patch("release_agent.socket.create_connection") as connect:
            connection._create_connection(("foruda.gitee.com", 443), 12)
        connect.assert_called_once_with(("127.0.0.1", 19444), 12, None)
        with self.assertRaises(ValueError):
            factory("gitee.com", timeout=12)
        with self.assertRaises(ValueError):
            connection._create_connection(("gitee.com", 443), 12)
        for port in (True, "19444", 443, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                GiteeTunnelHTTPSHandler(19443, port)

    def test_cdn_tunnel_cannot_be_silently_ignored(self):
        self.agent.config["gitee_cdn_tunnel_port"] = 19444
        with patch("release_agent.urllib.request.build_opener") as build, self.assertRaises(ValueError):
            self.agent.fetch("https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases", 100)
        build.assert_not_called()

    def test_tunnel_preserves_tls_hostname_and_certificate_verification(self):
        import ssl
        import urllib.request
        handler = GiteeTunnelHTTPSHandler(19443)
        request = urllib.request.Request("https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases")
        with patch.object(handler, "do_open") as do_open:
            handler.https_open(request)
        factory = do_open.call_args.args[0]
        connection = factory("gitee.com", timeout=12)
        self.assertEqual(connection.host, "gitee.com")
        self.assertEqual(connection.port, 443)
        self.assertTrue(connection._context.check_hostname)
        self.assertEqual(connection._context.verify_mode, ssl.CERT_REQUIRED)
        with patch("release_agent.socket.create_connection") as connect:
            connection._create_connection(("gitee.com", 443), 12)
        connect.assert_called_once_with(("127.0.0.1", 19443), 12, None)
        with self.assertRaises(ValueError):
            connection._create_connection(("other.example", 443), 12)
        for host in ("other.example", "gitee.com:444", "127.0.0.1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                factory(host, timeout=12)

    def test_tunnel_rejects_invalid_configuration(self):
        for port in (0, 443, -1, 65536, True, "19443", 19443.0):
            with self.subTest(port=port), self.assertRaises(ValueError):
                GiteeTunnelHTTPSHandler(port)

    def test_tunnel_bypasses_ambient_proxies_without_changing_request_destination(self):
        import urllib.request
        self.agent.config["gitee_tunnel_port"] = 19443
        self.agent.config["token"] = "synthetic-token"
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"[]"
        opener = MagicMock()
        opener.open.return_value = response
        url = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases"
        with patch("release_agent.urllib.request.build_opener", return_value=opener) as build:
            self.assertEqual(self.agent.fetch(url, 100), b"[]")
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(item, GiteeTunnelHTTPSHandler) for item in handlers))
        proxies = next(item for item in handlers if isinstance(item, urllib.request.ProxyHandler))
        self.assertEqual(proxies.proxies, {})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_header("Authorization"), "token synthetic-token")

    def test_unavailable_tunnel_reports_failure_without_direct_fallback(self):
        import urllib.request
        self.agent.config["gitee_tunnel_port"] = 19443
        with patch("release_agent.socket.create_connection", side_effect=ConnectionRefusedError) as connect, \
                patch("release_agent.time.sleep"):
            with self.assertRaises(urllib.error.URLError):
                self.agent.fetch("https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases", 100)
        self.assertEqual(connect.call_count, 3)
        for call in connect.call_args_list:
            self.assertEqual(call.args, (("127.0.0.1", 19443), 12, None))

    def test_transient_read_retries_are_bounded_and_can_recover(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b"[]"
        opener = MagicMock()
        opener.open.side_effect = [urllib.error.URLError(TimeoutError()), response]
        with patch("release_agent.urllib.request.build_opener", return_value=opener), \
                patch("release_agent.time.sleep") as sleep:
            self.assertEqual(self.agent.fetch(
                "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases", 100), b"[]")
        self.assertEqual(opener.open.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_certificate_and_http_errors_are_not_retried(self):
        import ssl
        url = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases"
        for error in (urllib.error.URLError(ssl.SSLCertVerificationError("synthetic certificate mismatch")),
                      urllib.error.HTTPError(url, 401, "unauthorized", None, None),
                      urllib.error.HTTPError(url, 403, "forbidden", None, None),
                      ValueError("redirect rejected")):
            with self.subTest(error=type(error).__name__):
                opener = MagicMock()
                opener.open.side_effect = error
                with patch("release_agent.urllib.request.build_opener", return_value=opener), \
                        patch("release_agent.time.sleep") as sleep, self.assertRaises(type(error)):
                    self.agent.fetch(url, 100)
                self.assertEqual(opener.open.call_count, 1)
                sleep.assert_not_called()

    def test_restart_blocks_an_interrupted_job(self):
        with self.agent.db() as db:
            db.execute("""INSERT INTO update_jobs(id,version,status,started_at)
                VALUES('interrupted','3.9.0','switching','2026-01-01')""")
        restarted = ReleaseAgent(self.agent.config)
        self.assertEqual(restarted.status()["job"]["status"], "recovery_required")
        with self.assertRaises(ValueError):
            restarted.apply({})

    def test_check_does_not_block_during_update(self):
        self.agent.mutex.acquire()
        try:
            self.assertFalse(self.agent.start_check()["checking"])
        finally:
            self.agent.mutex.release()

    def seed_execution(self):
        previous = {"version": "3.8.1", "container": "synthetic-app", "image": "synthetic-old"}
        self.agent.state_path.write_text(json.dumps(previous))
        for folder in ("incoming", "releases", "backups", "data"):
            (self.root / folder).mkdir()
        (self.root / ".env").write_text("SYNTHETIC_ONLY=true")
        with closing(sqlite3.connect(self.root / "data/team_manage.db")) as db:
            db.execute("CREATE TABLE balances(value INTEGER)")
            db.execute("INSERT INTO balances VALUES(100)")
            db.commit()
        with self.agent.db() as db:
            db.execute("""INSERT INTO update_jobs(id,version,status,started_at)
                VALUES('execution','3.10.0','queued','2026-01-01')""")
        return previous

    def test_losing_file_lock_preserves_other_maintenance_and_active_job(self):
        self.seed_execution()
        gate = self.agent.control / "maintenance"
        gate.write_text("other-task")
        with (self.root / "update.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.agent.db() as db:
                db.execute("UPDATE update_jobs SET status='switching'")
            restarted = ReleaseAgent(self.agent.config)
            self.assertEqual(restarted.status()["job"]["status"], "switching")
            self.agent.mutex.acquire()
            with patch.object(self.agent, "fetch") as fetch:
                self.agent.execute("execution", {})
            fetch.assert_not_called()
            self.assertEqual(gate.read_text(), "other-task")
            self.assertEqual(self.agent.status()["job"]["status"], "failed")
            self.assertFalse(self.agent.mutex.locked())

    def test_preexisting_maintenance_without_lock_is_preserved(self):
        self.seed_execution()
        gate = self.agent.control / "maintenance"
        gate.write_text("manual-maintenance")
        self.agent.mutex.acquire()
        self.agent.execute("execution", {})
        self.assertEqual(gate.read_text(), "manual-maintenance")

    def test_failed_candidate_restores_database_before_opening_access(self):
        previous = self.seed_execution()
        gate = self.agent.control / "maintenance"
        def launch(*args):
            self.assertTrue(gate.exists())
            with closing(sqlite3.connect(self.root / "data/team_manage.db")) as db:
                db.execute("UPDATE balances SET value=999")
                db.commit()
        commands = []
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=lambda args, log: commands.append(args)), \
             patch.object(self.agent, "launch", side_effect=launch), \
             patch.object(self.agent, "healthy", side_effect=[False, True]), \
             patch("release_agent.subprocess.check_output", return_value=b"candidate-id"):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "rolled_back")
        self.assertFalse(gate.exists())
        self.assertEqual(self.agent.deployment(), previous)
        with closing(sqlite3.connect(self.root / "data/team_manage.db")) as db:
            self.assertEqual(db.execute("SELECT value FROM balances").fetchone()[0], 100)
        self.assertTrue(any(args[:3] == ["docker", "rm", "-f"] for args in commands))

    def test_failed_container_removal_keeps_data_and_maintenance(self):
        self.seed_execution()
        def run(args, log):
            if args[:3] == ["docker", "rm", "-f"]:
                raise RuntimeError("synthetic daemon unavailable")
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=run), patch.object(self.agent, "launch"), \
             patch.object(self.agent, "healthy", return_value=False), \
             patch("release_agent.subprocess.check_output", return_value=b"candidate-id"):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "recovery_required")
        self.assertEqual((self.agent.control / "maintenance").read_text(), "execution")
        self.assertFalse((self.root / "backups/execution-failed-data").exists())

    def test_success_commits_state_before_resuming_workers(self):
        self.seed_execution()
        gate = self.agent.control / "maintenance"
        def ready(*args):
            self.assertEqual(gate.read_text(), "execution")
            return True
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run"), patch.object(self.agent, "launch"), \
             patch.object(self.agent, "healthy", side_effect=ready):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "succeeded")
        self.assertEqual(self.agent.deployment()["version"], "3.10.0")
        self.assertFalse(gate.exists())
        self.assertTrue((self.root / "backups/execution/data/team_manage.db").exists())

    def test_explicit_public_routes_preserve_tls_and_restrict_destinations(self):
        handler = GiteeAddressHTTPSHandler({"gitee.com": "180.76.199.13"})
        request = urllib.request.Request("https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases")
        with patch.object(handler, "do_open") as do_open:
            handler.https_open(request)
        connection = do_open.call_args.args[0]("gitee.com", timeout=12)
        self.assertEqual(connection.host, "gitee.com")
        self.assertTrue(connection._context.check_hostname)
        self.assertEqual(connection._context.verify_mode, ssl.CERT_REQUIRED)
        with patch("release_agent.socket.create_connection") as connect:
            connection._create_connection(("gitee.com", 443), 12)
        connect.assert_called_once_with(("180.76.199.13", 443), 12, None)
        for host in ("foruda.gitee.com", "evil.example"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                handler.https_open(urllib.request.Request("https://" + host + "/releases"))
        for routes in ({}, [], {"evil.example": "180.76.199.13"}, {"gitee.com": "localhost"},
                       {"gitee.com": "127.0.0.1"}, {"gitee.com": "10.0.0.1"},
                       {"gitee.com": "::1"}, {"gitee.com": True}):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                GiteeAddressHTTPSHandler(routes)

    def test_address_route_bypasses_proxies_and_cannot_mix_with_tunnel(self):
        self.agent.config["gitee_connect_addresses"] = {"gitee.com": "180.76.199.13"}
        self.agent.config["token"] = "synthetic-secret"
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(b"[]")
        url = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases"
        with patch("release_agent.urllib.request.build_opener", return_value=opener) as build:
            self.assertEqual(self.agent.fetch(url, 100), b"[]")
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(item, GiteeAddressHTTPSHandler) for item in handlers))
        self.assertEqual(next(h.proxies for h in handlers if isinstance(h, urllib.request.ProxyHandler)), {})
        self.assertEqual(opener.open.call_args.args[0].get_header("Authorization"), "token synthetic-secret")
        self.agent.config["gitee_tunnel_port"] = 19443
        with patch("release_agent.urllib.request.build_opener") as build, self.assertRaises(ValueError):
            self.agent.fetch(url, 100)
        build.assert_not_called()

    def test_streamed_download_reports_bytes_and_enforces_limit(self):
        url = "https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases"
        blob = b"x" * (64 * 1024 + 17)
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(blob)
        values = []
        with patch("release_agent.urllib.request.build_opener", return_value=opener):
            self.assertEqual(self.agent.fetch(url, len(blob), on_progress=values.append), blob)
        self.assertEqual(values, [0, 64 * 1024, len(blob)])
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 30)
        opener.open.return_value = io.BytesIO(blob)
        with patch("release_agent.urllib.request.build_opener", return_value=opener), self.assertRaises(ValueError):
            self.agent.fetch(url, 100, on_progress=lambda value: None)

    def test_streamed_retry_resets_byte_count(self):
        partial = MagicMock()
        partial.__enter__.return_value.read.side_effect = [b"partial", TimeoutError()]
        opener = MagicMock()
        opener.open.side_effect = [partial, io.BytesIO(b"complete")]
        values = []
        with patch("release_agent.urllib.request.build_opener", return_value=opener), patch("release_agent.time.sleep"):
            result = self.agent.fetch("https://gitee.com/api/v5/repos/" + REPOSITORY + "/releases",
                                      100, on_progress=values.append)
        self.assertEqual(result, b"complete")
        self.assertEqual(values, [0, 7, 0, 8])

    def test_progress_survives_restart_and_legacy_database_migrates(self):
        with self.agent.db() as db:
            db.execute("DROP TABLE update_jobs")
            db.execute("""CREATE TABLE update_jobs(
                id TEXT PRIMARY KEY, version TEXT, status TEXT, message TEXT,
                actor_id TEXT, sha256 TEXT, started_at TEXT, updated_at TEXT,
                backup_path TEXT, previous_image TEXT)""")
            db.execute("INSERT INTO update_jobs(id,status,started_at) VALUES('old','failed','2026-01-01')")
        migrated = ReleaseAgent(self.agent.config)
        self.assertIsNone(migrated.status()["job"]["progress"])
        migrated.progress("old", "downloading", "synthetic", progress=17, completed_bytes=10, total_bytes=20)
        migrated.progress("old", "failed", "synthetic failure")
        restarted = ReleaseAgent(self.agent.config)
        self.assertEqual(restarted.status()["job"]["progress"], 17)
        self.assertIsNone(restarted.status()["job"]["completed_bytes"])
        self.assertEqual(restarted.status()["backup_policy"]["keep"], 2)
        for keep in (0, 1, 11, True, "2"):
            with self.subTest(keep=keep), self.assertRaises(ValueError):
                ReleaseAgent({**self.agent.config, "backup_keep": keep})

    def test_backup_copies_all_bytes_and_preserves_integrity(self):
        self.seed_execution()
        (self.root / "data/nested").mkdir()
        blob = b"fixture" * 200000
        (self.root / "data/nested/asset.bin").write_bytes(blob)
        backup = self.root / "backups/copy-test"
        backup.mkdir()
        self.agent.copy_backup(self.root / "data", backup, "execution")
        self.assertEqual((backup / "data/nested/asset.bin").read_bytes(), blob)
        job = self.agent.status()["job"]
        self.assertEqual(job["progress"], 89)
        self.assertEqual(job["completed_bytes"], job["total_bytes"])
        with closing(sqlite3.connect(backup / "data/team_manage.db")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_backup_switch_is_explicit_boolean_and_survives_restart(self):
        self.assertTrue(self.agent.status()["backup_policy"]["enabled"])
        config = {**self.agent.config, "backup_enabled": False}
        disabled = ReleaseAgent(config)
        self.assertEqual(disabled.status()["backup_policy"],
                         {"enabled": False, "keep": 0, "scope": "managed_successful_updates"})
        self.assertFalse(ReleaseAgent(config).backup_enabled)
        for value in (None, 0, 1, "", "false", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ReleaseAgent({**self.agent.config, "backup_enabled": value})

    def test_disabled_backup_reserves_only_build_headroom_without_scanning_data(self):
        data = MagicMock()
        data.rglob.side_effect = AssertionError("disabled backup must not size snapshots")
        disabled = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        self.assertEqual(disabled.required_space(data), 2 * 1024**3)
        data.rglob.assert_not_called()
        self.seed_execution()
        size = (self.root / "data/team_manage.db").stat().st_size
        self.assertEqual(self.agent.required_space(self.root / "data"), size * 3 + 2 * 1024**3)

    def test_disabled_backup_success_creates_no_snapshot_or_restore_metadata(self):
        self.seed_execution()
        self.agent = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        database = self.root / "data/team_manage.db"
        inode = database.stat().st_ino
        content = database.read_bytes()
        phases = []
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run"), patch.object(self.agent, "launch"), \
             patch.object(self.agent, "healthy", return_value=True), \
             patch.object(self.agent, "copy_backup") as copy, \
             patch("release_agent.shutil.copy2") as copy_config, \
             patch.object(self.agent, "prune_backups") as prune, \
             patch.object(self.agent, "progress", wraps=self.agent.progress) as progress:
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
            phases = [call.args[1] for call in progress.call_args_list]
        copy.assert_not_called()
        copy_config.assert_not_called()
        prune.assert_not_called()
        self.assertNotIn("backing_up", phases)
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(database.stat().st_ino, inode)
        self.assertEqual(database.read_bytes(), content)
        state = self.agent.status()
        self.assertEqual(state["job"]["status"], "succeeded")
        self.assertIn("未创建数据备份", state["job"]["message"])
        self.assertEqual(state["rollback_versions"], [])
        with self.agent.db() as db:
            self.assertIsNone(db.execute("SELECT backup_path FROM update_jobs WHERE id='execution'").fetchone()[0])
        self.assertFalse((self.agent.control / "maintenance").exists())
        self.assertEqual(self.agent.deployment()["version"], "3.10.0")

    def test_disabled_backup_failed_candidate_keeps_migrated_data_and_blocks_downgrade(self):
        previous = self.seed_execution()
        self.agent = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        database = self.root / "data/team_manage.db"
        inode = database.stat().st_ino
        commands = []
        def launch(*args):
            with closing(sqlite3.connect(database)) as db:
                db.execute("UPDATE balances SET value=999")
                db.execute("CREATE TABLE candidate_schema(value INTEGER)")
                db.commit()
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=lambda args, log: commands.append(args)), \
             patch.object(self.agent, "launch", side_effect=launch), \
             patch.object(self.agent, "healthy", return_value=False) as healthy, \
             patch("release_agent.subprocess.check_output", return_value=b"candidate-id"), \
             patch("release_agent.shutil.copytree") as restore:
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "recovery_required")
        self.assertIn("现有数据未删除或覆盖", self.agent.status()["job"]["message"])
        self.assertEqual((self.agent.control / "maintenance").read_text(), "execution")
        self.assertEqual(self.agent.deployment(), previous)
        self.assertEqual(database.stat().st_ino, inode)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT value FROM balances").fetchone()[0], 999)
            self.assertIsNotNone(db.execute("SELECT name FROM sqlite_master WHERE name='candidate_schema'").fetchone())
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(healthy.call_count, 1)
        restore.assert_not_called()
        self.assertEqual(commands[-1], ["docker", "stop", "--time", "45", "synthetic-app"])
        self.assertFalse(any(args[:2] in (["docker", "rm"], ["docker", "start"]) for args in commands))
        with self.assertRaises(ValueError):
            self.agent.apply({})

    def test_disabled_backup_build_failure_keeps_old_service_and_data(self):
        previous = self.seed_execution()
        self.agent = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        database = self.root / "data/team_manage.db"
        content = database.read_bytes()
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=RuntimeError("fixture build failed")) as run, \
             patch.object(self.agent, "launch") as launch:
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "failed")
        self.assertEqual(self.agent.deployment(), previous)
        self.assertEqual(database.read_bytes(), content)
        self.assertFalse((self.agent.control / "maintenance").exists())
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:2], ["docker", "build"])
        launch.assert_not_called()

    def test_disabled_backup_still_rechecks_space_before_stopping(self):
        self.seed_execution()
        self.agent = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run") as run, \
             patch("release_agent.shutil.disk_usage",
                   side_effect=[MagicMock(free=3 * 1024**3), MagicMock(free=1024**3)]):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "failed")
        self.assertIn("空间不足", self.agent.status()["job"]["message"])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][:2], ["docker", "build"])
        self.assertFalse((self.agent.control / "maintenance").exists())

    def test_disabled_backup_failure_before_candidate_restores_old_service_without_copying_data(self):
        previous = self.seed_execution()
        self.agent = ReleaseAgent({**self.agent.config, "backup_enabled": False})
        commands = []
        def run(args, log):
            commands.append(args)
            if args[:2] == ["docker", "rename"]:
                raise RuntimeError("fixture rename failure")
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=run), patch.object(self.agent, "launch") as launch, \
             patch.object(self.agent, "healthy", return_value=True), \
             patch("release_agent.shutil.copytree") as restore:
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "failed")
        self.assertEqual(self.agent.deployment(), previous)
        self.assertFalse((self.agent.control / "maintenance").exists())
        self.assertEqual(commands[-1], ["docker", "start", "synthetic-app"])
        launch.assert_not_called()
        restore.assert_not_called()

    def seed_managed_backups(self):
        parent = self.root / "backups"
        parent.mkdir()
        paths = []
        for index in range(4):
            ident = f"{index:032x}"
            path = parent / ident
            (path / "data").mkdir(parents=True)
            (path / ".env").write_text("SYNTHETIC=true")
            (path / "deployment.json").write_text('{"version":"3.8.1"}')
            (path / "managed-backup.json").write_text(json.dumps(
                {"schema": 1, "owner": "team-manage-updater", "job_id": ident}))
            with closing(sqlite3.connect(path / "data/team_manage.db")) as db:
                db.execute("CREATE TABLE fixture(value INTEGER)")
                db.commit()
            with self.agent.db() as db:
                db.execute("INSERT INTO update_jobs(id,status,started_at,backup_path) VALUES(?,?,?,?)",
                           (ident, "succeeded", f"2026-01-0{index + 1}", str(path)))
            paths.append(path)
        return paths

    def test_retention_keeps_two_and_leaves_manual_archives_and_history(self):
        paths = self.seed_managed_backups()
        manual = self.root / "backups/manual-snapshot"
        manual.mkdir()
        (manual / "evidence.txt").write_text("keep")
        self.agent.prune_backups()
        self.assertEqual([p.exists() for p in paths], [False, False, True, True])
        self.assertTrue((manual / "evidence.txt").exists())
        with self.agent.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM update_jobs").fetchone()[0], 4)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM update_jobs WHERE backup_path IS NULL").fetchone()[0], 2)

    def test_unowned_and_failed_backups_never_count_toward_retention(self):
        paths = self.seed_managed_backups()
        (paths[0] / "managed-backup.json").unlink()
        with self.agent.db() as db:
            db.execute("UPDATE update_jobs SET status='failed' WHERE id=?", (paths[1].name,))
        self.agent.prune_backups()
        self.assertTrue(all(p.exists() for p in paths))

    def test_recovery_or_active_jobs_block_all_cleanup(self):
        paths = self.seed_managed_backups()
        for status in ("recovery_required", "downloading", "backing_up"):
            with self.agent.db() as db:
                db.execute("UPDATE update_jobs SET status=? WHERE id=?", (status, paths[-1].name))
            self.agent.prune_backups()
            self.assertTrue(all(p.exists() for p in paths))

    def test_corrupt_retained_database_prevents_deletion(self):
        paths = self.seed_managed_backups()
        (paths[-1] / "data/team_manage.db").write_bytes(b"corrupted")
        with self.assertRaises(sqlite3.DatabaseError):
            self.agent.prune_backups()
        self.assertTrue(all(p.exists() for p in paths))

    def test_retention_rejects_symlinks_and_outside_paths(self):
        paths = self.seed_managed_backups()
        outside = self.root / "external"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        (paths[0] / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.agent.prune_backups()
        self.assertTrue(all(p.exists() for p in paths))
        (paths[0] / "link").unlink()
        with self.agent.db() as db:
            db.execute("UPDATE update_jobs SET backup_path=? WHERE id=?", (str(outside), paths[0].name))
        self.agent.prune_backups()
        self.assertTrue(paths[0].exists())
        self.assertTrue((outside / "keep.txt").exists())

    def test_cleanup_failure_cannot_rollback_a_committed_update(self):
        self.seed_execution()
        commands = []
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=lambda args, log: commands.append(args)), \
             patch.object(self.agent, "launch"), patch.object(self.agent, "healthy", return_value=True), \
             patch.object(self.agent, "prune_backups", side_effect=OSError("fixture cleanup failure")):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "succeeded")
        self.assertEqual(self.agent.status()["job"]["progress"], 100)
        self.assertTrue(self.agent.status()["job"]["cleanup_warning"])
        self.assertFalse((self.agent.control / "maintenance").exists())
        self.assertFalse(any(args[:3] == ["docker", "rm", "-f"] for args in commands))
        self.assertEqual(self.agent.deployment()["version"], "3.10.0")

    def test_disk_is_rechecked_after_build_before_stopping_application(self):
        self.seed_execution()
        commands = []
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=lambda args, log: commands.append(args)), \
             patch("release_agent.shutil.disk_usage", side_effect=[MagicMock(free=10**12), MagicMock(free=0)]):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(self.agent.status()["job"]["status"], "failed")
        self.assertIn("空间不足", self.agent.status()["job"]["message"])
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][:2], ["docker", "build"])
        self.assertFalse((self.agent.control / "maintenance").exists())

    def test_build_completes_before_maintenance_backup_and_switch(self):
        self.seed_execution()
        gate = self.agent.control / "maintenance"
        phases = []
        def run(args, log):
            if args[:2] == ["docker", "build"]:
                self.assertFalse(gate.exists())
                self.assertFalse((self.root / "backups/execution").exists())
                phases.append("built")
            elif args[:2] == ["docker", "stop"]:
                self.assertEqual(phases, ["built"])
                self.assertEqual(gate.read_text(), "execution")
                phases.append("stopped")
        def launch(*args):
            self.assertEqual(phases, ["built", "stopped"])
            self.assertTrue((self.root / "backups/execution/data/team_manage.db").is_file())
            self.assertTrue(gate.exists())
            phases.append("launched")
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=run), patch.object(self.agent, "launch", side_effect=launch), \
             patch.object(self.agent, "healthy", return_value=True):
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(phases, ["built", "stopped", "launched"])
        self.assertEqual(self.agent.status()["job"]["status"], "succeeded")
        self.assertFalse(gate.exists())

    def test_build_failure_never_stops_running_container_or_closes_access(self):
        previous = self.seed_execution()
        commands = []
        def run(args, log):
            commands.append(args)
            self.assertFalse((self.agent.control / "maintenance").exists())
            raise RuntimeError("synthetic build failure")
        with patch("release_agent.unpack_verified"), patch.object(self.agent, "fetch", return_value=b"fixture"), \
             patch.object(self.agent, "run", side_effect=run), patch.object(self.agent, "launch") as launch:
            self.agent.mutex.acquire()
            self.agent.execute("execution", {"payload": self.payload, "url": "synthetic"})
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][:2], ["docker", "build"])
        launch.assert_not_called()
        self.assertEqual(self.agent.status()["job"]["status"], "failed")
        self.assertEqual(self.agent.deployment(), previous)
        self.assertFalse((self.agent.control / "maintenance").exists())

    def test_download_errors_have_actionable_sanitized_messages(self):
        secret = "https://private.invalid/?token=do-not-print"
        cases = [
            (urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, secret)), "解析"),
            (urllib.error.URLError(TimeoutError(secret)), "超时"),
            (urllib.error.URLError(ssl.SSLCertVerificationError(secret)), "证书"),
            (urllib.error.HTTPError(secret, 403, secret, None, None), "HTTP 403"),
            (InsufficientSpaceError(secret), "空间不足"),
        ]
        for error, expected in cases:
            text = failure_message("downloading", error)
            self.assertIn(expected, text)
            self.assertNotIn(secret, text)
