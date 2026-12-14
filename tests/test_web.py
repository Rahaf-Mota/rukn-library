import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from horoof import create_app, db
from horoof.services import users as users_svc
from horoof.services.ingest import ingest_dataset
from horoof.web import common

from .helpers import SAMPLE_DIR

_ROOT = {}


def setUpModule():
    tmp = Path(tempfile.mkdtemp(prefix="horoof_web_"))
    _ROOT["tmp"] = tmp
    conn = db.connect(tmp / "base.db")
    db.migrate(conn)
    ingest_dataset(conn, SAMPLE_DIR)
    conn.close()


def tearDownModule():
    shutil.rmtree(_ROOT["tmp"], ignore_errors=True)


class WebCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(dir=_ROOT["tmp"]))
        shutil.copy(_ROOT["tmp"] / "base.db", tmp / "t.db")
        self.app = create_app({"DATABASE": str(tmp / "t.db"), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / "art"),
                               "LOG_DIR": str(tmp / "log"), "TESTING": True, "SECRET_KEY": "test-secret"})
        self.client = self.app.test_client()
        common.throttle._failures.clear()
        self.conn = db.connect(tmp / "t.db")

    def tearDown(self):
        self.conn.close()

    # helpers
    def token(self, client=None, url="/about"):
        html = (client or self.client).get(url).get_data(as_text=True)
        return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)

    def post(self, url, data=None, client=None, **kw):
        c = client or self.client
        data = dict(data or {}, csrf_token=self.token(c))
        return c.post(url, data=data, **kw)

    def api(self, url, payload, client=None):
        c = client or self.client
        return c.post(url, json=payload, headers={"X-CSRF-Token": self.token(c)})

    def register(self, username="amal", email="amal@example.com", password="Passw0rd!x", display="أمل", client=None):
        return self.post("/register", {"username": username, "email": email, "display_name": display,
                                       "password": password, "password2": password}, client=client)

    def make_admin(self, username="boss", password="Adm1nPass!x"):
        uid = users_svc.create_user(self.conn, username, f"{username}@example.com", username, password, is_admin=True)
        c = self.app.test_client()
        self.post("/login", {"identifier": username, "password": password}, client=c)
        return c, uid

    def book(self, title="Dune"):
        return self.conn.execute("SELECT id FROM books WHERE title=?", (title,)).fetchone()["id"]


