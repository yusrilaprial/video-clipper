"""Web UI + API.  Lokal: python app.py   |   Server: gunicorn (lihat Dockerfile).

Identitas: tamu (per-browser, cookie sesi acak), pengguna terdaftar, atau admin. Setiap hasil render dimiliki satu
identitas dan tidak bisa diakses identitas lain. Data akun/sesi/job disimpan di SQLite (db.py).
"""
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

import accounts
import config
import cookies as ck
import db
import jobsdb
import maintenance
import render
import security as sec
import yterrors
from clipper import QUALITIES, clip_auto, get_info, resolve_look, resolve_range

CFG = config.get()  # dibaca dari .env / environment variable CLIPPER_*
OUTPUT = Path(CFG.output_dir)
OUTPUT.mkdir(parents=True, exist_ok=True)
SESSION_COOKIE = "__Host-clipper_sid" if CFG.cookie_secure else "clipper_sid"  # __Host-: wajib Secure, tanpa Domain
UNSAFE = ("POST", "PUT", "PATCH", "DELETE")
SELF_CSRF = {"login", "register"}  # form ini memeriksa token sendiri dan menampilkan ulang halaman bila gagal

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # batas unggahan (cookies.txt maks. 1 MB)
if CFG.trust_proxy:  # di belakang reverse proxy: pakai IP/skema/host asli dari X-Forwarded-*
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

db.conn()
try:
    accounts.ensure_admin()
except sec.ValidationError as _e:
    raise RuntimeError(f"CLIPPER_ADMIN_USER/PASSWORD tidak valid: {_e}") from None
jobsdb.fail_stale_on_start()

LIVE: dict[str, dict] = {}  # status job yang sedang/baru berjalan (progres detik-demi-detik tidak ditulis ke DB)
_SLOTS = threading.BoundedSemaphore(CFG.max_jobs)  # batasi render bersamaan (ffmpeg berat)


# ------------------------------------------------------------------ identitas, CSRF, sesi
def _ip() -> str:
    return request.remote_addr or "?"


def _wants_json() -> bool:
    return request.path.startswith("/api/") or "application/json" in request.headers.get("Accept", "")


def _fail(status: int, msg: str, **extra):
    if _wants_json():
        return jsonify(error=msg, **extra), status
    return Response(msg, status, mimetype="text/plain")


def _origin_ok() -> bool:
    """Tolak permintaan ubah-data lintas-situs (lapis tambahan selain token CSRF dan SameSite)."""
    sfs = request.headers.get("Sec-Fetch-Site")
    if sfs == "cross-site":
        return False
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    if origin == "null":
        # Browser mengirim "null" bila Referrer-Policy no-referrer atau dari konteks tersandbox. Dipercaya HANYA bila
        # browser sendiri menyatakan permintaan ini same-origin lewat Sec-Fetch-Site (header ini tidak bisa dipalsukan halaman web).
        return sfs == "same-origin"
    try:
        return urlsplit(origin).netloc == request.host
    except ValueError:
        return False


def _csrf_sent() -> str:
    return request.headers.get("X-CSRF-Token") or request.form.get("csrf", "")


@app.before_request
def _before():
    g.ident, g.set_cookie, g.clear_cookie = None, None, False
    if request.endpoint in (None, "healthz", "static"):
        return None
    g.ident = accounts.identity_from_token(request.cookies.get(SESSION_COOKIE))
    if request.method in UNSAFE:
        if not _origin_ok():
            return _fail(403, "Permintaan lintas-situs ditolak.")
        if request.endpoint not in SELF_CSRF:
            if g.ident is None:
                return _fail(403, "Sesi tidak ditemukan. Muat ulang halaman dan pastikan cookie browser aktif.")
            if not sec.safe_eq(_csrf_sent(), g.ident.csrf):
                return _fail(403, "Token keamanan tidak valid. Muat ulang halaman.")
    if CFG.require_login and not (g.ident and g.ident.logged_in) and request.endpoint not in ("login", "register"):
        if request.path.startswith("/api/"):
            return jsonify(error="Login diperlukan.", login=url_for("login")), 401
        return redirect(url_for("login", next=_safe_next(request.full_path.rstrip("?"))))
    return None


def _ensure_session() -> accounts.Identity:
    """Halaman HTML: pastikan ada sesi (tamu per-browser bila belum login)."""
    if g.ident is None:
        token, g.ident = accounts.create_session(ip=_ip())
        g.set_cookie = (token, g.ident)
    return g.ident


