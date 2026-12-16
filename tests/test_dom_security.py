import os
from pathlib import Path
import shutil
import subprocess

from pydantic import EmailStr, TypeAdapter


def test_member_email_cannot_inject_admin_dom_event_handlers():
    email = "audit'onpointerover='alert`1`'@example.com"
    assert str(TypeAdapter(EmailStr).validate_python(email)) == email
    node = os.environ.get("NODE_EXECUTABLE") or shutil.which("node")
    assert node, "Node.js and Playwright are required for the browser security test"
    environment = os.environ.copy()
    result = subprocess.run([node, "tests/browser_security.mjs"], capture_output=True,
                            text=True, encoding="utf-8", env=environment, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