class PublicPageTests(WebCase):
    def test_pages_render(self):
        for url in ("/", "/goals", "/recommendations", "/recommendations?goals=science&mine=0", "/search",
                    "/search?q=dune", f"/books/{self.book()}", "/about", "/login", "/register"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertIn('dir="rtl"', r.get_data(as_text=True))

    def test_404_and_sample_banner(self):
        self.assertEqual(self.client.get("/books/999999").status_code, 404)
        self.assertEqual(self.client.get("/nope").status_code, 404)
        self.assertIn("اصطناعية", self.client.get("/").get_data(as_text=True))

    def test_security_headers(self):
        r = self.client.get("/")
        self.assertIn("script-src 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    def test_no_inline_script_or_style(self):
        html = self.client.get(f"/recommendations?goals=science&mine=0").get_data(as_text=True)
        self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)")
        self.assertNotRegex(html, r"\sstyle=")

    def test_goal_recommendations_for_guest_have_arabic_reasons(self):
        html = self.client.get("/recommendations?goals=science&mine=0").get_data(as_text=True)
        self.assertIn("يناسب هدفك", html)
        r = self.client.get("/api/recommendations?goals=history&mine=0").get_json()
        self.assertTrue(r["ok"] and r["results"])
        self.assertTrue(all(x["reasons"] for x in r["results"]))

    def test_search_handles_hostile_input(self):
        for q in ("' OR 1=1 --", "%", "_", "\\", "<script>alert(1)</script>", "a" * 500):
            r = self.client.get("/search", query_string={"q": q})
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("<script>alert(1)</script>", r.get_data(as_text=True))
        all_n = self.client.get("/api/search?q=the").get_json()["total"]
        self.assertEqual(self.client.get("/api/search", query_string={"q": "%"}).get_json()["total"], 0)
        self.assertGreaterEqual(all_n, 0)

    def test_search_finds_arabic_and_english(self):
        self.assertGreater(self.client.get("/api/search?q=dune").get_json()["total"], 0)
        ar = self.conn.execute("SELECT title FROM books WHERE language_code LIKE 'ar%' LIMIT 1").fetchone()
        self.assertGreater(self.client.get("/api/search", query_string={"q": ar["title"].split()[0]}).get_json()["total"], 0)

    def test_bad_filters_are_ignored_not_crash(self):
        r = self.client.get("/recommendations?goals=bogus&genres=x&level=y&fgenre=z&min_rating=abc&sort=zzz&mine=0")
        self.assertEqual(r.status_code, 200)


class AuthTests(WebCase):
    def test_register_success_hashes_password_and_logs_in(self):
        r = self.register()
        self.assertEqual(r.status_code, 302)
        row = self.conn.execute("SELECT * FROM users WHERE username='amal'").fetchone()
        self.assertNotIn("Passw0rd", row["password_hash"])
        self.assertTrue(row["password_hash"].startswith(("scrypt:", "pbkdf2:")))
        self.assertEqual(self.client.get("/profile").status_code, 200)

    def test_register_validation(self):
        cases = [
            dict(username="a", errors="username"), dict(email="bad", errors="email"),
            dict(password="short1", errors="password"), dict(password="onlyletters", errors="password"),
            dict(password="12345678", errors="password"), dict(display="", errors="display_name"),
        ]
        for case in cases:
            kwargs = {k: v for k, v in case.items() if k != "errors"}
            r = self.register(**kwargs)
            self.assertEqual(r.status_code, 400, case)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"], 0)

    def test_password_mismatch_and_duplicates(self):
        r = self.post("/register", {"username": "amal", "email": "a@example.com", "display_name": "x",
                                    "password": "Passw0rd!x", "password2": "different1"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.register().status_code, 302)
        other = self.app.test_client()
        self.assertEqual(self.register(client=other).status_code, 400)                       # same username
        self.assertEqual(self.register(username="amal2", client=other).status_code, 400)      # same email
        self.assertEqual(self.register(username="AMAL", email="z@example.com", client=other).status_code, 400)  # nocase

    def test_csrf_required(self):
        self.assertEqual(self.client.post("/login", data={"identifier": "x", "password": "y"}).status_code, 400)
        self.assertEqual(self.client.post("/api/favorite", json={"book_id": 1, "on": True}).status_code, 400)
        self.assertEqual(self.client.post("/logout").status_code, 400)

    def test_login_logout(self):
        self.register()
        c = self.app.test_client()
        bad = self.post("/login", {"identifier": "amal", "password": "wrong"}, client=c)
        self.assertEqual(bad.status_code, 401)
        ghost = self.post("/login", {"identifier": "nobody", "password": "wrong"}, client=c)
        self.assertEqual(ghost.status_code, 401)
        msg = lambda r: re.search(r'class="flash error"[^>]*>([^<]+)<', r.get_data(as_text=True)).group(1)
        self.assertEqual(msg(bad), msg(ghost), "must not reveal whether the account exists")
        ok = self.post("/login", {"identifier": "amal@example.com", "password": "Passw0rd!x"}, client=c)
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(c.get("/profile").status_code, 200)
        self.post("/logout", client=c)
        self.assertEqual(c.get("/profile").status_code, 302)

    def test_login_throttle(self):
        self.register()
        c = self.app.test_client()
        for _ in range(5):
            self.assertEqual(self.post("/login", {"identifier": "amal", "password": "bad"}, client=c).status_code, 401)
        self.assertEqual(self.post("/login", {"identifier": "amal", "password": "Passw0rd!x"}, client=c).status_code, 429)

    def test_open_redirect_blocked(self):
        self.register()
        for target in ("//evil.com", "https://evil.com", "/\\evil.com", "javascript:alert(1)"):
            c = self.app.test_client()
            r = self.post(f"/login?next={target}", {"identifier": "amal", "password": "Passw0rd!x"}, client=c)
            self.assertEqual(r.status_code, 302)
            self.assertNotIn("evil", r.headers["Location"])
        c = self.app.test_client()
        r = self.post("/login?next=/search", {"identifier": "amal", "password": "Passw0rd!x"}, client=c)
        self.assertTrue(r.headers["Location"].endswith("/search"))

    def test_session_cookie_flags(self):
        r = self.register()
        cookie = r.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)


class AuthorizationTests(WebCase):
    def test_guest_redirected_or_401(self):
        self.assertEqual(self.client.get("/profile").status_code, 302)
        self.assertIn("/login", self.client.get("/profile").headers["Location"])
        for url, payload in (("/api/rate", {"book_id": 1, "rating": 5}), ("/api/favorite", {"book_id": 1, "on": True}),
                             ("/api/status", {"book_id": 1, "status": "read"})):
            self.assertEqual(self.api(url, payload).status_code, 401)
        self.assertEqual(self.client.get("/profile/export.json").status_code, 302)

    def test_admin_area_only_for_admins(self):
        for url in ("/admin/", "/admin/books", "/admin/goals", "/admin/users", "/admin/evaluation", "/admin/books/new"):
            self.assertEqual(self.client.get(url).status_code, 302, url)       # guest -> login
        self.register()
        for url in ("/admin/", "/admin/books", "/admin/goals", "/admin/users", "/admin/evaluation", "/admin/books/new"):
            self.assertEqual(self.client.get(url).status_code, 403, url)       # reader
        self.assertEqual(self.post("/admin/model/rebuild").status_code, 403)
        self.assertEqual(self.post("/admin/users/1/admin").status_code, 403)
        admin, _ = self.make_admin()
        for url in ("/admin/", "/admin/books", "/admin/goals", "/admin/users", "/admin/evaluation", "/admin/books/new"):
            self.assertEqual(admin.get(url).status_code, 200, url)

    def test_user_data_is_isolated(self):
        self.register(username="amal", email="amal@example.com")
        self.api("/api/rate", {"book_id": self.book(), "rating": 5})
        other = self.app.test_client()
        self.register(username="omar", email="omar@example.com", display="عمر", client=other)
        exp = other.get("/profile/export.json").get_json()
        self.assertEqual(exp["ratings"], [])
        self.assertEqual(exp["profile"]["username"], "omar")
        self.assertEqual(self.api("/api/rate", {"book_id": self.book(), "rating": 1}, client=other).status_code, 200)
        mine = self.client.get("/profile/export.json").get_json()
        self.assertEqual(mine["ratings"][0]["rating"], 5)

    def test_admin_cannot_demote_self(self):
        admin, uid = self.make_admin()
        r = self.post(f"/admin/users/{uid}/admin", client=admin)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0], 1)


