"""Guard the deployment cache scope against caching business or session data."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ConsoleStaticCacheConfigTests(unittest.TestCase):
    def test_only_hash_named_console_scripts_and_styles_match(self):
        text = (ROOT / "deploy/nginx-console-assets-location.conf").read_text()
        pattern = re.search(r'location ~ "([^"]+)"', text).group(1)
        for path in ("/static/console/assets/index-Bqa0swRo.js",
                     "/static/console/assets/element-plus-CO-0wZgi.css"):
            self.assertIsNotNone(re.fullmatch(pattern, path))
        for path in ("/admin-v2/", "/agent/orders", "/pay/epay/notify",
                     "/static/console/index.html", "/static/js/csrf.js",
                     "/static/console/assets/index.js",
                     "/static/console/assets/user-data.json",
                     "/static/console/assets/../private-12345678.js"):
            with self.subTest(path=path):
                self.assertIsNone(re.fullmatch(pattern, path))

    def test_static_caching_cannot_forward_session_credentials(self):
        text = (ROOT / "deploy/nginx-console-assets-location.conf").read_text()
        for header in ("Cookie", "Authorization", "X-Admin-API-Key"):
            self.assertIn(f'proxy_set_header {header} "";', text)
        for header in ("Set-Cookie", "X-CSRF-Token", "Cache-Control", "Vary"):
            self.assertIn(f"proxy_hide_header {header};", text)
        self.assertIn('add_header Vary "Accept-Encoding" always;', text)
        self.assertIn("proxy_cache off;", text)

    def test_only_successful_asset_responses_are_immutable(self):
        text = (ROOT / "deploy/nginx-console-assets-map.conf").read_text()
        self.assertIn('default "no-store";', text)
        statuses = re.findall(r'^\s*(\d+) "public, max-age=31536000, immutable";', text, re.M)
        self.assertEqual(statuses, ["200", "206", "304"])
