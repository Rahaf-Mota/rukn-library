"""Proxy-address handling, HSTS/cookie flags and throttle memory. Every app is built on a throw-away copy of the fixture
database in a temp dir with explicit paths (the real database and its WAL/SHM are never opened); sockets are blocked."""
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from horoof import config as cfgmod, create_app, db
from horoof.web.common import LoginThrottle

from . import test_realdata as rd
from .test_accounts import PW, Client
from .test_realdata import _TMP
from horoof.services import users as users_svc
import shutil

PROJECT = Path(__file__).resolve().parent.parent


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def _refuse(*a, **k):
    raise AssertionError("network access attempted")


class Site:
    def __init__(self, **extra):
        self.tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
        self.path = self.tmp / "fixture.db"
        shutil.copy(_TMP["dir"] / "fixture.db", self.path)
        resolved = self.path.resolve()
        assert resolved.is_relative_to(Path(tempfile.gettempdir()).resolve()) and not resolved.is_relative_to((PROJECT / "instance").resolve())
        self.app = create_app({"DATABASE": str(self.path), "INSTANCE_DIR": str(self.tmp), "ARTIFACT_DIR": str(self.tmp / "art"),
                               "LOG_DIR": str(self.tmp / "log"), "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": "auto", **extra})
        self.conn = db.connect(self.path)

    def client(self):
        return Client(self)

    def user(self, name):
        return users_svc.create_user(self.conn, name, f"{name}@example.com", name.title(), PW)


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)

    def site(self, **extra):
        s = Site(**extra); self.addCleanup(s.conn.close); return s


def bad_login(c, name, xff=None, n=1):
    headers = {"X-Forwarded-For": xff} if xff else {}
    out = []
    for _ in range(n):
        out.append(c.c.post("/login", data={"identifier": name, "password": "wrong-pass-9", "csrf_token": c.token()}, headers=headers).status_code)
    return out


