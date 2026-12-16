import os
from pathlib import Path
import shutil
import subprocess

from jinja2 import Environment, FileSystemLoader, select_autoescape


def test_repair_form_on_desktop_and_mobile(tmp_path):
    output = Path(os.environ.get("AUDIT_EVIDENCE_RUN_DIR", tmp_path))
    env = Environment(loader=FileSystemLoader("app/templates"), autoescape=select_autoescape(["html"]))
    html = env.get_template("user/redeem.html").render(
        announcements=[], turnstile_enabled=False, turnstile_site_key="",
        ui_theme="ocean", ui_style="cartoon", remaining_spots=1, app_version="local-audit",
    )
    rendered = output / "synthetic-repair-page.html"
    rendered.write_text(html, encoding="utf-8")
    node = os.environ.get("NODE_EXECUTABLE") or shutil.which("node")
    assert node, "Node.js and Playwright are required for the browser UI test"
    result = subprocess.run([node, "tests/browser_repair_ui.mjs", str(rendered), str(output)],
                            capture_output=True, text=True, encoding="utf-8", timeout=120,
                            env=os.environ.copy())
    assert result.returncode == 0, result.stdout + result.stderr