class ApiTests(WebCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.dune = self.book()

    def rating_in_db(self):
        r = self.conn.execute("SELECT rating FROM ratings WHERE book_id=?", (self.dune,)).fetchall()
        return [x["rating"] for x in r]

    def test_rate_upsert_and_clear(self):
        self.assertEqual(self.api("/api/rate", {"book_id": self.dune, "rating": 4}).get_json()["rating"], 4)
        self.assertEqual(self.api("/api/rate", {"book_id": self.dune, "rating": 2}).status_code, 200)
        self.assertEqual(self.rating_in_db(), [2])
        self.assertEqual(self.api("/api/rate", {"book_id": self.dune, "rating": None}).status_code, 200)
        self.assertEqual(self.rating_in_db(), [])

    def test_rate_validation(self):
        for bad in (6, -1, 3.5, "5", True, [], {}):
            r = self.api("/api/rate", {"book_id": self.dune, "rating": bad})
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.api("/api/rate", {"book_id": 99999999, "rating": 5}).status_code, 404)
        self.assertEqual(self.api("/api/rate", {"book_id": "abc", "rating": 5}).status_code, 400)
        self.assertEqual(self.api("/api/rate", {"rating": 5}).status_code, 400)
        r = self.client.post("/api/rate", data="not json", headers={"X-CSRF-Token": self.token(), "Content-Type": "application/json"})
        self.assertEqual(r.status_code, 400)  # unparsable body -> no book_id -> invalid
        self.assertEqual(self.rating_in_db(), [])

    def test_favorite_toggle_and_validation(self):
        self.assertTrue(self.api("/api/favorite", {"book_id": self.dune, "on": True}).get_json()["favorite"])
        self.api("/api/favorite", {"book_id": self.dune, "on": True})  # idempotent
        n = lambda: self.conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
        self.assertEqual(n(), 1)
        self.assertEqual(self.api("/api/favorite", {"book_id": self.dune, "on": "yes"}).status_code, 400)
        self.api("/api/favorite", {"book_id": self.dune, "on": False})
        self.assertEqual(n(), 0)

    def test_status_flow_and_read_excludes_from_results(self):
        self.assertEqual(self.api("/api/status", {"book_id": self.dune, "status": "bogus"}).status_code, 400)
        self.assertEqual(self.api("/api/status", {"book_id": self.dune, "status": "read"}).status_code, 200)
        row = self.conn.execute("SELECT status, finished_at FROM reading_history").fetchone()
        self.assertEqual(row["status"], "read")
        self.assertIsNotNone(row["finished_at"])
        res = self.client.get("/api/recommendations?goals=adventure&mine=0").get_json()
        self.assertNotIn(self.dune, [x["id"] for x in res["results"]])
        self.api("/api/status", {"book_id": self.dune, "status": "reading"})
        self.assertIsNone(self.conn.execute("SELECT finished_at FROM reading_history").fetchone()[0])
        self.api("/api/status", {"book_id": self.dune, "status": None})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reading_history").fetchone()[0], 0)

    def test_ratings_change_recommendations(self):
        before = self.client.get("/api/recommendations").get_json()
        self.assertIn("no_history", before["notes"])
        for t in ("Dune", "Foundation", "The Martian"):
            self.api("/api/rate", {"book_id": self.book(t), "rating": 5})
        after = self.client.get("/api/recommendations").get_json()
        self.assertNotIn("no_history", after["notes"])
        self.assertTrue(after["used"]["content"] and after["used"]["collab"])
        rated = {self.book(t) for t in ("Dune", "Foundation", "The Martian")}
        self.assertFalse(rated & {x["id"] for x in after["results"]})

    def test_preferences_saved_and_used(self):
        r = self.post("/preferences", {"goals": ["science", "history"], "genres": ["science"], "level": "advanced"})
        self.assertEqual(r.status_code, 302)
        prefs = users_svc.get_preferences(self.conn, 1)
        self.assertEqual((prefs["goals"], prefs["genres"], prefs["level"]), (["science", "history"], ["science"], "advanced"))
        res = self.client.get("/api/recommendations").get_json()
        self.assertEqual(set(res["params"]["goals"]), {"science", "history"})
        self.post("/preferences", {"goals": ["bogus"], "level": "nonsense"})
        self.assertEqual(users_svc.get_preferences(self.conn, 1), {"goals": [], "genres": [], "level": None})