class ForwardedHeadersIgnoredByDefault(Base):
    def test_default_is_zero_trusted_proxies(self):
        self.assertEqual(cfgmod.default_config()["TRUSTED_PROXIES"], 0)

    def test_spoofed_forwarded_for_cannot_escape_the_login_lock(self):
        s = self.site(); s.user("spoofed1"); c = s.client()
        codes = []
        for i in range(7):                                         # a new fake address on every attempt
            codes += bad_login(c, "spoofed1", xff=f"10.0.0.{i}")
        self.assertEqual(codes[:5], [401] * 5); self.assertEqual(codes[5:], [429, 429])

    def test_forwarded_headers_do_not_change_remote_addr_or_https(self):
        s = self.site()
        @s.app.route("/_probe")
        def probe():
            from flask import request
            return f"{request.remote_addr}|{request.is_secure}|{request.host}"
        r = s.app.test_client().get("/_probe", headers={"X-Forwarded-For": "9.9.9.9", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example"})
        self.assertEqual(r.get_data(as_text=True), "127.0.0.1|False|localhost")


class TrustedProxy(Base):
    def probe(self, s):
        @s.app.route("/_probe")
        def probe():
            from flask import request
            return f"{request.remote_addr}|{request.is_secure}|{request.host}"
        return s.app.test_client()

    def test_one_trusted_proxy_uses_only_the_rightmost_hop(self):
        s = self.site(TRUSTED_PROXIES=1); c = self.probe(s)
        r = c.get("/_probe", headers={"X-Forwarded-For": "6.6.6.6, 203.0.113.7", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example"})
        self.assertEqual(r.get_data(as_text=True), "203.0.113.7|True|localhost")       # forged left hops and Host ignored

    def test_two_trusted_proxies_take_the_second_from_the_right(self):
        s = self.site(TRUSTED_PROXIES=2); c = self.probe(s)
        r = c.get("/_probe", headers={"X-Forwarded-For": "6.6.6.6, 198.51.100.5, 203.0.113.7"})
        self.assertTrue(r.get_data(as_text=True).startswith("198.51.100.5|"))

    def test_login_lock_is_per_client_behind_the_proxy(self):
        s = self.site(TRUSTED_PROXIES=1); s.user("shared1"); c = s.client()
        self.assertEqual(bad_login(c, "shared1", xff="203.0.113.10", n=6)[-1], 429)       # one client locked ...
        self.assertEqual(bad_login(c, "shared1", xff="203.0.113.11")[0], 401)             # ... another client is not
        self.assertEqual(bad_login(c, "shared1", xff="1.1.1.1, 203.0.113.10")[0], 429)    # forging a left hop does not help

    def test_recovery_limits_are_per_client_behind_the_proxy(self):
        s = self.site(TRUSTED_PROXIES=1, MAIL_BACKEND="outbox", MAIL_OUTBOX=str(Path(tempfile.mkdtemp(dir=_TMP["dir"])) / "o"))
        c = s.client()
        def forgot(ip):
            return c.c.post("/forgot", data={"email": "nobody@example.com", "csrf_token": c.token()}, headers={"X-Forwarded-For": ip}).status_code
        self.assertEqual([forgot("203.0.113.20") for _ in range(6)][-1], 429)
        self.assertEqual(forgot("203.0.113.21"), 200)

    def test_site_rating_limit_is_per_client_behind_the_proxy(self):
        s = self.site(TRUSTED_PROXIES=1, SITE_RATING_MAX_PER_HOUR=2); c = s.client()
        def rate(ip):
            return c.c.post("/api/site-rating", json={"rating": 5, "comment": ""}, headers={"X-CSRF-Token": c.token(), "X-Forwarded-For": ip}).status_code
        codes = [rate("203.0.113.30") for _ in range(3)]
        self.assertEqual(codes[2], 429)
        self.assertEqual(rate("203.0.113.31"), 200)


class ConfigValidation(unittest.TestCase):
    def test_trusted_proxies_and_hsts_are_validated(self):
        for name, bad in (("HOROOF_TRUSTED_PROXIES", "-1"), ("HOROOF_TRUSTED_PROXIES", "9"), ("HOROOF_TRUSTED_PROXIES", "two"),
                          ("HOROOF_HSTS_SECONDS", "-5"), ("HOROOF_HSTS_SECONDS", "forever")):
            with mock.patch.dict(os.environ, {name: bad}):
                with self.assertRaises(ValueError, msg=f"{name}={bad}"):
                    cfgmod.default_config()
        with mock.patch.dict(os.environ, {"HOROOF_TRUSTED_PROXIES": "1", "HOROOF_HSTS_SECONDS": "0"}):
            c = cfgmod.default_config(); self.assertEqual((c["TRUSTED_PROXIES"], c["HSTS_SECONDS"]), (1, 0))


class HttpsAndCookies(Base):
    def hsts(self, s, **headers):
        return s.app.test_client().get("/about", headers=headers).headers.get("Strict-Transport-Security")

    def test_development_defaults_send_no_hsts_and_no_secure_cookie(self):
        s = self.site()
        self.assertFalse(s.app.config["SESSION_COOKIE_SECURE"])
        self.assertIsNone(self.hsts(s)); self.assertIsNone(self.hsts(s, **{"X-Forwarded-Proto": "https"}))
        r = s.client().post("/language", {"lang": "en"})
        cookies = r.headers.getlist("Set-Cookie")
        self.assertTrue(any(ck.startswith("horoof_lang=en") for ck in cookies))
        self.assertTrue(all("Secure" not in ck for ck in cookies))

    def test_https_mode_sends_hsts_only_on_real_https_requests(self):
        s = self.site(SESSION_COOKIE_SECURE=True, TRUSTED_PROXIES=1, HSTS_SECONDS=3600)
        self.assertEqual(self.hsts(s, **{"X-Forwarded-Proto": "https"}), "max-age=3600")       # no includeSubDomains / preload
        self.assertIsNone(self.hsts(s))                                                          # plain-HTTP response: never
        self.assertIsNone(self.hsts(s, **{"X-Forwarded-Proto": "http"}))

    def test_forged_proto_header_is_ignored_without_trusted_proxy(self):
        s = self.site(SESSION_COOKIE_SECURE=True)
        self.assertIsNone(self.hsts(s, **{"X-Forwarded-Proto": "https"}))

    def test_hsts_can_be_switched_off(self):
        s = self.site(SESSION_COOKIE_SECURE=True, TRUSTED_PROXIES=1, HSTS_SECONDS=0)
        self.assertIsNone(self.hsts(s, **{"X-Forwarded-Proto": "https"}))

    def test_session_and_language_cookies_are_secure_httponly_in_https_mode(self):
        s = self.site(SESSION_COOKIE_SECURE=True, TRUSTED_PROXIES=1); s.user("cookie1")
        c = s.client()
        hdr = {"X-Forwarded-Proto": "https"}
        c.c.get("/about", headers=hdr)
        r = c.c.post("/login", data={"identifier": "cookie1", "password": PW, "csrf_token": c.token()}, headers=hdr)
        cookies = r.headers.getlist("Set-Cookie")
        for ck in cookies:
            self.assertIn("HttpOnly", ck); self.assertIn("Secure", ck); self.assertIn("SameSite=Lax", ck)
        r = c.c.post("/language", data={"lang": "en", "csrf_token": c.token()}, headers=hdr)
        lang = [ck for ck in r.headers.getlist("Set-Cookie") if ck.startswith("horoof_lang=")][0]
        self.assertIn("Secure", lang); self.assertIn("HttpOnly", lang)


class FactoryFromEnvironment(Base):
    """The documented production entry point `horoof:create_app()` (no arguments) must take everything from HOROOF_* env."""
    def test_create_app_without_arguments_reads_the_environment_and_stays_in_the_temp_dir(self):
        import logging
        from logging.handlers import RotatingFileHandler
        tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
        env = {"HOROOF_INSTANCE_DIR": str(tmp / "instance"), "HOROOF_DB": str(tmp / "instance" / "prodlike.db"),
               "HOROOF_ARTIFACT_DIR": str(tmp / "artifacts"), "HOROOF_LOG_DIR": str(tmp / "logs"), "HOROOF_HTTPS": "1",
               "HOROOF_DATA_MODE": "auto", "HOROOF_SECRET_KEY": "prodlike-test-key"}
        for k in ("HOROOF_TRUSTED_PROXIES", "HOROOF_HSTS_SECONDS", "HOROOF_COVER_DIR", "HOROOF_MAIL_BACKEND"):
            os.environ.pop(k, None) if k not in env else None
        before = list(logging.getLogger().handlers)
        with mock.patch.dict(os.environ, env):
            (tmp / "instance").mkdir()
            app = create_app()
        try:
            self.assertEqual(Path(app.config["DATABASE"]).resolve(), (tmp / "instance" / "prodlike.db").resolve())
            self.assertTrue(Path(app.config["DATABASE"]).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
            self.assertEqual((app.config["TRUSTED_PROXIES"], app.config["SESSION_COOKIE_SECURE"], app.config["HSTS_SECONDS"]), (0, True, 15552000))
            self.assertEqual(app.config["MAIL_BACKEND"], "disabled")
            c = app.test_client()
            r = c.get("/about", headers={"X-Forwarded-Proto": "https"})            # forged: no trusted proxy, so no HSTS
            self.assertIsNone(r.headers.get("Strict-Transport-Security"))
            self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
            self.assertTrue((tmp / "logs" / "horoof.log").exists())
        finally:
            for h in list(logging.getLogger().handlers):
                if h not in before and isinstance(h, RotatingFileHandler):
                    logging.getLogger().removeHandler(h); h.close()


class ThrottleMemory(unittest.TestCase):
    def test_expired_keys_are_dropped(self):
        t = LoginThrottle()
        with mock.patch("horoof.web.common.time.time", return_value=1000.0):
            t.fail("a", 60)
        with mock.patch("horoof.web.common.time.time", return_value=2000.0):
            self.assertEqual(t.locked("a", 5, 60), 0)
        self.assertNotIn("a", t._failures)

    def test_untouched_keys_are_swept_when_the_table_grows(self):
        t = LoginThrottle(); t.SWEEP_AT = 50
        with mock.patch("horoof.web.common.time.time", return_value=1000.0):
            for i in range(60):
                t.fail(f"k{i}", 60)
        with mock.patch("horoof.web.common.time.time", return_value=5000.0):
            t.fail("fresh", 60)
        self.assertEqual(list(t._failures), ["fresh"])

    def test_lock_semantics_are_unchanged(self):
        t = LoginThrottle()
        for _ in range(5):
            t.fail("x", 60)
        self.assertGreater(t.locked("x", 5, 60), 0); t.reset("x"); self.assertEqual(t.locked("x", 5, 60), 0)


if __name__ == "__main__":
    unittest.main()
