"""Book completion + rating, website-satisfaction rating, and the private analytics dashboard.

Everything runs on temporary copies of the SYNTHETIC sample database (never instance/horoof.db, never real data)."""
import hashlib
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from horoof import db
from horoof.ml.evaluate import run_evaluation, split_ratings
from horoof.services import feedback as fb
from horoof.services import users as users_svc
from horoof.web import api as api_module

from .test_web import WebCase, setUpModule, tearDownModule  # noqa: F401  (module fixtures)

NOW = datetime.now(timezone.utc)


def ts(days_ago=0, hours_ago=0):
    return (NOW - timedelta(days=days_ago, hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


class FeatureCase(WebCase):
    def setUp(self):
        super().setUp()
        api_module._site_throttle._failures.clear()

    def login(self, username="amal"):
        self.register(username=username, email=f"{username}@example.com", display=username)
        # register logs the new user in (same client)

    def second_client(self, username="omar"):
        c = self.app.test_client()
        self.register(username=username, email=f"{username}@example.com", display=username, client=c)
        return c

    def user_id(self, username):
        return self.conn.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]

    def my_ratings(self, username="amal"):
        return [dict(r) for r in self.conn.execute(
            "SELECT book_id, rating, created_at, updated_at FROM ratings WHERE user_id=?", (self.user_id(username),))]

    def add_feedback(self, rating, when, comment="", guest=None, user_id=None):
        if user_id is None:
            guest = guest or hashlib.sha256(f"{rating}{when}{comment}".encode()).hexdigest()
        self.conn.execute(
            "INSERT INTO site_feedback(user_id, guest_key, rating, comment, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (user_id, None if user_id else guest, rating, comment, when, when))
        self.conn.commit()


# ======================================================================================
class BookCompletionAndRatingTests(FeatureCase):
    def test_guest_keeps_browsing_and_is_asked_to_login_only_for_personal_actions(self):
        b = self.book()
        for url in ("/", f"/books/{b}", "/search?q=dune", "/goals", "/recommendations?goals=science&mine=0"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        r = self.api("/api/status", {"book_id": b, "status": "read"})
        self.assertEqual(r.status_code, 401)
        self.assertFalse(r.get_json()["ok"])
        self.assertEqual(self.api("/api/rate", {"book_id": b, "rating": 5}).status_code, 401)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reading_history").fetchone()[0], 0)
        html = self.client.get(f"/books/{b}").get_data(as_text=True)
        self.assertIn("data-auth=\"0\"", html)
        self.assertNotIn('id="rate-dialog"', html)  # the dialog exists only for signed-in users

    def test_completion_then_later_then_rate_and_edit(self):
        self.login()
        b = self.book()
        r = self.api("/api/status", {"book_id": b, "status": "read"}).get_json()
        self.assertTrue(r["ok"] and r["needs_rating"])
        self.assertEqual(r["status"], "read")
        self.assertEqual(r["title"], "Dune")
        self.assertIsNone(r["rating"])
        # "لاحقًا" = no request at all: nothing was stored and the book is reported as awaiting a rating
        self.assertEqual(self.my_ratings(), [])
        self.assertEqual(users_svc.profile_stats(self.conn, self.user_id("amal"))["unrated_read"], 1)
        self.assertIn("أنهيتها دون تقييم", self.client.get("/profile?tab=read").get_data(as_text=True))
        card = self.client.get(f"/books/{b}").get_data(as_text=True)
        self.assertRegex(card, r'data-rate-prompt(?! hidden)[^>]*>قيّمه الآن')
        # later: submit
        self.assertEqual(self.api("/api/rate", {"book_id": b, "rating": 4}).get_json(), {"ok": True, "rating": 4})
        rows = self.my_ratings()
        self.assertEqual([(x["book_id"], x["rating"]) for x in rows], [(b, 4)])
        self.assertEqual(users_svc.profile_stats(self.conn, self.user_id("amal"))["unrated_read"], 0)
        self.assertFalse(self.api("/api/status", {"book_id": b, "status": "read"}).get_json()["needs_rating"])
        # edit: still ONE row
        self.api("/api/rate", {"book_id": b, "rating": 2})
        rows = self.my_ratings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rating"], 2)
        self.assertIn("rate-prompt", self.client.get(f"/books/{b}").get_data(as_text=True))
        self.assertRegex(self.client.get(f"/books/{b}").get_data(as_text=True), r'data-rate-prompt hidden')

    def test_rating_without_completion_is_allowed_and_prompt_hidden(self):
        self.login()
        b = self.book()
        self.api("/api/rate", {"book_id": b, "rating": 5})
        self.assertEqual(len(self.my_ratings()), 1)
        self.assertRegex(self.client.get(f"/books/{b}").get_data(as_text=True), r'data-rate-prompt hidden')

    def test_one_current_rating_is_enforced_by_the_database_too(self):
        self.login()
        b, uid = self.book(), self.user_id("amal")
        self.api("/api/rate", {"book_id": b, "rating": 3})
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO ratings(user_id, book_id, rating) VALUES (?,?,?)", (uid, b, 5))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO ratings(user_id, book_id, rating) VALUES (?,?,?)", (uid, self.book("The Martian"), 6))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO ratings(user_id, book_id, rating) VALUES (?,?,?)", (uid, 999999, 3))
        self.conn.rollback()
        for _ in range(3):  # repeated submissions never create duplicates
            self.api("/api/rate", {"book_id": b, "rating": 4})
        self.assertEqual(len(self.my_ratings()), 1)

    def test_server_side_validation(self):
        self.login()
        b = self.book()
        for bad in (6, -1, 3.5, "5", True, [4], {"a": 1}):
            r = self.api("/api/rate", {"book_id": b, "rating": bad})
            self.assertEqual(r.status_code, 400, repr(bad))
            self.assertIn("من ١ إلى ٥", r.get_json()["error"])
        self.assertEqual(self.api("/api/rate", {"book_id": 999999, "rating": 3}).status_code, 404)
        self.assertEqual(self.api("/api/rate", {"book_id": "abc", "rating": 3}).status_code, 400)
        self.assertEqual(self.api("/api/rate", {"rating": 3}).status_code, 400)
        self.assertEqual(self.api("/api/status", {"book_id": b, "status": "finished"}).status_code, 400)
        self.assertEqual(self.my_ratings(), [])

    def test_csrf_is_required_for_state_changes(self):
        self.login()
        b = self.book()
        r = self.client.post("/api/rate", json={"book_id": b, "rating": 5})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/status", json={"book_id": b, "status": "read"}, headers={"X-CSRF-Token": "forged"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.my_ratings(), [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reading_history").fetchone()[0], 0)

    def test_users_cannot_touch_each_others_ratings(self):
        self.login("amal")
        omar = self.second_client("omar")
        b = self.book()
        self.api("/api/rate", {"book_id": b, "rating": 5})
        self.api("/api/rate", {"book_id": b, "rating": 1}, client=omar)
        self.assertEqual(self.my_ratings("amal")[0]["rating"], 5)
        self.assertEqual(self.my_ratings("omar")[0]["rating"], 1)
        # a forged user_id in the payload is ignored: identity always comes from the session
        self.api("/api/rate", {"book_id": b, "rating": 2, "user_id": self.user_id("amal")}, client=omar)
        self.assertEqual(self.my_ratings("amal")[0]["rating"], 5)
        self.assertEqual(self.my_ratings("omar")[0]["rating"], 2)
        # clearing one user's rating leaves the other's
        self.api("/api/rate", {"book_id": b, "rating": None}, client=omar)
        self.assertEqual(self.my_ratings("omar"), [])
        self.assertEqual(len(self.my_ratings("amal")), 1)
        export = omar.get("/profile/export.json").get_json()
        self.assertEqual(export["ratings"], [])

    def test_rating_changes_are_counted_for_the_admin_until_next_rebuild(self):
        self.login()
        b = self.book()
        self.api("/api/rate", {"book_id": b, "rating": 5})
        self.api("/api/rate", {"book_id": b, "rating": 4})
        self.assertEqual(db.get_setting(self.conn, "user_ratings_pending"), "2")
        boss, _ = self.make_admin()
        self.assertIn("تغيير في تقييمات الكتب منذ آخر بناء", boss.get("/admin/").get_data(as_text=True))
        self.post("/admin/model/rebuild", client=boss)
        self.assertEqual(db.get_setting(self.conn, "user_ratings_pending"), "0")


