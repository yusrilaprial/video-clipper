"""Uji kepemilikan hasil render, kuota, admin, dan akun mandiri.   python tests/test_data.py"""
import json
import os
import stat
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import ADMIN_PW, PW, PW2, AppTestCase  # noqa: E402

import accounts  # noqa: E402
import db  # noqa: E402
import jobsdb  # noqa: E402

BOT = ("ERROR: [youtube] ty-bTl8iD7c: Sign in to confirm you\u2019re not a bot. This helps protect our community. "
       "Use --cookies-from-browser or --cookies for the authentication.")


class OwnershipTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.fake_clip(srt=True)

    def test_guest_result_is_private_to_that_browser(self):
        a, b = self.client(), self.client(ip="10.0.0.2")
        b.token()  # browser sungguhan selalu memuat halaman dulu (sesi tamu terbentuk)
        j, jid = self.run_job(a)
        self.assertEqual((j["status"], j["name"], j["has_srt"]), ("done", "klip.mp4", True))
        for path in (f"/api/job/{jid}", f"/media/{jid}", f"/download/{jid}", f"/download/{jid}/srt"):
            self.assertEqual(a.get(path).status_code, 200, path)
            self.assertEqual(b.get(path).status_code, 404, path)       # 404, bukan 403: tidak membocorkan keberadaan
        self.assertEqual(b.delete(f"/api/job/{jid}").status_code, 404)
        self.assertEqual(len(a.get("/api/history").json["items"]), 1)
        self.assertEqual(b.get("/api/history").json["items"], [])

    def test_same_ip_different_browser_cannot_read(self):
        a, b = self.client(ip="10.7.7.7"), self.client(ip="10.7.7.7")
        _, jid = self.run_job(a)
        self.assertEqual(b.get(f"/media/{jid}").status_code, 404)

    def test_user_cannot_read_guest_or_other_users_results(self):
        guest, u1, u2 = self.client(), self.user_client("budi"), self.user_client("sari", ip="10.0.0.3")
        _, g_id = self.run_job(guest)
        _, u_id = self.run_job(u1)
        for who, path, code in ((u1, f"/media/{g_id}", 404), (u2, f"/media/{u_id}", 404), (guest, f"/media/{u_id}", 404),
                                (u1, f"/media/{u_id}", 200), (u2, f"/download/{u_id}", 404)):
            self.assertEqual(who.get(path).status_code, code, path)

    def test_admin_cannot_open_other_peoples_files(self):
        u = self.user_client("budi"); _, jid = self.run_job(u)
        admin = self.admin_client()
        self.assertEqual(admin.get(f"/media/{jid}").status_code, 404)    # privasi: admin mengelola akun, bukan isi berkas
        self.assertEqual(admin.get(f"/api/job/{jid}").status_code, 404)

    def test_unauthenticated_no_cookie_gets_nothing(self):
        _, jid = self.run_job(self.client())
        anon = self.app.app.test_client()
        self.assertEqual(anon.get(f"/media/{jid}").status_code, 404)
        self.assertEqual(anon.get(f"/api/job/{jid}").status_code, 401)

    def test_path_traversal_ids_are_rejected(self):
        c = self.client(); c.token()
        for bad in ("..", "..%2f..%2fetc%2fpasswd", "%2e%2e", "0123456789abcdeg", "A" * 16, "x"):
            for base in ("/api/job/", "/media/", "/download/"):
                self.assertIn(c.get(base + bad).status_code, (404, 405), base + bad)
        with self.assertRaises(ValueError):
            jobsdb.job_dir("../x")
        with self.assertRaises(ValueError):
            jobsdb.job_dir("0" * 15 + "/")

    def test_result_dir_is_private_and_inside_output(self):
        _, jid = self.run_job(self.client())
        d = jobsdb.job_dir(jid)
        self.assertEqual(d.parent, jobsdb.output_root())
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertTrue((d / "klip.mp4").is_file())

    def test_result_outside_job_dir_is_refused(self):
        def evil(url, start, end, outdir, quality, **k):
            p = Path(self.tmp.name) / "lari.mp4"; p.write_bytes(b"x"); return p
        self.app.clip_auto = evil
        j, jid = self.run_job(self.client())
        self.assertEqual(j["status"], "error")

    def test_delete_own_result_removes_files(self):
        c = self.client(); _, jid = self.run_job(c)
        d = jobsdb.job_dir(jid)
        self.assertEqual(c.delete(f"/api/job/{jid}").status_code, 200)
        self.assertFalse(d.exists())
        self.assertEqual(c.get(f"/media/{jid}").status_code, 404)
        self.assertEqual(c.get("/api/history").json["items"], [])

    def test_expired_result_not_served_or_listed(self):
        c = self.client(); _, jid = self.run_job(c)
        db.conn().execute("UPDATE jobs SET expires_at=?", (time.time() - 5,))
        self.assertEqual(c.get(f"/media/{jid}").status_code, 404)
        self.assertEqual(c.get("/api/history").json["items"], [])

    def test_guest_results_move_to_account_on_register_and_login(self):
        g = self.client(); _, jid = self.run_job(g)
        row = jobsdb.get(jid); self.assertTrue(row["owner"].startswith("a:"))
        self.assertLess(row["expires_at"] - row["finished_at"], 25 * 3600)       # tamu: 24 jam
        self.assertEqual(g.register("budi", PW).status_code, 302)
        row = jobsdb.get(jid)
        self.assertEqual(row["owner"], f"u:{accounts.get_by_name('budi')['id']}")
        self.assertGreater(row["expires_at"] - row["finished_at"], 160 * 3600)   # akun: 7 hari
        self.assertEqual(g.get(f"/media/{jid}").status_code, 200)
        g2 = self.client(); _, jid2 = self.run_job(g2)                            # tamu lain -> login akun yang sudah ada
        g2.login("budi")
        self.assertEqual(jobsdb.get(jid2)["owner"], jobsdb.get(jid)["owner"])
        self.assertEqual(len(g2.get("/api/history").json["items"]), 2)

    def test_logout_returns_to_guest_without_access_to_account_results(self):
        u = self.user_client("budi"); _, jid = self.run_job(u)
        u.logout()
        self.assertEqual(u.get(f"/media/{jid}").status_code, 404)

    def test_job_status_survives_in_db_after_live_state_gone(self):
        c = self.client(); _, jid = self.run_job(c)
        self.app.LIVE.clear()
        j = c.get(f"/api/job/{jid}").json
        self.assertEqual((j["status"], j["stage"], j["percent"], j["name"]), ("done", "done", 100.0, "klip.mp4"))
        self.assertIn("expires_at", j)

    def test_stale_running_jobs_failed_on_restart(self):
        db.conn().execute("INSERT INTO jobs(id,owner,status,created_at) VALUES('00000000000000aa','a:x','running',?)", (time.time(),))
        self.start_app()
        self.assertEqual(jobsdb.get("00000000000000aa")["status"], "error")


