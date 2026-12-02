"""Pembersihan terjadwal dan penghapusan data. Dipanggil oleh cron / `python manage.py cleanup` / thread internal."""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

import config
import db
import jobsdb
import security as sec

_ID = re.compile(r"^[0-9a-f]{16}$")
ORPHAN_GRACE = 3600          # dir tanpa catatan DB baru dihapus setelah 1 jam (hindari menghapus yang sedang dibuat)
ERROR_KEEP = 24 * 3600
ZOMBIE_AFTER = 6 * 3600
DELETED_ROW_KEEP = 7 * 86400  # baris job terhapus disimpan sebentar agar kuota 24 jam tetap akurat


def _rm(p: Path) -> bool:
    try:
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        else:
            return False
        return True
    except OSError:
        return False


def cleanup(dry_run: bool = False) -> dict:
    """Hapus hasil render kedaluwarsa (tamu: RETENTION_ANON_HOURS, akun: RETENTION_USER_HOURS), sisa berkas yatim,
    sesi kedaluwarsa, dan catatan lama. Tidak pernah menyentuh job yang sedang berjalan."""
    cfg, now, c = config.get(), time.time(), db.conn()
    root = jobsdb.output_root()
    s = {"expired_jobs": 0, "failed_jobs": 0, "stale_jobs": 0, "orphans": 0, "sessions": 0, "rate_rows": 0,
         "job_rows": 0, "audit_rows": 0, "freed_mb": 0.0, "dry_run": dry_run}

    def size_of(p: Path) -> int:
        try:
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.is_dir() else p.stat().st_size
        except OSError:
            return 0

    def drop(job_id: str) -> None:
        d = jobsdb.job_dir(job_id)
        s["freed_mb"] += size_of(d) / 1048576 if d.exists() else 0
        if not dry_run:
            jobsdb.remove_files(job_id)
            jobsdb.mark_deleted(job_id)

    for r in c.execute("SELECT id FROM jobs WHERE deleted_at IS NULL AND status='done' AND expires_at<?", (now,)).fetchall():
        drop(r["id"]); s["expired_jobs"] += 1
    for r in c.execute("SELECT id FROM jobs WHERE deleted_at IS NULL AND status='error' AND finished_at<?",
                       (now - ERROR_KEEP,)).fetchall():
        drop(r["id"]); s["failed_jobs"] += 1
    stale = c.execute("SELECT id FROM jobs WHERE status IN ('queued','running') AND created_at<?", (now - ZOMBIE_AFTER,)).fetchall()
    s["stale_jobs"] = len(stale)
    if stale and not dry_run:
        err = json.dumps({"message": "Proses terhenti dan dibatalkan otomatis.", "code": "stale", "hint": "", "detail": ""})
        for r in stale:
            c.execute("UPDATE jobs SET status='error', error=?, finished_at=? WHERE id=?", (err, now, r["id"]))

    # berkas/folder yang tidak punya catatan job aktif
    if root.is_dir():
        live = {r["id"] for r in c.execute("SELECT id FROM jobs WHERE deleted_at IS NULL").fetchall()}
        legacy_age = cfg.retention_anon_hours * 3600
        for e in root.iterdir():
            if e.parent != root:
                continue
            tracked = e.is_dir() and not e.is_symlink() and _ID.match(e.name) and e.name in live
            if tracked:
                continue
            try:
                age = now - e.lstat().st_mtime
            except OSError:
                continue
            if age > (ORPHAN_GRACE if e.is_dir() else max(ORPHAN_GRACE, legacy_age)):
                s["freed_mb"] += size_of(e) / 1048576
                if dry_run or _rm(e):
                    s["orphans"] += 1

    if not dry_run:
        s["sessions"] = c.execute("DELETE FROM sessions WHERE expires_at<?", (now,)).rowcount
        s["rate_rows"] = c.execute("DELETE FROM rate WHERE ts<?", (now - 2 * 86400,)).rowcount
        s["job_rows"] = c.execute("DELETE FROM jobs WHERE deleted_at IS NOT NULL AND deleted_at<?",
                                  (now - DELETED_ROW_KEEP,)).rowcount
        s["audit_rows"] = c.execute("DELETE FROM audit WHERE ts<?", (now - cfg.audit_days * 86400,)).rowcount
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    s["freed_mb"] = round(s["freed_mb"], 2)
    return s


def delete_user_data(user_id: int, actor: str = "", ip=None) -> dict:
    """Hapus akun beserta SEMUA data miliknya: berkas hasil, catatan job, sesi."""
    owner = f"u:{user_id}"
    ids = [r["id"] for r in db.conn().execute("SELECT id FROM jobs WHERE owner=?", (owner,)).fetchall()]
    for j in ids:
        jobsdb.remove_files(j)
    with db.tx() as c:
        c.execute("DELETE FROM jobs WHERE owner=?", (owner,))
        c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM users WHERE id=?", (user_id,))
    sec.audit("user.delete", user_id=None, actor=actor or owner, ip=ip, detail=f"id={user_id} files={len(ids)}")
    return {"jobs": len(ids)}


def storage_bytes() -> int:
    root = jobsdb.output_root()
    try:
        return sum(f.stat().st_size for f in root.rglob("*") if f.is_file()) if root.is_dir() else 0
    except OSError:
        return 0
