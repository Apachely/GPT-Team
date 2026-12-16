"""Exercise the status exception with an isolated Nginx, never the live site."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request


@unittest.skipUnless(sys.platform != "win32" and shutil.which("nginx"), "Requires Linux Nginx")
class UpdateStatusProxyTests(unittest.TestCase):
    def test_maintenance_is_explicit_without_bypassing_auth_or_update_controls(self):
        class Backend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.headers.get("X-Test-Upstream-Failure"):
                    code, body = 503, {"code": "updater_unavailable"}
                elif self.headers.get("Cookie") == "synthetic=admin":
                    code, body = 200, {"authorized": True}
                else:
                    code, body = 401, {"detail": "Authentication required"}
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                self.send_response(403)
                self.end_headers()

        backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        process = None
        try:
            with tempfile.TemporaryDirectory(prefix="team-update-nginx-test-") as directory:
                root = Path(directory)
                root.chmod(0o755)
                marker = root / "maintenance"
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                upstream = f"http://127.0.0.1:{backend.server_port}"
                source = Path(__file__).resolve().parents[1] / "deploy/nginx-update-status.conf"
                snippet = source.read_text().replace(
                    "/var/lib/team-manage-update/control/maintenance", str(marker)
                ).replace("http://127.0.0.1:8008", upstream)
                config = root / "nginx.conf"
                config.write_text(
                    f"pid {root}/nginx.pid; error_log stderr warn;\n"
                    "events { worker_connections 64; }\nhttp { access_log off; server {\n"
                    f"listen 127.0.0.1:{port};\n"
                    "error_page 503 @generic_maintenance;\n"
                    'location @generic_maintenance { return 503 "maintenance page"; }\n'
                    f"location / {{ if (-f {marker}) {{ return 503; }} proxy_pass {upstream}; }}\n"
                    + snippet + "\n} }\n"
                )
                command = [shutil.which("nginx"), "-p", str(root), "-c", str(config)]
                subprocess.run(command + ["-t"], capture_output=True, check=True, timeout=10)
                process = subprocess.Popen(command + ["-g", "daemon off;"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def request(path, *, method="GET", headers=None):
                    req = urllib.request.Request(f"http://127.0.0.1:{port}" + path, method=method, headers=headers or {})
                    try:
                        response = opener.open(req, timeout=3)
                    except urllib.error.HTTPError as error:
                        response = error
                    with response:
                        return response.status, response.headers, response.read()

                try:
                    for attempt in range(50):
                        try:
                            result = request("/admin/system-update/status")
                            break
                        except urllib.error.URLError:
                            if process.poll() is not None:
                                self.fail("Isolated Nginx failed to start")
                            time.sleep(0.05)
                    else:
                        self.fail("Isolated Nginx startup timed out")
                    self.assertEqual(result[0], 401)
                    self.assertEqual(request("/admin/system-update/status", headers={"Cookie": "synthetic=admin"})[0], 200)
                    self.assertEqual(request("/admin/system-update/apply", method="POST")[0], 403)
                    code, headers, body = request("/admin/system-update/status", headers={"X-Test-Upstream-Failure": "1"})
                    self.assertEqual(code, 503)
                    self.assertEqual(json.loads(body)["code"], "updater_unavailable")
                    marker.write_text("synthetic-job-never-exposed")
                    marker.chmod(0o644)
                    code, headers, body = request("/admin/system-update/status")
                    self.assertEqual(code, 503)
                    self.assertEqual(headers["Content-Type"], "application/json")
                    self.assertIn("no-store", headers["Cache-Control"])
                    self.assertEqual(headers["Retry-After"], "3")
                    self.assertEqual(json.loads(body)["code"], "update_maintenance")
                    self.assertNotIn(b"synthetic-job", body)
                    self.assertEqual(request("/admin/system-update/apply", method="POST")[0], 503)
                    self.assertEqual(request("/pay/epay/notify")[0], 503)
                    self.assertEqual(request("/agent/orders")[0], 503)
                    marker.unlink()
                    self.assertEqual(request("/admin/system-update/status")[0], 401)
                finally:
                    process.send_signal(signal.SIGQUIT)
                    try:
                        process.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate(timeout=5)
        finally:
            backend.shutdown()
            backend.server_close()
            thread.join(timeout=5)