def _login_session(user_id: int, persistent: bool) -> None:
    """Sesi baru setelah login/daftar (cegah session fixation); klip sesi tamu dipindah ke akun."""
    old = g.ident
    claimed = jobsdb.claim_guest_jobs(old.anon_id if old else None, user_id)
    if old:
        accounts.destroy_session(old.sid)
    token, g.ident = accounts.create_session(user_id=user_id, persistent=persistent, ip=_ip())
    g.set_cookie = (token, g.ident)
    db.conn().execute("UPDATE users SET last_login_at=? WHERE id=?", (time.time(), user_id))
    if claimed:
        sec.audit("jobs.claimed", user_id=user_id, ip=_ip(), detail=f"n={claimed}")


@app.after_request
def _after(resp):
    h = resp.headers
    if g.get("set_cookie"):
        token, ident = g.set_cookie
        max_age = accounts.ANON_DAYS * 86400 if not ident.logged_in else (CFG.session_days * 86400 if ident.persistent else None)
        resp.set_cookie(SESSION_COOKIE, token, max_age=max_age, httponly=True, secure=CFG.cookie_secure, samesite="Lax", path="/")
    elif g.get("clear_cookie"):
        resp.delete_cookie(SESSION_COOKIE, path="/", secure=CFG.cookie_secure, httponly=True, samesite="Lax")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "same-origin")  # bukan no-referrer: itu membuat browser mengirim "Origin: null" pada POST
    h.setdefault("Cache-Control", "no-store")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    h.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    h.setdefault("Content-Security-Policy",
                 "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
                 "script-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
    if CFG.cookie_secure:
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


def _safe_next(target: str) -> str:
    """Hanya path internal (cegah open redirect)."""
    t = (target or "").strip()
    if t.startswith("/") and not t.startswith("//") and "\\" not in t and "://" not in t and t.isprintable():
        return t
    return "/"


def api_user(fn):
    """Endpoint API: butuh identitas (tamu atau akun)."""
    def wrapper(*a, **k):
        if g.ident is None:
            return jsonify(error="Sesi tidak ditemukan. Muat ulang halaman."), 401
        return fn(*a, **k)
    wrapper.__name__ = fn.__name__
    return wrapper


def api_login(fn):
    def wrapper(*a, **k):
        if g.ident is None or not g.ident.logged_in:
            return jsonify(error="Masuk ke akun terlebih dahulu.", login=url_for("login")), 401
        return fn(*a, **k)
    wrapper.__name__ = fn.__name__
    return wrapper


def api_admin(fn):
    def wrapper(*a, **k):
        if g.ident is None or not g.ident.logged_in:
            return jsonify(error="Masuk ke akun terlebih dahulu.", login=url_for("login")), 401
        if not g.ident.is_admin:
            return jsonify(error="Hanya admin yang bisa melakukan ini."), 403
        return fn(*a, **k)
    wrapper.__name__ = fn.__name__
    return wrapper


# ------------------------------------------------------------------ login / daftar / keluar
def _render_auth(tpl: str, error=None, status=200, username="", retry_after=0, info=None):
    html = render_template(tpl, error=error, info=info, username=username, csrf=g.ident.csrf, retry_after=retry_after,
                           next=_safe_next(request.values.get("next", "")), bye=request.args.get("bye") == "1",
                           registration=CFG.registration, invite=bool(CFG.invite_code), guest_ok=not CFG.require_login,
                           min_len=CFG.password_min_length, session_days=CFG.session_days,
                           ret_anon_h=CFG.retention_anon_hours, ret_user_h=CFG.retention_user_hours)
    return html, status


def _remember_form() -> bool:
    return request.form.get("remember") == "1"


@app.route("/login", methods=["GET", "POST"])
def login():
    ident = _ensure_session()
    if request.method == "GET":
        if ident.logged_in:
            return redirect(_safe_next(request.args.get("next", "")))
        return _render_auth("login.html")
    username = (request.form.get("username") or "").strip()[:64]
    if not sec.safe_eq(_csrf_sent(), ident.csrf):
        return _render_auth("login.html", "Halaman login kedaluwarsa. Silakan coba lagi.", 400, username)
    iph = sec.ip_hash(_ip())
    k_ip, k_user = f"login:ip:{iph}", f"login:user:{username.lower()}:{iph}"
    lock = CFG.login_lock_seconds  # N gagal berturut-turut dalam `lock` detik -> tunggu sampai percobaan tertua keluar dari jendela
    limits = ((k_ip, max(20, 4 * CFG.login_max_attempts), max(900, lock)), (k_user, CFG.login_max_attempts, lock))
    for key, lim, win in limits:
        wait = sec.rate_blocked(key, lim, win)
        if wait:
            return _render_auth("login.html", f"Terlalu banyak percobaan gagal. Coba lagi dalam {wait} detik.", 429, username, wait)
    user, why = accounts.authenticate(username, request.form.get("password") or "")
    if why == "bad":
        sec.rate_hit(k_ip); sec.rate_hit(k_user)
        sec.audit("login.fail", actor=username[:32], ip=_ip())
        time.sleep(0.3)  # perlambat tebak-tebakan
        waits = [sec.rate_blocked(k, lim, win) for k, lim, win in limits]
        if any(waits):
            return _render_auth("login.html", f"Terlalu banyak percobaan gagal. Coba lagi dalam {max(waits)} detik.", 429, username, max(waits))
        return _render_auth("login.html", "Nama pengguna atau kata sandi salah.", 401, username)
    if why == "pending":
        return _render_auth("login.html", "Akun Anda menunggu persetujuan admin.", 403, username)
    if why == "disabled":
        return _render_auth("login.html", "Akun ini dinonaktifkan. Hubungi admin.", 403, username)
    sec.rate_clear(k_user)
    _login_session(user["id"], _remember_form())
    sec.audit("login.ok", user_id=user["id"], actor=user["username"], ip=_ip())
    return redirect(_safe_next(request.form.get("next", "")))


@app.route("/register", methods=["GET", "POST"])
def register():
    ident = _ensure_session()
    if CFG.registration == "closed":
        return _render_auth("register.html", "Pendaftaran akun sedang ditutup.", 403)
    if request.method == "GET":
        return redirect("/") if ident.logged_in else _render_auth("register.html")
    username = (request.form.get("username") or "").strip()[:64]
    if not sec.safe_eq(_csrf_sent(), ident.csrf):
        return _render_auth("register.html", "Halaman pendaftaran kedaluwarsa. Silakan coba lagi.", 400, username)
    iph = sec.ip_hash(_ip())
    key = f"register:ip:{iph}"
    wait = sec.rate_blocked(key, 5, 3600)
    if wait:
        return _render_auth("register.html", f"Terlalu banyak pendaftaran dari jaringan ini. Coba lagi dalam {wait // 60 + 1} menit.", 429, username, wait)
    sec.rate_hit(key)
    if request.form.get("website"):  # honeypot: kolom tersembunyi yang hanya diisi bot
        sec.audit("register.bot", ip=_ip())
        return _render_auth("register.html", "Pendaftaran gagal. Silakan coba lagi.", 400, username)
    if CFG.invite_code and not sec.safe_eq((request.form.get("invite") or "").strip(), CFG.invite_code):
        sec.audit("register.badinvite", actor=username[:32], ip=_ip())
        return _render_auth("register.html", "Kode undangan salah.", 403, username)
    pw = request.form.get("password") or ""
    if pw != (request.form.get("password2") or ""):
        return _render_auth("register.html", "Konfirmasi kata sandi tidak sama.", 400, username)
    try:
        status = "pending" if CFG.registration == "approval" else "active"
        uid = accounts.create_user(username, pw, status=status)
    except sec.ValidationError as e:
        return _render_auth("register.html", str(e), 400, username)
    sec.audit("user.register", user_id=uid, actor=username, ip=_ip(), detail=status)
    if status == "pending":
        return _render_auth("login.html", None, 200, username, info="Pendaftaran berhasil. Akun Anda menunggu persetujuan admin sebelum bisa dipakai.")
    _login_session(uid, False)
    return redirect(_safe_next(request.form.get("next", "")))


@app.post("/logout")
def logout():
    if g.ident is not None:
        if g.ident.logged_in:
            sec.audit("logout", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip())
        accounts.destroy_session(g.ident.sid)
    g.clear_cookie = True
    return redirect(url_for("login", bye=1))


# ------------------------------------------------------------------ halaman utama
_FRAME_UI = [  # (id, label, rasio) untuk kartu pilihan frame
    ("original", "Asli", None), ("tiktok", "TikTok", "9:16"), ("reels", "Reels", "9:16"), ("shorts", "Shorts", "9:16"),
    ("instagram", "IG Feed", "4:5"), ("square", "Persegi", "1:1"), ("youtube", "YouTube", "16:9"),
    ("twitter", "X / Twitter", "16:9"), ("cinema", "Sinema", "21:9"),
]
_QUALITY_LABELS = {"best": "Terbaik", "1080": "1080p", "720": "720p", "480": "480p", "360": "360p", "audio": "Audio (MP3)"}


def _frames() -> list[dict]:
    out = []
    for fid, label, ratio in _FRAME_UI:
        wh = render.FRAME_PRESETS.get(fid)
        if wh:
            w, h = wh
            k = 34 / max(w, h)
            out.append(dict(id=fid, label=label, ratio=ratio, w=w, h=h, sw=round(w * k), sh=round(h * k)))
        else:
            out.append(dict(id=fid, label=label, ratio="Ukuran asli", w=None, h=None, sw=34, sh=22))
    return out


def _quota_limit(ident) -> int:
    """Batas klip per 24 jam (0 = tanpa batas)."""
    if ident.is_admin:
        return 0
    return CFG.quota_user_daily if ident.logged_in else CFG.quota_anon_daily


def _max_clip(ident) -> int:
    if ident.is_admin:
        return 0
    vals = [v for v in (CFG.max_clip_seconds, 0 if ident.logged_in else CFG.anon_max_clip_seconds) if v]
    return min(vals) if vals else 0


def _me(ident) -> dict:
    used, reset = jobsdb.quota_used(ident.owner, sec.ip_hash(_ip()))
    return dict(
        role=ident.role, username=ident.username, logged_in=ident.logged_in,
        quota=dict(used=used, limit=_quota_limit(ident), resets_in=int(reset)),
        max_clip=_max_clip(ident), retention_hours=(CFG.retention_user_hours if ident.logged_in else CFG.retention_anon_hours),
        retention_user_hours=CFG.retention_user_hours, retention_anon_hours=CFG.retention_anon_hours,
        registration=CFG.registration, test_seconds=CFG.test_seconds)


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


@app.get("/")
def index():
    ident = _ensure_session()
    known = {f[0] for f in _FRAME_UI}
    custom = CFG.frame if CFG.frame not in known else ""
    me = _me(ident)
    defaults = dict(
        frame="custom" if custom else CFG.frame, custom_frame=custom, fit=CFG.fit, focus=CFG.focus, subs=CFG.subs,
        sub_lang=CFG.sub_lang, sub_mode=CFG.sub_mode, quality=CFG.quality, precise=CFG.precise,
        test_seconds=CFG.test_seconds, me=me)
    frames = _frames()
    return render_template(
        "index.html", frames=frames, frames_json={f["id"]: f for f in frames},
        qualities=[(q, _QUALITY_LABELS[q]) for q in QUALITIES], defaults=defaults, csrf=ident.csrf, me=me,
        registration=CFG.registration, max_clip=me["max_clip"], require_login=CFG.require_login)


@app.get("/api/me")
@api_user
def api_me():
    return jsonify(_me(g.ident))


# ------------------------------------------------------------------ info & klip
def _check_url(url: str) -> str:
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Link harus diawali http:// atau https://")
    host = u.hostname.lower()
    if CFG.allowed_domains and not any(host == d or host.endswith("." + d) for d in CFG.allowed_domains):
        raise ValueError("Domain tidak diizinkan di server ini. Diizinkan: " + ", ".join(CFG.allowed_domains))
    return u.geturl()


def _err_payload(e: Exception, ident=None) -> dict:
    admin = bool(ident and ident.is_admin)
    d = yterrors.explain(str(e), ck.active_source() is not None, "admin" if admin else "user")
    d["error"] = d["message"]
    d["can_manage_cookies"] = admin
    return d


@app.errorhandler(413)
def _too_large(_e):
    return jsonify(error="File terlalu besar (maksimal 1 MB)."), 413


@app.errorhandler(404)
def _not_found(_e):
    return (jsonify(error="Tidak ditemukan."), 404) if request.path.startswith("/api/") else (Response("Tidak ditemukan.", 404, mimetype="text/plain"))


@app.post("/api/info")
@api_user
def api_info():
    iph = sec.ip_hash(_ip())
    for key, lim in ((f"info:{g.ident.owner}", 20), (f"info:ip:{iph}", 60)):
        wait = sec.rate_blocked(key, lim, 60)
        if wait:
            return jsonify(error=f"Terlalu sering memeriksa link. Coba lagi dalam {wait} detik.", code="rate_limit"), 429
        sec.rate_hit(key)
    try:
        return jsonify(get_info(_check_url((request.get_json(silent=True) or {}).get("url"))))
    except Exception as e:  # noqa: BLE001
        return jsonify(_err_payload(e, g.ident)), 400


def _percent(d: dict):
    """Persen unduhan dari dict progress yt-dlp / unduhan segmen (None bila tidak diketahui)."""
    done, total = d.get("downloaded_bytes"), d.get("total_bytes") or d.get("total_bytes_estimate")
    if done and total:
        return max(0.0, min(100.0, done * 100 / total))
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", d.get("_percent_str", "") or "")
    return float(m.group(1)) if m else None


def _run(job_id: str, owner: str, is_admin: bool, p: dict) -> None:
    live = LIVE[job_id]
    live.update(status="queued", stage="queued", progress="Menunggu antrean...")
    with _SLOTS:
        jobsdb.set_status(job_id, "running")
        live.update(status="running", stage="download", percent=None, progress="Memulai...")

        def progress(d):
            if d.get("status") == "downloading":
                live["stage"], live["percent"] = "download", _percent(d)
                live["progress"] = f"Mengunduh {live['percent']:.0f}%" if live["percent"] is not None else "Mengunduh..."
            elif d.get("status") == "finished":
                mb = d.get("downloaded_bytes")
                live["stage"], live["percent"] = "process", None
                if mb:
                    live["downloaded_mb"] = round(mb / 1048576, 1)
                live["progress"] = "Memproses (subtitle & render)..."
            elif d.get("status") == "message":
                live["notes"].append({"level": d.get("level", "info"), "text": d.get("message", "")})
                if d.get("level") == "info":
                    live["progress"] = d.get("message", "")

        try:
            out_dir = jobsdb.job_dir(job_id)
            out_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(out_dir, 0o700)
            path = clip_auto(p["url"], p["start"], p["end"], out_dir, p["quality"], precise=p["precise"],
                             progress=progress, mode="auto", test=p["test"], look=p["look"])
            path = Path(path).resolve()
            if path.parent != out_dir:
                raise RuntimeError("Lokasi hasil tidak valid")
            srt = path.with_suffix(".srt")
            size, kind = path.stat().st_size, "audio" if path.suffix.lower() == ".mp3" else "video"
            jobsdb.finish(job_id, owner, path.name, size, kind, srt.exists(), live["notes"])
            live.update(status="done", stage="done", percent=100.0, name=path.name, size=size, kind=kind, has_srt=srt.exists())
        except Exception as e:  # noqa: BLE001
            d = yterrors.explain(str(e), ck.active_source() is not None, "admin" if is_admin else "user")
            jobsdb.fail(job_id, {"message": d["message"], "code": d["code"], "hint": d["hint"], "detail": d["detail"]}, live["notes"])
            jobsdb.remove_files(job_id)
            live.update(status="error", error=d["message"], error_code=d["code"], hint=d["hint"], detail=d["detail"],
                        can_manage_cookies=is_admin)
        finally:
            live["finished"] = time.time()


@app.post("/api/clip")
@api_user
def api_clip():
    ident, d = g.ident, request.get_json(silent=True) or {}
    iph = sec.ip_hash(_ip())
    try:
        url = _check_url(d.get("url"))
        t0, t1, _ = resolve_range(d.get("start", ""), d.get("end", ""))
        quality = d.get("quality") or CFG.quality
        if quality not in QUALITIES:
            raise ValueError("Kualitas tidak valid")
        look = {k: (d.get(k) if d.get(k) not in ("", None) else None)
                for k in ("frame", "fit", "focus", "subs", "sub_lang", "sub_mode")}
        resolve_look(look)
        test = bool(d.get("test", False))
        limit = _max_clip(ident)
        if limit and not test and (t1 - t0) > limit:
            raise ValueError(f"Durasi klip maksimal {limit // 60} menit {limit % 60} detik"
                             f"{'' if ident.logged_in else ' untuk tamu (masuk/daftar untuk batas lebih besar)' if CFG.registration != 'closed' else ''}.")
    except (KeyError, ValueError) as ex:
        return jsonify(error=str(ex)), 400
    qlim = _quota_limit(ident)
    used, reset = jobsdb.quota_used(ident.owner, iph)
    if qlim and used >= qlim:
        hint = "" if ident.logged_in or CFG.registration == "closed" else " Daftar akun untuk kuota yang lebih besar."
        return jsonify(error=f"Kuota harian habis ({used}/{qlim} klip). Kuota berkurang lagi dalam {int(reset // 3600)} jam {int(reset % 3600 // 60)} menit.{hint}",
                       code="quota", quota=dict(used=used, limit=qlim, resets_in=int(reset))), 429
    if jobsdb.active_count(ident.owner) >= CFG.max_active_per_owner:
        return jsonify(error=f"Masih ada {CFG.max_active_per_owner} proses yang berjalan. Tunggu salah satunya selesai.", code="busy"), 429
    job_id = uuid.uuid4().hex[:16]
    jobsdb.create(job_id, ident.owner, iph, urlparse(url).hostname or "", t1 - t0)
    LIVE[job_id] = {"notes": [], "created": time.time()}
    params = dict(url=url, start=d["start"], end=d["end"], quality=quality, test=test, look=look,
                  precise=bool(d.get("precise", CFG.precise)))
    _gc_live()
    threading.Thread(target=_run, args=(job_id, ident.owner, ident.is_admin, params), daemon=True).start()
    return jsonify(job_id=job_id)


def _job_public(row, live) -> dict:
    notes = (live or {}).get("notes")
    if live is not None and live.get("status") in ("queued", "running", "done", "error"):
        out = {k: live.get(k) for k in ("status", "stage", "percent", "progress", "name", "size", "kind", "downloaded_mb",
                                         "error", "error_code", "hint", "detail", "can_manage_cookies") if live.get(k) is not None}
        out["notes"] = notes or []
        out["has_srt"] = bool(live.get("has_srt"))
    else:
        out = {"status": row["status"], "stage": {"running": "download"}.get(row["status"], row["status"]),
               "percent": 100.0 if row["status"] == "done" else None, "progress": "",
               "notes": json.loads(row["notes"] or "[]"), "has_srt": bool(row["has_srt"])}
        if row["status"] == "done":
            out.update(name=row["name"], size=row["size"], kind=row["kind"])
        if row["status"] == "error":
            e = json.loads(row["error"] or "{}")
            out.update(error=e.get("message", "Proses gagal"), error_code=e.get("code"), hint=e.get("hint"), detail=e.get("detail"))
    out.setdefault("status", row["status"])
    out["expires_at"] = row["expires_at"]
    return out


@app.get("/api/job/<job_id>")
@api_user
def api_job(job_id):
    row = jobsdb.get_owned(job_id, g.ident.owner)
    if row is None or row["deleted_at"]:
        return jsonify(error="Job tidak ditemukan"), 404
    return jsonify(_job_public(row, LIVE.get(job_id)))


@app.delete("/api/job/<job_id>")
@api_user
def api_job_delete(job_id):
    row = jobsdb.get_owned(job_id, g.ident.owner)
    if row is None or row["deleted_at"]:
        return jsonify(error="Job tidak ditemukan"), 404
    if row["status"] in ("queued", "running"):
        return jsonify(error="Proses masih berjalan."), 409
    jobsdb.remove_files(job_id)
    jobsdb.mark_deleted(job_id)
    LIVE.pop(job_id, None)
    return jsonify(ok=True)


@app.get("/api/history")
@api_user
def api_history():
    return jsonify(items=jobsdb.history(g.ident.owner))


def _file_of(job_id: str, kind: str = "video"):
    """Path berkas milik identitas saat ini, atau None (404 untuk 'bukan milik Anda' maupun 'tidak ada')."""
    row = jobsdb.get_owned(job_id, g.ident.owner) if g.ident else None
    if row is None or row["status"] != "done" or row["deleted_at"] or (row["expires_at"] or 0) < time.time():
        return None
    base = jobsdb.job_dir(job_id)
    p = (base / (row["name"] or "")).resolve()
    if kind == "srt":
        p = p.with_suffix(".srt")
    return p if p.parent == base and p.is_file() else None


@app.get("/media/<job_id>")
def media(job_id):
    """Putar hasil langsung di browser (mendukung Range agar bisa di-seek)."""
    p = _file_of(job_id)
    if p is None:
        return "File tidak ditemukan (mungkin sudah kedaluwarsa)", 404
    return send_file(p, mimetype=mimetypes.guess_type(str(p))[0] or "application/octet-stream", conditional=True, as_attachment=False)


@app.get("/download/<job_id>")
@app.get("/download/<job_id>/<kind>")
def download(job_id, kind="video"):
    p = _file_of(job_id, "srt" if kind == "srt" else "video")
    if p is None:
        return "File tidak ditemukan (mungkin sudah kedaluwarsa)", 404
    return send_file(p, as_attachment=True, download_name=p.name)


# ------------------------------------------------------------------ cookies YouTube (khusus admin)
@app.get("/api/cookies")
@api_admin
def cookies_status():
    return jsonify(ck.status(True))


@app.post("/api/cookies")
@api_admin
def cookies_upload():
    f = request.files.get("file")
    if not f:
        return jsonify(error="Pilih file cookies.txt terlebih dahulu."), 400
    try:
        ck.save(f.read(ck.MAX_BYTES + 1))
    except ck.CookieError as e:
        return jsonify(error=str(e)), 400
    sec.audit("cookies.upload", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip())
    return jsonify(ck.status(True))


@app.delete("/api/cookies")
@api_admin
def cookies_delete():
    ck.delete()
    sec.audit("cookies.delete", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip())
    return jsonify(ck.status(True))


# ------------------------------------------------------------------ akun sendiri
@app.post("/api/account/password")
@api_login
def account_password():
    d = request.get_json(silent=True) or {}
    key = f"pwchange:{g.ident.user_id}"
    wait = sec.rate_blocked(key, 5, 900)
    if wait:
        return jsonify(error=f"Terlalu banyak percobaan. Coba lagi dalam {wait} detik."), 429
    u = accounts.get_user(g.ident.user_id)
    if not sec.verify_password(d.get("current") or "", u["pw_hash"]):
        sec.rate_hit(key)
        return jsonify(error="Kata sandi saat ini salah."), 400
    try:
        accounts.set_password(g.ident.user_id, d.get("new") or "", keep_sid=g.ident.sid)
    except sec.ValidationError as e:
        return jsonify(error=str(e)), 400
    sec.audit("password.change", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip())
    return jsonify(ok=True, message="Kata sandi diganti. Perangkat lain otomatis keluar.")


@app.post("/api/account/logout-all")
@api_login
def account_logout_all():
    n = accounts.destroy_user_sessions(g.ident.user_id, except_sid=g.ident.sid)
    sec.audit("logout.all", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip(), detail=f"n={n}")
    return jsonify(ok=True, devices=n)


@app.get("/api/account/export")
@api_login
def account_export():
    u = accounts.get_user(g.ident.user_id)
    jobs = [dict(r) for r in db.conn().execute(
        "SELECT id,name,size,kind,has_srt,url_host,clip_seconds,created_at,finished_at,expires_at,status FROM jobs "
        "WHERE owner=? AND deleted_at IS NULL ORDER BY created_at DESC", (g.ident.owner,)).fetchall()]
    data = {"akun": {"username": u["username"], "role": u["role"], "dibuat": u["created_at"], "login_terakhir": u["last_login_at"]},
            "klip": jobs, "diekspor": time.time()}
    resp = Response(json.dumps(data, ensure_ascii=False, indent=2), mimetype="application/json")
    resp.headers["Content-Disposition"] = 'attachment; filename="data-saya.json"'
    return resp


@app.delete("/api/account")
@api_login
def account_delete():
    d = request.get_json(silent=True) or {}
    key = f"acctdelete:{g.ident.user_id}"
    if sec.rate_blocked(key, 5, 900):
        return jsonify(error="Terlalu banyak percobaan. Coba lagi nanti."), 429
    u = accounts.get_user(g.ident.user_id)
    if not sec.verify_password(d.get("password") or "", u["pw_hash"]):
        sec.rate_hit(key)
        return jsonify(error="Kata sandi salah."), 400
    if u["role"] == "admin" and accounts.admin_count() <= 1:
        return jsonify(error="Tidak bisa menghapus admin terakhir."), 400
    maintenance.delete_user_data(u["id"], actor=u["username"], ip=_ip())
    g.clear_cookie = True
    return jsonify(ok=True)


# ------------------------------------------------------------------ admin
@app.get("/admin")
def admin_page():
    if g.ident is None or not g.ident.is_admin:
        return Response("Tidak ditemukan.", 404, mimetype="text/plain")  # sembunyikan keberadaan halaman
    return render_template("admin.html", csrf=g.ident.csrf, me=g.ident.username)


@app.get("/api/admin/users")
@api_admin
def admin_users():
    return jsonify(users=accounts.list_users(), me=g.ident.user_id, registration=CFG.registration)


def _temp_password() -> str:
    while True:
        pw = secrets.token_urlsafe(12) + secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") + secrets.choice("23456789") + secrets.choice("!@#$%*")
        try:
            sec.validate_password(pw)
            return pw
        except sec.ValidationError:
            continue


@app.post("/api/admin/users/<int:uid>/<action>")
@api_admin
def admin_user_action(uid, action):
    u = accounts.get_user(uid)
    if u is None:
        return jsonify(error="Pengguna tidak ditemukan."), 404
    me, actor = g.ident.user_id, g.ident.username
    is_last_admin = u["role"] == "admin" and accounts.admin_count() <= 1
    out: dict = {}
    if action in ("disable", "delete", "remove-admin") and uid == me:
        return jsonify(error="Anda tidak bisa melakukan ini pada akun sendiri."), 400
    if action in ("disable", "delete", "remove-admin") and is_last_admin:
        return jsonify(error="Tidak bisa mengubah admin terakhir."), 400
    if action in ("approve", "enable"):
        accounts.set_status(uid, "active")
    elif action == "disable":
        accounts.set_status(uid, "disabled")
    elif action == "make-admin":
        accounts.set_role(uid, "admin")
    elif action == "remove-admin":
        accounts.set_role(uid, "user")
    elif action == "reset-password":
        temp = _temp_password()
        accounts.set_password(uid, temp)
        out["temp_password"] = temp  # ditampilkan sekali; semua sesi pengguna itu dikeluarkan
    elif action == "delete":
        out.update(maintenance.delete_user_data(uid, actor=actor, ip=_ip()))
    else:
        return jsonify(error="Aksi tidak dikenal."), 400
    if action != "delete":
        sec.audit(f"admin.{action}", user_id=uid, actor=actor, ip=_ip(), detail=u["username"])
    return jsonify(ok=True, **out)


@app.get("/api/admin/stats")
@api_admin
def admin_stats():
    c, now = db.conn(), time.time()
    one = lambda q, *a: c.execute(q, a).fetchone()[0]  # noqa: E731
    return jsonify(
        users=dict(total=one("SELECT COUNT(*) FROM users"), pending=one("SELECT COUNT(*) FROM users WHERE status='pending'"),
                   disabled=one("SELECT COUNT(*) FROM users WHERE status='disabled'")),
        jobs_24h=one("SELECT COUNT(*) FROM jobs WHERE created_at>?", now - 86400),
        jobs_active=one("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"),
        files=one("SELECT COUNT(*) FROM jobs WHERE status='done' AND deleted_at IS NULL"),
        guests_files=one("SELECT COUNT(*) FROM jobs WHERE status='done' AND deleted_at IS NULL AND owner LIKE 'a:%'"),
        sessions=one("SELECT COUNT(*) FROM sessions WHERE expires_at>?", now),
        storage_mb=round(maintenance.storage_bytes() / 1048576, 1),
        db_kb=round(sum(f.stat().st_size for f in db.path().parent.glob(db.path().name + "*") if f.is_file()) / 1024),  # termasuk -wal/-shm
        settings=dict(registration=CFG.registration, require_login=CFG.require_login, quota_anon=CFG.quota_anon_daily,
                      quota_user=CFG.quota_user_daily, retention_anon_h=CFG.retention_anon_hours,
                      retention_user_h=CFG.retention_user_hours, internal_cleanup=CFG.internal_cleanup,
                      cookies=ck.active_source()))


@app.get("/api/admin/audit")
@api_admin
def admin_audit():
    rows = db.conn().execute("SELECT ts,actor,event,detail FROM audit ORDER BY id DESC LIMIT 100").fetchall()
    return jsonify(items=[dict(r) for r in rows])


@app.post("/api/admin/cleanup")
@api_admin
def admin_cleanup():
    r = maintenance.cleanup()
    sec.audit("admin.cleanup", user_id=g.ident.user_id, actor=g.ident.username, ip=_ip())
    return jsonify(r)


# ------------------------------------------------------------------ pembersihan latar belakang
def _gc_live() -> None:
    now = time.time()
    for jid in [j for j, v in list(LIVE.items()) if v.get("finished") and now - v["finished"] > 600]:
        LIVE.pop(jid, None)


def _cleanup_loop() -> None:
    while True:
        try:
            maintenance.cleanup()
        except Exception as e:  # noqa: BLE001
            print(f"[cleanup] gagal: {e}", flush=True)
        time.sleep(600)


if CFG.internal_cleanup:  # di Docker dimatikan: cron yang menjalankan `manage.py cleanup`
    threading.Thread(target=_cleanup_loop, daemon=True).start()


if __name__ == "__main__":
    print(f"Web UI: http://{CFG.host}:{CFG.port}  (hasil di folder: {OUTPUT})")
    if CFG.host not in ("127.0.0.1", "localhost"):
        print("Terbuka untuk jaringan: pastikan reverse proxy HTTPS dan CLIPPER_COOKIE_SECURE=true (lihat README).")
    app.run(host=CFG.host, port=CFG.port, debug=False, threaded=True)
