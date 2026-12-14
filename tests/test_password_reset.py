"""Password recovery. Isolation: every app is a Site (throw-away fixture DB copy in a temp dir, explicit temp paths);
the real database and its WAL/SHM are never opened; socket connects are blocked; mail goes to a temp outbox folder
(no mail is ever sent anywhere)."""
import hashlib
import logging
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from horoof import db
from horoof.services import mailer, recovery

from . import test_realdata as rd
from .test_accounts import PW, Site

PROJECT = Path(__file__).resolve().parent.parent
NEW_PW = "Br4ndNewPass!"
LINK_RE = re.compile(r"(https?://[^\s]+/reset/([A-Za-z0-9_\-]+))")


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def _refuse(*a, **k):
    raise AssertionError("network access attempted in a password-reset test")


class Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG); self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class ResetCase(unittest.TestCase):
    backend = "outbox"

    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        self.site = Site(); self.addCleanup(self.site.conn.close)
        path = Path(self.site.path).resolve()
        self.assertTrue(path.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertFalse(path.is_relative_to((PROJECT / "instance").resolve()))
        self.assertNotEqual(path.name, "horoof.db")
        self.outbox = Path(self.site.tmp) / "outbox"
        self.site.app.config.update(MAIL_BACKEND=self.backend, MAIL_OUTBOX=str(self.outbox), PUBLIC_BASE_URL="")
        self.uid = self.site.user("alice")
        self.c = self.site.client()
        self.logs = Collect(); logging.getLogger().addHandler(self.logs); self.addCleanup(logging.getLogger().removeHandler, self.logs)
        self._level = logging.getLogger().level; logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().setLevel, self._level)

    def mails(self):
        return sorted(self.outbox.glob("mail_*.txt")) if self.outbox.exists() else []

    def forgot(self, email="alice@example.com", client=None):
        return (client or self.c).post("/forgot", {"email": email})

    def last_token(self):
        text = self.mails()[-1].read_text(encoding="utf-8")
        return LINK_RE.search(text).group(2)

    def rows(self):
        return self.site.conn.execute("SELECT * FROM password_resets").fetchall()

    def follow(self, token, client=None):
        return (client or self.c).get(f"/reset/{token}")


class AvailabilityTests(ResetCase):
    backend = "disabled"

    def test_disabled_by_default_reports_unavailable_and_creates_nothing(self):
        r = self.c.get("/forgot"); self.assertEqual(r.status_code, 503)
        self.assertIn("غير مفعّلة", r.get_data(as_text=True))
        self.assertEqual(self.forgot().status_code, 503)
        self.assertEqual(self.rows(), []); self.assertEqual(self.mails(), [])

    def test_unregistered_backend_is_unavailable_and_login_page_links_to_forgot(self):
        self.site.app.config["MAIL_BACKEND"] = "smtp"          # nothing registered for it
        self.assertEqual(self.c.get("/forgot").status_code, 503)
        self.assertIn("/forgot", self.c.get("/login").get_data(as_text=True))

    def test_outbox_without_folder_is_unavailable(self):
        self.site.app.config.update(MAIL_BACKEND="outbox", MAIL_OUTBOX="")
        self.assertFalse(mailer.is_configured(self.site.app.config))
        self.assertEqual(self.c.get("/forgot").status_code, 503)


