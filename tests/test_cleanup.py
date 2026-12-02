"""Uji pembersihan terjadwal (cron) dan perintah manage.py.   python tests/test_cleanup.py"""
import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import ADMIN_PW, PW, AppTestCase  # noqa: E402

import accounts  # noqa: E402
import db  # noqa: E402
import jobsdb  # noqa: E402
import maintenance  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
H = 3600


class CleanupTest(AppTestCase):
    def make(self, owner="a:tamu1", finished_ago_h=0.0, retention_h=24.0, status="done", with_file=True):
        jid = uuid.uuid4().hex[:16]
        jobsdb.create(jid, owner, "iph", "youtube.com", 10)
        d = jobsdb.job_dir(jid); d.mkdir(parents=True)
        if with_file:
            (d / "k.mp4").write_bytes(b"x" * 2048)
        now = time.time()
        db.conn().execute("UPDATE jobs SET status=?, name='k.mp4', size=2048, kind='video', created_at=?, finished_at=?, expires_at=? WHERE id=?",
                          (status, now - finished_ago_h * H - 60, now - finished_ago_h * H, now - finished_ago_h * H + retention_h * H, jid))
        return jid, d

    def age(self, path, hours):
        t = time.time() - hours * H
        os.utime(path, (t, t), follow_symlinks=False)

    def test_retention_differs_for_guest_and_account(self):
        self.assertEqual(jobsdb.retention_seconds("a:x"), 24 * H)
        self.assertEqual(jobsdb.retention_seconds("u:1"), 168 * H)
        self.start_app(RETENTION_ANON_HOURS=2, RETENTION_USER_HOURS=48)
        self.assertEqual((jobsdb.retention_seconds("a:x"), jobsdb.retention_seconds("u:1")), (2 * H, 48 * H))

    def test_legacy_retention_hours_env_still_sets_guest_retention(self):
        self.start_app(RETENTION_HOURS=6)
        self.assertEqual(jobsdb.retention_seconds("a:x"), 6 * H)

    def test_expired_guest_results_deleted_but_account_results_kept(self):
        g_old, g_dir = self.make("a:tamu1", finished_ago_h=25, retention_h=24)
        (g_dir / "k.mp4").write_bytes(b"x" * 1_500_000)   # cukup besar agar terlihat di "freed_mb"
        g_new, g_new_dir = self.make("a:tamu1", finished_ago_h=1, retention_h=24)
        u_mid, u_dir = self.make("u:1", finished_ago_h=25, retention_h=168)     # 25 jam: akun masih menyimpan
        u_old, u_old_dir = self.make("u:1", finished_ago_h=170, retention_h=168)
        r = maintenance.cleanup()
        self.assertEqual(r["expired_jobs"], 2)
        self.assertFalse(g_dir.exists()); self.assertFalse(u_old_dir.exists())
        self.assertTrue(g_new_dir.exists()); self.assertTrue(u_dir.exists())
        self.assertIsNotNone(jobsdb.get(g_old)["deleted_at"])
        self.assertIsNone(jobsdb.get(u_mid)["deleted_at"])
        self.assertGreater(r["freed_mb"], 0)

    def test_running_jobs_are_never_touched(self):
        run, run_dir = self.make("a:tamu1", finished_ago_h=0, status="running")
        db.conn().execute("UPDATE jobs SET created_at=? WHERE id=?", (time.time() - 3 * H, run))   # lama tapi < 6 jam
        self.age(run_dir, 5)
        r = maintenance.cleanup()
        self.assertTrue(run_dir.exists())
        self.assertEqual((r["orphans"], r["stale_jobs"]), (0, 0))
        self.assertEqual(jobsdb.get(run)["status"], "running")

    def test_zombie_jobs_marked_failed_after_6_hours(self):
        z, _ = self.make("a:tamu1", status="queued")
        db.conn().execute("UPDATE jobs SET created_at=? WHERE id=?", (time.time() - 7 * H, z))
        self.assertEqual(maintenance.cleanup()["stale_jobs"], 1)
        self.assertEqual(jobsdb.get(z)["status"], "error")

    def test_failed_jobs_cleaned_after_a_day(self):
        j, d = self.make("a:tamu1", finished_ago_h=30, status="error")
        self.assertEqual(maintenance.cleanup()["failed_jobs"], 1)
        self.assertFalse(d.exists())

    def test_orphan_dirs_and_files_removed_only_after_grace(self):
        root = jobsdb.output_root()
        old_dir, new_dir = root / ("a" * 16), root / ("b" * 16)
        for d in (old_dir, new_dir):
            d.mkdir(); (d / "sisa.mp4").write_bytes(b"x")
        old_file, new_file, legacy = root / "lama.mp4", root / "baru.mp4", root / "peninggalan.mp4"
        for f in (old_file, new_file, legacy):
            f.write_bytes(b"x")
        self.age(old_dir, 2); self.age(old_file, 2); self.age(legacy, 30)
        r = maintenance.cleanup()
        self.assertFalse(old_dir.exists()); self.assertTrue(new_dir.exists())          # folder yatim: grace 1 jam
        self.assertTrue(old_file.exists() and new_file.exists())                       # berkas lepas: ikut masa simpan tamu
        self.assertFalse(legacy.exists())
        self.assertEqual(r["orphans"], 2)

    def test_symlinks_are_removed_not_followed(self):
        outside = Path(self.tmp.name) / "penting"; outside.mkdir(); (outside / "rahasia.txt").write_text("jangan hapus")
        link = jobsdb.output_root() / ("c" * 16)
        os.symlink(outside, link)
        self.age(link, 3)
        maintenance.cleanup()
        self.assertFalse(link.is_symlink() or link.exists())
        self.assertEqual((outside / "rahasia.txt").read_text(), "jangan hapus")       # target di luar folder output aman

    def test_dry_run_changes_nothing(self):
        j, d = self.make("a:tamu1", finished_ago_h=30)
        orphan = jobsdb.output_root() / ("d" * 16); orphan.mkdir(); self.age(orphan, 5)
        db.conn().execute("INSERT INTO sessions(id,csrf,created_at,last_seen,expires_at) VALUES('s','c',0,0,1)")
        r = maintenance.cleanup(dry_run=True)
        self.assertTrue(r["dry_run"])
        self.assertEqual((r["expired_jobs"], r["orphans"]), (1, 1))
        self.assertTrue(d.exists() and orphan.exists())
        self.assertIsNone(jobsdb.get(j)["deleted_at"])
        self.assertEqual(db.conn().execute("SELECT COUNT(*) FROM sessions WHERE id='s'").fetchone()[0], 1)

    def test_database_housekeeping(self):
        now, c = time.time(), db.conn()
        j, _ = self.make("a:tamu1", finished_ago_h=30); maintenance.cleanup()                  # tandai terhapus lebih dulu
        c.execute("UPDATE jobs SET deleted_at=? WHERE id=?", (now - 8 * 86400, j))             # sudah > 7 hari terhapus
        c.execute("INSERT INTO sessions(id,csrf,created_at,last_seen,expires_at) VALUES('mati','c',0,0,?)", (now - 10,))
        c.execute("INSERT INTO sessions(id,csrf,created_at,last_seen,expires_at) VALUES('hidup','c',?,?,?)", (now, now, now + 1000))
        c.execute("INSERT INTO rate(key,ts) VALUES('lama',?)", (now - 3 * 86400,)); c.execute("INSERT INTO rate(key,ts) VALUES('baru',?)", (now,))
        c.execute("INSERT INTO audit(ts,event) VALUES(?, 'tua')", (now - 100 * 86400,)); c.execute("INSERT INTO audit(ts,event) VALUES(?, 'baru')", (now,))
        r = maintenance.cleanup()
        self.assertEqual((r["sessions"], r["rate_rows"], r["audit_rows"], r["job_rows"]), (1, 1, 1, 1))
        left = {x[0] for x in c.execute("SELECT id FROM sessions")}
        self.assertEqual(left, {"hidup"})
        self.assertIsNone(jobsdb.get(j))

    def test_cleanup_is_idempotent(self):
        self.make("a:tamu1", finished_ago_h=30)
        first = maintenance.cleanup(); second = maintenance.cleanup()
        self.assertEqual(first["expired_jobs"], 1)
        self.assertEqual((second["expired_jobs"], second["orphans"], second["freed_mb"]), (0, 0, 0))

    def test_quota_still_counts_recently_deleted_jobs(self):
        self.make("a:tamu1", finished_ago_h=30)         # kedaluwarsa, berkas dihapus, tetapi dibuat < 24 jam? tidak: 30 jam lalu
        self.make("a:tamu1", finished_ago_h=5, retention_h=1)   # berkas dihapus, dibuat 5 jam lalu: tetap dihitung kuota
        maintenance.cleanup()
        used, _ = jobsdb.quota_used("a:tamu1", "iph")
        self.assertEqual(used, 1)

    def test_internal_cleanup_thread_disabled_by_env_in_docker_mode(self):
        self.start_app(INTERNAL_CLEANUP="false")
        names = [t.name for t in __import__("threading").enumerate()]
        self.assertFalse(any("cleanup" in n.lower() for n in names))