class QuotaTest(AppTestCase):
    def setUp(self):
        super().setUp()
        self.fake_clip()

    def test_guest_quota_is_per_browser_and_per_ip(self):
        self.start_app(QUOTA_ANON_DAILY=2)
        self.fake_clip()
        a = self.client(ip="10.4.4.4")
        self.run_job(a); self.run_job(a)
        r = a.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"})
        self.assertEqual((r.status_code, r.json["code"]), (429, "quota"))
        self.assertIn("2/2", r.json["error"])
        self.assertIn("Daftar akun", r.json["error"])
        b = self.client(ip="10.4.4.4")                      # hapus cookie / browser baru, IP sama: tetap kena
        self.assertEqual(b.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}).status_code, 429)
        c = self.client(ip="10.4.4.5")                      # IP lain: kuota sendiri
        self.assertEqual(c.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}).status_code, 200)
        me = a.get("/api/me").json["quota"]
        self.assertEqual((me["used"], me["limit"]), (2, 2))

    def test_registered_user_has_own_larger_quota_admin_unlimited(self):
        self.start_app(QUOTA_ANON_DAILY=1, QUOTA_USER_DAILY=3)
        self.fake_clip()
        u = self.user_client("budi", ip="10.4.4.4")
        for _ in range(3):
            self.run_job(u)
        self.assertEqual(u.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}).status_code, 429)
        self.assertEqual(u.get("/api/me").json["quota"]["limit"], 3)
        admin = self.admin_client(ip="10.4.4.4")
        for _ in range(5):
            self.run_job(admin)
        self.assertEqual(admin.get("/api/me").json["quota"]["limit"], 0)  # 0 = tanpa batas

    def test_active_jobs_per_owner_limited(self):
        self.start_app(MAX_ACTIVE_PER_OWNER=1, MAX_JOBS=4)
        gate = threading.Event()

        def slow(url, start, end, outdir, quality, **k):
            gate.wait(5); p = Path(outdir) / "k.mp4"; p.write_bytes(b"x"); return p
        self.app.clip_auto = slow
        c, d = self.client(ip="10.4.4.4"), self.client(ip="10.4.4.8")
        body = {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}
        r1 = c.post_json("/api/clip", body)
        self.assertEqual(r1.status_code, 200)
        r2 = c.post_json("/api/clip", body)
        self.assertEqual((r2.status_code, r2.json["code"]), (429, "busy"))
        self.assertEqual(d.post_json("/api/clip", body).status_code, 200)   # pemilik lain tidak terpengaruh
        gate.set()
        self.wait_job(c, r1.json["job_id"])

    def test_clip_length_limits_by_role(self):
        long_ = {"url": "https://youtu.be/abc12345678", "start": "0:00", "end": "10:00"}
        g, u, a = self.client(), self.user_client("budi", ip="10.0.0.2"), self.admin_client()
        r = g.post_json("/api/clip", long_)
        self.assertEqual(r.status_code, 400)
        self.assertIn("tamu", r.json["error"])
        self.assertEqual(u.post_json("/api/clip", long_).status_code, 200)       # akun: tanpa batas ANON
        self.assertEqual(a.post_json("/api/clip", long_).status_code, 200)
        self.assertEqual(g.post_json("/api/clip", {**long_, "test": True}).status_code, 200)  # mode uji dikecualikan

    def test_global_max_clip_applies_to_users_too(self):
        self.start_app(MAX_CLIP_SECONDS=120)
        self.fake_clip()
        u = self.user_client("budi")
        r = u.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:00", "end": "5:00"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("maksimal 2 menit", r.json["error"])

    def test_info_lookups_rate_limited(self):
        c = self.client(); self.app.get_info = lambda u: {"title": "t", "duration": 1, "uploader": "u", "thumbnail": None, "live_status": "not_live"}
        codes = [c.post_json("/api/info", {"url": "https://youtu.be/abc12345678"}).status_code for _ in range(22)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20:], [429, 429])

    def test_domain_allowlist_and_validation(self):
        self.start_app(ALLOWED_DOMAINS="youtube.com,youtu.be")
        c = self.client()
        for u in ("https://evil.com/x", "https://youtube.com.evil.com/x", "ftp://youtube.com/x", "file:///etc/passwd", "bukan url"):
            self.assertEqual(c.post_json("/api/info", {"url": u}).status_code, 400, u)
            self.assertEqual(c.post_json("/api/clip", {"url": u, "start": "0:10", "end": "0:20"}).status_code, 400, u)
        for bad in ({"frame": "bogus"}, {"fit": "x"}, {"subs": "x"}, {"quality": "9999"}, {"start": "5:00", "end": "1:00"}):
            r = c.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20", **bad})
            self.assertEqual(r.status_code, 400, bad)


