"""Camoufox launch smoke test (runs inside container)."""
from camoufox.sync_api import Camoufox

with Camoufox(headless=True) as browser:
    page = browser.new_page()
    page.goto("https://example.com", timeout=45000)
    print("TITLE:", page.title())
    ua = page.evaluate("navigator.userAgent")
    print("UA:", ua[:100])
    print("IS_FIREFOX:", page.evaluate("navigator.userAgent.includes('Firefox')"))
print("CAMOUFOX_LAUNCH_OK")
