"""Uji web: siklus job, progres, media, render halaman, antrean.   python tests/test_web.py"""
import json
import re
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import AppTestCase  # noqa: E402

import jobsdb  # noqa: E402


class JobLifecycleTest(AppTestCase):
    def test_notes_downloads_and_result_fields(self):
        def fake(url, start, end, outdir, quality, precise=None, progress=None, mode=None, test=False, look=None):
            progress({"status": "message", "level": "info", "message": "Subtitle: Whisper, bahasa terdeteksi 'id' (otomatis)"})
            progress({"status": "message", "level": "warning", "message": "peringatan uji"})
            progress({"status": "finished", "downloaded_bytes": 1048576})
            out = Path(outdir) / "hasil [tiktok].mp4"
            out.write_bytes(b"VIDEO")
            out.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhalo\n\n")
            return out
        self.app.clip_auto = fake
        c = self.client()
        seen = {}
        orig = self.app.clip_auto

        def spy(*a, **k):
            seen.update(k)
            return orig(*a, **k)
        self.app.clip_auto = spy
        j, jid = self.run_job(c, frame="tiktok", fit="crop", subs="auto", sub_lang="auto", sub_mode="srt")
        self.assertEqual((j["status"], j["stage"], j["percent"], j["kind"], j["size"]), ("done", "done", 100.0, "video", 5))
        self.assertEqual(seen["look"]["frame"], "tiktok")
        self.assertEqual([n["level"] for n in j["notes"]], ["info", "warning"])
        self.assertTrue(j["has_srt"])
        self.assertEqual(j["downloaded_mb"], 1.0)
        self.assertNotIn(self.tmp.name, json.dumps(j))             # path server tidak bocor
        self.assertEqual(c.get(f"/download/{jid}").data, b"VIDEO")
        self.assertIn(b"halo", c.get(f"/download/{jid}/srt").data)
        self.assertEqual(c.get("/api/job/0123456789abcdef").status_code, 404)

    def test_progress_stage_and_percent_midrun(self):
        mid, go = threading.Event(), threading.Event()

        def fake(url, start, end, outdir, quality, precise=None, progress=None, mode=None, test=False, look=None):
            progress({"status": "downloading", "downloaded_bytes": 250, "total_bytes": 1000})
            mid.set(); go.wait(5)
            out = Path(outdir) / "klip.mp4"; out.write_bytes(b"x" * 1234); return out
        self.app.clip_auto = fake
        c = self.client()
        jid = c.post_json("/api/clip", {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}).json["job_id"]
        self.assertTrue(mid.wait(5))
        j = c.get(f"/api/job/{jid}").json
        self.assertEqual((j["status"], j["stage"], j["percent"]), ("running", "download", 25.0))
        go.set()
        self.assertEqual(self.wait_job(c, jid)["size"], 1234)

    def test_percent_helper(self):
        p = self.app._percent
        self.assertEqual(p({"downloaded_bytes": 50, "total_bytes_estimate": 200}), 25.0)
        self.assertEqual(p({"_percent_str": " 45.5%"}), 45.5)
        self.assertEqual(p({"_percent_str": "\x1b[0;94m 12.0%\x1b[0m"}), 12.0)
        self.assertEqual(p({"downloaded_bytes": 999, "total_bytes": 100}), 100.0)
        self.assertIsNone(p({}))

    def test_generic_failure_is_reported_and_files_removed(self):
        self.app.clip_auto = mock.Mock(side_effect=RuntimeError("gagal unduh"))
        c = self.client()
        j, jid = self.run_job(c)
        self.assertEqual((j["status"], j["error"]), ("error", "gagal unduh"))
        self.assertFalse(jobsdb.job_dir(jid).exists())

    def test_queue_limits_concurrent_renders(self):
        self.start_app(MAX_JOBS=1, MAX_ACTIVE_PER_OWNER=4)
        gate, running, peak, lock = threading.Event(), [0], [0], threading.Lock()

        def slow(url, start, end, outdir, quality, **k):
            with lock:
                running[0] += 1; peak[0] = max(peak[0], running[0])
            gate.wait(5)
            with lock:
                running[0] -= 1
            p = Path(outdir) / "k.mp4"; p.write_bytes(b"x"); return p
        self.app.clip_auto = slow
        c = self.client()
        body = {"url": "https://youtu.be/abc12345678", "start": "0:10", "end": "0:20"}
        j1 = c.post_json("/api/clip", body).json["job_id"]
        for _ in range(100):
            if c.get(f"/api/job/{j1}").json["status"] == "running":
                break
            time.sleep(0.03)
        j2 = c.post_json("/api/clip", body).json["job_id"]
        time.sleep(0.3)
        self.assertEqual(c.get(f"/api/job/{j2}").json["status"], "queued")
        gate.set()
        self.wait_job(c, j1); self.wait_job(c, j2)
        self.assertEqual(peak[0], 1)