class ErrorAudienceTest(AppTestCase):
    def test_bot_error_hint_depends_on_role(self):
        self.app.get_info = mock.Mock(side_effect=Exception(BOT))
        guest, admin = self.client(), self.admin_client()
        gj = guest.post_json("/api/info", {"url": "https://youtu.be/abc12345678"}).json
        aj = admin.post_json("/api/info", {"url": "https://youtu.be/abc12345678"}).json
        self.assertEqual((gj["code"], aj["code"]), ("bot_check", "bot_check"))
        self.assertFalse(gj["can_manage_cookies"])
        self.assertTrue(aj["can_manage_cookies"])
        self.assertNotIn("Cookies", gj["hint"])
        self.assertNotIn("CLIPPER", gj["hint"])
        self.assertIn("Cookies", aj["hint"])
        self.assertEqual(gj["detail"], "")                        # detail teknis tidak dibocorkan ke pengguna biasa
        self.assertIn("cookies-from-browser", aj["detail"])

    def test_unknown_error_hides_server_paths_from_users(self):
        self.app.get_info = mock.Mock(side_effect=Exception("ERROR: gagal membuka /home/clipper/data/output/abc123/klip.mp4 : izin ditolak"))
        g, admin = self.client(), self.admin_client()
        gj = g.post_json("/api/info", {"url": "https://youtu.be/abc12345678"}).json
        aj = admin.post_json("/api/info", {"url": "https://youtu.be/abc12345678"}).json
        self.assertNotIn("/home/clipper", gj["error"])
        self.assertIn("[lokasi server]", gj["error"])
        self.assertIn("/home/clipper", aj["error"])               # admin tetap melihat lengkap untuk debugging

    def test_job_error_stored_and_translated(self):
        self.app.clip_auto = mock.Mock(side_effect=Exception(BOT))
        g = self.client()
        j, jid = self.run_job(g)
        self.assertEqual((j["status"], j["error_code"], j["can_manage_cookies"]), ("error", "bot_check", False))
        self.assertNotIn("Cookies", j["hint"])
        self.app.LIVE.clear()
        j2 = g.get(f"/api/job/{jid}").json                # dari DB setelah state memori hilang
        self.assertEqual((j2["status"], j2["error_code"]), ("error", "bot_check"))
        self.assertFalse(jobsdb.job_dir(jid).exists())    # sisa berkas dibersihkan


