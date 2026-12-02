"""SQLite (tanpa server database terpisah): akun, sesi, job, pembatasan laju, log audit.

Satu file (config.db_path; di Docker /data/clipper.db). Mode WAL agar web dan proses pembersihan (cron) bisa
membaca/menulis bersamaan. File dibuat dengan izin 0600.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

import config

SCHEMA_VERSION = 1
_tl = threading.local()

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  pw_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','pending','disabled')),
  created_at REAL NOT NULL, last_login_at REAL, pw_changed_at REAL
);
CREATE TABLE sessions (
  id TEXT PRIMARY KEY,
  user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  anon_id TEXT,
  csrf TEXT NOT NULL,
  created_at REAL NOT NULL, last_seen REAL NOT NULL, expires_at REAL NOT NULL,
  persistent INTEGER NOT NULL DEFAULT 0, ip_hash TEXT
);
CREATE INDEX sessions_user ON sessions(user_id);
CREATE INDEX sessions_exp ON sessions(expires_at);
CREATE TABLE jobs (
  id TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  ip_hash TEXT,
  status TEXT NOT NULL,
  url_host TEXT, clip_seconds REAL,
  name TEXT, size INTEGER, kind TEXT, has_srt INTEGER NOT NULL DEFAULT 0,
  notes TEXT, error TEXT,
  created_at REAL NOT NULL, finished_at REAL, expires_at REAL, deleted_at REAL
);
CREATE INDEX jobs_owner ON jobs(owner, created_at);
CREATE INDEX jobs_ip ON jobs(ip_hash, created_at);
CREATE INDEX jobs_status ON jobs(status);
CREATE TABLE rate (key TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX rate_key ON rate(key, ts);
CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, user_id INTEGER, actor TEXT, event TEXT NOT NULL, ip_hash TEXT, detail TEXT
);
CREATE INDEX audit_ts ON audit(ts);
"""


def path() -> Path:
    return Path(config.get().db_path)


def _init(c: sqlite3.Connection) -> None:
    if c.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    c.execute("BEGIN IMMEDIATE")  # web dan cron bisa start bersamaan: cek ulang di dalam transaksi
    try:
        if c.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            for stmt in _SCHEMA.split(";\n"):
                if stmt.strip():
                    c.execute(stmt)
            c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise


def conn() -> sqlite3.Connection:
    """Koneksi per thread (di-cache per path database)."""
    p = str(path())
    cache = getattr(_tl, "cache", None)
    if cache is None:
        cache = _tl.cache = {}
    c = cache.get(p)
    if c is None:
        Path(p).parent.mkdir(parents=True, exist_ok=True)
        fresh = not Path(p).exists()
        c = sqlite3.connect(p, timeout=10, isolation_level=None)  # autocommit; transaksi eksplisit lewat tx()
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=8000")
        c.execute("PRAGMA secure_delete=ON")  # data yang dihapus (mis. akun) ditimpa, bukan hanya ditandai
        if fresh:
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        _init(c)
        cache[p] = c
    return c


@contextmanager
def tx():
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    else:
        c.execute("COMMIT")


def close_all() -> None:
    """Tutup koneksi thread ini (dipakai uji / akhir skrip)."""
    cache = getattr(_tl, "cache", None) or {}
    for c in cache.values():
        try:
            c.close()
        except sqlite3.Error:
            pass
    _tl.cache = {}


def meta_get(key: str):
    r = conn().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def meta_set_if_absent(key: str, value: str) -> str:
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (key, value))
        return c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()["value"]
