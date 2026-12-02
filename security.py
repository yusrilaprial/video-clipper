"""Keamanan akun: hashing kata sandi, validasi, token, pembatasan laju, hash IP, log audit."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from functools import lru_cache
from typing import Optional

from werkzeug.security import check_password_hash, generate_password_hash

import config
import db

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,31}$")
RESERVED = {"admin", "administrator", "root", "system", "support", "null", "undefined", "anonymous", "guest", "tamu", "clipper"}
COMMON_PASSWORDS = set("""
password password1 password123 passw0rd p@ssw0rd 123456 1234567 12345678 123456789 1234567890 12345678910 0123456789
qwerty qwerty123 qwertyuiop asdfghjkl zxcvbnm 1q2w3e4r 1qaz2wsx abc123 abcd1234 iloveyou admin admin123 administrator
welcome welcome1 letmein monkey dragon football baseball master sunshine princess login passwd secret trustno1
rahasia rahasia123 katasandi katasandi123 sandi sandi123 indonesia indonesia123 jakarta123 bismillah sayang
sayangku123 123123123 111111 000000 654321 987654321 changeme default test1234 testing123 videoclipper clipper123
""".split())


class ValidationError(ValueError):
    """Pesan aman ditampilkan ke pengguna."""


# ------------------------------------------------------------------ validasi
def validate_username(u: str, allow_reserved: bool = False) -> str:
    u = (u or "").strip()
    if not USERNAME_RE.match(u):
        raise ValidationError("Nama pengguna 3-32 karakter: huruf, angka, titik, garis bawah atau strip, diawali huruf/angka.")
    if not allow_reserved and u.lower() in RESERVED:
        raise ValidationError("Nama pengguna ini tidak tersedia.")
    return u


def validate_password(pw: str, username: str = "") -> None:
    n = config.get().password_min_length
    if not isinstance(pw, str) or len(pw) < n:
        raise ValidationError(f"Kata sandi minimal {n} karakter.")
    if len(pw) > 128:
        raise ValidationError("Kata sandi maksimal 128 karakter.")
    low = pw.lower()
    if low in COMMON_PASSWORDS or re.sub(r"\d+$", "", low) in COMMON_PASSWORDS:
        raise ValidationError("Kata sandi ini terlalu umum dan mudah ditebak. Pilih yang lain.")
    if username and len(username) >= 3 and username.lower() in low:
        raise ValidationError("Kata sandi tidak boleh memuat nama pengguna.")
    if len(set(pw)) < 4:
        raise ValidationError("Kata sandi terlalu monoton. Gunakan karakter yang lebih bervariasi.")
    classes = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if classes < 2 and len(pw) < 16:
        raise ValidationError("Gabungkan minimal dua jenis karakter (huruf, angka, simbol) atau pakai kalimat sandi 16+ karakter.")


# ------------------------------------------------------------------ hashing
def hash_password(pw: str) -> str:
    return generate_password_hash(pw, method="scrypt")


def verify_password(pw: str, pw_hash: str) -> bool:
    try:
        return check_password_hash(pw_hash, pw)
    except (ValueError, TypeError):
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password(secrets.token_urlsafe(16))


def burn_time(pw: str) -> None:
    """Samakan waktu respons saat pengguna tidak ada (cegah enumerasi nama pengguna lewat timing)."""
    verify_password(pw, _dummy_hash())


# ------------------------------------------------------------------ token & hash IP
def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_id(token: str) -> str:
    """Hanya hash token yang disimpan di database (kebocoran DB tidak membocorkan sesi aktif)."""
    return hashlib.sha256(token.encode()).hexdigest()


_secret_cache: dict = {}


def secret() -> bytes:
    """Kunci server: CLIPPER_SECRET_KEY, atau kunci acak yang dibuat sekali dan disimpan di database."""
    cfg = config.get()
    if cfg.secret_key:
        return cfg.secret_key.encode()
    p = cfg.db_path
    if p not in _secret_cache:
        _secret_cache[p] = db.meta_set_if_absent("secret", secrets.token_hex(32)).encode()
    return _secret_cache[p]


def ip_hash(ip: Optional[str]) -> str:
    """IP tidak disimpan mentah; hanya HMAC-nya (cukup untuk kuota dan deteksi penyalahgunaan)."""
    return hmac.new(secret(), (ip or "?").encode(), hashlib.sha256).hexdigest()[:20]


def safe_eq(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


# ------------------------------------------------------------------ pembatasan laju (tersimpan di SQLite)
def rate_count(key: str, window: float) -> tuple[int, float]:
    """(jumlah kejadian dalam jendela, detik sampai kejadian tertua keluar dari jendela)."""
    now = time.time()
    r = db.conn().execute("SELECT COUNT(*) n, MIN(ts) t FROM rate WHERE key=? AND ts>?", (key, now - window)).fetchone()
    n = r["n"] or 0
    return n, (max(0.0, r["t"] + window - now) if n else 0.0)


def rate_hit(key: str) -> None:
    db.conn().execute("INSERT INTO rate(key, ts) VALUES(?,?)", (key, time.time()))


def rate_blocked(key: str, limit: int, window: float) -> int:
    """0 bila boleh; selain itu detik yang harus ditunggu."""
    n, wait = rate_count(key, window)
    return int(wait) + 1 if n >= limit else 0


def rate_clear(key: str) -> None:
    db.conn().execute("DELETE FROM rate WHERE key=?", (key,))


# ------------------------------------------------------------------ audit
def audit(event: str, user_id: Optional[int] = None, actor: str = "", ip: Optional[str] = None, detail: str = "") -> None:
    db.conn().execute("INSERT INTO audit(ts,user_id,actor,event,ip_hash,detail) VALUES(?,?,?,?,?,?)",
                      (time.time(), user_id, actor, event, ip_hash(ip) if ip else None, detail[:300]))
