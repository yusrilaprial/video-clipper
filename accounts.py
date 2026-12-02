"""Akun pengguna, sesi (server-side di SQLite), dan identitas (tamu / pengguna / admin)."""
from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

import config
import db
import security as sec

ANON_DAYS = 30           # identitas tamu per browser
ABSOLUTE_DAYS = 30       # batas mutlak umur sesi pengguna, walau terus dipakai
SHORT_SESSION_HOURS = 12  # tanpa "ingat saya"
TOUCH_EVERY = 300        # perbarui last_seen paling sering tiap 5 menit
MAX_SESSIONS = 10        # perangkat bersamaan per pengguna


@dataclass
class Identity:
    sid: str
    csrf: str
    user_id: Optional[int]
    username: Optional[str]
    role: str            # 'anon' | 'user' | 'admin'
    anon_id: Optional[str]
    persistent: bool = False

    @property
    def logged_in(self) -> bool:
        return self.user_id is not None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def owner(self) -> str:
        return f"u:{self.user_id}" if self.user_id is not None else f"a:{self.anon_id}"


# ------------------------------------------------------------------ pengguna
def create_user(username: str, password: str, role: str = "user", status: str = "active",
                allow_reserved: bool = False) -> int:
    username = sec.validate_username(username, allow_reserved)
    sec.validate_password(password, username)
    pw_hash = sec.hash_password(password)
    now = time.time()
    try:
        cur = db.conn().execute(
            "INSERT INTO users(username,pw_hash,role,status,created_at,pw_changed_at) VALUES(?,?,?,?,?,?)",
            (username, pw_hash, role, status, now, now))
    except sqlite3.IntegrityError:
        raise sec.ValidationError("Nama pengguna sudah dipakai.") from None
    return cur.lastrowid


def get_user(user_id: int):
    return db.conn().execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def get_by_name(username: str):
    return db.conn().execute("SELECT * FROM users WHERE username=?", ((username or "").strip(),)).fetchone()


def authenticate(username: str, password: str):
    """Return (user_row | None, alasan) dengan alasan: ok | bad | pending | disabled."""
    u = get_by_name(username)
    if u is None:
        sec.burn_time(password)
        return None, "bad"
    if not sec.verify_password(password, u["pw_hash"]):
        return None, "bad"
    if u["status"] == "pending":
        return None, "pending"
    if u["status"] == "disabled":
        return None, "disabled"
    return u, "ok"


def set_password(user_id: int, new_password: str, keep_sid: Optional[str] = None) -> None:
    u = get_user(user_id)
    sec.validate_password(new_password, u["username"])
    db.conn().execute("UPDATE users SET pw_hash=?, pw_changed_at=? WHERE id=?",
                      (sec.hash_password(new_password), time.time(), user_id))
    destroy_user_sessions(user_id, except_sid=keep_sid)  # sesi di perangkat lain otomatis keluar


def set_status(user_id: int, status: str) -> None:
    db.conn().execute("UPDATE users SET status=? WHERE id=?", (status, user_id))
    if status != "active":
        destroy_user_sessions(user_id)


def set_role(user_id: int, role: str) -> None:
    db.conn().execute("UPDATE users SET role=? WHERE id=?", (role, user_id))


def admin_count() -> int:
    return db.conn().execute("SELECT COUNT(*) FROM users WHERE role='admin' AND status='active'").fetchone()[0]


def list_users() -> list[dict]:
    rows = db.conn().execute("""
        SELECT u.id, u.username, u.role, u.status, u.created_at, u.last_login_at,
               (SELECT COUNT(*) FROM jobs j WHERE j.owner='u:'||u.id AND j.deleted_at IS NULL AND j.status='done') AS files,
               (SELECT COUNT(*) FROM jobs j WHERE j.owner='u:'||u.id) AS jobs
        FROM users u ORDER BY u.created_at DESC""").fetchall()
    return [dict(r) for r in rows]