class ManageCliTest(AppTestCase):
    def run_cli(self, *args, env=None):
        import manage
        out, err = io.StringIO(), io.StringIO()
        old = dict(os.environ)
        os.environ.update(env or {})
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = manage.main(list(args))
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
                    err.write(str(e.code) if not isinstance(e.code, int) else "")
        finally:
            os.environ.clear(); os.environ.update(old)
        return rc, out.getvalue(), err.getvalue()

    def test_create_admin_and_login(self):
        rc, out, _ = self.run_cli("create-admin", "pemilik", "--password-env", "TESTPW", env={"TESTPW": ADMIN_PW})
        self.assertEqual(rc, 0); self.assertIn("pemilik", out)
        c = self.client()
        self.assertEqual(c.login("pemilik", ADMIN_PW).status_code, 302)
        self.assertEqual(c.get("/api/me").json["role"], "admin")

    def test_weak_password_and_duplicates_rejected(self):
        rc, _, err = self.run_cli("create-admin", "pemilik", "--password-env", "TESTPW", env={"TESTPW": "lemah"})
        self.assertEqual(rc, 1); self.assertIn("minimal", err)
        self.run_cli("create-admin", "pemilik", "--password-env", "TESTPW", env={"TESTPW": ADMIN_PW})
        rc, _, err = self.run_cli("create-admin", "Pemilik", "--password-env", "TESTPW", env={"TESTPW": ADMIN_PW})
        self.assertEqual(rc, 1); self.assertIn("sudah dipakai", err)

    def test_reset_password_logs_user_out_everywhere(self):
        u = self.user_client("budi")
        rc, out, _ = self.run_cli("reset-password", "budi", "--password-env", "TESTPW", env={"TESTPW": "Sandi-Setelah-Reset#9"})
        self.assertEqual(rc, 0)
        self.assertEqual(u.get("/api/me").status_code, 401)
        self.assertEqual(self.client().login("budi", PW).status_code, 401)
        self.assertEqual(self.client().login("budi", "Sandi-Setelah-Reset#9").status_code, 302)
        self.assertNotEqual(self.run_cli("reset-password", "tidak-ada", "--password-env", "TESTPW", env={"TESTPW": PW})[0], 0)

    def test_list_status_and_delete(self):
        self.fake_clip()
        u = self.user_client("budi"); _, jid = self.run_job(u)
        self.run_cli("create-admin", "pemilik", "--password-env", "TESTPW", env={"TESTPW": ADMIN_PW})
        rc, out, _ = self.run_cli("list-users")
        self.assertIn("budi", out); self.assertIn("pemilik", out); self.assertIn("berkas=1", out)
        self.assertEqual(self.run_cli("set-status", "budi", "disabled")[0], 0)
        self.assertEqual(u.get("/api/me").status_code, 401)
        d = jobsdb.job_dir(jid)
        rc, out, _ = self.run_cli("delete-user", "budi", "--yes")
        self.assertEqual(rc, 0); self.assertIn("1 hasil render", out)
        self.assertFalse(d.exists()); self.assertIsNone(accounts.get_by_name("budi"))

    def test_last_admin_protected_in_cli(self):
        self.run_cli("create-admin", "pemilik", "--password-env", "TESTPW", env={"TESTPW": ADMIN_PW})
        for args in (("set-status", "pemilik", "disabled"), ("delete-user", "pemilik", "--yes")):
            rc, _, err = self.run_cli(*args)
            self.assertNotEqual(rc, 0, args); self.assertIn("admin terakhir", err)
        self.assertEqual(accounts.get_by_name("pemilik")["status"], "active")

    def test_cleanup_command_quiet_and_verbose(self):
        rc, out, _ = self.run_cli("cleanup", "--quiet")
        self.assertEqual((rc, out), (0, ""))                              # tidak ada yang dibersihkan: diam (cocok untuk cron)
        j, d = CleanupTest.make(self, "a:tamu1", finished_ago_h=30)
        rc, out, _ = self.run_cli("cleanup", "--dry-run")
        self.assertIn('"expired_jobs": 1', out); self.assertTrue(d.exists())
        rc, out, _ = self.run_cli("cleanup", "--quiet")
        self.assertIn('"expired_jobs": 1', out); self.assertFalse(d.exists())  # ada pekerjaan: tampilkan ringkasan

    def test_backup_is_consistent_private_and_pruned(self):
        import sqlite3
        import stat
        self.user_client("budi")
        dest = Path(self.tmp.name) / "salinan"
        for _ in range(3):
            rc, out, _ = self.run_cli("backup", "--to", str(dest), "--keep", "2")
            self.assertEqual(rc, 0); self.assertIn("Backup:", out)
            time.sleep(1.1)  # nama berkas memuat detik
        files = sorted(dest.glob("clipper-*.db"))
        self.assertEqual(len(files), 2)                                              # yang lama dipangkas
        self.assertEqual(stat.S_IMODE(files[-1].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o700)
        con = sqlite3.connect(files[-1])
        self.assertEqual(con.execute("SELECT username FROM users").fetchone()[0], "budi")   # salinan bisa dibuka & berisi data
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        con.close()

    def test_backup_default_location_next_to_database(self):
        rc, out, _ = self.run_cli("backup")
        self.assertEqual(rc, 0)
        self.assertTrue(list((Path(self.tmp.name) / "data" / "backups").glob("clipper-*.db")))

    def test_stats_and_init_db(self):
        rc, out, _ = self.run_cli("stats")
        self.assertEqual(rc, 0); self.assertIn('"pengguna"', out)
        self.assertEqual(self.run_cli("init-db")[0], 0)

    def test_runs_standalone_as_a_real_process_like_cron(self):
        env = {**os.environ, "CLIPPER_OUTPUT_DIR": str(Path(self.tmp.name) / "data" / "output"), "CLIPPER_INTERNAL_CLEANUP": "false"}
        j, d = CleanupTest.make(self, "a:tamu1", finished_ago_h=30)
        r = subprocess.run([sys.executable, str(ROOT / "manage.py"), "cleanup", "--quiet"], capture_output=True, text=True, env=env, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("expired_jobs", r.stdout)
        self.assertFalse(d.exists())
        bad = subprocess.run([sys.executable, str(ROOT / "manage.py"), "cleanup"], capture_output=True, text=True,
                             env={**env, "CLIPPER_PORT": "abc"}, cwd=str(ROOT))
        self.assertEqual(bad.returncode, 2); self.assertIn("CLIPPER_PORT", bad.stderr)


# bantu: CleanupTest.make dipakai ulang oleh ManageCliTest
CleanupTest.make = CleanupTest.make
if __name__ == "__main__":
    unittest.main(verbosity=2)
