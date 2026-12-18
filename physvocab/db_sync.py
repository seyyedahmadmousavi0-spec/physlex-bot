"""Safe periodic SQLite backup and startup restore via GitHub Contents API.

Keeps ``bot.sqlite3`` persistent across ephemeral container restarts (e.g. Render Free)
using ``sqlite3.Connection.backup`` + gzip compression + integrity verification.
Activated only when both ``GITHUB_BACKUP_REPO`` and ``GITHUB_BACKUP_TOKEN`` are set.
"""
from __future__ import annotations

import atexit
import base64
import gzip
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

API_ROOT = "https://api.github.com"


@dataclass(frozen=True)
class SyncConfig:
    repo: str
    token: str
    branch: str = "main"
    remote_path: str = "bot.sqlite3.gz"
    interval_s: int = 120
    force_restore: bool = False


def load_sync_config() -> SyncConfig | None:
    repo = os.getenv("GITHUB_BACKUP_REPO", "").strip().strip("/")
    token = os.getenv("GITHUB_BACKUP_TOKEN", "").strip()
    if not repo or not token:
        return None
    branch = os.getenv("GITHUB_BACKUP_BRANCH", "main").strip() or "main"
    remote_path = os.getenv("GITHUB_BACKUP_PATH", "bot.sqlite3.gz").strip().lstrip("/") or "bot.sqlite3.gz"
    try:
        interval = max(30, int(os.getenv("DB_SYNC_INTERVAL", "120").strip() or "120"))
    except ValueError:
        interval = 120
    force = os.getenv("DB_SYNC_FORCE_RESTORE", "0").strip().lower() in {"1", "true", "yes"}
    return SyncConfig(repo=repo, token=token, branch=branch, remote_path=remote_path,
                      interval_s=interval, force_restore=force)


def snapshot_bytes(db_path: Path) -> bytes:
    """Create a consistent, WAL-flushed SQLite snapshot and verify its integrity."""
    with tempfile.TemporaryDirectory() as tmpdir:
        snap = Path(tmpdir) / "snapshot.sqlite3"
        src = sqlite3.connect(str(db_path), timeout=20)
        dst = sqlite3.connect(str(snap))
        try:
            src.backup(dst)
            row = dst.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                raise RuntimeError(f"SQLite snapshot integrity check failed: {row}")
        finally:
            dst.close()
            src.close()
        return snap.read_bytes()


def verify_sqlite_bytes(raw: bytes, tmp_dir: Path) -> Path:
    """Write *raw* to a temp file in *tmp_dir*, verify SQLite integrity, and return its path."""
    tmp = tmp_dir / ".restore.sqlite3.tmp"
    tmp.write_bytes(raw)
    conn = sqlite3.connect(str(tmp))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or row[0] != "ok":
            raise RuntimeError(f"Restored SQLite failed integrity check: {row}")
    finally:
        conn.close()
    return tmp


def _gh_request(cfg: SyncConfig, method: str, url: str, payload: dict | None = None) -> dict | None:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {cfg.token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "physlex-bot-db-sync",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = resp.read()
            return json.loads(body.decode("utf-8")) if body else {}
    except urllib.error.HTTPError as e:
        if e.code == 404 and method == "GET":
            return None
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"GitHub API {method} {url} -> HTTP {e.code}: {detail}") from e


def fetch_remote(cfg: SyncConfig) -> tuple[bytes, str] | None:
    """Return ``(decompressed_sqlite_bytes, git_sha)`` or None when not yet created."""
    url = f"{API_ROOT}/repos/{cfg.repo}/contents/{cfg.remote_path}?ref={cfg.branch}"
    meta = _gh_request(cfg, "GET", url)
    if meta is None:
        return None
    sha = meta["sha"]
    b64 = (meta.get("content") or "").replace("\n", "")
    if not b64:
        blob = _gh_request(cfg, "GET", f"{API_ROOT}/repos/{cfg.repo}/git/blobs/{sha}")
        b64 = (blob or {}).get("content", "").replace("\n", "")
    compressed = base64.b64decode(b64)
    raw = gzip.decompress(compressed) if cfg.remote_path.endswith(".gz") else compressed
    return raw, sha


