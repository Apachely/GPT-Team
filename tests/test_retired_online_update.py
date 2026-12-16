"""An upgrade must not resurrect the retired online-update attack surface."""
from pathlib import Path
from contextlib import closing
import unittest

from fastapi.testclient import TestClient
from app.config import settings
from app.main import app
from app.services.audit import ADMIN_WRITE_ACTIONS

ROOT = Path(__file__).resolve().parents[1]


class RetiredUpdateTests(unittest.TestCase):
    def test_routes_are_absent_and_return_404_for_all_credentials(self):
        paths = app.openapi()["paths"]
        with closing(TestClient(app, raise_server_exceptions=False)) as client:
            for name in ("check", "guide", "apply", "apply-status"):
                path = f"/admin/updates/{name}"
                self.assertNotIn(path, paths)
                self.assertNotIn(("POST", path), ADMIN_WRITE_ACTIONS)
                for headers in ({}, {"X-API-Key": "fixture-only"}):
                    for method in ("get", "post"):
                        with self.subTest(path=path, headers=headers, method=method):
                            self.assertEqual(getattr(client, method)(path, headers=headers).status_code, 404)

    def test_configuration_and_ui_do_not_advertise_updater(self):
        for key in ("update_control_dir", "update_check_enabled", "update_repository", "update_token"):
            self.assertNotIn(key, type(settings).model_fields)
        for name in ("app/templates/admin/settings/index.html", "frontend/src/views/Settings.vue",
                     "app/static/js/main.js", ".env.example", "docker-compose.yml"):
            source = (ROOT / name).read_text(encoding="utf-8")
            for marker in ("settingsUpdateApplyBtn", "latestUpdateAvailable",
                           "/admin/updates/", "UPDATE_CONTROL_DIR", "UPDATE_CHECK_ENABLED"):
                self.assertNotIn(marker, source, name)

    def test_server_side_executor_and_service_are_not_shipped(self):
        for name in ("app/services/update.py", "scripts/update_executor.py", "scripts/git_askpass.sh",
                     "deploy/team-manage-update-executor.service",
                     "deploy/team-manage-update-executor.env.example"):
            self.assertFalse((ROOT / name).exists(), name)