class ProfileTests(WebCase):
    def setUp(self):
        super().setUp()
        self.register(display="<b>أمل</b>")

    def test_profile_page_shows_all_information_and_escapes_html(self):
        self.api("/api/rate", {"book_id": self.book(), "rating": 5})
        self.api("/api/favorite", {"book_id": self.book(), "on": True})
        self.api("/api/status", {"book_id": self.book(), "status": "read"})
        html = self.client.get("/profile").get_data(as_text=True)
        for needle in ("amal@example.com", "@amal", "عضو منذ", "هدف", "تفضيلاتي"):
            self.assertIn(needle, html)
        self.assertNotIn("<b>أمل</b>", html)
        self.assertIn("&lt;b&gt;", html)
        for tab in ("favorites", "read", "reading", "want", "rated", "history", "settings"):
            r = self.client.get(f"/profile?tab={tab}")
            self.assertEqual(r.status_code, 200, tab)
        self.assertIn("Dune", self.client.get("/profile?tab=rated").get_data(as_text=True))
        self.assertIn("Dune", self.client.get("/profile?tab=history").get_data(as_text=True))

    def test_stats(self):
        self.api("/api/rate", {"book_id": self.book(), "rating": 4})
        self.api("/api/rate", {"book_id": self.book("Foundation"), "rating": 2})
        self.api("/api/status", {"book_id": self.book(), "status": "read"})
        s = users_svc.profile_stats(self.conn, 1)
        self.assertEqual((s["ratings"], s["avg_given"], s["read"], s["read_this_year"]), (2, 3.0, 1, 1))

    def test_edit_profile(self):
        r = self.post("/profile/edit", {"display_name": "أمل علي", "email": "new@example.com", "city": "كفر الشيخ",
                                        "bio": "أحب الروايات", "yearly_goal": "24", "avatar_color": users_svc.AVATAR_COLORS[3]})
        self.assertEqual(r.status_code, 302)
        row = self.conn.execute("SELECT * FROM users WHERE id=1").fetchone()
        self.assertEqual((row["display_name"], row["email"], row["city"], row["yearly_goal"]),
                         ("أمل علي", "new@example.com", "كفر الشيخ", 24))
        base = {"display_name": "x", "email": "ok@example.com", "city": "", "bio": "", "yearly_goal": "12",
                "avatar_color": users_svc.AVATAR_COLORS[0]}
        for bad in ({"email": "nope"}, {"display_name": ""}, {"yearly_goal": "-5"}, {"yearly_goal": "abc"},
                    {"avatar_color": "#000000"}, {"bio": "x" * 401}):
            self.assertEqual(self.post("/profile/edit", {**base, **bad}).status_code, 400, bad)

    def test_edit_cannot_steal_other_email(self):
        other = self.app.test_client()
        self.register(username="omar", email="omar@example.com", display="عمر", client=other)
        r = self.post("/profile/edit", {"display_name": "x", "email": "omar@example.com", "yearly_goal": "12",
                                        "avatar_color": users_svc.AVATAR_COLORS[0]})
        self.assertEqual(r.status_code, 400)

    def test_change_password(self):
        self.post("/profile/password", {"current_password": "bad", "new_password": "NewPassw0rd", "new_password2": "NewPassw0rd"})
        c = self.app.test_client()
        self.assertEqual(self.post("/login", {"identifier": "amal", "password": "NewPassw0rd"}, client=c).status_code, 401)
        self.post("/profile/password", {"current_password": "Passw0rd!x", "new_password": "NewPassw0rd", "new_password2": "NewPassw0rd"})
        self.assertEqual(self.post("/login", {"identifier": "amal", "password": "NewPassw0rd"}, client=c).status_code, 302)
        self.post("/profile/password", {"current_password": "NewPassw0rd", "new_password": "weak", "new_password2": "weak"})
        self.assertEqual(self.post("/login", {"identifier": "amal", "password": "weak"}, client=self.app.test_client()).status_code, 401)

    def test_export_and_delete_account(self):
        self.api("/api/rate", {"book_id": self.book(), "rating": 5})
        exp = self.client.get("/profile/export.json")
        self.assertIn("attachment", exp.headers["Content-Disposition"])
        self.assertNotIn("password_hash", exp.get_data(as_text=True))
        self.post("/profile/delete", {"password": "wrong"})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        r = self.post("/profile/delete", {"password": "Passw0rd!x"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0], 0)   # cascade
        self.assertEqual(self.client.get("/profile").status_code, 302)