def ensure_admin() -> Optional[str]:
    """Buat akun admin dari CLIPPER_ADMIN_USER/PASSWORD bila belum ada (tidak menimpa yang sudah ada)."""
    cfg = config.get()
    if not (cfg.admin_user and cfg.admin_password) or get_by_name(cfg.admin_user):
        return None
    uid = create_user(cfg.admin_user, cfg.admin_password, role="admin", allow_reserved=True)
    sec.audit("admin.bootstrap", user_id=uid, actor=cfg.admin_user)
    return cfg.admin_user


# ------------------------------------------------------------------ sesi
def create_session(*, user_id: Optional[int] = None, anon_id: Optional[str] = None,
                   persistent: bool = False, ip: Optional[str] = None) -> tuple[str, Identity]:
    cfg = config.get()
    token, now = sec.new_token(), time.time()
    csrf = secrets.token_urlsafe(24)
    if user_id is not None:
        ttl = cfg.session_days * 86400 if persistent else SHORT_SESSION_HOURS * 3600
        anon_id = None
    else:
        ttl, anon_id = ANON_DAYS * 86400, anon_id or secrets.token_hex(12)
    sid = sec.token_id(token)
    iph = sec.ip_hash(ip) if ip else None  # dihitung SEBELUM transaksi (membaca meta di DB)
    with db.tx() as c:
        c.execute("INSERT INTO sessions(id,user_id,anon_id,csrf,created_at,last_seen,expires_at,persistent,ip_hash) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",
                  (sid, user_id, anon_id, csrf, now, now, now + ttl, int(persistent), iph))
        if user_id is not None:
            c.execute("DELETE FROM sessions WHERE user_id=? AND id NOT IN "
                      "(SELECT id FROM sessions WHERE user_id=? ORDER BY last_seen DESC LIMIT ?)",
                      (user_id, user_id, MAX_SESSIONS))
    user = get_user(user_id) if user_id is not None else None
    return token, Identity(sid, csrf, user_id, user["username"] if user else None,
                           user["role"] if user else "anon", anon_id, persistent)


def identity_from_token(token: Optional[str]) -> Optional[Identity]:
    if not token or len(token) > 100:
        return None
    sid, now = sec.token_id(token), time.time()
    c = db.conn()
    r = c.execute("SELECT s.*, u.username, u.role, u.status FROM sessions s LEFT JOIN users u ON u.id=s.user_id "
                  "WHERE s.id=?", (sid,)).fetchone()
    if r is None:
        return None
    absolute = (ANON_DAYS if r["user_id"] is None else ABSOLUTE_DAYS) * 86400
    dead = r["expires_at"] <= now or r["created_at"] + absolute <= now
    if r["user_id"] is not None and r["status"] != "active":
        dead = True
    if dead:
        c.execute("DELETE FROM sessions WHERE id=?", (sid,))
        return None
    if now - r["last_seen"] > TOUCH_EVERY:  # perpanjang (sliding) hanya sesekali
        if r["user_id"] is not None:
            ttl = config.get().session_days * 86400 if r["persistent"] else SHORT_SESSION_HOURS * 3600
            c.execute("UPDATE sessions SET last_seen=?, expires_at=? WHERE id=?",
                      (now, min(now + ttl, r["created_at"] + absolute), sid))
        else:
            c.execute("UPDATE sessions SET last_seen=? WHERE id=?", (now, sid))
    return Identity(sid, r["csrf"], r["user_id"], r["username"], r["role"] or "anon", r["anon_id"], bool(r["persistent"]))


def destroy_session(sid: str) -> None:
    db.conn().execute("DELETE FROM sessions WHERE id=?", (sid,))


def destroy_user_sessions(user_id: int, except_sid: Optional[str] = None) -> int:
    cur = db.conn().execute("DELETE FROM sessions WHERE user_id=? AND id<>?", (user_id, except_sid or ""))
    return cur.rowcount
