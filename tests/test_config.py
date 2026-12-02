"""Uji konfigurasi env/.env.  Jalankan: python tests/test_config.py"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402


def env(**kw):
    """Isolasi: hapus semua CLIPPER_*, set yang diminta, pindah ke folder kosong (tanpa .env)."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("CLIPPER_")}
    clean.update({f"CLIPPER_{k}": str(v) for k, v in kw.items()})
    return mock.patch.dict(os.environ, clean, clear=True)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        config.get.cache_clear()

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()
        config.get.cache_clear()

    def test_defaults(self):
        with env():
            c = config.load()
        self.assertEqual((c.output_dir, c.quality, c.mode, c.precise), ("output", "best", "auto", True))
        self.assertEqual((c.live_workers, c.live_margin, c.port, c.host), (4, 1, 5000, "127.0.0.1"))
        self.assertEqual((c.video_preset, c.video_crf, c.audio_bitrate), ("veryfast", 20, "192k"))

    def test_env_override_and_types(self):
        with env(QUALITY="720", PRECISE="no", LIVE_WORKERS=8, PORT=8080, TEST_SECONDS="5.5", MODE="LIVE"):
            c = config.load()
        self.assertEqual((c.quality, c.precise, c.live_workers, c.port, c.test_seconds, c.mode),
                         ("720", False, 8, 8080, 5.5, "live"))

    def test_dotenv_file_and_priority(self):
        Path(".env").write_text(
            "# komentar\nCLIPPER_QUALITY=480\nexport CLIPPER_OUTPUT_DIR='hasil klip'\n"
            "CLIPPER_PORT=9000  # inline\nCLIPPER_MODE=vod\n", encoding="utf-8")
        with env(PORT="7000"):  # env asli menang atas .env
            c = config.load()
        self.assertEqual((c.quality, c.output_dir, c.port, c.mode), ("480", "hasil klip", 7000, "vod"))

    def test_explicit_env_file(self):
        Path("lain.env").write_text("CLIPPER_QUALITY=360\n")
        with env(ENV_FILE="lain.env"):
            self.assertEqual(config.load().quality, "360")
        with env(ENV_FILE="tidak-ada.env"):
            with self.assertRaises(config.ConfigError):
                config.load()

    def test_invalid_values(self):
        for k, v in [("PORT", "abc"), ("PORT", "70000"), ("QUALITY", "9999"), ("PRECISE", "mungkin"),
                     ("AUDIO_BITRATE", "tinggi"), ("VIDEO_CRF", "99"), ("VIDEO_PRESET", "kilat"),
                     ("LIVE_WORKERS", "0"), ("MODE", "xyz")]:
            with self.subTest(k=k, v=v), env(**{k: v}):
                with self.assertRaises(config.ConfigError) as cm:
                    config.load()
                self.assertIn(f"CLIPPER_{k}", str(cm.exception))

    def test_new_defaults_frame_subs_server(self):
        with env():
            c = config.get.__wrapped__()
        self.assertEqual((c.frame, c.fit, c.focus, c.subs, c.sub_lang, c.sub_mode), ("original", "blur", 0.5, "off", "auto", "burn"))
        self.assertEqual((c.whisper_model, c.whisper_device, c.max_jobs, c.max_clip_seconds, c.retention_anon_hours),
                         ("base", "auto", 2, 0, 24.0))
        self.assertEqual((c.admin_user, c.allowed_domains), (None, ()))
        self.assertEqual((c.registration, c.require_login, c.retention_user_hours, c.quota_anon_daily, c.quota_user_daily,
                          c.anon_max_clip_seconds, c.max_active_per_owner, c.password_min_length, c.session_days, c.internal_cleanup),
                         ("open", False, 168.0, 5, 30, 300, 2, 10, 14, True))
        self.assertTrue(c.db_path.endswith("clipper.db"))

    def test_new_env_values(self):
        with env(FRAME="TikTok", FIT="crop", FOCUS="0.2", SUBS="auto", SUB_LANG="ID", SUB_MODE="soft",
                 WHISPER_MODEL="small", ALLOWED_DOMAINS="YouTube.com, .youtu.be ", MAX_JOBS=3,
                 ADMIN_USER="pemilik", ADMIN_PASSWORD="Kunci-Server#2026", RETENTION_ANON_HOURS="1.5"):
            c = config.get.__wrapped__()
        self.assertEqual((c.frame, c.fit, c.focus, c.subs, c.sub_lang, c.sub_mode),
                         ("tiktok", "crop", 0.2, "auto", "id", "soft"))
        self.assertEqual(c.allowed_domains, ("youtube.com", "youtu.be"))
        self.assertEqual((c.whisper_model, c.max_jobs, c.retention_anon_hours, c.admin_user), ("small", 3, 1.5, "pemilik"))

    def test_new_invalid_values(self):
        for k, v in [("FRAME", "bogus"), ("FRAME", "10:1"), ("FIT", "stretch"), ("FOCUS", "2"), ("SUBS", "ya"),
                     ("SUB_MODE", "x"), ("SUB_SCALE", "9"), ("WHISPER_DEVICE", "tpu"), ("MAX_JOBS", "0")]:
            with self.subTest(k=k, v=v), env(**{k: v}):
                with self.assertRaises(config.ConfigError) as cm:
                    config.get.__wrapped__()
                self.assertIn(f"CLIPPER_{k}", str(cm.exception))

    def test_login_settings(self):
        with env():
            c = config.get.__wrapped__()
        self.assertEqual((c.secret_key, c.cookie_secure, c.trust_proxy, c.login_max_attempts, c.login_lock_seconds),
                         (None, False, False, 5, 300))
        with env(COOKIE_SECURE="true", TRUST_PROXY="yes", LOGIN_MAX_ATTEMPTS=3, LOGIN_LOCK_SECONDS=60, SECRET_KEY="abc"):
            c = config.get.__wrapped__()
        self.assertEqual((c.secret_key, c.cookie_secure, c.trust_proxy, c.login_max_attempts, c.login_lock_seconds),
                         ("abc", True, True, 3, 60))
        for k, v in [("COOKIE_SECURE", "mungkin"), ("LOGIN_MAX_ATTEMPTS", "0"), ("LOGIN_LOCK_SECONDS", "1")]:
            with self.subTest(k=k), env(**{k: v}):
                with self.assertRaises(config.ConfigError):
                    config.get.__wrapped__()
        with env(ADMIN_USER="a", ADMIN_PASSWORD="b", SECRET_KEY="kunci", INVITE_CODE="undangan"):
            d = config.describe(config.get.__wrapped__())
        self.assertEqual((d["admin_password"], d["secret_key"], d["invite_code"]), ("***", "***", "***"))

    def test_account_and_security_settings(self):
        with env(REGISTRATION="approval", REQUIRE_LOGIN="true", INVITE_CODE="x", PASSWORD_MIN_LENGTH=12, SESSION_DAYS=7,
                 QUOTA_ANON_DAILY=0, QUOTA_USER_DAILY=100, ANON_MAX_CLIP_SECONDS=120, MAX_ACTIVE_PER_OWNER=3,
                 RETENTION_USER_HOURS=720, INTERNAL_CLEANUP="false", DB_PATH="/tmp/lain.db", AUDIT_DAYS=30):
            c = config.get.__wrapped__()
        self.assertEqual((c.registration, c.require_login, c.invite_code, c.password_min_length, c.session_days),
                         ("approval", True, "x", 12, 7))
        self.assertEqual((c.quota_anon_daily, c.quota_user_daily, c.anon_max_clip_seconds, c.max_active_per_owner,
                          c.retention_user_hours, c.internal_cleanup, c.db_path, c.audit_days),
                         (0, 100, 120, 3, 720.0, False, "/tmp/lain.db", 30))

    def test_invalid_account_settings(self):
        for k, v in [("REGISTRATION", "bebas"), ("PASSWORD_MIN_LENGTH", "4"), ("SESSION_DAYS", "0"), ("QUOTA_ANON_DAILY", "-1"),
                     ("MAX_ACTIVE_PER_OWNER", "0"), ("REQUIRE_LOGIN", "mungkin"), ("RETENTION_USER_HOURS", "0")]:
            with self.subTest(k=k), env(**{k: v}):
                with self.assertRaises(config.ConfigError) as cm:
                    config.get.__wrapped__()
                self.assertIn(f"CLIPPER_{k}", str(cm.exception))

    def test_admin_credentials_must_come_together(self):
        with env(ADMIN_USER="a"):
            with self.assertRaises(config.ConfigError):
                config.get.__wrapped__()
        with env(ADMIN_PASSWORD="Kunci-Server#2026"):
            with self.assertRaises(config.ConfigError):
                config.get.__wrapped__()

    def test_legacy_auth_vars_map_to_admin_and_require_login(self):
        with env(AUTH_USER="tim", AUTH_PASSWORD="Kunci-Server#2026"):
            c = config.get.__wrapped__()
        self.assertEqual((c.admin_user, c.require_login), ("tim", True))
        with env(AUTH_USER="tim", AUTH_PASSWORD="Kunci-Server#2026", REQUIRE_LOGIN="false"):
            self.assertFalse(config.get.__wrapped__().require_login)
        with env(ADMIN_USER="pemilik", ADMIN_PASSWORD="Kunci-Server#2026"):   # gaya baru: tamu tetap boleh
            self.assertFalse(config.get.__wrapped__().require_login)

    def test_closed_registration_with_required_login_needs_an_admin(self):
        with env(REQUIRE_LOGIN="true", REGISTRATION="closed"):
            with self.assertRaises(config.ConfigError):
                config.get.__wrapped__()

    def test_legacy_retention_hours_is_guest_retention(self):
        with env(RETENTION_HOURS="6"):
            self.assertEqual(config.get.__wrapped__().retention_anon_hours, 6.0)
        with env(RETENTION_HOURS="6", RETENTION_ANON_HOURS="2"):
            self.assertEqual(config.get.__wrapped__().retention_anon_hours, 2.0)

    def test_db_path_defaults_next_to_output_dir(self):
        with env(OUTPUT_DIR="/srv/clip/output"):
            self.assertEqual(config.get.__wrapped__().db_path, "/srv/clip/clipper.db")

    def test_bad_dotenv_line(self):
        Path(".env").write_text("INI BUKAN KEY VALUE\n")
        with env():
            with self.assertRaises(config.ConfigError):
                config.load()

    def test_cookies_file_must_exist(self):
        with env(COOKIES_FILE="nope.txt"):
            with self.assertRaises(config.ConfigError):
                config.load()

    def test_ffmpeg_dir_and_file(self):
        d = Path("bin"); d.mkdir()
        with env(FFMPEG_PATH=str(d)):
            c = config.load()
        self.assertEqual(Path(c.ffmpeg).parent, d)
        self.assertEqual(Path(c.ffprobe).parent, d)
        self.assertEqual(c.ffmpeg_location, str(d))
        with env(FFMPEG_PATH="/opt/x/ffmpeg-custom", FFPROBE_PATH="/opt/x/probe"):
            c = config.load()
        self.assertEqual((c.ffmpeg, c.ffprobe), ("/opt/x/ffmpeg-custom", "/opt/x/probe"))

    def test_describe_masks_proxy_password(self):
        with env(PROXY="http://budi:rahasia@10.0.0.1:8080"):
            d = config.describe(config.load())
        self.assertNotIn("rahasia", d["proxy"])
        self.assertIn("budi:***@10.0.0.1:8080", d["proxy"])

    def test_ydl_opts_follow_config(self):
        import clipper
        Path("c.txt").write_text("# Netscape HTTP Cookie File\n")
        with env(PROXY="http://p:1", COOKIES_FILE="c.txt", FFMPEG_PATH="/opt/ffmpeg"):
            config.reload()
            o = clipper.ydl_base_opts()
        self.assertEqual((o["proxy"], o["ffmpeg_location"]), ("http://p:1", "/opt/ffmpeg"))
        self.assertTrue(o["cookiefile"].endswith("c.txt"))
        with env(COOKIES_FROM_BROWSER="firefox:default"):
            config.reload()
            self.assertEqual(clipper.ydl_base_opts()["cookiesfrombrowser"], ("firefox", "default"))

    def test_cli_show_config_and_error(self):
        import io, contextlib, cli
        with env(QUALITY="720", PORT="8123"), mock.patch.object(sys, "argv", ["cli.py", "--show-config"]):
            config.reload()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main()
        self.assertEqual(rc, 0)
        self.assertIn('"quality": "720"', buf.getvalue())
        self.assertIn('"port": 8123', buf.getvalue())
        with env(PORT="abc"), mock.patch.object(sys, "argv", ["cli.py", "--show-config"]):
            config.get.cache_clear()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = cli.main()
        self.assertEqual(rc, 2)
        self.assertIn("CLIPPER_PORT", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