class RecommendationIntegrationTests(FeatureCase):
    def recs(self, client=None):
        r = (client or self.client).get("/api/recommendations?mine=1")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def test_personal_ratings_change_recommendations_immediately_and_rated_books_are_excluded(self):
        self.login()
        before = [x["id"] for x in self.recs()["results"]]
        liked = [self.book(t) for t in ("Dune", "The Martian", "The Alchemist")
                 if self.conn.execute("SELECT 1 FROM books WHERE title=?", (t,)).fetchone()]
        self.assertTrue(liked, "sample data must contain at least one of the chosen titles")
        for b in liked:
            self.api("/api/rate", {"book_id": b, "rating": 5})
        data = self.recs()
        after = [x["id"] for x in data["results"]]
        self.assertTrue(data["used"].get("content"), data["used"])
        self.assertNotEqual(before, after)
        for b in liked:
            self.assertNotIn(b, after)
        # completing (reading) a book removes it from future recommendations as well
        pick = after[0]
        self.api("/api/status", {"book_id": pick, "status": "read"})
        self.assertNotIn(pick, [x["id"] for x in self.recs()["results"]])

    def test_user_ratings_join_the_training_pool_at_rebuild_without_breaking_models(self):
        from horoof.ml.bundle import build_bundle
        from horoof.services.models import ModelManager
        self.login()
        for t in ("Dune", "The Martian"):
            self.api("/api/rate", {"book_id": self.book(t), "rating": 5})
        mgr = ModelManager(self.app.config)
        bundle = mgr.rebuild(self.conn)
        n_dataset = self.conn.execute("SELECT COUNT(*) FROM dataset_ratings").fetchone()[0]
        n_user = self.conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
        self.assertEqual(n_user, 2)
        self.assertEqual(bundle.meta["n_training_ratings"], n_dataset + n_user)
        self.assertTrue(bundle.meta["collab_enabled"])
        self.assertIsNotNone(bundle.clusters)
        self.assertGreater(len(bundle.content.matrix.shape), 1)
        self.assertEqual(self.client.get("/recommendations?goals=science&mine=0").status_code, 200)
        self.assertEqual(self.recs()["ok"], True)
        del build_bundle

    def test_evaluation_ignores_user_ratings_so_nothing_can_leak(self):
        import pandas as pd
        self.login()
        config = dict(self.app.config)
        kwargs = dict(max_eval_users=40, seed=7)
        base = run_evaluation(self.conn, config, **kwargs)
        for t in ("Dune", "The Martian", "The Alchemist"):
            row = self.conn.execute("SELECT id FROM books WHERE title=?", (t,)).fetchone()
            if row:
                self.api("/api/rate", {"book_id": row["id"], "rating": 5})
        self.assertGreater(self.conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0], 0)
        again = run_evaluation(self.conn, config, **kwargs)
        self.assertEqual(base["split"], again["split"])
        self.assertEqual(base["ranking"], again["ranking"])
        self.assertEqual(base["rating_prediction"], again["rating_prediction"])
        # the split itself only ever sees imported dataset ratings: no negative (Horoof) user ids, no overlap
        data = pd.read_sql_query("SELECT dataset_user_id AS user_id, book_id, rating FROM dataset_ratings", self.conn)
        train, test = split_ratings(data, 0.2, 5, 7)
        self.assertTrue((data["user_id"] >= 0).all())
        merged = train.merge(test, on=["user_id", "book_id"])
        self.assertTrue(merged.empty)

    def test_site_feedback_cannot_influence_recommendations(self):
        self.login()
        before = self.recs()
        self.api("/api/site-rating", {"rating": 1, "comment": "x"})
        self.assertEqual(self.recs()["results"], before["results"])
        root = Path(__file__).resolve().parents[1] / "horoof" / "ml"
        self.assertFalse([p.name for p in root.glob("*.py") if "site_feedback" in p.read_text(encoding="utf-8")])