def push_remote(cfg: SyncConfig, raw_bytes: bytes, known_sha: str | None = None) -> str:
    """Upload compressed SQLite snapshot to GitHub and return the new blob sha."""
    payload_bytes = gzip.compress(raw_bytes, compresslevel=6) if cfg.remote_path.endswith(".gz") else raw_bytes
    b64 = base64.b64encode(payload_bytes).decode("ascii")
    url = f"{API_ROOT}/repos/{cfg.repo}/contents/{cfg.remote_path}"
    sha = known_sha
    if sha is None:
        existing = _gh_request(cfg, "GET", f"{url}?ref={cfg.branch}")
        if existing:
            sha = existing["sha"]

    body = {"message": "Sync bot.sqlite3 backup", "content": b64, "branch": cfg.branch}
    if sha:
        body["sha"] = sha
    try:
        res = _gh_request(cfg, "PUT", url, body)
    except RuntimeError as e:
        if "HTTP 409" not in str(e):
            raise
        existing = _gh_request(cfg, "GET", f"{url}?ref={cfg.branch}")
        if existing:
            body["sha"] = existing["sha"]
        res = _gh_request(cfg, "PUT", url, body)
    return str((res or {}).get("content", {}).get("sha") or "")


def restore_if_missing(db_path: str | Path, cfg: SyncConfig | None = None) -> bool:
    """Restore *db_path* from GitHub when missing (or DB_SYNC_FORCE_RESTORE=1). Returns True if restored."""
    if str(db_path) == ":memory:":
        return False
    cfg = cfg or load_sync_config()
    if cfg is None:
        return False
    target = Path(db_path)
    if target.exists() and target.stat().st_size > 0 and not cfg.force_restore:
        log.info("db_sync: local database exists (%s bytes), skipping restore", target.stat().st_size)
        return False
    try:
        fetched = fetch_remote(cfg)
    except Exception as e:
        log.error("db_sync: failed to fetch backup from %s: %s", cfg.repo, e)
        return False
    if fetched is None:
        log.info("db_sync: no remote backup found at %s/%s yet", cfg.repo, cfg.remote_path)
        return False
    raw, _sha = fetched
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        tmp = verify_sqlite_bytes(raw, target.parent)
        os.replace(tmp, target)
        log.info("db_sync: restored %s (%d bytes) from %s", target, len(raw), cfg.repo)
        return True
    except Exception as e:
        log.error("db_sync: backup verification/restore failed: %s", e)
        return False


class SyncRunner:
    def __init__(self, db_path: Path, cfg: SyncConfig) -> None:
        self.db_path = db_path
        self.cfg = cfg
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_hash: str | None = None
        self._remote_sha: str | None = None
        if db_path.exists() and db_path.stat().st_size > 0:
            try:
                self._last_hash = hashlib.sha256(snapshot_bytes(db_path)).hexdigest()
            except Exception:
                self._last_hash = None
        self._thread = threading.Thread(target=self._loop, name="db-sync", daemon=True)

    def start(self) -> None:
        self._thread.start()
        atexit.register(self.stop_and_flush)
        log.info("db_sync: periodic backup active -> %s/%s every %ss",
                 self.cfg.repo, self.cfg.remote_path, self.cfg.interval_s)

    def sync_once(self, force: bool = False) -> bool:
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return False
        with self._lock:
            try:
                raw = snapshot_bytes(self.db_path)
                digest = hashlib.sha256(raw).hexdigest()
                if not force and digest == self._last_hash:
                    return False
                new_sha = push_remote(self.cfg, raw, self._remote_sha)
                self._last_hash = digest
                if new_sha:
                    self._remote_sha = new_sha
                log.info("db_sync: backed up %s (%d bytes)", self.db_path.name, len(raw))
                return True
            except Exception as e:
                log.warning("db_sync: backup failed: %s", e)
                return False

    def _loop(self) -> None:
        while not self._stop.wait(self.cfg.interval_s):
            self.sync_once()

    def stop_and_flush(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)
        self.sync_once()


def start(db_path: str | Path, cfg: SyncConfig | None = None) -> SyncRunner | None:
    if str(db_path) == ":memory:":
        return None
    cfg = cfg or load_sync_config()
    if cfg is None:
        return None
    runner = SyncRunner(Path(db_path), cfg)
    runner.start()
    return runner
