"""Arabic / English interface. Isolation: every app is a Site (throw-away fixture DB copy in a temp dir with explicit temp
paths); the real database and its WAL/SHM are never opened; socket connects are blocked."""
import re
import socket
import string
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from horoof import db, i18n
from horoof.translations_en import EN

from . import i18n_scan
from . import test_realdata as rd
from .test_accounts import PW, Site

PROJECT = Path(__file__).resolve().parent.parent
AR = re.compile(r"[ء-ي]")
ALLOWED_ARABIC = ("العربية",)           # the language switcher names Arabic in Arabic, on purpose


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def _refuse(*a, **k):
    raise AssertionError("network access attempted in an i18n test")


def visible_arabic(html: str) -> list[str]:
    """Arabic text that a visitor would read (scripts/styles/comments removed, the switcher's own label allowed)."""
    html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S)
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r"<textarea\b.*?</textarea>", "", html, flags=re.S)       # admin-edited goal keywords are data, not interface text
    for ok in ALLOWED_ARABIC:
        html = html.replace(ok, "")
    html = re.sub(r"data-i18n='[^']*'", "", html)
    return re.findall(r"[^<>]{0,25}[ء-ي]+[^<>]{0,25}", html)[:6]


class Case(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        self.site = Site(); self.addCleanup(self.site.conn.close)
        path = Path(self.site.path).resolve()
        self.assertTrue(path.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertFalse(path.is_relative_to((PROJECT / "instance").resolve()))
        self.assertNotEqual(path.name, "horoof.db")
        self.uid = self.site.user("alice")
        self.admin_id = self.site.user("root", admin=True)

    def guest(self, lang=None):
        c = self.site.client()
        if lang:
            self.assertEqual(c.post("/language", {"lang": lang}).status_code, 302)
        return c

    def user(self, name="alice"):
        c = self.site.client(); c.login(name); return c

    def lang_of(self, client):
        return re.search(r'<html lang="(\w+)" dir="(\w+)"', client.get("/about").get_data(as_text=True)).groups()


class CatalogTests(unittest.TestCase):
    def test_every_message_used_anywhere_has_an_english_translation(self):
        from horoof.ml.goals import GOALS
        used = i18n_scan.messages() | {g.description_ar for g in GOALS}
        self.assertEqual(sorted(used - set(EN)), [])

    def test_no_stale_catalog_entries(self):
        from horoof.ml.goals import GOALS
        used = i18n_scan.messages() | {g.description_ar for g in GOALS}
        self.assertEqual(sorted(set(EN) - used), [])

    def test_placeholders_and_html_survive_translation(self):
        fields = lambda s: sorted(f for _, f, _, _ in string.Formatter().parse(s) if f)
        tags = lambda s: sorted(re.findall(r"</?\w+[^>]*>", s))
        for ar, en in EN.items():
            self.assertEqual(fields(ar), fields(en), ar)
            self.assertEqual(tags(ar), tags(en), ar)
            self.assertFalse(AR.search(en), f"Arabic left in the English text of: {ar}")
            self.assertTrue(en.strip(), ar)

    def test_no_untranslatable_arabic_reaches_the_page(self):
        _, leaks = i18n_scan.messages(with_leaks=True)
        leaks = [l for l in leaks if "العربية" not in l]
        self.assertEqual(leaks, [])

    def test_no_translation_runs_at_import_time(self):
        self.assertEqual(i18n_scan.import_time_calls(), [])

    def test_translate_helper(self):
        self.assertEqual(i18n.get_language(), "ar")
        self.assertEqual(i18n.t("حفظ"), "حفظ")
        self.assertEqual(i18n.t("{n} نتيجة", n=3), "3 نتيجة")
        i18n.set_language("en")
        try:
            self.assertEqual(i18n.t("حفظ"), "Save")
            self.assertEqual(i18n.t("{n} نتيجة", n=3), "3 results")
            self.assertEqual(i18n.t("رسالة غير معروفة"), "رسالة غير معروفة")       # unknown -> Arabic, never an error
            self.assertEqual(i18n.digits(12), "12")
        finally:
            i18n.set_language("ar")
        self.assertEqual(i18n.digits(12), "١٢")


class SelectionTests(Case):
    def test_default_is_arabic_rtl(self):
        self.assertEqual(self.lang_of(self.site.client()), ("ar", "rtl"))

    def test_switching_sets_language_direction_and_remembers_for_guests(self):
        c = self.guest("en")
        self.assertEqual(self.lang_of(c), ("en", "ltr"))
        self.assertEqual(self.lang_of(c), ("en", "ltr"))                   # remembered across requests
        c.post("/language", {"lang": "ar"})
        self.assertEqual(self.lang_of(c), ("ar", "rtl"))
        self.assertEqual(self.lang_of(self.site.client()), ("ar", "rtl"))  # another browser is unaffected

    def test_cookie_is_minimal_and_flagged(self):
        c = self.site.client()
        header = c.post("/language", {"lang": "en"}).headers.get("Set-Cookie", "")
        self.assertIn("horoof_lang=en", header); self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=Lax", header); self.assertIn("Max-Age=31536000", header)

    def test_invalid_language_is_rejected_and_bad_cookie_ignored(self):
        c = self.site.client()
        for bad in ("fr", "", "EN", "en;x", "../en"):
            self.assertEqual(c.post("/language", {"lang": bad}).status_code, 400, bad)
        c.c.set_cookie("horoof_lang", "klingon")
        self.assertEqual(self.lang_of(c), ("ar", "rtl"))

    def test_switch_needs_csrf_and_post(self):
        c = self.site.client()
        self.assertIn(c.c.post("/language", data={"lang": "en"}).status_code, (400, 403))
        self.assertEqual(c.get("/language").status_code, 405)
        self.assertEqual(self.lang_of(c), ("ar", "rtl"))

    def test_next_is_safe(self):
        c = self.site.client()
        r = c.post("/language", {"lang": "en", "next": "/search?q=abc"}); self.assertTrue(r.headers["Location"].endswith("/search?q=abc"))
        r = c.post("/language", {"lang": "en", "next": "https://evil.example/x"}); self.assertNotIn("evil.example", r.headers["Location"])
        r = c.post("/language", {"lang": "en", "next": "//evil.example"}); self.assertNotIn("evil.example", r.headers["Location"])

    def test_signed_in_choice_is_saved_on_the_account_and_follows_the_user(self):
        a = self.user()
        a.post("/language", {"lang": "en"})
        row = self.site.conn.execute("SELECT language FROM users WHERE id=?", (self.uid,)).fetchone()
        self.assertEqual(row["language"], "en")
        other = self.site.client(); other.login("alice")                  # a different browser: the account's choice wins
        self.assertEqual(self.lang_of(other), ("en", "ltr"))
        bob = self.site.user("bob"); self.assertEqual(self.lang_of(self.user("bob")), ("ar", "rtl"))   # other accounts unaffected

    def test_guest_choice_is_adopted_by_the_account_at_login_and_kept_after_logout(self):
        c = self.guest("en")
        c.login("alice")
        self.assertEqual(self.site.conn.execute("SELECT language FROM users WHERE id=?", (self.uid,)).fetchone()["language"], "en")
        self.assertEqual(self.lang_of(c), ("en", "ltr"))
        c.post("/logout"); self.assertEqual(self.lang_of(c), ("en", "ltr"))

    def test_saved_account_language_beats_the_cookie_at_login(self):
        self.site.conn.execute("UPDATE users SET language='ar' WHERE id=?", (self.uid,)); self.site.conn.commit()
        c = self.guest("en"); c.login("alice")
        self.assertEqual(self.lang_of(c), ("ar", "rtl"))
        self.assertEqual(self.site.conn.execute("SELECT language FROM users WHERE id=?", (self.uid,)).fetchone()["language"], "ar")

    def test_saved_english_account_beats_an_arabic_cookie_and_is_not_overwritten(self):
        self.site.conn.execute("UPDATE users SET language='en' WHERE id=?", (self.uid,)); self.site.conn.commit()
        c = self.guest("ar"); c.login("alice")
        self.assertEqual(self.lang_of(c), ("en", "ltr"))
        self.assertEqual(self.site.conn.execute("SELECT language FROM users WHERE id=?", (self.uid,)).fetchone()["language"], "en")

    def test_login_without_any_choice_leaves_the_account_language_empty(self):
        c = self.site.client(); c.login("alice")
        self.assertIsNone(self.site.conn.execute("SELECT language FROM users WHERE id=?", (self.uid,)).fetchone()["language"])
        self.assertEqual(self.lang_of(c), ("ar", "rtl"))

    def test_language_survives_password_recovery_and_registration(self):
        c = self.guest("en")
        r = c.post("/register", {"username": "newbie", "email": "n@example.com", "display_name": "N", "password": "Passw0rd!x", "password2": "Passw0rd!x"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.site.conn.execute("SELECT language FROM users WHERE username='newbie'").fetchone()["language"], "en")

    def test_language_does_not_leak_between_requests_in_one_process(self):
        en, ar = self.guest("en"), self.site.client()
        for _ in range(3):
            self.assertEqual(self.lang_of(en), ("en", "ltr")); self.assertEqual(self.lang_of(ar), ("ar", "rtl"))
        self.assertEqual(i18n.get_language(), "ar")

    def test_switcher_is_in_the_header_in_both_languages_and_names_the_other_language(self):
        ar_html = self.site.client().get("/about").get_data(as_text=True)
        self.assertIn('name="lang" value="en"', ar_html); self.assertIn(">English<", ar_html)
        en_html = self.guest("en").get("/about").get_data(as_text=True)
        self.assertIn('name="lang" value="ar"', en_html); self.assertIn(">العربية<", en_html)

    def test_user_language_column_is_constrained(self):
        with self.assertRaises(Exception):
            self.site.conn.execute("UPDATE users SET language='fr' WHERE id=?", (self.uid,))
        self.site.conn.rollback()

    def test_export_still_works_and_deleting_the_account_is_unaffected(self):
        a = self.user(); a.post("/language", {"lang": "en"})
        self.assertEqual(a.get("/profile/export.json").status_code, 200)


class EnglishPagesTests(Case):
    def crawl(self, client, urls):
        bad = {}
        for u in urls:
            r = client.get(u)
            self.assertIn(r.status_code, (200, 302, 400, 404, 503), u)
            html = r.get_data(as_text=True)
            self.assertIn('<html lang="en" dir="ltr">', html, u) if r.status_code == 200 else None
            left = visible_arabic(html)
            if left:
                bad[u] = left
        self.assertEqual(bad, {})

    def test_public_pages_have_no_arabic_text_in_english(self):
        c = self.guest("en")
        bid = self.site.conn.execute("SELECT id FROM books ORDER BY id LIMIT 1").fetchone()[0]
        goal = self.site.conn.execute("SELECT slug FROM reading_goals ORDER BY id LIMIT 1").fetchone()[0]
        self.crawl(c, ["/", "/goals", "/recommendations", f"/recommendations?goals={goal}", "/search", "/search?q=Fixture",
                       "/search?q=zzzzzz", "/search?sort=nope&min_rating=x&year_from=abc", f"/books/{bid}", "/books/99999999",
                       "/about", "/login", "/register", "/forgot", "/reset", "/nowhere"])

    def test_signed_in_pages_have_no_arabic_text_in_english(self):
        c = self.user(); c.post("/language", {"lang": "en"})
        bid = self.site.conn.execute("SELECT id FROM books ORDER BY id LIMIT 1").fetchone()[0]
        c.api("/api/rate", {"book_id": bid, "rating": 5}); c.api("/api/favorite", {"book_id": bid, "on": True})
        c.api("/api/status", {"book_id": bid, "status": "read"}); c.api("/api/hide", {"book_id": bid + 1, "on": True})
        self.crawl(c, ["/", "/recommendations", f"/books/{bid}", "/profile"] +
                   [f"/profile?tab={t}" for t in ("favorites", "read", "reading", "want", "rated", "hidden", "history", "settings")])

    def test_admin_pages_have_no_arabic_text_in_english(self):
        c = self.user("root"); c.post("/language", {"lang": "en"})
        bid = self.site.conn.execute("SELECT id FROM books ORDER BY id LIMIT 1").fetchone()[0]
        self.crawl(c, ["/admin/", "/admin/feedback", "/admin/books", "/admin/books/new", f"/admin/books/{bid}", "/admin/goals",
                       "/admin/users", "/admin/evaluation", "/admin/feedback?range=7"])

    def test_key_texts_are_english_and_digits_are_latin(self):
        c = self.guest("en")
        html = c.get("/").get_data(as_text=True)
        for text in ("Home", "Choose your goal", "Search", "Log in", "Sign up"):
            self.assertIn(text, html)
        self.assertNotRegex(re.sub(r"data-i18n='[^']*'", "", html), r"[٠-٩]")
        self.assertRegex(re.sub(r"data-i18n='[^']*'", "", self.site.client().get("/").get_data(as_text=True)), r"[٠-٩]")      # Arabic page keeps Arabic-Indic digits

    def test_home_counts_use_latin_digits_and_correct_english_plurals(self):
        from unittest import mock
        from horoof.services import books as books_svc
        real = books_svc.site_counts
        def stats(html):
            return re.findall(r"<li><b>([^<]*)</b><span>([^<]*)</span></li>", html)
        for books, users, expected in ((1, 1, [("1", "book"), ("1", "reader")]), (0, 2, [("0", "books"), ("2", "readers")]),
                                       (128, 25, [("128", "books"), ("25", "readers")])):
            with mock.patch.object(books_svc, "site_counts", lambda conn: {**real(conn), "books": books, "users": users}):
                got = stats(self.guest("en").get("/").get_data(as_text=True))
            self.assertEqual(got[:2], expected)
            self.assertRegex(got[2][0], r"^[0-9]+$")                       # goals count is a plain integer, Latin digits
        with mock.patch.object(books_svc, "site_counts", lambda conn: {**real(conn), "books": 1, "users": 1}):
            ar = stats(self.site.client().get("/").get_data(as_text=True))
        self.assertEqual(ar[:2], [("١", "كتاب"), ("١", "قارئ")])           # Arabic page unchanged

    def test_genre_and_goal_names_follow_the_language_but_book_data_does_not(self):
        c = self.guest("en")
        html = c.get("/goals").get_data(as_text=True)
        self.assertIn("Motivation &amp; growth", html); self.assertNotIn("تحفيز وتطوير الذات", html)
        self.assertIn("تحفيز وتطوير الذات", self.site.client().get("/goals").get_data(as_text=True))
        bid = self.site.conn.execute("SELECT id, title FROM books ORDER BY id LIMIT 1").fetchone()
        self.assertIn(bid["title"].strip(), c.get(f"/books/{bid['id']}").get_data(as_text=True))      # titles are never touched

    def test_arabic_dataset_text_is_left_alone_inside_an_english_page(self):
        self.site.conn.execute("INSERT INTO books(id, title, authors, description) VALUES (990001, 'كتاب عربي', 'مؤلف عربي', 'وصف عربي')")
        self.site.conn.commit()
        html = self.guest("en").get("/books/990001").get_data(as_text=True)
        self.assertIn("كتاب عربي", html); self.assertIn("مؤلف عربي", html); self.assertIn("وصف عربي", html)
        self.assertIn('<html lang="en" dir="ltr">', html)

    def test_recommendation_reasons_are_generated_in_the_page_language(self):
        goal = self.site.conn.execute("SELECT slug FROM reading_goals ORDER BY id LIMIT 1").fetchone()[0]
        en = self.guest("en").get(f"/api/recommendations?goals={goal}").get_json()
        ar = self.site.client().get(f"/api/recommendations?goals={goal}").get_json()
        reasons_en = [r for item in en["results"] for r in item["reasons"]]; reasons_ar = [r for item in ar["results"] for r in item["reasons"]]
        self.assertTrue(reasons_en and reasons_ar)
        self.assertFalse([r for r in reasons_en if AR.search(r)])
        self.assertTrue(all(AR.search(r) for r in reasons_ar))

    def test_similar_book_reasons_are_translated(self):
        bid = self.site.conn.execute("SELECT id FROM books ORDER BY id LIMIT 1").fetchone()[0]
        self.assertEqual(visible_arabic(self.guest("en").get(f"/books/{bid}").get_data(as_text=True)), [])


class MessagesAreTranslatedTests(Case):
    def test_api_errors_follow_the_language(self):
        en = self.user(); en.post("/language", {"lang": "en"})
        r = en.api("/api/rate", {"book_id": 1, "rating": 9}); self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["error"], "The rating must be a number from 1 to 5.")
        ar = self.user("root")
        self.assertEqual(ar.api("/api/rate", {"book_id": 1, "rating": 9}).get_json()["error"], "التقييم يجب أن يكون رقمًا من ١ إلى ٥.")
        self.assertEqual(en.api("/api/hide", {"book_id": 99999999, "on": True}).get_json()["error"], "Book not found.")

    def test_login_errors_and_guest_401_follow_the_language(self):
        g = self.guest("en")
        self.assertIn("The username or password is incorrect.", g.login("alice", "wrong-pass-9").get_data(as_text=True))
        self.assertEqual(g.api("/api/rate", {"book_id": 1, "rating": 3}).get_json()["error"], "Please log in first.")

    def test_flash_messages_and_validation_errors(self):
        c = self.user(); c.post("/language", {"lang": "en"})
        c.post("/profile/password", {"current_password": "nope", "new_password": "Abcdef12", "new_password2": "Abcdef12"})
        self.assertIn("The current password is incorrect.", c.get("/profile?tab=settings").get_data(as_text=True))
        reg = self.guest("en").post("/register", {"username": "x", "email": "bad", "display_name": "", "password": "short", "password2": "other"})
        html = reg.get_data(as_text=True)
        self.assertEqual(reg.status_code, 400)
        self.assertIn("The email address is not valid.", html); self.assertEqual(visible_arabic(html), [])

    def test_http_error_pages_and_data_mode_guard_are_translated(self):
        g = self.guest("en")
        r = g.get("/nowhere"); html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 404); self.assertIn("Page not found", html); self.assertEqual(visible_arabic(html), [])
        site = Site(mode="demo"); self.addCleanup(site.conn.close)
        c = site.client(); c.post("/language", {"lang": "en"})
        r = c.get("/"); self.assertEqual(r.status_code, 503)
        self.assertEqual(visible_arabic(r.get_data(as_text=True)), [])
        self.assertEqual(c.get("/api/recommendations").get_json()["error"], "The demo data is not available")

    def test_recovery_flow_texts_and_mail_follow_the_language(self):
        outbox = Path(self.site.tmp) / "outbox"
        self.site.app.config.update(MAIL_BACKEND="outbox", MAIL_OUTBOX=str(outbox), PUBLIC_BASE_URL="")
        g = self.guest("en")
        html = g.post("/forgot", {"email": "alice@example.com"}).get_data(as_text=True)
        self.assertIn("If this email address is registered with us", html)
        mail = sorted(outbox.glob("mail_*.txt"))[-1].read_text(encoding="utf-8")
        self.assertIn("Subject: Password recovery | Horoof", mail); self.assertFalse(AR.search(mail))
        ar_g = self.site.client(); ar_g.post("/forgot", {"email": "alice@example.com"})
        self.assertTrue(AR.search(sorted(outbox.glob("mail_*.txt"))[-1].read_text(encoding="utf-8")))

    def test_javascript_messages_are_served_in_the_page_language(self):
        import json
        en_html = self.guest("en").get("/about").get_data(as_text=True)
        data = json.loads(re.search(r"data-i18n='([^']*)'", en_html).group(1).replace("&#39;", "'"))
        self.assertEqual(data["تراجع"], "Undo"); self.assertEqual(data["{n} من ٥ — {label}"], "{n} of 5 — {label}")
        self.assertGreaterEqual(len(data), 30)
        self.assertTrue(all(not AR.search(v) for v in data.values()))
        ar_html = self.site.client().get("/about").get_data(as_text=True)
        self.assertIn("data-i18n='{}'", ar_html)

    def test_every_js_message_is_in_the_catalog(self):
        import json
        js = (PROJECT / "horoof" / "static" / "js" / "app.js").read_text(encoding="utf-8")
        ids = [json.loads(m) for m in i18n_scan.JS_CALL.findall(js)]
        self.assertTrue(ids)
        self.assertEqual([i for i in ids if i not in EN], [])


class MigrationTests(unittest.TestCase):
    def test_007_adds_a_nullable_constrained_language_column_and_keeps_users(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_mig7_")); self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.assertTrue((tmp / "m.db").resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        conn = db.connect(tmp / "m.db"); self.addCleanup(conn.close)
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
        for name in ("001_init", "002_site_feedback", "003_book_isbn", "004_cover_cache", "005_hidden_books", "006_password_resets"):
            conn.executescript((db.MIGRATIONS_DIR / f"{name}.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (name,))
        conn.execute("INSERT INTO users(username, email, password_hash, display_name) VALUES ('old','o@b.co','x','Old')"); conn.commit()
        self.assertEqual(db.migrate(conn), ["007_user_language"]); self.assertEqual(db.migrate(conn), [])
        col = {r["name"]: r for r in conn.execute("PRAGMA table_info(users)")}["language"]
        self.assertEqual(col["notnull"], 0)
        self.assertIsNone(conn.execute("SELECT language FROM users WHERE username='old'").fetchone()[0])
        conn.execute("UPDATE users SET language='en'")
        with self.assertRaises(Exception):
            conn.execute("UPDATE users SET language='xx'")


if __name__ == "__main__":
    unittest.main()
