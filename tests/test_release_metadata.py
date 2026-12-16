import json
import hashlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from dotenv import dotenv_values
from app import __version__

ROOT = Path(__file__).resolve().parents[1]


class ReleaseMetadataTests(unittest.TestCase):
    def test_release_metadata_matches_application_version(self):
        self.assertEqual(json.loads((ROOT / '.release.json').read_text())['version'], __version__)

    def test_console_package_matches_application_version(self):
        self.assertEqual(json.loads((ROOT / 'frontend/package.json').read_text())['version'], __version__)

    def test_environment_example_does_not_pin_an_old_version(self):
        self.assertNotIn('APP_VERSION', dotenv_values(ROOT / '.env.example'))

    def test_release_manifest_has_portable_line_endings(self):
        self.assertNotIn(b"\r\n", (ROOT / "release-manifest.json").read_bytes())

    def test_release_manifest_matches_current_files_and_snapshot(self):
        release = json.loads((ROOT / '.release.json').read_text(encoding='utf-8'))
        manifest = json.loads((ROOT / 'release-manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['version'], __version__)
        self.assertEqual(manifest['snapshot'], release['snapshot'])
        for name, digest in manifest['files'].items():
            with self.subTest(file=name):
                file = ROOT / name
                self.assertTrue(file.is_file(), name)
                self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest, name)

    def test_signed_release_archive_contains_repository_files(self):
        with tempfile.TemporaryDirectory(prefix="team-release-test-") as directory:
            key_path = Path(directory) / "signing.key"
            output = Path(directory) / "output"
            subprocess.run(
                [
                    sys.executable,
                    "scripts/sign_release.py",
                    "--key",
                    str(key_path),
                    "--init-key",
                ],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    sys.executable,
                    "scripts/sign_release.py",
                    "--key",
                    str(key_path),
                    "--output",
                    str(output),
                ],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            archive = output / "team-manage.tar.gz"
            self.assertGreater(archive.stat().st_size, 1000)
            with tarfile.open(archive, "r:gz") as tar:
                names = set(tar.getnames())
            self.assertIn("app/main.py", names)
            self.assertIn("release-manifest.json", names)
            self.assertNotIn("work", {Path(name).parts[0] for name in names})
