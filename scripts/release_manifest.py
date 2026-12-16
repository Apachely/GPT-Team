"""Refresh hashes after building the frontend; never include runtime data."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BLOCKED = {".git", "data", "node_modules", "node_modules.copied", "__pycache__",
           ".venv", ".pytest_cache", ".pnpm-store", ".cache", "logs", "outputs", "work"}


def release_files():
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or path.is_symlink() or BLOCKED.intersection(rel.parts):
            continue
        if path.name in {"release-manifest.json", "LOCAL-CANDIDATE-MANIFEST.json"}:
            continue
        if (path.name.startswith(".env") and path.name != ".env.example") or path.suffix in {
            ".db", ".sqlite", ".sqlite3", ".log", ".pyc", ".pem", ".key"
        }:
            continue
        yield rel.as_posix(), path


if __name__ == "__main__":
    release = json.loads((ROOT / ".release.json").read_text(encoding="utf-8"))
    manifest = {"version": release["version"], "snapshot": release["snapshot"],
                "files": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in release_files()}}
    (ROOT / "release-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps({"version": release["version"], "files": len(manifest["files"])}))
