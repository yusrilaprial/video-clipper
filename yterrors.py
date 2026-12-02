"""Terjemahkan pesan error yt-dlp/YouTube menjadi penjelasan + saran yang sesuai peran pembaca."""
from __future__ import annotations

import re

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_PREFIX = re.compile(r"^\s*(ERROR:\s*)?(\[[^\]]+\]\s*[\w\-]*:?\s*)?", re.I)

# (kode, pola, pesan, saran admin tanpa cookies, saran admin dengan cookies, saran pengguna biasa)
_RULES = [
    ("bot_check", r"confirm you.{0,4}re not a bot|not a bot",
     "YouTube meminta verifikasi anti-bot untuk server ini. Ini terjadi pada IP server/datacenter dan bukan karena link Anda salah.",
     "Unggah cookies YouTube lewat tombol Cookies di pojok kanan atas. Jika tetap gagal, pakai proxy (CLIPPER_PROXY).",
     "Cookies yang tersimpan ditolak atau sudah kedaluwarsa. Ekspor ulang dari jendela privat yang baru lalu unggah lagi.",
     "Server sedang dibatasi YouTube. Coba lagi beberapa saat lagi; jika terus terjadi, hubungi admin server."),
    ("age", r"confirm your age|age-restricted|inappropriate for some users",
     "Video ini dibatasi usia.",
     "Unggah cookies dari akun YouTube yang sudah login dan terverifikasi usia (tombol Cookies).",
     "Pastikan akun pemilik cookies bisa menonton video ini di browser (sudah terverifikasi usia).",
     "Video dibatasi usia tidak bisa diproses oleh server ini. Coba video lain."),
    ("members", r"members-only|join this channel|available to this channel's members",
     "Video ini khusus anggota (member) kanal.",
     "Unggah cookies dari akun yang menjadi member kanal tersebut (tombol Cookies).",
     "Pastikan akun pemilik cookies masih menjadi member kanal ini.",
     "Video khusus member tidak bisa diproses oleh server ini."),
    ("private", r"private video",
     "Video ini privat.",
     "Hanya pemilik video yang bisa mengaksesnya. Unggah cookies dari akun yang punya akses.",
     "Pastikan akun pemilik cookies punya akses ke video privat ini.",
     "Video privat tidak bisa diproses."),
    ("geo", r"available in your country|geo.?restrict|not available from your location",
     "Video ini diblokir di negara lokasi server.",
     "Gunakan proxy di negara yang diizinkan (CLIPPER_PROXY).", "Gunakan proxy di negara yang diizinkan (CLIPPER_PROXY).",
     "Video ini diblokir di lokasi server. Coba video lain."),
    ("upcoming", r"live event will begin|premieres in|this live event|is upcoming",
     "Stream/premiere ini belum dimulai.", "Coba lagi setelah stream berjalan.", "Coba lagi setelah stream berjalan.",
     "Coba lagi setelah stream berjalan."),
    ("rate_limit", r"http error 429|too many requests|rate.?limit",
     "YouTube membatasi permintaan dari IP ini (terlalu banyak permintaan).",
     "Tunggu beberapa menit lalu coba lagi, atau pakai proxy (CLIPPER_PROXY).",
     "Tunggu beberapa menit lalu coba lagi, atau pakai proxy (CLIPPER_PROXY).",
     "Server sedang kebanyakan permintaan ke YouTube. Coba lagi beberapa menit lagi."),
    ("unavailable", r"video unavailable|this video is (not available|no longer available)|has been removed|account.*terminated",
     "Video tidak tersedia (dihapus, disembunyikan, atau link salah).", "Periksa kembali link-nya di browser.",
     "Periksa kembali link-nya di browser.", "Periksa kembali link-nya di browser."),
    ("format", r"requested format is not available|no video formats found",
     "Format/kualitas yang diminta tidak tersedia untuk video ini.",
     "Coba kualitas lain (mis. Terbaik) atau perbarui yt-dlp.", "Coba kualitas lain (mis. Terbaik) atau perbarui yt-dlp.",
     "Coba kualitas lain, misalnya Terbaik."),
    ("network", r"unable to download webpage|name resolution|getaddrinfo|timed out|connection (refused|reset)|network is unreachable",
     "Server tidak bisa menghubungi YouTube (masalah jaringan).",
     "Periksa koneksi internet/DNS server atau pengaturan proxy.", "Periksa koneksi internet/DNS server atau pengaturan proxy.",
     "Coba lagi beberapa saat lagi. Jika terus terjadi, hubungi admin server."),
]


def clean(raw: str) -> str:
    """Hilangkan kode warna ANSI dan awalan 'ERROR: [youtube] id:' dari pesan yt-dlp."""
    t = _ANSI.sub("", str(raw)).strip()
    return _PREFIX.sub("", t, count=1).strip() or t


_PATH = re.compile(r"(?:[A-Za-z]:)?(?:[/\\][\w.\- ]+){2,}")


def scrub(text: str, limit: int = 200) -> str:
    """Untuk pengguna biasa: sembunyikan path/lokasi di server dan batasi panjang pesan."""
    return _PATH.sub("[lokasi server]", text)[:limit].strip()


def explain(raw: str, cookies_active: bool, audience: str = "admin") -> dict:
    """Return {code, message, hint, detail}.  audience: 'admin' (boleh kelola cookies/proxy) atau 'user'.
    code='other' bila tidak dikenali (message = pesan asli yang dibersihkan)."""
    detail = _ANSI.sub("", str(raw)).strip()
    text = detail.lower()
    for code, pat, msg, hint_no, hint_yes, hint_user in _RULES:
        if re.search(pat, text, re.I):
            hint = hint_user if audience != "admin" else (hint_yes if cookies_active else hint_no)
            return {"code": code, "message": msg, "hint": hint, "detail": detail if audience == "admin" else ""}
    admin = audience == "admin"
    return {"code": "other", "message": clean(raw) if admin else (scrub(clean(raw)) or "Terjadi kesalahan saat memproses video."),
            "hint": "", "detail": detail if admin else ""}
