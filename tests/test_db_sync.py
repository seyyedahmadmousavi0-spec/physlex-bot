import base64
import gzip
import sqlite3

from physvocab import db_sync


def _make_sample_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO t(val) VALUES('hello-physlex')")
    conn.commit()
    conn.close()


def test_snapshot_and_restore_roundtrip(tmp_path, monkeypatch):
    src = tmp_path / "src.sqlite3"
    _make_sample_db(src)

    # Simulate remote store in memory
    remote = {}
    cfg = db_sync.SyncConfig(repo="user/backup", token="tok", branch="main", remote_path="bot.sqlite3.gz")

    def fake_req(_cfg, method, url, payload=None):
        if method == "GET":
            if "bot.sqlite3.gz" not in remote:
                return None
            return {"sha": remote["sha"], "content": remote["b64"]}
        if method == "PUT":
            remote["b64"] = payload["content"]
            remote["sha"] = "sha2"
            return {"content": {"sha": "sha2"}}
        raise AssertionError(method)

    monkeypatch.setattr(db_sync, "_gh_request", fake_req)

    # Runner backs up src, skips unchanged second call, then detects change
    runner = db_sync.SyncRunner(src, cfg)
    assert runner.sync_once(force=True) is True
    assert runner.sync_once() is False

    # Restore into fresh path
    dst = tmp_path / "sub" / "bot.sqlite3"
    assert db_sync.restore_if_missing(dst, cfg) is True
    c = sqlite3.connect(str(dst))
    assert c.execute("SELECT val FROM t").fetchone()[0] == "hello-physlex"
    c.close()

    # Does not overwrite existing non-empty db
    c2 = sqlite3.connect(str(dst))
    c2.execute("INSERT INTO t(val) VALUES('local-new')")
    c2.commit()
    c2.close()
    assert db_sync.restore_if_missing(dst, cfg) is False
    c3 = sqlite3.connect(str(dst))
    assert len(c3.execute("SELECT val FROM t").fetchall()) == 2
    c3.close()


def test_corrupted_backup_does_not_overwrite(tmp_path, monkeypatch):
    cfg = db_sync.SyncConfig(repo="user/backup", token="tok", branch="main", remote_path="bot.sqlite3.gz")
    bad = base64.b64encode(gzip.compress(b"not-a-sqlite-file")).decode("ascii")
    monkeypatch.setattr(db_sync, "_gh_request", lambda *a, **k: {"sha": "s1", "content": bad})
    dst = tmp_path / "bot.sqlite3"
    assert db_sync.restore_if_missing(dst, cfg) is False
    assert not dst.exists()