# ======================================================================================
class SiteRatingTests(FeatureCase):
    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM site_feedback").fetchone()[0]

    def test_guest_can_rate_and_update_without_duplicates(self):
        self.assertEqual(self.client.get("/api/site-rating").get_json()["rating"], None)
        r = self.api("/api/site-rating", {"rating": 4, "comment": "  جميل  "}).get_json()
        self.assertEqual(r, {"ok": True, "rating": 4, "updated": False})
        r = self.api("/api/site-rating", {"rating": 2}).get_json()
        self.assertEqual((r["rating"], r["updated"]), (2, True))
        self.assertEqual(self.count(), 1)
        own = self.client.get("/api/site-rating").get_json()
        self.assertEqual((own["rating"], own["comment"]), (2, ""))
        row = self.conn.execute("SELECT * FROM site_feedback").fetchone()
        self.assertIsNone(row["user_id"])
        self.assertEqual(len(row["guest_key"]), 64)
        # a different browser (new session) is a different guest and sees nothing of the first one
        other = self.app.test_client()
        self.assertIsNone(other.get("/api/site-rating").get_json()["rating"])
        self.api("/api/site-rating", {"rating": 5}, client=other)
        self.assertEqual(self.count(), 2)

    def test_guest_key_is_a_hash_and_no_ip_or_identity_is_stored(self):
        self.api("/api/site-rating", {"rating": 3})
        cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(site_feedback)")]
        self.assertEqual(cols, ["id", "user_id", "guest_key", "rating", "comment", "created_at", "updated_at"])
        with self.client.session_transaction() as s:
            token = s["fb_guest"]
        key = self.conn.execute("SELECT guest_key FROM site_feedback").fetchone()[0]
        self.assertNotIn(token, key)
        self.assertEqual(key, fb.guest_hash(token, "test-secret"))

    def test_signed_in_user_updates_their_single_rating(self):
        self.login()
        self.api("/api/site-rating", {"rating": 5, "comment": "ممتاز"})
        r = self.api("/api/site-rating", {"rating": 3, "comment": "أقل من توقعي"}).get_json()
        self.assertTrue(r["updated"])
        rows = self.conn.execute("SELECT * FROM site_feedback").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["user_id"], rows[0]["rating"], rows[0]["comment"]),
                         (self.user_id("amal"), 3, "أقل من توقعي"))
        self.assertIsNone(rows[0]["guest_key"])
        own = self.client.get("/api/site-rating").get_json()
        self.assertEqual((own["rating"], own["comment"]), (3, "أقل من توقعي"))

    def test_each_user_only_ever_sees_and_changes_their_own(self):
        self.login("amal")
        omar = self.second_client("omar")
        self.api("/api/site-rating", {"rating": 5, "comment": "سري"})
        self.assertIsNone(omar.get("/api/site-rating").get_json()["rating"])
        self.api("/api/site-rating", {"rating": 1, "user_id": self.user_id("amal")}, client=omar)
        by_user = {r["user_id"]: r["rating"] for r in self.conn.execute("SELECT user_id, rating FROM site_feedback")}
        self.assertEqual(by_user, {self.user_id("amal"): 5, self.user_id("omar"): 1})
        self.assertEqual(omar.get("/profile/export.json").get_json()["site_feedback"][0]["rating"], 1)

    def test_server_side_validation(self):
        for bad in (0, 6, -1, 2.5, "4", None, True, [3]):
            r = self.api("/api/site-rating", {"rating": bad})
            self.assertEqual(r.status_code, 400, repr(bad))
            self.assertFalse(r.get_json()["ok"])
        self.assertEqual(self.api("/api/site-rating", {"rating": 4, "comment": "x" * 501}).status_code, 400)
        self.assertEqual(self.api("/api/site-rating", {"rating": 4, "comment": 123}).status_code, 400)
        self.assertEqual(self.api("/api/site-rating", {}).status_code, 400)
        self.assertEqual(self.count(), 0)
        self.api("/api/site-rating", {"rating": 4, "comment": "a\x00b\x07c"})
        self.assertEqual(self.conn.execute("SELECT comment FROM site_feedback").fetchone()[0], "abc")

    def test_csrf_and_method_checks(self):
        self.assertEqual(self.client.post("/api/site-rating", json={"rating": 5}).status_code, 400)
        self.assertEqual(self.client.post("/api/site-rating", json={"rating": 5}, headers={"X-CSRF-Token": "bad"}).status_code, 400)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.client.delete("/api/site-rating", headers={"X-CSRF-Token": self.token()}).status_code, 405)

    def test_abuse_throttle(self):
        self.app.config["SITE_RATING_MAX_PER_HOUR"] = 3
        codes = [self.api("/api/site-rating", {"rating": 1 + i % 5}).status_code for i in range(5)]
        self.assertEqual(codes, [200, 200, 200, 429, 429])
        self.assertEqual(self.count(), 1)  # same guest: updated in place, never duplicated
        # invalid submissions do not burn the quota
        api_module._site_throttle._failures.clear()
        for _ in range(5):
            self.api("/api/site-rating", {"rating": 99})
        self.assertEqual(self.api("/api/site-rating", {"rating": 4}).status_code, 200)

    def test_database_constraints(self):
        uid = users_svc.create_user(self.conn, "dbuser", "dbuser@example.com", "DB", "Passw0rd!x")
        guest = "a" * 64

        def insert(user_id, guest_key, rating=3, comment=""):
            self.conn.execute("INSERT INTO site_feedback(user_id, guest_key, rating, comment) VALUES (?,?,?,?)",
                              (user_id, guest_key, rating, comment))
        insert(uid, None)
        insert(None, guest)
        self.conn.commit()
        for args in ((uid, None), (None, guest), (uid, guest), (None, None), (uid + 100, None),
                     (None, "short"), (None, "b" * 64, 6), (None, "c" * 64, 0), (None, "d" * 64, 3, "x" * 501)):
            with self.assertRaises(sqlite3.IntegrityError, msg=repr(args)):
                insert(*args)
            self.conn.rollback()
        self.conn.execute("DELETE FROM users WHERE id=?", (uid,))  # cascades
        self.conn.commit()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM site_feedback WHERE user_id IS NOT NULL").fetchone()[0], 0)

    def test_book_ratings_and_site_ratings_are_independent(self):
        self.login()
        b = self.book()
        self.api("/api/rate", {"book_id": b, "rating": 5})
        self.api("/api/site-rating", {"rating": 2})
        self.assertEqual(self.my_ratings()[0]["rating"], 5)
        self.assertEqual(self.conn.execute("SELECT rating FROM site_feedback").fetchone()[0], 2)
        self.api("/api/rate", {"book_id": b, "rating": None})
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.conn.execute("SELECT AVG(rating) FROM ratings").fetchone()[0], None)

    def test_widget_markup_for_guests_and_users_is_csp_safe_and_labelled(self):
        for client in (self.client,):
            html = client.get("/about").get_data(as_text=True)
            self.assertIn('id="site-dialog"', html)
            self.assertIn("data-open-site-rating", html)
            self.assertIn("قيّم تجربتك في <span class=rokn>رُكن</span>", html)
            self.assertIn('role="radiogroup"', html)
            self.assertNotRegex(html, r'\sstyle="')
            self.assertNotRegex(html, r"\son(click|load|error)=")
        css = self.client.get("/static/css/app.css").get_data(as_text=True)
        js = self.client.get("/static/js/app.js").get_data(as_text=True)
        self.assertIn(".dlg", css)
        for label in ("سيئ جدًا", "ضعيف", "مقبول", "جيد", "ممتاز", "لاحقًا"):
            self.assertIn(label, js + self.client.get("/about").get_data(as_text=True))
        self.login()
        self.assertIn('id="rate-dialog"', self.client.get("/about").get_data(as_text=True))
        self.assertIn(">لاحقًا<", self.client.get("/about").get_data(as_text=True))


