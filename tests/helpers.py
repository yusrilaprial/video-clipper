"""Alat bantu uji: app terisolasi (DB + folder sementara) dan klien yang mengurus CSRF/sesi."""
import importlib
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import db  # noqa: E402

PW = "Kunci-Rahasia#2026"
PW2 = "Sandi-Baru-Lagi#7788"
ADMIN_PW = "Server-Utama#2026"


class Client:
    def __init__(self, flask_client, ip="10.0.0.1"):
        self.c, self.ip, self._csrf = flask_client, ip, None

    def _kw(self, kw):
        kw.setdefault("environ_overrides", {})["REMOTE_ADDR"] = self.ip
        return kw

    def get(self, path, **kw):
        return self.c.get(path, **self._kw(kw))

    def token(self, fresh=False):
        if self._csrf and not fresh:
            return self._csrf
        r = self.get("/login")
        m = re.search(r'name="csrf" value="([^"]+)"', r.data.decode()) if r.status_code == 200 else None
        if not m:
            m = re.search(r'name="csrf-token" content="([^"]+)"', self.get("/").data.decode())
        self._csrf = m.group(1)
        return self._csrf

    def post_json(self, path, data=None, **kw):
        h = kw.pop("headers", {})
        h.setdefault("X-CSRF-Token", self.token())
        return self.c.post(path, json=data if data is not None else {}, headers=h, **self._kw(kw))

    def delete(self, path, data=None, **kw):
        h = kw.pop("headers", {})
        h.setdefault("X-CSRF-Token", self.token())
        return self.c.delete(path, json=data, headers=h, **self._kw(kw))

    def form(self, path, data, csrf=True, **kw):
        d = dict(data)
        if csrf:
            d.setdefault("csrf", self.token())
        return self.c.post(path, data=d, **self._kw(kw))

    def login(self, username, password=PW, **extra):
        r = self.form("/login", {"username": username, "password": password, **extra})
        self._csrf = None
        return r

    def register(self, username, password=PW, password2=None, **extra):
        r = self.form("/register", {"username": username, "password": password,
                                     "password2": password if password2 is None else password2, **extra})
        self._csrf = None
        return r

    def logout(self):
        r = self.form("/logout", {"csrf": self.token()}, csrf=False)
        self._csrf = None
        return r

    def cookie(self, name="clipper_sid"):
        c = self.c.get_cookie(name)
        return c.value if c else None


class AppTestCase(unittest.TestCase):
    ENV: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self._patchers = []
        self.start_app(**self.ENV)

    def start_app(self, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("CLIPPER_")}
        clean.update(CLIPPER_OUTPUT_DIR=str(Path(self.tmp.name) / "data" / "output"), CLIPPER_INTERNAL_CLEANUP="false")
        clean.update({f"CLIPPER_{k}": str(v) for k, v in env.items()})
        p = mock.patch.dict(os.environ, clean, clear=True)
        p.start()
        self._patchers.append(p)
        config.get.cache_clear()
        import app
        importlib.reload(app)
        self.app = app
        return app

    def client(self, ip="10.0.0.1"):
        return Client(self.app.app.test_client(), ip)

    def user_client(self, username="budi", password=PW, ip="10.0.0.1"):
        c = self.client(ip)
        assert c.register(username, password).status_code == 302
        return c

    def admin_client(self, username="pak-admin", password=ADMIN_PW, ip="10.0.0.9"):
        import accounts
        if not accounts.get_by_name(username):
            accounts.create_user(username, password, role="admin", allow_reserved=True)
        c = self.client(ip)
        assert c.login(username, password).status_code == 302
        return c

    def tearDown(self):
        import time
        end = time.time() + 8
        while time.time() < end:  # thread job milik uji ini harus selesai sebelum DB/folder dihapus
            try:
                if db.conn().execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0] == 0:
                    break
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.05)
        for p in reversed(self._patchers):
            p.stop()
        os.chdir(self.cwd)
        config.get.cache_clear()
        db.close_all()
        self.tmp.cleanup()

    # ---- bantu job palsu
    def fake_clip(self, content=b"VIDEO", srt=False, name="klip.mp4"):
        def fake(url, start, end, outdir, quality, precise=None, progress=None, mode=None, test=False, look=None):
            out = Path(outdir) / name
            out.write_bytes(content)
            if srt:
                out.with_suffix(".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhalo\n\n")
            return out
        self.app.clip_auto = fake

    def run_job(self, c, **over):
        payload = {"url": "https://www.youtube.com/watch?v=abc", "start": "0:10", "end": "0:40", **over}
        r = c.post_json("/api/clip", payload)
        assert r.status_code == 200, r.json
        return self.wait_job(c, r.json["job_id"]), r.json["job_id"]

    def wait_job(self, c, jid, timeout=10):
        import time
        end = time.time() + timeout
        j = {}
        while time.time() < end:
            j = c.get(f"/api/job/{jid}").json
            if j.get("status") in ("done", "error"):
                return j
            time.sleep(0.03)
        self.fail(f"job tidak selesai: {j}")