class AdminTests(WebCase):
    def setUp(self):
        super().setUp()
        self.admin, self.admin_id = self.make_admin()

    def test_dashboard_has_no_fake_evaluation(self):
        html = self.admin.get("/admin/").get_data(as_text=True)
        self.assertIn("لم يُشغَّل تقييم بعد", html)
        self.assertIn("اصطناعية", html)

    def test_add_edit_delete_book_and_model_follows(self):
        form = {"title": "كتاب الاختبار الجديد", "authors": "مؤلف تجريبي", "description": "رواية عن الصحراء والمغامرة",
                "language_code": "ara", "year": "2020", "reading_level": "beginner", "tags": "adventure, desert",
                "genres": ["fiction"], "goal_adventure": "0.9"}
        r = self.post("/admin/books/new", form, client=self.admin)
        self.assertEqual(r.status_code, 302)
        row = self.conn.execute("SELECT * FROM books WHERE title=?", (form["title"],)).fetchone()
        self.assertEqual((row["source"], row["reading_level"]), ("admin", "beginner"))
        m = self.conn.execute("SELECT m.score, m.source FROM book_goal_mappings m JOIN reading_goals g ON g.id=m.goal_id "
                              "WHERE m.book_id=? AND g.slug='adventure'", (row["id"],)).fetchone()
        self.assertEqual((m["score"], m["source"]), (0.9, "manual"))
        # the new book is picked up by the model on the next request (stale flag -> rebuild)
        res = self.client.get("/api/recommendations?goals=adventure&mine=0").get_json()
        self.assertTrue(res["ok"])
        self.assertIn(row["id"], [x["id"] for x in res["results"]])
        # edit + delete
        form["title"] = "عنوان معدّل"
        self.assertEqual(self.post(f"/admin/books/{row['id']}", form, client=self.admin).status_code, 302)
        self.assertEqual(self.conn.execute("SELECT title FROM books WHERE id=?", (row["id"],)).fetchone()[0], "عنوان معدّل")
        self.post(f"/admin/books/{row['id']}/delete", client=self.admin)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM books WHERE id=?", (row["id"],)).fetchone())
        self.assertTrue(self.client.get("/api/recommendations?goals=adventure&mine=0").get_json()["ok"])

    def test_book_form_validation(self):
        base = {"title": "x", "reading_level": "advanced"}
        for bad in ({"title": ""}, {"year": "abc"}, {"reading_level": "zzz"}, {"goal_relax": "2"}, {"goal_relax": "abc"}):
            r = self.post("/admin/books/new", {**base, **bad}, client=self.admin)
            self.assertEqual(r.status_code, 400, bad)

    def test_goal_keywords_edit_recomputes_mappings(self):
        before = self.conn.execute("SELECT COUNT(*) FROM book_goal_mappings m JOIN reading_goals g ON g.id=m.goal_id "
                                   "WHERE g.slug='romance'").fetchone()[0]
        self.post("/admin/goals", {"slug": "romance", "keywords": "zzzqqq", "tag_hints": "zzzqqq-tag"}, client=self.admin)
        after = self.conn.execute("SELECT COUNT(*) FROM book_goal_mappings m JOIN reading_goals g ON g.id=m.goal_id "
                                  "WHERE g.slug='romance'").fetchone()[0]
        self.assertGreater(before, after)
        self.assertEqual(self.post("/admin/goals", {"slug": "nope"}, client=self.admin).status_code, 404)

    def test_model_rebuild_and_evaluation(self):
        self.assertEqual(self.post("/admin/model/rebuild", client=self.admin).status_code, 302)
        self.assertGreater(self.conn.execute("SELECT COUNT(*) FROM model_runs").fetchone()[0], 0)
        self.assertEqual(self.post("/admin/evaluation", client=self.admin).status_code, 302)
        html = self.admin.get("/admin/evaluation").get_data(as_text=True)
        self.assertIn("SYNTHETIC", html)
        self.assertIn("cluster_paper", html)
        self.assertGreater(self.conn.execute("SELECT COUNT(*) FROM evaluation_runs").fetchone()[0], 0)

    def test_user_list_and_promotion(self):
        self.register(username="reader", email="reader@example.com", client=self.app.test_client())
        html = self.admin.get("/admin/users").get_data(as_text=True)
        self.assertIn("reader@example.com", html)
        uid = self.conn.execute("SELECT id FROM users WHERE username='reader'").fetchone()[0]
        self.post(f"/admin/users/{uid}/admin", client=self.admin)
        self.assertEqual(self.conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0], 1)


class EmptyDatabaseTests(unittest.TestCase):
    def test_no_books_gives_friendly_message_not_crash(self):
        tmp = Path(tempfile.mkdtemp(dir=_ROOT["tmp"]))
        app = create_app({"DATABASE": str(tmp / "e.db"), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / "a"),
                          "LOG_DIR": str(tmp / "l"), "TESTING": True, "SECRET_KEY": "k"})
        c = app.test_client()
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/recommendations").status_code, 503)
        self.assertEqual(c.get("/api/recommendations").status_code, 503)
        self.assertEqual(c.get("/search?q=x").status_code, 200)


if __name__ == "__main__":
    unittest.main()