class MediaTest(AppTestCase):
    def test_media_streams_with_range_and_correct_mime(self):
        def fake(url, start, end, outdir, quality, **k):
            p = Path(outdir) / ("klip.mp3" if quality == "audio" else "klip.mp4")
            p.write_bytes(bytes(range(256)) * 4); return p
        self.app.clip_auto = fake
        c = self.client()
        _, v = self.run_job(c)
        a_job, a = self.run_job(c, quality="audio")
        r = c.get(f"/media/{v}")
        self.assertEqual((r.status_code, r.mimetype), (200, "video/mp4"))
        self.assertNotIn("attachment", r.headers.get("Content-Disposition", ""))   # diputar inline
        r = c.get(f"/media/{v}", headers={"Range": "bytes=10-19"})
        self.assertEqual((r.status_code, r.data), (206, bytes(range(10, 20))))
        self.assertEqual(c.get(f"/media/{a}").mimetype, "audio/mpeg")
        self.assertEqual(a_job["kind"], "audio")
        self.assertIn("attachment", c.get(f"/download/{v}").headers["Content-Disposition"])
        self.assertEqual(c.get("/media/tidakada").status_code, 404)


class PagesTest(AppTestCase):
    def test_index_renders_frame_cards_defaults_and_mobile_bar(self):
        self.start_app(FRAME="3:4", QUALITY="720", SUBS="auto")
        html = self.client().get("/").data.decode()
        for fid in ("original", "tiktok", "reels", "shorts", "instagram", "square", "youtube", "twitter", "cinema", "custom"):
            self.assertIn(f'name="frame" value="{fid}"', html)
        self.assertEqual(html.count('name="quality"'), 6)
        d = json.loads(re.search(r"var D = (\{.*?\});\n", html, re.S).group(1))
        self.assertEqual((d["frame"], d["custom_frame"], d["quality"], d["subs"]), ("custom", "3:4", "720", "auto"))
        self.assertEqual(d["me"]["role"], "anon")
        for needle in ("viewport-fit=cover", 'id="actionbar"', 'name="csrf-token"'):
            self.assertIn(needle, html)

    def test_guest_notice_shows_retention_quota_and_register_cta(self):
        html = self.client().get("/").data.decode()
        self.assertIn("dihapus otomatis dalam 24 jam", html)
        self.assertIn("5 klip/hari", html)
        self.assertIn("maks. <b>5 menit</b>", html)
        self.assertIn("simpan 7 hari", html)
        self.start_app(REGISTRATION="closed")
        self.assertNotIn("Daftar gratis", self.client().get("/").data.decode())

    def test_max_clip_hint_in_range_card(self):
        self.start_app(MAX_CLIP_SECONDS=1800)
        u = self.user_client("budi")
        self.assertIn("maks. 30 mnt", u.get("/").data.decode())

    def test_healthz_is_open_and_creates_no_session(self):
        r = self.app.app.test_client().get("/healthz")
        self.assertEqual((r.status_code, r.json), (200, {"status": "ok"}))
        self.assertNotIn("Set-Cookie", r.headers)

    def test_user_page_has_account_menu_and_no_guest_notice(self):
        html = self.user_client("budi").get("/").data.decode()
        self.assertIn('id="accountBtn"', html)
        self.assertIn(">budi<", html)
        self.assertNotIn('id="cardGuest"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
