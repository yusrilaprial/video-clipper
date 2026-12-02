"""Job klip berpemilik (tamu per-browser atau akun), kuota, riwayat, dan penghapusan berkas."""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Optional

import config
import db

_ID = re.compile(r"^[0-9a-f]{16}$")


def output_root() -> Path:
    return Path(config.get().output_dir).resolve()


def job_dir(job_id: str) -> Path:
    """Folder hasil satu job: <output>/<id>. ID divalidasi agar tidak bisa keluar dari folder output."""
    if not _ID.match(job_id or ""):
        raise ValueError("ID job tidak valid")
    p = (output_root() / job_id).resolve()
    if p.parent != output_root():
        raise ValueError("Path tidak valid")
    return p


def retention_seconds(owner: str) -> float:
    cfg = config.get()
    return (cfg.retention_user_hours if owner.startswith("u:") else cfg.retention_anon_hours) * 3600


def create(job_id: str, owner: str, ip_hash: str, url_host: str, clip_seconds: float) -> None:
    db.conn().execute("INSERT INTO jobs(id,owner,ip_hash,status,url_host,clip_seconds,created_at) VALUES(?,?,?,?,?,?,?)",
                      (job_id, owner, ip_hash, "queued", url_host, clip_seconds, time.time()))


def get(job_id: str):
    return db.conn().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def get_owned(job_id: str, owner: str):
    """Job milik `owner` atau None. Sengaja tanpa membedakan 'tidak ada' dan 'bukan milik Anda' (404 untuk keduanya)."""
    r = get(job_id) if _ID.match(job_id or "") else None
    return r if r is not None and r["owner"] == owner else None


def set_status(job_id: str, status: str) -> None:
    db.conn().execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))


def finish(job_id: str, owner: str, name: str, size: int, kind: str, has_srt: bool, notes: list) -> None:
    now = time.time()
    db.conn().execute(
        "UPDATE jobs SET status='done', name=?, size=?, kind=?, has_srt=?, notes=?, finished_at=?, expires_at=? WHERE id=?",
        (name, size, kind, int(has_srt), json.dumps(notes), now, now + retention_seconds(owner), job_id))


def fail(job_id: str, error: dict, notes: list) -> None:
    db.conn().execute("UPDATE jobs SET status='error', error=?, notes=?, finished_at=? WHERE id=?",
                      (json.dumps(error), json.dumps(notes), time.time(), job_id))


def history(owner: str, limit: int = 20) -> list[dict]:
    rows = db.conn().execute(
        "SELECT id,name,size,kind,has_srt,created_at,finished_at,expires_at FROM jobs "
        "WHERE owner=? AND status='done' AND deleted_at IS NULL AND expires_at>? ORDER BY created_at DESC LIMIT ?",
        (owner, time.time(), limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if (job_dir(d["id"]) / (d["name"] or "?")).is_file():
            out.append(d)
    return out


def active_count(owner: str) -> int:
    return db.conn().execute("SELECT COUNT(*) FROM jobs WHERE owner=? AND status IN ('queued','running')", (owner,)).fetchone()[0]


def quota_used(owner: str, ip_hash: str) -> tuple[int, float]:
    """(jumlah klip 24 jam terakhir, detik sampai kuota berkurang). Tamu dihitung per browser DAN per IP,
    jadi menghapus cookie browser tidak mengosongkan kuota."""
    since = time.time() - 86400
    if owner.startswith("a:"):
        r = db.conn().execute("SELECT COUNT(*) n, MIN(created_at) t FROM jobs WHERE created_at>? AND "
                              "((owner=?) OR (owner LIKE 'a:%' AND ip_hash=?))", (since, owner, ip_hash)).fetchone()
    else:
        r = db.conn().execute("SELECT COUNT(*) n, MIN(created_at) t FROM jobs WHERE created_at>? AND owner=?",
                              (since, owner)).fetchone()
    return r["n"], (max(0.0, r["t"] + 86400 - time.time()) if r["n"] else 0.0)


def claim_guest_jobs(anon_id: Optional[str], user_id: int) -> int:
    """Saat tamu login/daftar: pindahkan klip sesi tamu ke akunnya (masa simpan mengikuti akun)."""
    if not anon_id:
        return 0
    owner = f"u:{user_id}"
    cur = db.conn().execute(
        "UPDATE jobs SET owner=?, expires_at=CASE WHEN finished_at IS NOT NULL THEN MAX(expires_at, finished_at+?) ELSE expires_at END "
        "WHERE owner=? AND deleted_at IS NULL", (owner, retention_seconds(owner), f"a:{anon_id}"))
    return cur.rowcount


def remove_files(job_id: str) -> bool:
    p = job_dir(job_id)
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
        return True
    return False


def mark_deleted(job_id: str) -> None:
    db.conn().execute("UPDATE jobs SET deleted_at=? WHERE id=?", (time.time(), job_id))


def fail_stale_on_start() -> int:
    """Job yang masih 'berjalan' dari proses sebelumnya (server mati) ditandai gagal."""
    err = json.dumps({"message": "Server dimulai ulang saat proses berjalan. Silakan ulangi.", "code": "restart",
                      "hint": "", "detail": ""})
    cur = db.conn().execute("UPDATE jobs SET status='error', error=?, finished_at=? WHERE status IN ('queued','running')",
                            (err, time.time()))
    return cur.rowcount
