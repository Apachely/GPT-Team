"""Root-installed, Unix-socket release agent. Never expose this listener to TCP."""
from datetime import datetime, timezone
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from release_trust import MAX_ARCHIVE, REPOSITORY, unpack_verified, verify_manifest, version_tuple

TERMINAL = {"succeeded", "failed", "rolled_back", "recovery_required"}
STAGE_PROGRESS = {"queued": 0, "downloading": 0, "building": 30, "backing_up": 65,
                  "switching": 90, "checking": 95, "succeeded": 100}


def now():
    return datetime.now(timezone.utc).isoformat()


class InsufficientSpaceError(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Credentials must never follow an unexpected asset redirect.
        raise ValueError("Release download redirects are not allowed")


class GiteeAssetRedirect(NoRedirect):
    """Accept one signed CDN handoff without forwarding repository credentials."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        source_path = re.fullmatch(
            "/api/v5/repos/" + re.escape(REPOSITORY) + r"/releases/[0-9]+/attach_files/[0-9]+/download",
            source.path,
        )
        asset_path = re.fullmatch(
            r"/attach_file/[0-9]+/(team-manage-release\.json|team-manage\.tar\.gz)", target.path,
        )
        query = urllib.parse.parse_qs(target.query, keep_blank_values=True)
        if (code != 302 or req.get_method() != "GET" or getattr(req, "_gitee_asset_redirect", False)
                or source.scheme != "https" or source.hostname != "gitee.com"
                or source.port not in (None, 443) or source.username or source.password
                or source.query or source.fragment or not source_path
                or target.scheme != "https" or target.hostname != "foruda.gitee.com"
                or target.port not in (None, 443) or target.username or target.password or target.fragment
                or not asset_path or len(newurl) > 8192 or any(ord(char) <= 32 for char in newurl)
                or set(query) != {"token", "ts", "attname"}
                or any(len(values) != 1 or not values[0] for values in query.values())
                or query["attname"][0] != asset_path[1] or not query["ts"][0].isdigit()):
            raise ValueError("Untrusted release download redirect")
        redirected = urllib.request.Request(newurl, headers={
            "Accept": "application/octet-stream", "User-Agent": "TeamManage-SignedUpdater",
        }, method="GET")
        redirected._gitee_asset_redirect = True
        return redirected


class GiteeRoutedHTTPSHandler(urllib.request.HTTPSHandler):
    """Change the TCP destination only, preserving TLS and redirect restrictions."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes

    def https_open(self, request):
        expected_host = urllib.parse.urlsplit(request.full_url).hostname
        if expected_host not in {"gitee.com", "foruda.gitee.com"}:
            raise ValueError("Unexpected release host")
        if expected_host == "foruda.gitee.com" and not getattr(request, "_gitee_asset_redirect", False):
            raise ValueError("CDN requests require a verified Gitee handoff")
        destination = self.routes.get(expected_host)
        if destination is None:
            return super().https_open(request)

        def connection(host, **kwargs):
            conn = http.client.HTTPSConnection(host, **kwargs)
            if conn.host != expected_host or conn.port != 443:
                raise ValueError("Unexpected Gitee tunnel host")

            def connect(address, timeout, source_address=None):
                if address != (expected_host, 443):
                    raise ValueError("Unexpected tunneled destination")
                return socket.create_connection(destination, timeout, source_address)

            conn._create_connection = connect
            return conn

        return self.do_open(connection, request, context=self._context)


class GiteeTunnelHTTPSHandler(GiteeRoutedHTTPSHandler):
    def __init__(self, port, cdn_port=None):
        for value in (port,) if cdn_port is None else (port, cdn_port):
            if type(value) is not int or not 1024 <= value <= 65535:
                raise ValueError("Gitee tunnel port must be an unprivileged local port")
        routes = {"gitee.com": ("127.0.0.1", port)}
        if cdn_port is not None:
            routes["foruda.gitee.com"] = ("127.0.0.1", cdn_port)
        super().__init__(routes)


class GiteeAddressHTTPSHandler(GiteeRoutedHTTPSHandler):
    """Operator-provided public IPs, not redirects or release-supplied destinations."""

    def __init__(self, addresses):
        if (not isinstance(addresses, dict) or not addresses
                or not addresses.keys() <= {"gitee.com", "foruda.gitee.com"}):
            raise ValueError("Invalid release address configuration")
        routes = {}
        for host, value in addresses.items():
            if not isinstance(value, str) or not ipaddress.ip_address(value).is_global:
                raise ValueError("Release routes require public IP addresses")
            routes[host] = (value, 443)
        super().__init__(routes)


def failure_message(stage, error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(error, InsufficientSpaceError):
        return "可用空间不足，未切换版本；请清理或扩容后重试"
    if isinstance(reason, socket.gaierror):
        return "下载失败：服务器无法解析发布服务地址，原服务未修改"
    if isinstance(reason, ssl.SSLError):
        return "下载失败：发布服务的 HTTPS 证书校验未通过，原服务未修改"
    if isinstance(error, urllib.error.HTTPError):
        return f"下载失败：发布服务返回 HTTP {error.code}，原服务未修改"
    if isinstance(reason, (TimeoutError, ConnectionError)):
        return "下载失败：连接发布服务超时或中断，原服务未修改"
    if stage == "building":
        return "镜像构建失败，原服务未修改；请检查服务器构建日志与镜像源连接"
    if stage == "downloading":
        return "发布包下载或完整性校验失败，原服务未修改"
    return "更新准备未通过，原服务未修改"


class ReleaseAgent:
    def __init__(self, config):
        self.config = config
        self.root = Path(config["root"]).resolve()
        self.state_path = self.root / "deployment.json"
        self.control = Path(config["socket"]).parent
        self.control.mkdir(parents=True, exist_ok=True, mode=0o755)
        self.database = self.root / "evidence/update-jobs.sqlite"
        self.mutex = threading.Lock()
        self.check_mutex = threading.Lock()
        self.available = None
        self.checked_at = None
        self.check_error = None
        self.check_running = False
        self.message = "尚未检查签名发布"
        self.release = None
        self.backup_enabled = config.get("backup_enabled", True)
        if type(self.backup_enabled) is not bool:
            raise ValueError("Backup enabled must be a boolean")
        self.backup_keep = config.get("backup_keep", 2)
        if type(self.backup_keep) is not int or not 2 <= self.backup_keep <= 10:
            raise ValueError("Keep between two and ten managed update backups")
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS update_jobs(
                id TEXT PRIMARY KEY, version TEXT, status TEXT, message TEXT,
                actor_id TEXT, sha256 TEXT, started_at TEXT, updated_at TEXT,
                backup_path TEXT, previous_image TEXT)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(update_jobs)")}
            for name, kind in (("progress", "INTEGER"), ("completed_bytes", "INTEGER"),
                               ("total_bytes", "INTEGER"), ("cleanup_warning", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE update_jobs ADD COLUMN {name} {kind}")
        with (self.root / "update.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with self.db() as db:
                db.execute("""UPDATE update_jobs SET status='recovery_required',
                    message='更新服务曾中断，请先核对容器与备份后恢复', updated_at=?
                    WHERE status NOT IN ('succeeded','failed','rolled_back','recovery_required')""", (now(),))
                gate = self.control / "maintenance"
                if gate.is_file():
                    db.execute("""UPDATE update_jobs SET status='recovery_required',
                        message='版本已切换但维护尚未解除，请人工核对后恢复',updated_at=?
                        WHERE id=? AND status='succeeded'""", (now(), gate.read_text()))

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def deployment(self):
        return json.loads(self.state_path.read_text())

    def status(self):
        with self.db() as db:
            job = db.execute("SELECT * FROM update_jobs ORDER BY started_at DESC LIMIT 1").fetchone()
            history = db.execute("SELECT id,version,status,message,started_at,updated_at FROM update_jobs "
                                 "ORDER BY started_at DESC LIMIT 10").fetchall()
            backups = db.execute("SELECT id,started_at,backup_path FROM update_jobs "
                                 "WHERE status='succeeded' ORDER BY started_at DESC LIMIT 20").fetchall()
        rollback_versions = []
        for item in backups:
            if not item["backup_path"]:
                continue
            backup = Path(item["backup_path"])
            try:
                if not backup.resolve().is_relative_to((self.root / "backups").resolve()):
                    continue
                if not (backup / "data/team_manage.db").is_file() or not (backup / ".env").is_file():
                    continue
                previous = json.loads((backup / "deployment.json").read_text())
                version_tuple(previous["version"])
                rollback_versions.append({"id": item["id"], "version": previous["version"],
                                          "created_at": item["started_at"], "recovery_mode": "manual",
                                          "can_rollback": False,
                                          "reason": "此版本仅有更新前的数据备份，恢复前需核对后续订单与到账记录"})
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return {"success": True, "enabled": True, "repository": REPOSITORY,
                "current_version": self.deployment()["version"], "checked_at": self.checked_at,
                "available": self.available, "message": self.message,
                "checking": self.check_running, "check_error": self.check_error,
                "backup_policy": {"enabled": self.backup_enabled,
                                  "keep": self.backup_keep if self.backup_enabled else 0,
                                  "scope": "managed_successful_updates"},
                "rollback_versions": rollback_versions,
                "history": [dict(item) for item in history],
                "job": {k: job[k] for k in ("id", "version", "status", "message", "started_at", "updated_at",
                                           "progress", "completed_bytes", "total_bytes", "cleanup_warning")} if job else None}

    def fetch(self, url, limit, *, on_progress=None):
        parsed = urllib.parse.urlsplit(url)
        prefix = "/api/v5/repos/" + REPOSITORY + "/"
        asset_prefix = "/" + REPOSITORY + "/"
        if (parsed.scheme != "https" or parsed.hostname != "gitee.com" or parsed.port not in (None, 443)
                or parsed.username or parsed.password or parsed.fragment
                or not parsed.path.startswith((prefix, asset_prefix))):
            raise ValueError("Untrusted release URL")
        headers = {"Accept": "application/json", "User-Agent": "TeamManage-SignedUpdater"}
        token = self.config.get("token")
        if token:
            headers["Authorization"] = "token " + token
        request = urllib.request.Request(url, headers=headers)
        handlers = [GiteeAssetRedirect()]
        tunnel_port = self.config.get("gitee_tunnel_port")
        cdn_port = self.config.get("gitee_cdn_tunnel_port")
        addresses = self.config.get("gitee_connect_addresses")
        if cdn_port is not None and tunnel_port is None:
            raise ValueError("CDN tunnel requires an explicit Gitee tunnel configuration")
        if addresses is not None and tunnel_port is not None:
            raise ValueError("Choose either direct release addresses or loopback tunnels")
        if tunnel_port is not None:
            handlers.extend([urllib.request.ProxyHandler({}), GiteeTunnelHTTPSHandler(tunnel_port, cdn_port)])
        elif addresses is not None:
            handlers.extend([urllib.request.ProxyHandler({}), GiteeAddressHTTPSHandler(addresses)])
        opener = urllib.request.build_opener(*handlers)
        for attempt in range(3):
            try:
                with opener.open(request, timeout=30 if on_progress else 12) as response:
                    if on_progress is None:
                        result = response.read(limit + 1)
                    else:
                        result = bytearray()
                        on_progress(0)
                        while len(result) <= limit:
                            block = response.read(min(64 * 1024, limit + 1 - len(result)))
                            if not block:
                                break
                            result.extend(block)
                            on_progress(len(result))
                        result = bytes(result)
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                transient = not isinstance(exc, urllib.error.HTTPError) and (
                    isinstance(reason, (TimeoutError, ConnectionError))
                    or isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN
                )
                if isinstance(reason, ssl.SSLError) or not transient or attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        if len(result) > limit:
            raise ValueError("Release response exceeds size limit")
        return result

    def start_check(self):
        if not self.mutex.acquire(blocking=False):
            return self.status()
        try:
            if self.check_running:
                return self.status()
            self.check_running = True
        finally:
            self.mutex.release()
        def worker():
            try:
                self.check()
            except Exception:
                pass
            finally:
                self.check_running = False
        threading.Thread(target=worker, daemon=True).start()
        return self.status()

    def check(self):
        if not self.check_mutex.acquire(blocking=False):
            raise ValueError("正在检查发布版本，请稍候")
        try:
            current = self.deployment()["version"]
            self.check_error = None
            self.available = self.release = None
            releases = []
            for page in range(1, 21):
                data = json.loads(self.fetch(
                    f"https://gitee.com/api/v5/repos/{REPOSITORY}/releases?per_page=100&page={page}", 4 * 1024 * 1024))
                if not isinstance(data, list):
                    raise ValueError("Invalid release listing")
                releases.extend(data)
                if len(data) < 100:
                    break
            candidates = []
            for release in releases:
                try:
                    version = version_tuple(release.get("tag_name"))
                except ValueError:
                    continue
                if release.get("prerelease") or release.get("draft") or version <= version_tuple(current):
                    continue
                candidates.append((version, release))
            for _, release in sorted(candidates, key=lambda row: row[0], reverse=True)[:20]:
                release_id = int(release["id"])
                prefix = f"https://gitee.com/api/v5/repos/{REPOSITORY}/releases/{release_id}/attach_files"
                attachments = json.loads(self.fetch(prefix + "?per_page=100&page=1", 1024 * 1024))
                if not isinstance(attachments, list):
                    raise ValueError("Invalid attachment listing")
                assets = {}
                for asset in attachments:
                    name = asset.get("name")
                    if name not in {"team-manage-release.json", "team-manage.tar.gz"}:
                        continue
                    if name in assets:
                        raise ValueError("Ambiguous release assets")
                    assets[name] = f"{prefix}/{int(asset['id'])}/download"
                if not {"team-manage-release.json", "team-manage.tar.gz"} <= assets.keys():
                    continue
                envelope = json.loads(self.fetch(assets["team-manage-release.json"], 16384))
                payload = verify_manifest(envelope, self.config["public_key"], current)
                if version_tuple(payload["version"]) != version_tuple(release["tag_name"]):
                    raise ValueError("Gitee tag and signature version differ")
                self.release = {"payload": payload, "url": assets["team-manage.tar.gz"],
                                "release_id": int(release["id"])}
                self.available = {**payload, "release_id": int(release["id"]),
                                  "name": str(release.get("name") or release["tag_name"])[:160],
                                  "notes": str(release.get("body") or "")[:20000],
                                  "published_at": str(release.get("published_at") or "")[:60]}
                self.message = "发现已验证的稳定版本"
                break
            if not self.available:
                self.message = "没有高于当前版本的签名发布包"
            self.checked_at = now()
            return self.status()
        except (urllib.error.URLError, TimeoutError, OSError):
            self.checked_at = now()
            self.check_error = "服务器连接 Gitee 失败，请检查出站 HTTPS 网络和仓库授权"
            self.message = self.check_error
            raise
        except Exception:
            self.checked_at = now()
            self.check_error = "发布附件或签名验证失败，未修改运行服务"
            self.message = self.check_error
            raise
        finally:
            self.check_mutex.release()

    def progress(self, job_id, status, message, **extra):
        values = {"status": status, "message": message, "updated_at": now(), **extra}
        if "progress" not in values and status in STAGE_PROGRESS:
            values["progress"] = STAGE_PROGRESS[status]
        if "completed_bytes" not in values:
            values.update(completed_bytes=None, total_bytes=None)
        with self.db() as db:
            db.execute("UPDATE update_jobs SET " + ", ".join(f"{key}=?" for key in values) + " WHERE id=?",
                       [*values.values(), job_id])

    def byte_progress(self, job_id, status, start, span, total, label):
        last_value, last_time = -1, 0.0

        def update(completed):
            nonlocal last_value, last_time
            value = start + int(span * min(completed, total) / max(total, 1))
            stamp = time.monotonic()
            if completed != total and value == last_value and stamp - last_time < 1:
                return
            last_value, last_time = value, stamp
            self.progress(job_id, status, label, progress=value,
                          completed_bytes=min(completed, total), total_bytes=total)
        return update

    def copy_backup(self, data, backup, job_id):
        files = list(data.rglob("*"))
        if any(path.is_symlink() for path in files):
            raise ValueError("Data directory contains unexpected links")
        total = sum(path.stat().st_size for path in files if path.is_file())
        copied = 0
        report = self.byte_progress(job_id, "backing_up", 65, 24, total, "正在备份应用数据")

        def copy(source, destination):
            nonlocal copied
            with open(source, "rb") as reader, open(destination, "xb") as writer:
                for block in iter(lambda: reader.read(1024 * 1024), b""):
                    writer.write(block)
                    copied += len(block)
                    report(copied)
            shutil.copystat(source, destination)
            return destination

        report(0)
        shutil.copytree(data, backup / "data", copy_function=copy)
        report(total)

    def required_space(self, data):
        reserve = 2 * 1024**3
        if not self.backup_enabled:
            return reserve
        return sum(path.stat().st_size for path in data.rglob("*") if path.is_file()) * 3 + reserve

    def prune_backups(self):
        """Only self-owned successful snapshots are eligible; legacy archives stay."""
        with self.db() as db:
            if db.execute("SELECT 1 FROM update_jobs WHERE status NOT IN ('succeeded','failed','rolled_back')").fetchone():
                return
            rows = db.execute("SELECT id,backup_path FROM update_jobs WHERE status='succeeded' "
                              "ORDER BY started_at DESC,id DESC").fetchall()
        parent = self.root / "backups"
        if parent.is_symlink():
            raise ValueError("Unexpected backup directory link")
        managed = []
        for row in rows:
            if not re.fullmatch(r"[0-9a-f]{32}", row["id"]):
                continue
            path = parent / row["id"]
            if (not row["backup_path"] or Path(row["backup_path"]) != path
                    or path.is_symlink() or not path.is_dir()):
                continue
            marker = path / "managed-backup.json"
            if not marker.is_file() or marker.is_symlink():
                continue
            metadata = json.loads(marker.read_text())
            if metadata != {"schema": 1, "owner": "team-manage-updater", "job_id": row["id"]}:
                continue
            if any(item.is_symlink() for item in path.rglob("*")):
                raise ValueError("Unexpected link in managed backup")
            if not all((path / name).is_file() for name in (".env", "deployment.json", "data/team_manage.db")):
                raise ValueError("Incomplete managed backup")
            managed.append((row["id"], path))
        for _, path in managed[:self.backup_keep]:
            with sqlite3.connect(f"file:{path}/data/team_manage.db?mode=ro", uri=True) as db:
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("Retained backup failed integrity check")
        for job_id, path in managed[self.backup_keep:]:
            if path.resolve().parent != parent.resolve():
                raise ValueError("Backup outside managed directory")
            shutil.rmtree(path)
            with self.db() as db:
                db.execute("UPDATE update_jobs SET backup_path=NULL WHERE id=?", (job_id,))

    def apply(self, request):
        if not self.mutex.acquire(blocking=False):
            raise ValueError("已有更新任务正在执行")
        try:
            with self.db() as db:
                blocked = db.execute("SELECT 1 FROM update_jobs WHERE status='recovery_required' LIMIT 1").fetchone()
            if blocked:
                raise ValueError("上次更新需要人工确认恢复，暂不能继续更新")
            release = self.release
            if (not release or request.get("release_id") != release["release_id"]
                    or request.get("digest") != release["payload"]["sha256"]):
                raise ValueError("发布内容已变化，请重新检查更新")
            if version_tuple(release["payload"]["version"]) <= version_tuple(self.deployment()["version"]):
                raise ValueError("禁止重复安装或降级")
            job_id = uuid.uuid4().hex
            with self.db() as db:
                db.execute("""INSERT INTO update_jobs
                    (id,version,status,message,actor_id,sha256,started_at,updated_at,progress)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (job_id, release["payload"]["version"], "queued", "更新任务已排队",
                     str(request.get("actor_id", "")), request["digest"], now(), now(), 0))
            threading.Thread(target=self.execute, args=(job_id, dict(release)), daemon=False).start()
            return self.status()
        except Exception:
            self.mutex.release()
            raise

    def run(self, args, log, timeout=1800):
        result = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            raise RuntimeError("Release command failed")

    def launch(self, image, container, log):
        port = int(self.config.get("port", 8008))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid loopback port")
        self.run(["docker", "run", "-d", "--name", container, "--restart", "unless-stopped",
                  "--env-file", str(self.root / ".env"), "--security-opt", "no-new-privileges",
                  "--cap-drop", "ALL", "--log-opt", "max-size=10m", "--log-opt", "max-file=3",
                  "-e", "RELEASE_UPDATE_SOCKET=/run/team-update/control.sock",
                  "-p", f"127.0.0.1:{port}:8008", "-v", f"{self.root}/data:/app/data",
                  "-v", f"{self.root}/data/register-state:/app/app/data",
                  "-v", f"{self.root}/.env:/app/.env:ro",
                  "-v", f"{self.control}:/run/team-update:ro", image], log)

    def healthy(self, container, version):
        for _ in range(60):
            try:
                port = int(self.config.get("port", 8008))
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=3) as response:
                    ready = response.status == 200
                actual = subprocess.check_output(
                    ["docker", "exec", container, "python", "-c", "from app import __version__; print(__version__)"],
                    text=True, timeout=10).strip()
                if ready and actual == version.lstrip("v"):
                    return True
            except Exception:
                pass
            time.sleep(2)
        return False

    def execute(self, job_id, release):
        gate = self.control / "maintenance"
        backup = self.root / "backups" / job_id
        stopping = renamed = backed_up = gate_owned = committed = False
        log_path = self.root / "evidence" / f"update-{job_id}.log"
        lock_file = None
        stage = "queued"

        def open_access():
            if gate_owned:
                if not gate.is_file() or gate.read_text() != job_id:
                    raise RuntimeError("Maintenance marker ownership changed")
                gate.unlink()

        try:
            lock_file = (self.root / "update.lock").open("a")
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if gate.exists():
                raise RuntimeError("Another maintenance operation is active")
            previous = self.deployment()
            container = previous["container"]
            old_container = f"{container}-previous-{job_id[:8]}"
            payload = release["payload"]
            archive = self.root / "incoming" / f"{job_id}.tar.gz"
            stage = "downloading"
            self.progress(job_id, "downloading", "下载并核对发布签名与摘要")
            report = self.byte_progress(job_id, "downloading", 0, 29, payload["size"], "正在下载已签名发布包")
            archive.write_bytes(self.fetch(release["url"], min(payload["size"], MAX_ARCHIVE), on_progress=report))
            target = self.root / "releases" / f"{payload['version']}-{job_id[:8]}"
            unpack_verified(archive, target, payload)
            data = self.root / "data"
            if any(p.is_symlink() for p in data.rglob("*")):
                raise ValueError("Data directory contains unexpected links")
            required = self.required_space(data)
            if shutil.disk_usage(self.root).free < required:
                raise InsufficientSpaceError()
            image = f"team-manage-signed:{payload['version'].lstrip('v')}-{payload['sha256'][:12]}"
            with log_path.open("w") as log:
                stage = "building"
                self.progress(job_id, "building", "构建已验证的发布包，现有服务保持可用")
                self.run(["docker", "build", "-t", image, str(target)], log)
                required = self.required_space(data)
                if shutil.disk_usage(self.root).free < required:
                    raise InsufficientSpaceError()
                stage = "backing_up" if self.backup_enabled else "switching"
                self.progress(job_id, stage,
                              "暂停访问并备份全部应用数据" if self.backup_enabled
                              else "自动备份已关闭，暂停访问并准备切换版本",
                              previous_image=previous["image"],
                              backup_path=str(backup) if self.backup_enabled else None,
                              progress=65)
                with gate.open("x") as marker:
                    gate_owned = True
                    marker.write(job_id)
                    marker.flush()
                    os.fsync(marker.fileno())
                gate.chmod(0o644)
                stopping = True
                self.run(["docker", "stop", "--time", "45", container], log)
                if self.backup_enabled:
                    backup.mkdir(mode=0o700)
                    self.copy_backup(data, backup, job_id)
                    shutil.copy2(self.root / ".env", backup / ".env")
                    shutil.copy2(self.state_path, backup / "deployment.json")
                    with sqlite3.connect(f"file:{backup}/data/team_manage.db?mode=ro", uri=True) as db:
                        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                            raise RuntimeError("Backup database integrity check failed")
                    (backup / "managed-backup.json").write_text(json.dumps(
                        {"schema": 1, "owner": "team-manage-updater", "job_id": job_id}))
                    backed_up = True
                stage = "switching"
                self.progress(job_id, "switching", "备份已完成，启动新版本" if self.backup_enabled
                              else "自动备份已关闭，使用现有数据启动新版本")
                self.run(["docker", "rename", container, old_container], log)
                renamed = True
                self.launch(image, container, log)
                stage = "checking"
                self.progress(job_id, "checking", "检查数据库、应用健康和运行版本")
                if not self.healthy(container, payload["version"]):
                    raise RuntimeError("Candidate readiness failed")
                updated = {"image": image, "source": str(target), "container": container,
                           "version": payload["version"].lstrip("v"), "job_id": job_id}
                temporary = self.state_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(updated, indent=2))
                os.replace(temporary, self.state_path)
                self.progress(job_id, "succeeded",
                              f"更新完成，自动保留最近 {self.backup_keep} 份更新备份" if self.backup_enabled
                              else "更新完成，自动备份已关闭，未创建数据备份")
                self.available = self.release = None
                # After access resumes, cleanup must never restore an older database.
                committed = True
                open_access()
                try:
                    if self.backup_enabled:
                        self.prune_backups()
                except Exception:
                    try:
                        with self.db() as db:
                            db.execute("UPDATE update_jobs SET cleanup_warning=? WHERE id=?",
                                       ("旧备份清理未完成，请管理员核对存储空间", job_id))
                    except Exception:
                        pass
        except Exception as exc:
            # Raw exceptions may contain credential-bearing URLs; persist only the class.
            with log_path.open("a") as log:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                log.write(f"\nFailure stage: {stage}; class: {type(exc).__name__}; "
                          f"reason: {type(reason).__name__}\n")
                try:
                    if committed:
                        raise RuntimeError("Committed deployment requires operator recovery")
                    if renamed:
                        exists = subprocess.check_output(["docker", "container", "ls", "-a",
                            "--filter", f"name=^/{container}$", "--format", "{{.ID}}"], stderr=log, timeout=30)
                        if not backed_up:
                            # The candidate may have migrated live data. Preserve it and stop writes;
                            # neither an unverified downgrade nor a fabricated data restore is safe.
                            if exists.strip():
                                self.run(["docker", "stop", "--time", "45", container], log)
                            raise RuntimeError("No snapshot: preserve candidate data for recovery")
                        if exists.strip():
                            self.run(["docker", "rm", "-f", container], log)
                        failed = self.root / "backups" / f"{job_id}-failed-data"
                        (self.root / "data").rename(failed)
                        shutil.copytree(backup / "data", self.root / "data")
                        self.run(["docker", "rename", old_container, container], log)
                        self.run(["docker", "start", container], log)
                        if not self.healthy(container, previous["version"]):
                            raise RuntimeError("Rollback readiness failed")
                        self.state_path.write_text(json.dumps(previous, indent=2))
                        self.progress(job_id, "rolled_back", "检查未通过，已恢复更新前数据与版本")
                    elif stopping:
                        self.run(["docker", "start", container], log)
                        if not self.healthy(container, previous["version"]):
                            raise RuntimeError("Original service did not recover")
                        self.progress(job_id, "failed", "更新未完成，原服务已恢复")
                    else:
                        self.progress(job_id, "failed", failure_message(stage, exc))
                    open_access()
                except Exception:
                    message = ("恢复未完成，访问保持暂停；请核对服务器备份" if self.backup_enabled
                               else "自动备份已关闭；现有数据未删除或覆盖，访问保持暂停，需核对后恢复服务")
                    self.progress(job_id, "recovery_required", message)
        finally:
            if lock_file is not None:
                lock_file.close()
            self.mutex.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.respond()

    def do_POST(self):
        self.respond()

    def respond(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096:
                raise ValueError("请求过大")
            body = json.loads(self.rfile.read(length) or b"{}")
            agent = self.server.agent
            if self.command == "GET" and self.path == "/status":
                value = agent.status()
            elif self.command == "POST" and self.path == "/check":
                value = agent.start_check()
            elif self.command == "POST" and self.path == "/apply":
                value = agent.apply(body)
            else:
                self.send_error(404)
                return
            status = 200
        except Exception:
            status, value = 409, {"success": False, "message": "更新检查未通过，请检查发布包签名、仓库授权或任务状态"}
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    config = json.loads(Path(args.config).read_text())
    agent = ReleaseAgent(config)
    socket_path = Path(config["socket"])
    socket_path.unlink(missing_ok=True)
    with Server(str(socket_path), Handler) as server:
        os.chmod(socket_path, 0o660)
        server.agent = agent
        server.serve_forever()


if __name__ == "__main__":
    main()
