"""Create signed release assets. Keep the private key outside this repository."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
from release_trust import REPOSITORY, canonical, version_tuple
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--init-key", action="store_true")
    args = parser.parse_args()
    key_path = args.key.resolve()
    if key_path.is_relative_to(ROOT):
        raise SystemExit("Signing keys must be outside the source repository")
    os.umask(0o077)
    if args.init_key:
        key = Ed25519PrivateKey.generate()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        with key_path.open("xb") as output:
            output.write(key.private_bytes(serialization.Encoding.Raw,
                         serialization.PrivateFormat.Raw, serialization.NoEncryption()))
        key_path.chmod(0o600)
        print(base64.b64encode(key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode())
        return
    if not args.output:
        raise SystemExit("--output is required")
    key = Ed25519PrivateKey.from_private_bytes(key_path.read_bytes())
    release = json.loads((ROOT / ".release.json").read_text(encoding="utf-8"))
    version_tuple(release["version"])
    try:
        paths = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
        ).decode().split("\0")
    except (OSError, subprocess.CalledProcessError):
        # Release archives are often validated from a Git-free extracted tree.
        # Fall back to the same runtime-safe file policy used by the manifest.
        sys.path.insert(0, str(ROOT / "scripts"))
        from release_manifest import release_files

        paths = [name for name, _ in release_files()]
        paths.append("release-manifest.json")
    forbidden = {".git", "data", "node_modules", "node_modules.copied", "__pycache__", ".venv",
                 "work", "outputs", "logs", ".pnpm-store", ".cache", ".pytest_cache"}
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "team-manage.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in sorted(set(paths)):
            path = ROOT / name
            if not name or not path.is_file() or path.is_symlink():
                continue
            if path.resolve().is_relative_to(output):
                continue
            if (path.name.startswith(".env") and path.name != ".env.example") or path.suffix in {
                ".db", ".sqlite", ".sqlite3", ".log", ".pyc", ".pem", ".key"
            }:
                continue
            # Check repository-relative parts; the checkout itself may live in
            # a directory named "work" or "data" on an operator machine.
            if forbidden.intersection(Path(name).parts):
                continue
            content = path.read_bytes()
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(content), 0o644
            tar.addfile(item, io.BytesIO(content))
    payload = {"schema": 1, "repository": REPOSITORY, "version": release["version"],
               "archive": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
               "size": archive.stat().st_size}
    envelope = {"payload": payload, "signature": base64.b64encode(key.sign(canonical(payload))).decode()}
    (output / "team-manage-release.json").write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