class AdminTest(AppTestCase):
    def test_admin_endpoints_need_admin(self):
        guest, user, admin = self.client(), self.user_client("budi", ip="10.0.0.2"), self.admin_client()
        guest.token()
        for method, path in (("get", "/api/admin/users"), ("get", "/api/admin/stats"), ("get", "/api/admin/audit"),
                             ("post", "/api/admin/cleanup"), ("post", "/api/admin/users/1/disable"), ("get", "/api/cookies")):
            r_g = getattr(guest, method if method == "get" else "post_json")(path)
            r_u = getattr(user, method if method == "get" else "post_json")(path)
            self.assertEqual(r_g.status_code, 401, path)
            self.assertEqual(r_u.status_code, 403, path)
        self.assertEqual(guest.get("/admin").status_code, 404)
        self.assertEqual(user.get("/admin").status_code, 404)
        self.assertEqual(admin.get("/admin").status_code, 200)

    def test_user_management_actions(self):
        self.start_app(REGISTRATION="approval")
        admin = self.admin_client()
        u = self.client(); u.register("budi", PW)
        uid = accounts.get_by_name("budi")["id"]
        users = {x["username"]: x for x in admin.get("/api/admin/users").json["users"]}
        self.assertEqual(users["budi"]["status"], "pending")
        for action, want in (("approve", "active"), ("disable", "disabled"), ("enable", "active")):
            self.assertEqual(admin.post_json(f"/api/admin/users/{uid}/{action}").status_code, 200)
            self.assertEqual(accounts.get_user(uid)["status"], want, action)
        self.assertEqual(admin.post_json(f"/api/admin/users/{uid}/make-admin").status_code, 200)
        self.assertEqual(accounts.get_user(uid)["role"], "admin")
        self.assertEqual(admin.post_json(f"/api/admin/users/{uid}/remove-admin").status_code, 200)
        self.assertEqual(admin.post_json(f"/api/admin/users/{uid}/hack").status_code, 400)
        self.assertEqual(admin.post_json("/api/admin/users/9999/disable").status_code, 404)

    def test_reset_password_gives_one_time_temp_password_and_kills_sessions(self):
        u = self.user_client("budi")
        admin = self.admin_client()
        uid = accounts.get_by_name("budi")["id"]
        r = admin.post_json(f"/api/admin/users/{uid}/reset-password")
        temp = r.json["temp_password"]
        self.assertGreaterEqual(len(temp), 16)
        self.assertEqual(u.get("/api/me").status_code, 401)                    # sesi lama dikeluarkan
        self.assertEqual(self.client().login("budi", PW).status_code, 401)     # sandi lama mati
        self.assertEqual(self.client().login("budi", temp).status_code, 302)
        audit = json.dumps(admin.get("/api/admin/audit").json)
        self.assertNotIn(temp, audit)                                           # sandi sementara tidak masuk log

    def test_delete_user_wipes_all_their_data(self):
        self.fake_clip()
        u = self.user_client("budi"); _, jid = self.run_job(u)
        d = jobsdb.job_dir(jid); self.assertTrue(d.exists())
        admin = self.admin_client(); uid = accounts.get_by_name("budi")["id"]
        r = admin.post_json(f"/api/admin/users/{uid}/delete")
        self.assertEqual((r.status_code, r.json["jobs"]), (200, 1))
        self.assertFalse(d.exists())
        self.assertIsNone(accounts.get_user(uid))
        self.assertEqual(db.conn().execute("SELECT COUNT(*) FROM jobs WHERE owner=?", (f"u:{uid}",)).fetchone()[0], 0)
        self.assertEqual(db.conn().execute("SELECT COUNT(*) FROM sessions WHERE user_id=?", (uid,)).fetchone()[0], 0)
        self.assertEqual(u.get("/api/me").status_code, 401)

    def test_cannot_lock_yourself_or_last_admin(self):
        admin = self.admin_client(); me = accounts.get_by_name("pak-admin")["id"]
        for action in ("disable", "delete", "remove-admin"):
            self.assertEqual(admin.post_json(f"/api/admin/users/{me}/{action}").status_code, 400, action)
        other = self.admin_client("admin-dua", ADMIN_PW, ip="10.0.0.10"); o = accounts.get_by_name("admin-dua")["id"]
        self.assertEqual(admin.post_json(f"/api/admin/users/{o}/disable").status_code, 200)   # masih ada 1 admin aktif lain
        self.assertEqual(other.get("/api/me").status_code, 401)                               # sesinya langsung mati
        db.conn().execute("UPDATE users SET status='active' WHERE id=?", (o,))
        other.login("admin-dua", ADMIN_PW)
        self.assertEqual(other.post_json(f"/api/admin/users/{me}/delete").status_code, 200)

    def test_stats_audit_and_manual_cleanup(self):
        self.fake_clip()
        self.run_job(self.client())
        admin = self.admin_client()
        st = admin.get("/api/admin/stats").json
        self.assertEqual((st["users"]["total"], st["jobs_24h"], st["files"], st["guests_files"]), (1, 1, 1, 1))
        self.assertIn("quota_anon", st["settings"])
        ev = [e["event"] for e in admin.get("/api/admin/audit").json["items"]]
        self.assertIn("login.ok", ev)
        r = admin.post_json("/api/admin/cleanup")
        self.assertEqual(r.status_code, 200)
        self.assertIn("expired_jobs", r.json)

    def test_cookies_admin_only_and_audited(self):
        import cookies as ck
        exp = int(time.time()) + 86400 * 90
        text = f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{exp}\tSID\trahasia-nilai\n"
        user, admin = self.user_client("budi", ip="10.0.0.2"), self.admin_client()

        def upload(c):
            return c.c.post("/api/cookies", data={"file": (__import__("io").BytesIO(text.encode()), "c.txt")},
                            headers={"X-CSRF-Token": c.token()}, content_type="multipart/form-data", environ_overrides={"REMOTE_ADDR": c.ip})
        self.assertEqual(upload(user).status_code, 403)
        self.assertFalse(ck.managed_path().exists())
        self.assertEqual(upload(admin).status_code, 200)
        self.assertTrue(ck.managed_path().is_file())
        self.assertEqual(user.delete("/api/cookies").status_code, 403)
        self.assertEqual(admin.delete("/api/cookies").status_code, 200)
        ev = [e["event"] for e in admin.get("/api/admin/audit").json["items"]]
        self.assertTrue({"cookies.upload", "cookies.delete"} <= set(ev))
        self.assertNotIn("rahasia-nilai", json.dumps(admin.get("/api/admin/audit").json))

    def test_ui_shows_admin_only_controls_to_admin(self):
        g, u, a = self.client(), self.user_client("budi", ip="10.0.0.2"), self.admin_client()
        gh, uh, ah = (x.get("/").data.decode() for x in (g, u, a))
        self.assertTrue('id="cookieBtn"' in ah and 'href="/admin"' in ah)
        for h in (gh, uh):
            self.assertFalse('id="cookieBtn"' in h or 'id="cookieDlg"' in h or 'href="/admin"' in h)
        self.assertTrue('id="cardGuest"' in gh and 'id="cardGuest"' not in uh)
        self.assertTrue('id="acctDlg"' in uh and 'id="acctDlg"' not in gh)