class RequestTests(ResetCase):
    def test_same_response_for_registered_unknown_and_invalid_free_mailbox(self):
        known = self.forgot("alice@example.com"); unknown = self.forgot("nobody@example.com")
        body = lambda r: re.sub(r'content="[^"]+"|value="[^"]+"', "", r.get_data(as_text=True))
        self.assertEqual((known.status_code, body(known)), (unknown.status_code, body(unknown)))
        self.assertEqual(known.status_code, 200)
        self.assertEqual(len(self.mails()), 1)               # only the registered mailbox got a message
        self.assertEqual(self.forgot("ALICE@Example.com").status_code, 200)       # case-insensitive match

    def test_malformed_address_is_rejected_without_lookup(self):
        self.assertEqual(self.forgot("not-an-email").status_code, 400); self.assertEqual(self.rows(), [])

    def test_username_is_not_accepted_as_identifier(self):
        self.forgot("alice"); self.assertEqual(self.mails(), [])

    def test_token_is_stored_only_as_hash_and_message_goes_to_the_registered_address(self):
        self.forgot(); token = self.last_token()
        row, = self.rows()
        self.assertEqual(row["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, " ".join(str(v) for v in tuple(row)))
        self.assertGreaterEqual(len(token), 43)                                      # 256 bits, url-safe base64
        self.assertEqual(row["expires_at"] - row["created_at"], 30 * 60)
        self.assertIsNone(row["used_at"])
        self.assertIn("To: alice@example.com", self.mails()[-1].read_text(encoding="utf-8"))

    def test_links_use_configured_public_url_not_the_host_header(self):
        self.site.app.config["PUBLIC_BASE_URL"] = "https://horoof.example/"
        evil = "http://evil.test"
        tok = re.search(r'name="csrf-token" content="([^"]+)"', self.c.c.get("/about", base_url=evil).get_data(as_text=True)).group(1)
        r = self.c.c.post("/forgot", data={"email": "alice@example.com", "csrf_token": tok}, base_url=evil)
        self.assertEqual(r.status_code, 200)
        self.assertIn("https://horoof.example/reset/", self.mails()[-1].read_text(encoding="utf-8"))
        self.assertNotIn("evil.test", self.mails()[-1].read_text(encoding="utf-8"))

    def test_new_request_invalidates_the_previous_link(self):
        self.forgot(); first = self.last_token(); self.forgot(); second = self.last_token()
        self.assertNotEqual(first, second); self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.follow(first).status_code, 400)
        self.assertEqual(self.follow(second).status_code, 302)

    def test_mail_failure_is_invisible_to_the_visitor_and_not_logged_with_details(self):
        def boom(*a, **k): raise OSError("smtp down for alice@example.com")
        with mock.patch.dict(mailer.BACKENDS, {"outbox": boom}):
            r = self.forgot()
        self.assertEqual(r.status_code, 200)
        self.assertFalse([l for l in self.logs.lines if "alice@example.com" in l])

    def test_request_rate_limit_per_address(self):
        codes = [self.forgot(f"x{i}@example.com").status_code for i in range(7)]
        self.assertEqual(codes[:5], [200] * 5); self.assertEqual(codes[5:], [429, 429])

    def test_per_mailbox_limit_is_silent(self):
        codes = [self.forgot().status_code for _ in range(4)]
        self.assertEqual(codes, [200, 200, 200, 200])                                # same answer, no hint of the limit
        self.assertEqual(len(self.mails()), 3)                                       # but the 4th message was not sent

    def test_logged_in_users_are_sent_to_their_profile(self):
        self.c.login("alice"); self.assertEqual(self.c.get("/forgot").status_code, 302)


class ResetFlowTests(ResetCase):
    def test_full_flow_changes_password_and_ends_all_sessions(self):
        other = self.site.client(); other.login("alice")
        self.assertEqual(other.get("/profile").status_code, 200)
        self.forgot(); token = self.last_token()
        r = self.follow(token)
        self.assertEqual(r.status_code, 302)
        self.assertNotIn(token, r.headers["Location"])                               # token leaves the address bar
        self.assertEqual(self.c.get("/reset").status_code, 200)
        r = self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW})
        self.assertEqual(r.status_code, 302); self.assertTrue(r.headers["Location"].endswith("/login"))
        self.assertEqual(self.site.client().login("alice", PW).status_code, 401)     # old password dead
        self.assertEqual(self.site.client().login("alice", NEW_PW).status_code, 302)
        self.assertEqual(other.get("/profile").status_code, 302)                     # the other session was ended
        self.assertEqual(self.rows(), [])

    def test_token_is_single_use(self):
        self.forgot(); token = self.last_token()
        self.follow(token); self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW})
        again = self.site.client()
        self.assertEqual(self.follow(token, again).status_code, 400)
        self.assertEqual(again.c.post("/reset", data={"password": "Another1pass", "password2": "Another1pass",
                                                      "csrf_token": again.token()}).status_code, 400)
        self.assertEqual(self.site.client().login("alice", NEW_PW).status_code, 302)

    def test_consume_is_atomic_second_claim_fails(self):
        self.forgot(); token = self.last_token()
        self.assertEqual(recovery.consume(self.site.conn, token, NEW_PW), self.uid)
        self.assertIsNone(recovery.consume(self.site.conn, token, "Hijack3dpass"))
        self.assertEqual(self.site.client().login("alice", NEW_PW).status_code, 302)

    def test_expired_token_is_rejected_everywhere(self):
        self.forgot(); token = self.last_token(); issued = self.rows()[0]["created_at"]
        self.follow(token)                                                           # valid now, token parked in the session
        late = issued + 30 * 60 + 1
        with mock.patch("horoof.services.recovery.time.time", return_value=late):
            self.assertEqual(self.follow(token, self.site.client()).status_code, 400)
            self.assertEqual(self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW}).status_code, 400)
        self.assertEqual(self.site.client().login("alice", PW).status_code, 302)     # password unchanged
        with mock.patch("horoof.services.recovery.time.time", return_value=issued + 30 * 60 - 1):
            self.assertEqual(self.follow(token, self.site.client()).status_code, 302)

    def test_wrong_garbage_and_oversized_tokens(self):
        self.forgot(); token = self.last_token()
        for bad in ("nope", token[:-1] + ("A" if token[-1] != "A" else "B"), "A" * 500, "%00"):
            self.assertEqual(self.follow(bad).status_code, 400, bad)
        self.assertEqual(self.c.get("/reset").status_code, 400)                      # no token in the session
        self.assertEqual(self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW}).status_code, 400)
        self.assertEqual(self.site.client().login("alice", PW).status_code, 302)

    def test_bad_link_attempts_are_rate_limited(self):
        codes = [self.follow(f"bad{i}").status_code for i in range(12)]
        self.assertEqual(codes[:10], [400] * 10); self.assertEqual(codes[10:], [429, 429])
        self.forgot()                                                                 # a genuine link is also refused while locked
        self.assertEqual(self.follow(self.last_token()).status_code, 429)

    def test_weak_or_mismatched_password_keeps_the_link_usable(self):
        self.forgot(); token = self.last_token(); self.follow(token)
        for pw, pw2 in (("short1", "short1"), ("onlyletters", "onlyletters"), ("alice12345", "alice12345"), (NEW_PW, "different1")):
            self.assertEqual(self.c.post("/reset", {"password": pw, "password2": pw2}).status_code, 400, pw)
        self.assertEqual(self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW}).status_code, 302)

    def test_changing_password_while_signed_in_revokes_pending_links(self):
        self.forgot(); token = self.last_token()
        self.c.login("alice")
        self.c.post("/profile/password", {"current_password": PW, "new_password": NEW_PW, "new_password2": NEW_PW})
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.follow(token, self.site.client()).status_code, 400)

    def test_csrf_is_enforced_on_the_new_forms(self):
        self.assertIn(self.c.c.post("/forgot", data={"email": "alice@example.com"}).status_code, (400, 403))
        self.forgot(); self.follow(self.last_token())
        self.assertIn(self.c.c.post("/reset", data={"password": NEW_PW, "password2": NEW_PW}).status_code, (400, 403))
        self.assertEqual(self.site.client().login("alice", PW).status_code, 302)

    def test_other_accounts_are_untouched(self):
        self.site.user("bob")
        self.forgot(); self.follow(self.last_token()); self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW})
        self.assertEqual(self.site.client().login("bob", PW).status_code, 302)

    def test_nothing_secret_reaches_the_logs(self):
        self.forgot(); token = self.last_token(); self.follow(token)
        self.c.post("/reset", {"password": NEW_PW, "password2": NEW_PW})
        joined = "\n".join(self.logs.lines)
        for secret in (token, NEW_PW, PW, "alice@example.com"):
            self.assertNotIn(secret, joined)

    def test_deleting_the_account_removes_its_tokens(self):
        self.forgot(); self.assertEqual(len(self.rows()), 1)
        self.site.conn.execute("DELETE FROM users WHERE id=?", (self.uid,)); self.site.conn.commit()
        self.assertEqual(self.rows(), [])


class MigrationTests(unittest.TestCase):
    def test_006_on_a_temp_db(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_mig6_")); self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.assertTrue((tmp / "m.db").resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        conn = db.connect(tmp / "m.db"); self.addCleanup(conn.close)
        self.assertIn("006_password_resets", db.migrate(conn)); self.assertEqual(db.migrate(conn), [])
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(password_resets)")}
        self.assertEqual(cols, {"id", "user_id", "token_hash", "created_at", "expires_at", "used_at"})
        fk, = conn.execute("PRAGMA foreign_key_list(password_resets)").fetchall()
        self.assertEqual((fk["table"], fk["on_delete"]), ("users", "CASCADE"))
        conn.execute("INSERT INTO users(id, username, email, password_hash, display_name) VALUES (1,'abc','a@b.co','x','A')")
        with self.assertRaises(Exception):
            conn.execute("INSERT INTO password_resets(user_id, token_hash, created_at, expires_at) VALUES (1,'short',0,1)")


if __name__ == "__main__":
    unittest.main()
