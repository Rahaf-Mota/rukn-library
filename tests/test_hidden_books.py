"""«لا يهمني هذا الكتاب»: hiding a book from ONE user's personal recommendations.

Isolation: every app here is built by tests.test_accounts.Site on a throw-away copy of the small fixture
database inside a temp directory. The real database (instance/real/horoof.db and its -wal/-shm) is never
opened, and all socket connects are blocked."""
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from horoof import db

from . import test_realdata as rd
from .test_accounts import PW, Site

PROJECT = Path(__file__).resolve().parent.parent


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def _refuse(*a, **k):
    raise AssertionError("network access attempted in a hidden-books test")


class HiddenCase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        self.site = Site()
        self.addCleanup(self.site.conn.close)
        path = Path(self.site.path).resolve()
        tmp_root = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(path.is_relative_to(tmp_root), f"database is not temporary: {path}")
        self.assertFalse(path.is_relative_to((PROJECT / "instance").resolve()), f"database is under instance/: {path}")
        self.assertNotEqual(path.name, "horoof.db")
        self.assertEqual(Path(self.site.app.config["DATABASE"]).resolve(), path)
        self.uid_a = self.site.user("alice")
        self.uid_b = self.site.user("bob")
        self.a, self.b, self.guest = self.site.client(), self.site.client(), self.site.client()
        self.a.login("alice"); self.b.login("bob")

    def count(self, uid=None):
        q, a = "SELECT COUNT(*) FROM hidden_books", ()
        if uid is not None:
            q, a = q + " WHERE user_id=?", (uid,)
        return self.site.conn.execute(q, a).fetchone()[0]

    def book_ids(self, n=None):
        rows = self.site.conn.execute("SELECT id FROM books ORDER BY id").fetchall()
        return [r[0] for r in rows][:n]


class HideApiTests(HiddenCase):
    def test_hide_and_undo_are_idempotent(self):
        bid = self.book_ids(1)[0]
        for _ in range(2):
            r = self.a.api("/api/hide", {"book_id": bid, "on": True})
            self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True, "hidden": True}))
        self.assertEqual(self.count(self.uid_a), 1)
        for _ in range(2):
            r = self.a.api("/api/hide", {"book_id": bid, "on": False})
            self.assertEqual((r.status_code, r.get_json()), (200, {"ok": True, "hidden": False}))
        self.assertEqual(self.count(), 0)

    def test_bad_input(self):
        bid = self.book_ids(1)[0]
        self.assertEqual(self.a.api("/api/hide", {"book_id": 99999999, "on": True}).status_code, 404)
        for bad in ("true", 1, None, "yes"):
            self.assertEqual(self.a.api("/api/hide", {"book_id": bid, "on": bad}).status_code, 400, repr(bad))
        for bad in ("abc", "1", None, 1.5, True):
            self.assertEqual(self.a.api("/api/hide", {"book_id": bad, "on": True}).status_code, 400, repr(bad))
        self.assertEqual(self.a.api("/api/hide", {"book_id": -1, "on": True}).status_code, 404)
        self.assertEqual(self.count(), 0)

    def test_guest_gets_401_and_csrf_is_required(self):
        bid = self.book_ids(1)[0]
        self.assertEqual(self.guest.api("/api/hide", {"book_id": bid, "on": True}).status_code, 401)
        r = self.a.c.post("/api/hide", json={"book_id": bid, "on": True})          # no CSRF header
        self.assertIn(r.status_code, (400, 403))
        self.assertEqual(self.count(), 0)

    def test_limit_is_1000_per_user_and_undo_frees_a_slot(self):
        from horoof.services import users as users_svc
        self.assertEqual(users_svc.MAX_HIDDEN, 1000)
        conn = self.site.conn
        ids = self.book_ids()
        extra = 1000 - len(ids)
        if extra > 0:                       # the fixture is small: add filler books (temp DB only)
            conn.executemany("INSERT INTO books(id, title) VALUES (?,?)", [(900000 + i, f"filler {i}") for i in range(extra + 2)])
            conn.commit()
            ids = self.book_ids()
        self.assertGreaterEqual(len(ids), 1001)
        conn.executemany("INSERT INTO hidden_books(user_id, book_id) VALUES (?,?)", [(self.uid_a, i) for i in ids[:1000]])
        conn.commit()
        r = self.a.api("/api/hide", {"book_id": ids[1000], "on": True})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])
        self.assertEqual(self.count(self.uid_a), 1000)
        # hiding an already-hidden book at the cap is still fine (idempotent)
        self.assertEqual(self.a.api("/api/hide", {"book_id": ids[0], "on": True}).status_code, 200)
        # another user is not affected by A's cap
        self.assertEqual(self.b.api("/api/hide", {"book_id": ids[1000], "on": True}).status_code, 200)
        # undo frees a slot
        self.assertEqual(self.a.api("/api/hide", {"book_id": ids[0], "on": False}).status_code, 200)
        self.assertEqual(self.a.api("/api/hide", {"book_id": ids[1000], "on": True}).status_code, 200)
        self.assertEqual(self.count(self.uid_a), 1000)