class AccountSelfServiceTest(AppTestCase):
    def test_export_contains_no_secrets(self):
        self.fake_clip()
        u = self.user_client("budi"); self.run_job(u)
        r = u.get("/api/account/export")
        self.assertIn("attachment", r.headers["Content-Disposition"])
        data = r.json
        self.assertEqual((data["akun"]["username"], len(data["klip"])), ("budi", 1))
        self.assertNotIn("pw_hash", r.data.decode())
        self.assertNotIn("scrypt", r.data.decode())
        self.assertEqual(self.client().get("/api/account/export").status_code, 401)

    def test_delete_account_requires_password_and_wipes_data(self):
        self.fake_clip()
        u = self.user_client("budi"); _, jid = self.run_job(u)
        self.assertEqual(u.delete("/api/account", {"password": "salah"}).status_code, 400)
        self.assertIsNotNone(accounts.get_by_name("budi"))
        r = u.delete("/api/account", {"password": PW})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(accounts.get_by_name("budi"))
        self.assertFalse(jobsdb.job_dir(jid).exists())
        self.assertEqual(self.client().login("budi").status_code, 401)

    def test_account_delete_attempts_rate_limited(self):
        u = self.user_client("budi")
        codes = [u.delete("/api/account", {"password": "salah"}).status_code for _ in range(7)]
        self.assertEqual(codes[:5], [400] * 5)
        self.assertEqual(codes[5:], [429, 429])

    def test_last_admin_cannot_delete_self(self):
        a = self.admin_client()
        r = a.delete("/api/account", {"password": ADMIN_PW})
        self.assertEqual(r.status_code, 400)

    def test_guest_cannot_use_account_endpoints(self):
        g = self.client(); g.token()
        for m, p in (("post_json", "/api/account/password"), ("post_json", "/api/account/logout-all"), ("delete", "/api/account")):
            self.assertEqual(getattr(g, m)(p).status_code, 401, p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
