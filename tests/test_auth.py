"""Uji akun, sesi, registrasi, CSRF, pembatasan laju, dan isolasi data.   python tests/test_auth.py"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import ADMIN_PW, PW, PW2, AppTestCase  # noqa: E402

import db  # noqa: E402


class RegistrationTest(AppTestCase):
    def test_guest_gets_httponly_lax_session_and_only_hash_is_stored(self):
        c = self.client()
        r = c.get("/")
        sc = r.headers["Set-Cookie"]
        for flag in ("HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(flag, sc)
        tok = c.cookie()
        rows = [r["id"] for r in db.conn().execute("SELECT id FROM sessions")]
        self.assertNotIn(tok, rows)               # token mentah tidak ada di DB
        self.assertTrue(all(len(i) == 64 for i in rows))  # hanya hash SHA-256

    def test_register_logs_in_and_stores_scrypt_hash_only(self):
        c = self.client()
        r = c.register("budi", PW)
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/"))
        self.assertEqual(c.get("/api/me").json["role"], "user")
        u = db.conn().execute("SELECT * FROM users WHERE username='budi'").fetchone()
        self.assertTrue(u["pw_hash"].startswith("scrypt:"))
        self.assertNotIn(PW, u["pw_hash"])
        dump = " ".join(str(tuple(r)) for r in db.conn().execute("SELECT * FROM audit"))
        self.assertNotIn(PW, dump)

    def test_duplicate_username_case_insensitive_and_reserved(self):
        self.user_client("Budi.S")
        r = self.client().register("budi.s", PW)
        self.assertEqual(r.status_code, 400)
        self.assertIn("sudah dipakai", r.data.decode())
        for i, bad in enumerate(("admin", "Root", "ab", "a b c", "nama$aneh", "x" * 40)):
            with self.subTest(bad=bad):  # IP berbeda: pendaftaran dibatasi 5/jam per IP
                self.assertEqual(self.client(ip=f"10.1.1.{i}").register(bad, PW).status_code, 400)

    def test_weak_passwords_rejected_with_reason(self):
        for i, (pw, frag) in enumerate([("pendek1A", "minimal 10"), ("password123", "terlalu umum"), ("budi-budi-1234", "nama pengguna"),
                                        ("aaaaaaaaaaaa", "monoton"), ("12345678901234", "dua jenis")]):
            with self.subTest(pw=pw):
                r = self.client(ip=f"10.2.2.{i}").register("budi", pw)
                self.assertEqual(r.status_code, 400)
                self.assertIn(frag, r.data.decode())

    def test_password_mismatch_and_csrf_and_honeypot(self):
        self.assertIn("tidak sama", self.client().register("budi", PW, PW2).data.decode())
        c = self.client()
        r = c.form("/register", {"username": "budi", "password": PW, "password2": PW}, csrf=False)
        self.assertEqual(r.status_code, 400)
        r = self.client().register("budi", PW, website="http://spam.example")
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(__import__("accounts").get_by_name("budi"))

    def test_invite_code_required_when_configured(self):
        self.start_app(INVITE_CODE="undangan-2026")
        self.assertEqual(self.client().register("budi", PW).status_code, 403)
        self.assertEqual(self.client().register("budi", PW, invite="salah").status_code, 403)
        self.assertEqual(self.client().register("budi", PW, invite="undangan-2026").status_code, 302)

    def test_registration_closed(self):
        self.start_app(REGISTRATION="closed")
        c = self.client()
        self.assertEqual(c.get("/register").status_code, 403)
        self.assertEqual(c.register("budi", PW).status_code, 403)
        self.assertNotIn('href="/register"', c.get("/login").data.decode())

    def test_approval_mode_blocks_login_until_admin_approves(self):
        self.start_app(REGISTRATION="approval")
        c = self.client()
        r = c.register("budi", PW)
        self.assertEqual(r.status_code, 200)
        self.assertIn("menunggu persetujuan", r.data.decode())
        self.assertEqual(c.login("budi").status_code, 403)
        admin = self.admin_client()
        uid = __import__("accounts").get_by_name("budi")["id"]
        self.assertEqual(admin.post_json(f"/api/admin/users/{uid}/approve").status_code, 200)
        self.assertEqual(self.client().login("budi").status_code, 302)

    def test_registration_rate_limited_per_ip(self):
        codes = [self.client(ip="10.9.9.9").register(f"user{i}x", PW).status_code for i in range(7)]
        self.assertEqual(codes[:5], [302] * 5)
        self.assertEqual(codes[5:], [429, 429])
        self.assertEqual(self.client(ip="10.9.9.10").register("userbeda", PW).status_code, 302)


class LoginSessionTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.user_client("budi")  # akun ada; klien baru di bawah belum login

    def test_generic_error_for_wrong_password_and_unknown_user(self):
        a = self.client().login("budi", "salah-salah-1")
        b = self.client().login("tidak-ada", "salah-salah-1")
        self.assertEqual((a.status_code, b.status_code), (401, 401))
        for r in (a, b):
            self.assertIn("Nama pengguna atau kata sandi salah.", r.data.decode())

    def test_login_ok_rotates_session_and_redirects(self):
        c = self.client()
        c.get("/")
        before = c.cookie()
        r = c.login("BUDI")  # nama pengguna tidak peka huruf besar/kecil
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/"))
        after = c.cookie()
        self.assertNotEqual(before, after)  # cegah session fixation
        self.assertIsNone(__import__("accounts").identity_from_token(before))  # sesi tamu lama tidak berlaku lagi

    def test_lockout_per_user_and_ip_but_not_other_ip(self):
        self.start_app(LOGIN_MAX_ATTEMPTS=3, LOGIN_LOCK_SECONDS=120)  # DB sama: akun budi dari setUp tetap ada
        with mock.patch.object(self.app.time, "sleep"):
            c = self.client(ip="10.5.5.5")
            codes = [c.login("budi", "salah-salah-1").status_code for _ in range(3)]
            self.assertEqual(codes, [401, 401, 429])
            r = c.login("budi", PW)  # password benar pun ditolak saat dikunci
            self.assertEqual(r.status_code, 429)
            self.assertIn('data-retry="', r.data.decode())
            self.assertEqual(self.client(ip="10.6.6.6").login("budi", PW).status_code, 302)  # IP lain tidak terkunci

    def test_login_needs_csrf_and_blocks_open_redirect(self):
        c = self.client()
        self.assertEqual(c.form("/login", {"username": "budi", "password": PW}, csrf=False).status_code, 400)
        for evil in ("//evil.com", "https://evil.com", "/\\evil.com", "javascript:1"):
            c = self.client()
            r = c.login("budi", PW, next=evil)
            self.assertEqual(r.headers["Location"], "/")
        r = self.client().login("budi", PW, next="/admin")
        self.assertEqual(r.headers["Location"], "/admin")

    def test_remember_me_controls_cookie_lifetime(self):
        a, b = self.client(), self.client()
        self.assertNotIn("Max-Age", a.login("budi").headers["Set-Cookie"])
        self.assertIn("Max-Age=1209600", b.login("budi", remember="1").headers["Set-Cookie"])  # 14 hari

    def test_logout_destroys_server_side_session(self):
        c = self.client()
        c.login("budi")
        tok = c.cookie()
        self.assertEqual(c.logout().headers["Location"], "/login?bye=1")
        self.assertIsNone(__import__("accounts").identity_from_token(tok))
        self.assertEqual(c.get("/api/me").status_code, 401)

    def test_logout_requires_csrf(self):
        c = self.client()
        c.login("budi")
        c.get("/")
        r = c.c.post("/logout", data={"csrf": "palsu"}, environ_overrides={"REMOTE_ADDR": c.ip})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(c.get("/api/me").json["role"], "user")

    def test_logout_all_and_password_change_invalidate_other_devices(self):
        d1, d2 = self.client(), self.client()
        d1.login("budi"); d2.login("budi")
        self.assertEqual(d1.post_json("/api/account/logout-all").json["devices"], 2)  # sesi setUp + d2
        self.assertEqual(d2.get("/api/me").status_code, 401)
        self.assertEqual(d1.get("/api/me").json["role"], "user")
        d3 = self.client(); d3.login("budi")
        r = d1.post_json("/api/account/password", {"current": "salah", "new": PW2})
        self.assertEqual(r.status_code, 400)
        r = d1.post_json("/api/account/password", {"current": PW, "new": PW2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(d3.get("/api/me").status_code, 401)   # perangkat lain keluar
        self.assertEqual(d1.get("/api/me").json["role"], "user")  # perangkat ini tetap
        self.assertEqual(self.client().login("budi", PW).status_code, 401)
        self.assertEqual(self.client().login("budi", PW2).status_code, 302)

    def test_weak_new_password_rejected(self):
        c = self.client(); c.login("budi")
        self.assertEqual(c.post_json("/api/account/password", {"current": PW, "new": "password123"}).status_code, 400)

    def test_disabled_user_session_dies_immediately(self):
        c = self.client(); c.login("budi")
        admin = self.admin_client()
        uid = __import__("accounts").get_by_name("budi")["id"]
        admin.post_json(f"/api/admin/users/{uid}/disable")
        self.assertEqual(c.get("/api/me").status_code, 401)
        r = self.client().login("budi")
        self.assertEqual(r.status_code, 403)
        self.assertIn("dinonaktifkan", r.data.decode())

    def test_expired_session_rejected(self):
        c = self.client(); c.login("budi")
        db.conn().execute("UPDATE sessions SET expires_at=?", (time.time() - 1,))
        self.assertEqual(c.get("/api/me").status_code, 401)

    def test_absolute_session_lifetime_cap(self):
        c = self.client(); c.login("budi", remember="1")
        db.conn().execute("UPDATE sessions SET created_at=?, last_seen=?", (time.time() - 31 * 86400, time.time()))
        self.assertEqual(c.get("/api/me").status_code, 401)

    def test_sessions_per_user_capped(self):
        for _ in range(13):
            self.client().login("budi")
        n = db.conn().execute("SELECT COUNT(*) FROM sessions WHERE user_id IS NOT NULL").fetchone()[0]
        self.assertLessEqual(n, 10)


class CsrfOriginTest(AppTestCase):
    def test_api_post_without_or_wrong_token_rejected(self):
        c = self.client(); c.get("/")
        for h in ({}, {"X-CSRF-Token": "palsu"}):
            r = c.c.post("/api/info", json={"url": "https://youtu.be/x"}, headers=h, environ_overrides={"REMOTE_ADDR": c.ip})
            self.assertEqual(r.status_code, 403)
        self.assertEqual(c.post_json("/api/info", {"url": "ftp://x"}).status_code, 400)  # token benar: lolos ke validasi

    def test_no_session_means_no_api(self):
        r = self.app.app.test_client().post("/api/info", json={"url": "https://youtu.be/x"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.app.app.test_client().get("/api/me").status_code, 401)

    def test_cross_site_requests_rejected_even_with_token(self):
        c = self.client()
        tok = c.token()
        for hdr in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}):
            r = c.post_json("/api/info", {"url": "ftp://x"}, headers={"X-CSRF-Token": tok, **hdr})
            self.assertEqual(r.status_code, 403, hdr)
        ok = c.post_json("/api/info", {"url": "ftp://x"}, headers={"X-CSRF-Token": tok, "Origin": "http://localhost"})
        self.assertEqual(ok.status_code, 400)  # Origin sama dengan Host: diterima

    def test_origin_null_only_trusted_when_browser_says_same_origin(self):
        """Browser mengirim 'Origin: null' pada POST bila halaman memakai Referrer-Policy no-referrer atau tersandbox."""
        c = self.client(); tok = c.token()
        body = {"url": "ftp://x"}
        same = c.post_json("/api/info", body, headers={"X-CSRF-Token": tok, "Origin": "null", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(same.status_code, 400)                      # lolos pemeriksaan Origin, gagal di validasi URL
        for sfs in (None, "cross-site", "same-site", "none"):
            h = {"X-CSRF-Token": tok, "Origin": "null", **({"Sec-Fetch-Site": sfs} if sfs else {})}
            self.assertEqual(c.post_json("/api/info", body, headers=h).status_code, 403, sfs)

    def test_form_post_with_browser_headers_works_for_login_and_register(self):
        """Regresi: form login/daftar harus berfungsi dengan header persis seperti yang dikirim browser nyata."""
        hdr = {"Origin": "null", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}
        c = self.client()
        r = c.c.post("/register", data={"csrf": c.token(), "username": "budi", "password": PW, "password2": PW}, headers=hdr,
                     environ_overrides={"REMOTE_ADDR": c.ip})
        self.assertEqual(r.status_code, 302)
        c2 = self.client()
        r = c2.c.post("/login", data={"csrf": c2.token(), "username": "budi", "password": PW}, headers=hdr,
                      environ_overrides={"REMOTE_ADDR": c2.ip})
        self.assertEqual(r.status_code, 302)
        r = c2.c.post("/logout", data={"csrf": c2.token(fresh=True)}, headers=hdr, environ_overrides={"REMOTE_ADDR": c2.ip})
        self.assertEqual(r.status_code, 302)

    def test_referrer_policy_does_not_null_the_origin_header(self):
        self.assertEqual(self.client().get("/").headers["Referrer-Policy"], "same-origin")   # bukan no-referrer

    def test_token_is_per_session(self):
        a, b = self.client(), self.client()
        r = a.c.post("/api/info", json={"url": "ftp://x"}, headers={"X-CSRF-Token": b.token()}, environ_overrides={"REMOTE_ADDR": a.ip})
        self.assertEqual(r.status_code, 403)


class HardeningTest(AppTestCase):
    def test_security_headers(self):
        h = self.client().get("/").headers
        self.assertEqual(h["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        self.assertEqual(h["Cross-Origin-Opener-Policy"], "same-origin")
        self.assertIn("camera=()", h["Permissions-Policy"])
        self.assertNotIn("Strict-Transport-Security", h)

    def test_secure_cookie_mode_uses_host_prefix_and_hsts(self):
        self.start_app(COOKIE_SECURE="true")
        r = self.client().get("/")
        self.assertIn("__Host-clipper_sid=", r.headers["Set-Cookie"])
        self.assertIn("Secure", r.headers["Set-Cookie"])
        self.assertIn("max-age=31536000", r.headers["Strict-Transport-Security"])

    def test_ip_never_stored_raw(self):
        c = self.client(ip="203.0.113.77")
        c.register("budi", PW); c.login("budi", "salah-salah-1")
        dump = ""
        for t in ("sessions", "jobs", "audit", "rate", "meta"):
            dump += " ".join(str(tuple(r)) for r in db.conn().execute(f"SELECT * FROM {t}"))
        self.assertNotIn("203.0.113.77", dump)

    def test_templates_have_no_native_popups(self):
        for f in (Path(__file__).resolve().parent.parent / "templates").glob("*.html"):
            t = f.read_text()
            for bad in ("alert(", "confirm(", "prompt("):
                self.assertFalse(bad in t, f"{f.name} memakai {bad}")

    def test_require_login_blocks_guests(self):
        self.start_app(REQUIRE_LOGIN="true")
        c = self.client()
        r = c.get("/")
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/login?next=/"))
        self.assertEqual(c.get("/api/me").status_code, 401)
        self.assertEqual(c.get("/login").status_code, 200)
        self.assertNotIn("sebagai tamu", c.get("/login").data.decode())
        self.assertEqual(c.register("budi", PW).status_code, 302)
        self.assertEqual(c.get("/").status_code, 200)

    def test_legacy_auth_vars_become_admin_and_require_login(self):
        self.start_app(AUTH_USER="tim-lama", AUTH_PASSWORD=ADMIN_PW)
        c = self.client()
        self.assertEqual(c.get("/").status_code, 302)        # perilaku lama dipertahankan: wajib login
        self.assertEqual(c.login("tim-lama", ADMIN_PW).status_code, 302)
        self.assertEqual(c.get("/api/me").json["role"], "admin")  # login bersama kini menjadi akun admin

    def test_admin_bootstrap_not_overwritten_on_restart(self):
        self.start_app(ADMIN_USER="pemilik", ADMIN_PASSWORD=ADMIN_PW)
        c = self.client(); self.assertEqual(c.login("pemilik", ADMIN_PW).status_code, 302)
        c.post_json("/api/account/password", {"current": ADMIN_PW, "new": PW2})
        self.start_app(ADMIN_USER="pemilik", ADMIN_PASSWORD=ADMIN_PW)  # restart dengan env yang sama
        self.assertEqual(self.client().login("pemilik", ADMIN_PW).status_code, 401)   # tidak ditimpa
        self.assertEqual(self.client().login("pemilik", PW2).status_code, 302)

    def test_weak_admin_env_password_fails_fast(self):
        with self.assertRaises(RuntimeError):
            self.start_app(ADMIN_USER="pemilik", ADMIN_PASSWORD="lemah")


if __name__ == "__main__":
    unittest.main(verbosity=2)
