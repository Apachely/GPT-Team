import tempfile
import unittest
from pathlib import Path

from app.config import Settings


class SettingsCompatibilityTests(unittest.TestCase):
    def test_existing_compose_and_retired_update_keys_do_not_block_startup(self):
        # Production .env files commonly outlive the code that consumes them;
        # Compose-only and retired update variables must therefore be ignored
        # by the application settings model.
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "APP_IMAGE=team-manage:3.0.1\n"
                "APP_BIND_ADDRESS=127.0.0.1\n"
                "UPDATE_CHECK_ENABLED=false\n"
                "UPDATE_REPOSITORY=https://example.invalid/repo\n"
                "UPSTREAM_TLS_VERIFY=false\n",
                encoding="utf-8",
            )
            config = Settings(_env_file=env_file)

        self.assertFalse(config.upstream_tls_verify)
        self.assertFalse(hasattr(config, "app_image"))
        self.assertFalse(hasattr(config, "update_repository"))

    def test_tls_verification_remains_enabled_by_default(self):
        self.assertTrue(Settings(_env_file=None).upstream_tls_verify)


if __name__ == "__main__":
    unittest.main()
