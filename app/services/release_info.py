"""Read-only, allowlisted release information for signed-in workspaces."""
import json
from pathlib import Path
import re

from app import __version__

NOTES_PATH = Path(__file__).resolve().parents[1] / "release_notes.json"
VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def bundled_notes():
    try:
        notes = json.loads(NOTES_PATH.read_text(encoding="utf-8"))
        if notes.get("version") != __version__:
            return {"title": "版本更新", "items": [], "channel": "stable"}
        return {
            "title": str(notes.get("title", "版本更新"))[:120],
            "items": [item[:1000] for item in notes.get("items", [])[:30] if isinstance(item, str)],
            "channel": "test" if notes.get("channel") == "test" else "stable",
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return {"title": "版本更新", "items": [], "channel": "stable"}


def public_release_info(state, *, can_update=False, unavailable=False):
    """Never expose repository URLs, digests, job logs, paths or credentials."""
    current = VERSION.fullmatch(__version__)
    available = state.get("available")
    candidate = available.get("version") if isinstance(available, dict) else None
    match = VERSION.fullmatch(candidate) if isinstance(candidate, str) and len(candidate) <= 40 else None
    newer = bool(match and current and tuple(map(int, match.groups())) > tuple(map(int, current.groups())))
    if unavailable or state.get("check_error"):
        status = "unavailable"
    elif state.get("checking"):
        status = "checking"
    elif newer:
        status = "available"
    elif not state.get("enabled"):
        status = "disabled"
    elif state.get("checked_at"):
        status = "up_to_date"
    else:
        status = "unchecked"
    return {
        "current_version": __version__,
        "current_release": bundled_notes(),
        "status": status,
        "available_version": candidate.removeprefix("v") if status == "available" else None,
        "can_update": can_update,
    }