class MigrationTests(unittest.TestCase):
    def test_migration_002_preserves_existing_data(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_mig_"))
        conn = db.connect(tmp / "old.db")
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
        conn.executescript((db.MIGRATIONS_DIR / "001_init.sql").read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations(version) VALUES ('001_init')")
        uid = users_svc.create_user(conn, "old", "old@example.com", "Old", "Passw0rd!x")
        conn.execute("INSERT INTO books(id, title) VALUES (1, 'B')")
        conn.execute("INSERT INTO ratings(user_id, book_id, rating) VALUES (?,1,4)", (uid,))
        conn.commit()
        self.assertEqual(db.migrate(conn), ["002_site_feedback", "003_book_isbn", "004_cover_cache", "005_hidden_books", "006_password_resets", "007_user_language"])
        self.assertEqual(db.migrate(conn), [])
        self.assertEqual(conn.execute("SELECT rating FROM ratings").fetchone()[0], 4)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM site_feedback").fetchone()[0], 0)
        conn.close()


# ======================================================================================
class FeedbackDashboardTests(FeatureCase):
    URLS = ("/admin/feedback", "/admin/feedback?range=7", "/admin/feedback?range=custom&from=2020-01-01&to=2030-01-01",
            "/admin/feedback?page=2")

    def test_anonymous_and_ordinary_users_are_blocked_on_every_route(self):
        self.add_feedback(5, ts(1), "تعليق خاص جدًا")
        for url in self.URLS:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/login", r.headers["Location"])
            self.assertNotIn("تعليق خاص جدًا", r.get_data(as_text=True))
        self.login()
        for url in self.URLS + ("/admin/feedback?range=all&x=1",):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 403, url)
            self.assertNotIn("تعليق خاص جدًا", r.get_data(as_text=True))
        # write-style requests are not routable on the dashboard at all
        self.assertEqual(self.post("/admin/feedback", {"range": "all"}).status_code, 405)
        # and no admin link is shown to an ordinary user
        self.assertNotIn("/admin/", self.client.get("/").get_data(as_text=True))

    def test_a_user_cannot_become_admin_through_requests(self):
        self.login()
        uid = self.user_id("amal")
        self.assertEqual(self.post("/admin/users/%d/admin" % uid).status_code, 403)
        self.assertEqual(self.api("/api/site-rating", {"rating": 3, "is_admin": 1}).status_code, 200)
        self.assertEqual(self.client.get("/admin/feedback").status_code, 403)
        self.assertEqual(self.conn.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0], 0)

    def test_metrics_distribution_and_privacy(self):
        boss, _ = self.make_admin()
        empty = boss.get("/admin/feedback").get_data(as_text=True)
        self.assertIn("لا توجد تقييمات", empty)
        uid = users_svc.create_user(self.conn, "secretname", "secretmail@example.com", "اسم سري", "Passw0rd!x")
        for rating, days in ((5, 1), (5, 2), (4, 3), (3, 4), (1, 5)):
            self.add_feedback(rating, ts(days), f"ملاحظة {rating}-{days}")
        self.add_feedback(2, ts(0), "من مستخدم", user_id=uid)
        resp = boss.get("/admin/feedback")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        num = self.app.jinja_env.filters["num"]
        self.assertIn(num(20 / 6, 2), html)                       # (5+5+4+3+1+2)/6 = 3.33
        self.assertIn(">%s<" % self.app.jinja_env.filters["ar"]("6"), html)  # total valid ratings
        for score, count in ((5, 2), (4, 1), (3, 1), (2, 1), (1, 1)):
            ar = self.app.jinja_env.filters["ar"]
            self.assertTrue(re.search(rf"{ar(str(score))} ★.*?<b>{ar(str(count))}</b>", html, re.S), score)
        for text in ("ملاحظة 5-1", "من مستخدم", "مستخدم مسجّل", "زائر"):
            self.assertIn(text, html)
        self.assertIn(ts(1)[:10], html)
        for secret in ("secretname", "secretmail", "اسم سري"):
            self.assertNotIn(secret, html)
        self.assertEqual(fb.summary(self.conn)["total"], 6)

    def test_recent_feedback_is_newest_first_paginated_and_escaped(self):
        boss, _ = self.make_admin()
        self.add_feedback(5, ts(1), "<script>alert(1)</script>")
        for i in range(30):
            self.add_feedback(1 + i % 5, ts(10, hours_ago=i), f"c{i:02d}")
        page1 = boss.get("/admin/feedback").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", page1)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page1)
        self.assertLess(page1.index("alert(1)"), page1.index("c00"))   # newest first
        self.assertLess(page1.index("c00"), page1.index("c01"))
        self.assertIn("c13", page1)
        self.assertNotIn("c14", page1)
        page2 = boss.get("/admin/feedback?page=2").get_data(as_text=True)
        self.assertIn("c14", page2)
        self.assertIn("c28", page2)
        self.assertNotIn("c29", page2)
        self.assertIn("c29", boss.get("/admin/feedback?page=3").get_data(as_text=True))
        self.assertEqual(boss.get("/admin/feedback?page=abc").status_code, 200)
        self.assertEqual(boss.get("/admin/feedback?page=999").status_code, 200)
        self.assertEqual(boss.get("/admin/feedback?page=-5").status_code, 200)

    def test_date_range_filters(self):
        boss, _ = self.make_admin()
        for days in (0, 3, 40, 200):
            self.add_feedback(1 + days % 5, ts(days), f"d{days}")
        total = lambda q: fb.summary(self.conn, *fb.parse_range(dict(q))[1:3])["total"]
        self.assertEqual(total({"range": "all"}), 4)
        self.assertEqual(total({"range": "today"}), 1)
        self.assertEqual(total({"range": "7"}), 2)
        self.assertEqual(total({"range": "30"}), 2)
        self.assertEqual(total({"range": "90"}), 3)
        # the rendered pages agree
        text = lambda q: boss.get("/admin/feedback" + q).get_data(as_text=True)
        self.assertIn("d200", text("?range=all"))
        self.assertNotIn("d200", text("?range=90"))
        self.assertIn("d40", text("?range=90"))
        self.assertNotIn("d40", text("?range=30"))
        self.assertNotIn("d3<", text("?range=today"))
        # custom range: both ends inclusive
        a, b = ts(40)[:10], ts(3)[:10]
        html = text(f"?range=custom&from={a}&to={b}")
        self.assertIn("d40", html)
        self.assertIn("d3", html)
        self.assertNotIn("d200", html)
        self.assertNotIn(">d0<", html)
        only_to = text(f"?range=custom&to={ts(100)[:10]}")
        self.assertIn("d200", only_to)
        self.assertNotIn("d40", only_to)
        same_day = text(f"?range=custom&from={ts(40)[:10]}&to={ts(40)[:10]}")
        self.assertIn("d40", same_day)
        self.assertNotIn("d3<", same_day)
        # the dashboard metrics follow the filter
        self.assertIn(self.app.jinja_env.filters["ar"]("2"), text("?range=7"))
        # the "all dates" control exists and the oldest/newest dates are shown
        self.assertIn("كل التواريخ", text(""))
        self.assertIn(ts(200)[:10], text(""))

    def test_invalid_filters_never_crash_and_fall_back_to_all_dates(self):
        boss, _ = self.make_admin()
        self.add_feedback(4, ts(5), "kept")
        for q, hint in (("range=custom&from=2026-13-45", "تاريخ غير صالح"), ("range=custom&from=abc", "صيغة التاريخ"),
                        ("range=custom&from=2026-10-10&to=2026-01-01", "بعد تاريخ النهاية"),
                        ("range=custom", "اختر تاريخ"), ("range=bogus", "نطاق غير معروف"),
                        ("range=custom&from=%27%3B+DROP+TABLE+site_feedback%3B--", "صيغة التاريخ")):
            r = boss.get("/admin/feedback?" + q)
            self.assertEqual(r.status_code, 200, q)
            html = r.get_data(as_text=True)
            self.assertIn(hint, html, q)
            self.assertIn("kept", html, q)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM site_feedback").fetchone()[0], 1)

    def test_admin_nav_link_and_dashboard_for_real_admin(self):
        boss, _ = self.make_admin()
        html = boss.get("/admin/").get_data(as_text=True)
        self.assertIn(">رضا الموقع<", html)
        self.assertIn('dir="rtl"', boss.get("/admin/feedback").get_data(as_text=True))
        # responses are not cacheable
        self.assertEqual(boss.get("/admin/feedback").headers.get("Cache-Control"), "no-store")


if __name__ == "__main__":
    unittest.main()
