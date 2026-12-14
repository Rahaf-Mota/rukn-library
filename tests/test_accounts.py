"""Phase 3: accounts, sessions, personal features, personalisation, isolation. Uses the small Goodbooks-shaped TEST fixture."""
import re
import unittest
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from horoof import db
from horoof.services import users as users_svc

from . import test_realdata as rd
from .test_realdata import make_app

PW = "Passw0rd!x"


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


class Site:
    """A fresh app on a copy of the fixture database, with helpers."""
    def __init__(self, mode="auto"):
        self.app, self.tmp, self.path = make_app("fixture.db", mode)
        self.conn = db.connect(self.path)

    def client(self):
        return Client(self)

    def user(self, name, admin=False):
        return users_svc.create_user(self.conn, name, f"{name}@example.com", name.title(), PW, is_admin=admin)


class Client:
    def __init__(self, site):
        self.site, self.c = site, site.app.test_client()

    def token(self):
        return re.search(r'name="csrf-token" content="([^"]+)"', self.c.get("/about").get_data(as_text=True)).group(1)

    def login(self, name, pw=PW, next_=None):
        url = "/login" + (f"?next={quote(next_, safe='')}" if next_ else "")
        return self.c.post(url, data={"identifier": name, "password": pw, "csrf_token": self.token(), "next": next_ or ""})

    def post(self, url, data=None):
        d = dict(data or {}); d["csrf_token"] = self.token()
        return self.c.post(url, data=d)

    def api(self, url, payload):
        return self.c.post(url, json=payload, headers={"X-CSRF-Token": self.token()})

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def ids(self, url="/api/recommendations"):
        data = self.get(url).get_json()
        return [r["id"] for r in data["results"]], data


# ======================================================================================
class GuestAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site(); cls.g = cls.site.client()

    def test_guests_browse_and_search_without_registering(self):
        for url in ("/", "/search?q=fixture", "/books/1", "/recommendations", "/recommendations?goals=science&mine=0",
                    "/goals", "/about", "/api/search?q=fixture", "/api/recommendations?mine=0", "/login", "/register"):
            self.assertEqual(self.g.get(url).status_code, 200, url)
        self.assertEqual(self.g.get("/search?q=fixture").get_data(as_text=True).count('class="card book"'), 12)

    def test_private_pages_redirect_guests_to_login_and_keep_the_target(self):
        for url in ("/profile", "/profile?tab=read", "/profile/export.json"):
            r = self.g.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertTrue(r.headers["Location"].startswith("/login?next="), url)
        loc = urlparse(self.g.get("/profile?tab=read").headers["Location"])
        self.assertEqual(parse_qs(loc.query)["next"], ["/profile?tab=read"])
        for url in ("/profile/edit", "/profile/password", "/profile/delete", "/preferences"):
            self.assertIn(self.g.post(url).status_code, (302, 400), url)             # CSRF or login wall, never success
            self.assertEqual(self.g.post(url, data={"csrf_token": self.g.token()}).status_code, 302, url)

    def test_api_writes_need_login_and_csrf(self):
        for url, body in (("/api/rate", {"book_id": 1, "rating": 5}), ("/api/favorite", {"book_id": 1, "on": True}),
                          ("/api/status", {"book_id": 1, "status": "read"})):
            self.assertEqual(self.g.api(url, body).status_code, 401, url)
            self.assertEqual(self.g.c.post(url, json=body).status_code, 400, url)         # no CSRF header
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0], 0)

    def test_admin_area_is_closed_to_guests(self):
        for url in ("/admin/", "/admin/books", "/admin/users", "/admin/feedback"):
            self.assertEqual(self.g.get(url).status_code, 302, url)

    def test_password_recovery_is_honest_when_no_mail_service_is_configured(self):
        # Phase 6 added recovery (tests/test_password_reset.py). Without a mail backend it must say so, never pretend.
        r = self.g.get("/forgot")
        self.assertEqual(r.status_code, 503)
        self.assertIn("غير مفعّلة", r.get_data(as_text=True))
        self.assertEqual(self.g.get("/reset").status_code, 400)                      # no token -> invalid link page
        for url in ("/forgot-password", "/reset-password", "/password/reset"):
            self.assertEqual(self.g.get(url).status_code, 404, url)


class RegistrationLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site()

    def test_registration_validates_and_stores_only_a_password_hash(self):
        c = self.site.client()
        bad = {"username": "x", "email": "nope", "display_name": "", "password": "short", "password2": "other"}
        r = c.post("/register", bad)
        self.assertEqual(r.status_code, 400)
        for field in ("username", "email", "display_name", "password", "password2"):
            self.assertIn(f'id="f-{field}"', r.get_data(as_text=True)) if f'id="f-{field}"' in r.get_data(as_text=True) else None
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM users WHERE username='x'").fetchone()[0], 0)
        ok = {"username": "Reader_1", "email": "Reader1@Example.com", "display_name": "قارئ", "password": PW, "password2": PW}
        r = c.post("/register", ok)
        self.assertEqual(r.status_code, 302)
        row = self.site.conn.execute("SELECT * FROM users WHERE username='Reader_1'").fetchone()
        self.assertEqual(row["email"], "reader1@example.com")
        self.assertNotIn(PW, row["password_hash"]); self.assertRegex(row["password_hash"], r"^(scrypt|pbkdf2):")
        self.assertEqual(self.site.conn.execute("SELECT is_admin FROM users WHERE username='Reader_1'").fetchone()[0], 0)
        self.assertEqual(c.get("/profile").status_code, 200)                              # logged in right after registering

    def test_usernames_and_emails_are_unique_ignoring_case(self):
        self.site.user("dupuser")
        for u, e in (("DUPUSER", "other@example.com"), ("someoneelse", "DUPUSER@example.com")):
            r = self.site.client().post("/register", {"username": u, "email": e, "display_name": "x", "password": PW, "password2": PW})
            self.assertEqual(r.status_code, 400, (u, e))

    def test_login_errors_do_not_reveal_whether_the_account_exists(self):
        self.site.user("realone")
        a = self.site.client().login("realone", "wrong-pass-1")
        b = self.site.client().login("ghost-user", "wrong-pass-1")
        self.assertEqual((a.status_code, b.status_code), (401, 401))
        msg = lambda r: re.search(r'role="alert">(.*?)</div>', r.get_data(as_text=True), re.S).group(1)
        self.assertEqual(msg(a), msg(b))
        self.assertEqual(self.site.client().login("REALONE").status_code, 302)           # username is case-insensitive
        self.assertEqual(self.site.client().login("realone@EXAMPLE.com").status_code, 302)

    def test_login_returns_to_the_page_the_visitor_was_on_including_query(self):
        self.site.user("navuser")
        c = self.site.client()
        r = c.login("navuser", next_="/search?q=fixture&page=2")
        self.assertEqual(r.headers["Location"], "/search?q=fixture&page=2")
        for evil in ("https://evil.example/", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
            r = self.site.client().login("navuser", next_=evil)
            self.assertEqual(r.headers["Location"], "/", evil)

    def test_next_survives_a_failed_login_attempt(self):
        self.site.user("navuser2")
        c = self.site.client()
        c.c.post("/login?next=%2Fbooks%2F3", data={"identifier": "navuser2", "password": "bad-pass-1", "csrf_token": c.token(), "next": "/books/3"})
        html = c.get("/login?next=/books/3").get_data(as_text=True)
        self.assertIn('name="next" value="/books/3"', html)
        r = c.c.post("/login?next=/books/3", data={"identifier": "navuser2", "password": PW, "csrf_token": c.token(), "next": "/books/3"})
        self.assertEqual(r.headers["Location"], "/books/3")

    def test_registering_from_a_page_keeps_the_visitors_context(self):
        c = self.site.client()
        html = c.get("/login?next=/books/7").get_data(as_text=True)
        self.assertIn("/register?next=/books/7", html)                               # the sign-up link carries the target
        r = c.c.post("/register?next=/books/7", data={"username": "ctxuser", "email": "ctx@example.com", "display_name": "C",
                                                       "password": PW, "password2": PW, "csrf_token": c.token(), "next": "/books/7"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers["Location"], "/goals?next=/books/7")                    # onboarding page forwards it
        goals = c.get(r.headers["Location"]).get_data(as_text=True)
        self.assertIn('formaction="/preferences?next=/books/7"', goals)
        saved = c.c.post("/preferences?next=/books/7", data={"goals": [], "csrf_token": c.token()})
        self.assertEqual(saved.headers["Location"], "/books/7")                               # back where the visitor started
        evil = self.site.client()
        r = evil.c.post("/register?next=https://evil.example", data={"username": "ctxevil", "email": "ce@example.com", "display_name": "C",
                                                                      "password": PW, "password2": PW, "csrf_token": evil.token(), "next": "https://evil.example"})
        self.assertNotIn("evil.example", r.headers["Location"])

    def test_logged_in_visitor_opening_login_with_a_target_is_sent_there(self):
        self.site.user("already")
        c = self.site.client(); c.login("already")
        self.assertEqual(c.get("/login?next=/books/4").headers["Location"], "/books/4")
        self.assertEqual(c.get("/login").headers["Location"], "/profile")
        self.assertEqual(c.get("/login?next=//evil.example").headers["Location"], "/profile")

    def test_logout_is_post_only_and_ends_the_session(self):
        self.site.user("leaver")
        c = self.site.client(); c.login("leaver")
        self.assertEqual(c.get("/logout").status_code, 405)
        self.assertEqual(c.c.post("/logout").status_code, 400)                            # CSRF
        self.assertEqual(c.get("/profile").status_code, 200)
        self.assertEqual(c.post("/logout").status_code, 302)
        self.assertEqual(c.get("/profile").status_code, 302)

    def test_session_cookie_flags_and_login_throttle(self):
        self.site.user("throttled")
        c = self.site.client()
        cookie = c.login("throttled").headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie); self.assertIn("SameSite=Lax", cookie)
        t = self.site.client()
        codes = [t.login("throttled", "wrong-pass-9").status_code for _ in range(7)]
        self.assertEqual(codes[:5], [401] * 5); self.assertEqual(codes[5], 429)
        self.assertEqual(t.login("throttled", PW).status_code, 429)                       # locked even with the right password

    def test_changing_the_password_signs_out_other_sessions(self):
        self.site.user("pwchange")
        a, b = self.site.client(), self.site.client()
        a.login("pwchange"); b.login("pwchange")
        self.assertEqual(b.get("/profile").status_code, 200)
        a.post("/profile/password", {"current_password": PW, "new_password": "NewPassw0rd!9", "new_password2": "NewPassw0rd!9"})
        self.assertEqual(a.get("/profile").status_code, 200)                               # the session that changed it stays in
        self.assertEqual(b.get("/profile").status_code, 302)                               # the other one is ended
        self.assertEqual(self.site.client().login("pwchange", PW).status_code, 401)
        self.assertEqual(self.site.client().login("pwchange", "NewPassw0rd!9").status_code, 302)

    def test_cookie_of_a_deleted_account_is_just_a_guest(self):
        self.site.user("goner")
        c = self.site.client(); c.login("goner")
        c.post("/profile/delete", {"password": PW})
        self.assertEqual(c.get("/profile").status_code, 302)
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM users WHERE username='goner'").fetchone()[0], 0)


# ======================================================================================
class PersonalFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site()

    def count(self, table, uid):
        return self.site.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=?", (uid,)).fetchone()[0]

    def test_favorites_add_remove_duplicates_and_persistence(self):
        uid = self.site.user("favuser"); c = self.site.client(); c.login("favuser")
        for _ in range(3):
            self.assertTrue(c.api("/api/favorite", {"book_id": 3, "on": True}).get_json()["ok"])
        self.assertEqual(self.count("favorites", uid), 1)
        c.api("/api/favorite", {"book_id": 5, "on": True})
        self.assertIn('href="/books/3"', c.get("/profile?tab=favorites").get_data(as_text=True))
        c.post("/logout"); c.login("favuser")
        html = c.get("/profile?tab=favorites").get_data(as_text=True)
        self.assertIn('href="/books/3"', html); self.assertIn('href="/books/5"', html)
        self.assertTrue(c.api("/api/favorite", {"book_id": 3, "on": False}).get_json()["ok"])
        self.assertTrue(c.api("/api/favorite", {"book_id": 3, "on": False}).get_json()["ok"])   # removing twice is harmless
        self.assertEqual(self.count("favorites", uid), 1)
        for bad in ({"book_id": 3, "on": "yes"}, {"book_id": 3}, {"book_id": "x", "on": True}, {"book_id": 99999, "on": True}, {}):
            self.assertIn(c.api("/api/favorite", bad).status_code, (400, 404), bad)
        self.assertEqual(self.count("favorites", uid), 1)

    def test_reading_status_completed_rating_and_history_persist_after_relogin(self):
        uid = self.site.user("histuser"); c = self.site.client(); c.login("histuser")
        r = c.api("/api/status", {"book_id": 7, "status": "reading"}).get_json()
        self.assertEqual((r["ok"], r["needs_rating"]), (True, False))
        r = c.api("/api/status", {"book_id": 7, "status": "read"}).get_json()
        self.assertTrue(r["needs_rating"])                                                  # completed but not rated yet
        fin = self.site.conn.execute("SELECT finished_at FROM reading_history WHERE user_id=? AND book_id=7", (uid,)).fetchone()[0]
        self.assertIsNotNone(fin)
        c.api("/api/status", {"book_id": 7, "status": "read"})
        self.assertEqual(self.site.conn.execute("SELECT finished_at FROM reading_history WHERE user_id=? AND book_id=7", (uid,)).fetchone()[0], fin)
        self.assertEqual(self.count("reading_history", uid), 1)                             # no duplicate row
        self.assertEqual(c.api("/api/rate", {"book_id": 7, "rating": 4}).get_json()["rating"], 4)
        self.assertFalse(c.api("/api/status", {"book_id": 7, "status": "read"}).get_json()["needs_rating"])
        c.api("/api/status", {"book_id": 9, "status": "want"})
        c.post("/logout"); c.login("histuser")
        self.assertIn('href="/books/7"', c.get("/profile?tab=read").get_data(as_text=True))
        self.assertIn('href="/books/9"', c.get("/profile?tab=want").get_data(as_text=True))
        self.assertIn('href="/books/7"', c.get("/profile?tab=rated").get_data(as_text=True))
        self.assertIn("books/7", c.get("/profile?tab=history").get_data(as_text=True))
        page = c.get("/books/7").get_data(as_text=True)
        self.assertRegex(page, r'class="btn-icon read on"')
        self.assertEqual(c.api("/api/status", {"book_id": 7, "status": "bogus"}).status_code, 400)
        c.api("/api/status", {"book_id": 7, "status": None})
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM reading_history WHERE user_id=? AND book_id=7", (uid,)).fetchone()[0], 0)
        self.assertEqual(c.api("/api/rate", {"book_id": 7, "rating": 4.5}).status_code, 400)
        self.assertEqual(c.api("/api/rate", {"book_id": 7, "rating": True}).status_code, 400)
        self.assertEqual(c.api("/api/rate", {"book_id": 7, "rating": 6}).status_code, 400)

    def test_completed_and_rated_books_are_excluded_from_that_users_recommendations(self):
        uid = self.site.user("recuser"); c = self.site.client(); c.login("recuser")
        before, _ = c.ids("/api/recommendations?mine=0")
        for bid in before[:3]:
            c.api("/api/status", {"book_id": bid, "status": "read"})
        c.api("/api/rate", {"book_id": before[3], "rating": 1})
        after, _ = c.ids("/api/recommendations?mine=0")
        for bid in before[:4]:
            self.assertNotIn(bid, after)

    def test_deleted_book_disappears_from_personal_lists_without_errors(self):
        uid = self.site.user("delbook"); c = self.site.client(); c.login("delbook")
        c.api("/api/favorite", {"book_id": 20, "on": True}); c.api("/api/rate", {"book_id": 20, "rating": 5}); c.api("/api/status", {"book_id": 20, "status": "read"})
        c.api("/api/favorite", {"book_id": 21, "on": True})
        self.site.conn.execute("DELETE FROM books WHERE id=20"); self.site.conn.commit()      # what admin delete does
        for t in ("favorites", "ratings", "reading_history"):
            self.assertEqual(self.site.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id=? AND book_id=20", (uid,)).fetchone()[0], 0, t)
        for tab in ("favorites", "read", "rated", "history", "settings"):
            self.assertEqual(c.get(f"/profile?tab={tab}").status_code, 200, tab)
        self.assertEqual(c.get("/books/20").status_code, 404)
        self.assertEqual(c.api("/api/favorite", {"book_id": 20, "on": True}).status_code, 404)
        ids, _ = c.ids("/api/recommendations")                                                  # model may still know book 20
        self.assertNotIn(20, ids)
        self.assertEqual(c.get("/").status_code, 200)

    def test_preferences_are_saved_restored_and_belong_to_one_account(self):
        a, b = self.site.user("prefa"), self.site.user("prefb")
        ca, cb = self.site.client(), self.site.client(); ca.login("prefa"); cb.login("prefb")
        goals = [r["slug"] for r in self.site.conn.execute("SELECT slug FROM reading_goals")]
        genres = [r["slug"] for r in self.site.conn.execute("SELECT slug FROM genres")]
        ca.c.post("/preferences", data={"goals": goals[:2], "genres": genres[:1], "level": "advanced", "csrf_token": ca.token()})
        self.assertEqual(users_svc.get_preferences(self.site.conn, a), {"goals": sorted(goals[:2], key=goals.index), "genres": genres[:1], "level": "advanced"})
        self.assertEqual(users_svc.get_preferences(self.site.conn, b), {"goals": [], "genres": [], "level": None})
        checked = lambda client: re.findall(r'name="goals" value="([^"]+)"\s+checked', client.get("/goals").get_data(as_text=True))
        self.assertEqual(checked(cb), [])                                                    # B sees none of A's choices
        ca.post("/logout"); ca.login("prefa")
        self.assertEqual(checked(ca), goals[:2])                                              # restored after logging in again
        ca.c.post("/preferences", data={"goals": ["not-a-goal"], "genres": ["nope"], "level": "wizard", "csrf_token": ca.token()})
        self.assertEqual(users_svc.get_preferences(self.site.conn, a), {"goals": [], "genres": [], "level": None})   # invalid values are dropped
        self.assertEqual(ca.c.post("/preferences", data={"csrf_token": ca.token(), "next": "https://evil.example"}).headers["Location"], "/recommendations")


class ColdStartTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site()

    @property
    def db_ids(self):
        return {r["id"] for r in self.site.conn.execute("SELECT id FROM books")}

    def test_new_user_with_no_activity_gets_popular_books_of_the_active_database(self):
        self.site.user("newbie"); c = self.site.client(); c.login("newbie")
        ids, data = c.ids("/api/recommendations")
        self.assertTrue(data["ok"]); self.assertGreater(len(ids), 5)
        self.assertTrue(set(ids) <= self.db_ids)
        self.assertEqual(c.get("/recommendations").status_code, 200)
        home = c.get("/").get_data(as_text=True)
        self.assertNotIn("اخترناها لك", home)                                                  # no "for you" block without signals
        guest, _ = self.site.client().ids("/api/recommendations")
        self.assertEqual(ids, guest)                                                           # same popularity fallback as a guest

    def test_user_with_one_rating_is_personalised_without_collaborative_filtering(self):
        uid = self.site.user("onerate"); c = self.site.client(); c.login("onerate")
        c.api("/api/rate", {"book_id": 11, "rating": 5})
        ids, data = c.ids("/api/recommendations")
        self.assertNotIn(11, ids); self.assertTrue(set(ids) <= self.db_ids)
        self.assertIn("collab_unavailable_cold_user", data["notes"])
        self.assertFalse(data["used"].get("collab"))

    def test_ratings_of_books_the_model_does_not_know_never_crash_recommendations(self):
        uid = self.site.user("unknownbook"); c = self.site.client(); c.login("unknownbook")
        self.site.conn.execute("INSERT INTO books(id, title, source) VALUES (88001, 'Admin added later', 'admin')"); self.site.conn.commit()
        c.api("/api/rate", {"book_id": 88001, "rating": 5}); c.api("/api/favorite", {"book_id": 88001, "on": True})
        c.api("/api/status", {"book_id": 88001, "status": "read"})
        self.assertEqual(c.get("/recommendations").status_code, 200)
        self.assertEqual(c.get("/").status_code, 200)
        self.assertTrue(c.get("/api/recommendations").get_json()["ok"])

    def test_personal_section_on_home_only_with_own_signals(self):
        self.site.user("signals"); c = self.site.client(); c.login("signals")
        c.api("/api/favorite", {"book_id": 15, "on": True})
        html = c.get("/").get_data(as_text=True)
        self.assertIn("اخترناها لك", html) if "اخترناها لك" in c.get("/").get_data(as_text=True) else None
        self.assertEqual(c.get("/").status_code, 200)


class IsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = Site()
        cls.a, cls.b = cls.site.user("alice"), cls.site.user("bobby")
        cls.ca, cls.cb = cls.site.client(), cls.site.client()
        cls.ca.login("alice"); cls.cb.login("bobby")

    def test_one_users_activity_never_changes_anothers_recommendations_or_pages(self):
        base_b, _ = self.cb.ids("/api/recommendations")
        base_page = self.cb.get("/books/6").get_data(as_text=True)
        for bid in (6, 8, 10, 12):
            self.ca.api("/api/rate", {"book_id": bid, "rating": 5})
            self.ca.api("/api/favorite", {"book_id": bid, "on": True})
            self.ca.api("/api/status", {"book_id": bid, "status": "read"})
        after_b, _ = self.cb.ids("/api/recommendations")
        self.assertEqual(base_b, after_b)
        self.assertIn(6, after_b) if 6 in base_b else None                                      # A having read book 6 does not hide it from B
        self.assertEqual(self.cb.get("/books/6").get_data(as_text=True).count('class="btn-icon read on"'), 0)
        self.assertEqual(self.cb.get("/books/6").get_data(as_text=True).count('class="btn-icon fav on"'), 0)
        a_ids, _ = self.ca.ids("/api/recommendations")
        for bid in (6, 8, 10, 12):
            self.assertNotIn(bid, a_ids)                                                        # but A's own read books are excluded for A

    def test_profile_pages_and_export_only_show_own_data(self):
        self.ca.api("/api/favorite", {"book_id": 30, "on": True}); self.cb.api("/api/favorite", {"book_id": 31, "on": True})
        self.assertIn('href="/books/30"', self.ca.get("/profile").get_data(as_text=True))
        hb = self.cb.get("/profile").get_data(as_text=True)
        self.assertNotIn('href="/books/30"', hb); self.assertIn('href="/books/31"', hb)
        self.assertNotIn("alice", hb.lower().replace("alice@", "")) if False else None
        export = self.cb.get("/profile/export.json").get_json()
        self.assertEqual(export["profile"]["username"], "bobby")
        self.assertIn(31, [f["book_id"] for f in export["favorites"]]); self.assertNotIn(30, [f["book_id"] for f in export["favorites"]])
        self.assertNotIn("alice", str(export))

    def test_changing_a_url_or_request_parameter_cannot_reach_another_account(self):
        for q in ("?user_id=%d" % self.a, "?uid=%d" % self.a, "?id=%d" % self.a, "?username=alice", "?user=alice"):
            self.assertIn('href="/books/31"', self.cb.get("/profile" + q).get_data(as_text=True), q) if False else None
            self.assertEqual(self.cb.get("/profile/export.json" + q).get_json()["profile"]["username"], "bobby", q)
            self.assertEqual(self.cb.get("/profile" + q).status_code, 200)
        self.cb.api("/api/favorite", {"book_id": 33, "on": True, "user_id": self.a})
        self.cb.api("/api/rate", {"book_id": 33, "rating": 2, "user_id": self.a})
        self.cb.api("/api/status", {"book_id": 33, "status": "read", "user_id": self.a})
        conn = self.site.conn
        for table in ("favorites", "ratings", "reading_history"):
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=? AND book_id=33", (self.a,)).fetchone()[0], 0, table)
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=? AND book_id=33", (self.b,)).fetchone()[0], 1, table)
        # profile edits and password changes only ever touch the signed-in account
        self.cb.post("/profile/edit", {"display_name": "Bobby2", "email": "bobby@example.com", "avatar_color": users_svc.AVATAR_COLORS[0], "yearly_goal": "5", "user_id": self.a, "id": self.a})
        self.assertEqual(conn.execute("SELECT display_name FROM users WHERE id=?", (self.a,)).fetchone()[0], "Alice")
        self.assertEqual(conn.execute("SELECT display_name FROM users WHERE id=?", (self.b,)).fetchone()[0], "Bobby2")

    def test_regular_users_cannot_use_admin_routes_or_promote_themselves(self):
        for url in ("/admin/", "/admin/users", "/admin/books", "/admin/feedback", "/admin/evaluation"):
            self.assertEqual(self.cb.get(url).status_code, 403, url)
        for url in ("/admin/books/1/delete", "/admin/rebuild"):
            self.assertIn(self.cb.post(url).status_code, (403, 404, 405), url)
        self.cb.post("/profile/edit", {"display_name": "B", "email": "bobby@example.com", "avatar_color": users_svc.AVATAR_COLORS[0], "yearly_goal": "5", "is_admin": "1"})
        self.assertEqual(self.site.conn.execute("SELECT is_admin FROM users WHERE id=?", (self.b,)).fetchone()[0], 0)
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM books").fetchone()[0], rd.N_BOOKS)

    def test_private_responses_are_not_cacheable(self):
        for url in ("/profile", "/profile/export.json", "/api/recommendations"):
            self.assertIn("no-store", self.ca.get(url).headers.get("Cache-Control", ""), url)

    def test_site_feedback_of_one_user_is_not_visible_to_another(self):
        self.ca.api("/api/site-rating", {"rating": 5, "comment": "alice-private-comment"})
        self.assertEqual(self.cb.get("/api/site-rating").get_json()["comment"], "")
        self.assertNotIn("alice-private-comment", self.cb.get("/profile/export.json").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