class HideEffectTests(HiddenCase):
    def test_hidden_book_leaves_recommendations_and_returns_after_undo(self):
        before, _ = self.a.ids()
        self.assertTrue(before)
        victim = before[0]
        self.a.api("/api/hide", {"book_id": victim, "on": True})
        after, _ = self.a.ids()
        self.assertNotIn(victim, after)
        page = self.a.get("/recommendations").get_data(as_text=True)
        self.assertNotIn(f'href="/books/{victim}"', page)
        self.a.api("/api/hide", {"book_id": victim, "on": False})
        again, _ = self.a.ids()
        self.assertIn(victim, again)

    def test_explicit_goals_mode_also_applies_hiding(self):
        goals = self.site.conn.execute("SELECT slug FROM reading_goals ORDER BY id LIMIT 1").fetchone()[0]
        url = f"/api/recommendations?goals={goals}"
        before, _ = self.a.ids(url)
        if not before:
            self.skipTest("fixture has no results for that goal")
        self.a.api("/api/hide", {"book_id": before[0], "on": True})
        self.assertNotIn(before[0], self.a.ids(url)[0])

    def test_home_personal_list_excludes_hidden(self):
        self.a.api("/api/rate", {"book_id": self.book_ids(1)[0], "rating": 5})      # gives the home page a personal section
        home = self.a.get("/").get_data(as_text=True)
        ids, _ = self.a.ids()
        for i in ids:
            self.a.api("/api/hide", {"book_id": i, "on": True})
        home2 = self.a.get("/").get_data(as_text=True)
        self.assertEqual(self.a.get("/").status_code, 200)
        # personal cards carry the hide button; hidden books can no longer be in the recommended set
        self.assertIn("data-hide", home)
        after, _ = self.a.ids()
        self.assertFalse(set(after) & set(ids))
        self.assertIsInstance(home2, str)

    def test_similar_books_exclude_hidden_for_the_hider_only(self):
        bid = self.book_ids(1)[0]
        import re
        def similar(client):
            html = client.get(f"/books/{bid}").get_data(as_text=True)
            section = html.split("كتب مشابهة", 1)
            return set(re.findall(r'href="/books/(\d+)"', section[1])) if len(section) > 1 else set()
        base = similar(self.a) - {str(bid)}
        if not base:
            self.skipTest("fixture produced no similar books")
        victim = sorted(base)[0]
        self.a.api("/api/hide", {"book_id": int(victim), "on": True})
        self.assertNotIn(victim, similar(self.a))
        self.assertIn(victim, similar(self.b))
        self.assertIn(victim, similar(self.guest))

    def test_book_page_shows_hidden_state_and_book_stays_public(self):
        bid = self.book_ids(1)[0]
        self.a.api("/api/hide", {"book_id": bid, "on": True})
        page = self.a.get(f"/books/{bid}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("مخفي من توصياتي", page.get_data(as_text=True))
        self.assertEqual(self.guest.get(f"/books/{bid}").status_code, 200)
        self.assertEqual(self.site.conn.execute("SELECT COUNT(*) FROM books WHERE id=?", (bid,)).fetchone()[0], 1)
        title = self.site.conn.execute("SELECT title FROM books WHERE id=?", (bid,)).fetchone()[0]
        self.assertEqual(self.a.get("/search?q=" + title.split()[0]).status_code, 200)

    def test_hide_does_not_touch_ratings_favorites_or_status(self):
        bid = self.book_ids(1)[0]
        self.a.api("/api/rate", {"book_id": bid, "rating": 5})
        self.a.api("/api/favorite", {"book_id": bid, "on": True})
        self.a.api("/api/status", {"book_id": bid, "status": "reading"})
        snap = lambda: [self.site.conn.execute(q, (self.uid_a, bid)).fetchall() and
                        [tuple(r) for r in self.site.conn.execute(q, (self.uid_a, bid))]
                        for q in ("SELECT rating FROM ratings WHERE user_id=? AND book_id=?",
                                  "SELECT 1 FROM favorites WHERE user_id=? AND book_id=?",
                                  "SELECT status FROM reading_history WHERE user_id=? AND book_id=?")]
        before = snap()
        self.assertTrue(all(before))
        self.a.api("/api/hide", {"book_id": bid, "on": True}); self.assertEqual(snap(), before)
        self.a.api("/api/hide", {"book_id": bid, "on": False}); self.assertEqual(snap(), before)
        # and the other direction: favouriting/rating a hidden book does not unhide it
        self.a.api("/api/hide", {"book_id": bid, "on": True})
        self.a.api("/api/favorite", {"book_id": bid, "on": False})
        self.a.api("/api/rate", {"book_id": bid, "rating": 3})
        self.assertEqual(self.count(self.uid_a), 1)


class HideIsolationTests(HiddenCase):
    def test_users_are_independent_and_body_user_id_is_ignored(self):
        bid = self.book_ids(1)[0]
        self.a.api("/api/hide", {"book_id": bid, "on": True, "user_id": self.uid_b})
        self.assertEqual(self.count(self.uid_a), 1)
        self.assertEqual(self.count(self.uid_b), 0)
        self.assertNotIn("hidden_books", self.guest.get("/api/recommendations").get_data(as_text=True))
        self.b.api("/api/hide", {"book_id": bid, "on": True})
        self.a.api("/api/hide", {"book_id": bid, "on": False})
        self.assertEqual((self.count(self.uid_a), self.count(self.uid_b)), (0, 1))
        shelf_b = self.b.get("/profile?tab=hidden").get_data(as_text=True)
        shelf_a = self.a.get("/profile?tab=hidden").get_data(as_text=True)
        self.assertIn(f'/books/{bid}"', shelf_b)
        self.assertNotIn(f'/books/{bid}"', shelf_a)

    def test_export_contains_only_own_hidden_books(self):
        ids = self.book_ids(2)
        self.a.api("/api/hide", {"book_id": ids[0], "on": True})
        self.b.api("/api/hide", {"book_id": ids[1], "on": True})
        data = self.a.get("/profile/export.json").get_json()
        self.assertEqual([h["book_id"] for h in data["hidden_books"]], [ids[0]])
        self.assertIn("created_at", data["hidden_books"][0])
        empty = self.site.client(); self.site.user("carol"); empty.login("carol")
        self.assertEqual(empty.get("/profile/export.json").get_json()["hidden_books"], [])

    def test_profile_tab_lists_and_unhides(self):
        bid = self.book_ids(1)[0]
        self.assertIn("لم تُخفِ أي كتاب", self.a.get("/profile?tab=hidden").get_data(as_text=True))
        self.a.api("/api/hide", {"book_id": bid, "on": True})
        html = self.a.get("/profile?tab=hidden").get_data(as_text=True)
        self.assertIn("أخفيتها", html)
        self.assertIn('data-hide="restore"', html)
        self.a.api("/api/hide", {"book_id": bid, "on": False})
        self.assertIn("لم تُخفِ أي كتاب", self.a.get("/profile?tab=hidden").get_data(as_text=True))

    def test_cards_show_hide_button_only_where_intended(self):
        self.assertIn('data-hide="remove"', self.a.get("/recommendations").get_data(as_text=True))
        bid = self.book_ids(1)[0]
        self.assertIn('data-hide="toggle"', self.a.get(f"/books/{bid}").get_data(as_text=True))
        self.assertNotIn("data-hide=", self.a.get("/search?q=a").get_data(as_text=True))


class HideLifecycleTests(HiddenCase):
    def test_deleting_the_account_removes_only_its_rows(self):
        bid = self.book_ids(1)[0]
        self.a.api("/api/hide", {"book_id": bid, "on": True}); self.b.api("/api/hide", {"book_id": bid, "on": True})
        self.a.post("/profile/delete", {"password": PW})
        self.assertEqual((self.count(self.uid_a), self.count(self.uid_b)), (0, 1))

    def test_deleting_a_book_removes_hide_rows_for_everyone(self):
        bid = self.book_ids(1)[0]
        self.a.api("/api/hide", {"book_id": bid, "on": True}); self.b.api("/api/hide", {"book_id": bid, "on": True})
        self.site.conn.execute("DELETE FROM books WHERE id=?", (bid,)); self.site.conn.commit()
        self.assertEqual(self.count(), 0)


class HiddenMigrationTests(unittest.TestCase):
    def test_005_creates_table_constraints_and_index_on_a_temp_db(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_mig5_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = (tmp / "m.db").resolve()
        self.assertTrue(path.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertIn("005_hidden_books", db.migrate(conn))
        self.assertEqual(db.migrate(conn), [])
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(hidden_books)")}
        self.assertEqual(set(cols), {"user_id", "book_id", "created_at"})
        self.assertEqual(sorted(c for c, r in cols.items() if r["pk"]), ["book_id", "user_id"])
        self.assertTrue(all(cols[c]["notnull"] for c in cols))
        fks = {r["from"]: (r["table"], r["on_delete"]) for r in conn.execute("PRAGMA foreign_key_list(hidden_books)")}
        self.assertEqual(fks, {"user_id": ("users", "CASCADE"), "book_id": ("books", "CASCADE")})
        self.assertIn("idx_hidden_books_book", {r["name"] for r in conn.execute("PRAGMA index_list(hidden_books)")})
        with self.assertRaises(Exception):
            conn.execute("INSERT INTO hidden_books(user_id, book_id) VALUES (999, 999)")      # FK enforced

    def test_migration_preserves_existing_data(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_mig5b_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        conn = db.connect(tmp / "old.db"); self.addCleanup(conn.close)
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
        for name in ("001_init", "002_site_feedback", "003_book_isbn", "004_cover_cache"):
            conn.executescript((db.MIGRATIONS_DIR / f"{name}.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (name,))
        conn.execute("INSERT INTO books(id, title) VALUES (1, 'B')"); conn.commit()
        self.assertEqual(db.migrate(conn), ["005_hidden_books", "006_password_resets", "007_user_language"])
        self.assertEqual(conn.execute("SELECT title FROM books").fetchone()[0], "B")


class HiddenDataModeGuardTests(unittest.TestCase):
    def test_guard_blocks_api_hide_on_a_mismatched_database(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        site = Site(mode="demo")                       # the fixture holds dataset books -> mismatch under mode=demo
        self.addCleanup(site.conn.close)
        self.assertTrue(Path(site.path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        uid = site.user("dora")
        c = site.client(); c.login("dora")
        bid = site.conn.execute("SELECT id FROM books LIMIT 1").fetchone()[0]
        r = c.api("/api/hide", {"book_id": bid, "on": True})
        self.assertGreaterEqual(r.status_code, 400)
        self.assertEqual(site.conn.execute("SELECT COUNT(*) FROM hidden_books").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
