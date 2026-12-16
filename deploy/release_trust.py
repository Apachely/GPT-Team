"""Small, shared format for publisher-signed release archives."""
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPOSITORY = "heimao666/team-manage-platform"
MAX_ARCHIVE = 80 * 1024 * 1024
MAX_UNPACKED = 300 * 1024 * 1024


def version_tuple(value):
    match = re.fullmatch(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", str(value))
    if not match:
        raise ValueError("Only stable semantic versions are supported")
    return tuple(int(part) for part in match.groups())


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def verify_manifest(envelope, public_key, current_version):
    if set(envelope) != {"payload", "signature"}:
        raise ValueError("Invalid signed manifest")
    payload = envelope["payload"]
    Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True)).verify(
        base64.b64decode(envelope["signature"], validate=True), canonical(payload))
    if set(payload) != {"schema", "repository", "version", "archive", "sha256", "size"}:
        raise ValueError("Invalid release fields")
    if payload["schema"] != 1 or payload["repository"] != REPOSITORY:
        raise ValueError("Unexpected release source")
    if version_tuple(payload["version"]) <= version_tuple(current_version):
        raise ValueError("Downgrade or same-version replacement is forbidden")
    if payload["archive"] != "team-manage.tar.gz":
        raise ValueError("Unexpected release asset")
    if not re.fullmatch(r"[0-9a-f]{64}", str(payload["sha256"])):
        raise ValueError("Invalid archive digest")
    if type(payload["size"]) is not int or not 0 < payload["size"] <= MAX_ARCHIVE:
        raise ValueError("Invalid archive size")
    return payload


def unpack_verified(archive, destination, payload):
    archive, destination = Path(archive), Path(destination)
    if archive.stat().st_size != payload["size"]:
        raise ValueError("Release size mismatch")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != payload["sha256"]:
        raise ValueError("Release digest mismatch")
    blocked = {"data", ".git", "node_modules", "__pycache__", ".venv", "logs", ".pnpm-store", ".cache"}
    seen, total = set(), 0
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if len(members) > 10000:
            raise ValueError("Too many release entries")
        for item in members:
            path = PurePosixPath(item.name)
            if (not item.isfile() or path.is_absolute() or ".." in path.parts
                    or "\\" in item.name or ":" in item.name or item.name in seen
                    or blocked.intersection(path.parts) or item.size < 0):
                raise ValueError("Unsafe release entry")
            if ((path.name.startswith(".env") and path.name != ".env.example")
                    or path.suffix in {".db", ".sqlite", ".sqlite3", ".log", ".pem", ".key"}):
                raise ValueError("Runtime data or secrets in release")
            total += item.size
            if total > MAX_UNPACKED:
                raise ValueError("Unpacked release exceeds limit")
            seen.add(item.name)
        for required in ("app/main.py", "app/__init__.py", "Dockerfile", "requirements.lock",
                         ".release.json", "app/static/console/index.html"):
            if required not in seen:
                raise ValueError("Incomplete release")
        metadata = json.load(tar.extractfile(".release.json"))
        if version_tuple(metadata.get("version")) != version_tuple(payload["version"]):
            raise ValueError("Application and signed versions differ")
        destination.mkdir(mode=0o750)
        for item in members:
            path = destination / item.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(tar.extractfile(item).read())
            path.chmod(0o644)
