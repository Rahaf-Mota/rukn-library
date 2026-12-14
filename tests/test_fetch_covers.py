"""scripts/fetch_missing_covers.py with a fake HTTP layer: no network is ever used."""
import csv
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "fetch_missing_covers", Path(__file__).resolve().parent.parent / "scripts" / "fetch_missing_covers.py")
fmc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fmc)

APPLE = "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/aa/bb/x.jpg/100x100bb.jpg"


class FakeHttp:
    def __init__(self, routes, fail=()):
        self.routes, self.fail, self.calls = routes, fail, []

    def get_json(self, url, host_key):
        self.calls.append(url)
        if any(f in url for f in self.fail):
            raise fmc.FetchError("boom")
        for part, payload in self.routes.items():
            if part in url:
                return payload
        return None


def book(**kw):
    b = {"id": 1, "title": "مزرعة الحيوان", "author": "جورج أورويل", "language": "ar", "image_url": "", "link": "",
         "format": "paper", "source": ""}
    b.update(kw)
    return b


class Matching(unittest.TestCase):
    def test_normalize_ignores_diacritics_alef_forms_and_noise(self):
        self.assertEqual(fmc.normalize("الأَبْطَالُ (كتاب صوتي)"), fmc.normalize("الابطال"))
        self.assertEqual(fmc.normalize("Animal Farm - Unabridged"), "animal farm")

    def test_same_book_matches_and_other_book_does_not(self):
        self.assertGreaterEqual(fmc.title_score("مزرعة الحيوان", "مزرعة الحَيَوان"), 0.95)
        self.assertLess(fmc.title_score("مزرعة الحيوان", "الحب في زمن الكوليرا"), 0.5)

    def test_short_generic_title_inside_a_longer_one_is_not_enough(self):
        self.assertLess(fmc.title_score("الحب", "الحب في زمن الكوليرا"), 0.88)

    def test_author_order_and_script(self):
        self.assertTrue(fmc.author_matches("George Orwell", ["Orwell, George"]))
        self.assertTrue(fmc.author_matches("جبر، سحر", ["سحر جبر"]))
        self.assertFalse(fmc.author_matches("George Orwell", ["Aldous Huxley"]))
        self.assertIsNone(fmc.author_matches("", ["Anyone"]))

    def test_without_author_only_a_near_exact_title_is_accepted(self):
        b = book(author="")
        self.assertIsNotNone(fmc.accept(b, "مزرعة الحيوان", ["x"]))
        self.assertIsNone(fmc.accept(b, "مزرعة الحيوان الكبرى والصغرى", ["x"]))


class Providers(unittest.TestCase):
    opts = {"itunes_countries": ["eg", "sa"]}

    def test_google_uses_the_books_own_record_and_needs_an_image(self):
        b = book(link="http://books.google.com.eg/books?id=tZzBzgEACAAJ&dq=x&source=gbs_api")
        ok = FakeHttp({"volumes/tZzBzgEACAAJ": {"volumeInfo": {"title": "t", "imageLinks": {"thumbnail": "http://x"}}}})
        url, _, score = fmc.google_by_id(b, ok, self.opts)
        self.assertEqual(url, "https://books.google.com/books/content?id=tZzBzgEACAAJ&printsec=frontcover&img=1&zoom=1&source=gbs_api")
        self.assertEqual(score, 1.0)
        none = FakeHttp({"volumes/tZzBzgEACAAJ": {"volumeInfo": {"title": "t"}}})
        self.assertIsNone(fmc.google_by_id(b, none, self.opts))
        self.assertIsNone(fmc.google_by_id(book(link="https://www.youtube.com/watch?v=jGcxG-qHI9I"), ok, self.opts))

    def test_itunes_picks_the_matching_result_and_skips_a_wrong_author(self):
        b = book(format="audiobook")
        data = {"results": [
            {"collectionName": "مزرعة الحيوان", "artistName": "كاتب آخر", "artworkUrl100": "https://is2-ssl.mzstatic.com/image/thumb/Wrong/100x100bb.jpg"},
            {"collectionName": "مزرعة الحيوان", "artistName": "جورج أورويل", "artworkUrl100": APPLE}]}
        url, name, score = fmc.itunes(b, FakeHttp({"itunes.apple.com/search": data}), self.opts)
        self.assertEqual(url, APPLE)
        self.assertGreaterEqual(score, 0.95)

    def test_itunes_ignores_artwork_that_the_site_could_not_show(self):
        data = {"results": [{"trackName": "مزرعة الحيوان", "artistName": "جورج أورويل", "artworkUrl100": "https://evil.example/a.jpg"}]}
        self.assertIsNone(fmc.itunes(book(), FakeHttp({"itunes.apple.com/search": data}), self.opts))

    def test_itunes_tries_the_next_country_when_the_first_has_no_match(self):
        http = FakeHttp({"country=sa": {"results": [{"trackName": "مزرعة الحيوان", "artistName": "جورج أورويل", "artworkUrl100": APPLE}]}})
        self.assertEqual(fmc.itunes(book(), http, self.opts)[0], APPLE)
        self.assertEqual(len(http.calls), 2)

    def test_openlibrary_needs_a_cover_id_and_a_matching_book(self):
        data = {"docs": [{"title": "Animal Farm", "author_name": ["George Orwell"]},                     # no cover
                         {"title": "Animal Farm", "author_name": ["George Orwell"], "cover_i": 12345},
                         ]}
        b = book(title="Animal Farm", author="George Orwell")
        url, _, _ = fmc.openlibrary(b, FakeHttp({"openlibrary.org/search.json": data}), self.opts)
        self.assertEqual(url, "https://covers.openlibrary.org/b/id/12345-M.jpg")
        wrong = {"docs": [{"title": "Animal Farm", "author_name": ["Someone Else"], "cover_i": 9}]}
        self.assertIsNone(fmc.openlibrary(b, FakeHttp({"openlibrary.org/search.json": wrong}), self.opts))

    def test_youtube_thumbnail_from_either_link_form(self):
        for link in ("https://www.youtube.com/watch?v=jGcxG-qHI9I", "https://youtu.be/jGcxG-qHI9I"):
            self.assertEqual(fmc.youtube(book(link=link), None, self.opts)[0], "https://i.ytimg.com/vi/jGcxG-qHI9I/hqdefault.jpg")
        self.assertIsNone(fmc.youtube(book(link="https://www.youtube.com/watch?v=short"), None, self.opts))

    def test_every_url_a_provider_returns_is_one_the_site_displays(self):
        for u in ("https://books.google.com/books/content?id=abc&printsec=frontcover&img=1&zoom=1&source=gbs_api", APPLE,
                  "https://covers.openlibrary.org/b/id/12345-M.jpg", "https://i.ytimg.com/vi/jGcxG-qHI9I/hqdefault.jpg"):
            self.assertTrue(fmc.DISPLAYABLE.match(u), u)
        for u in ("https://evil.example/a.jpg", "javascript:alert(1)", "https://covers.openlibrary.org/b/id/x-M.jpg"):
            self.assertFalse(fmc.DISPLAYABLE.match(u), u)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db, self.csv, self.rep = self.tmp / "h.db", self.tmp / "books.csv", self.tmp / "reports"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE books(id INTEGER PRIMARY KEY, title TEXT, authors TEXT, language_code TEXT, image_url TEXT, external_url TEXT)")
        conn.executemany("INSERT INTO books VALUES (?,?,?,?,?,?)", [
            (0, "كتاب له غلاف", "مؤلف", "ar", APPLE, ""),
            (1, "مزرعة الحيوان", "جورج أورويل", "ar", "", ""),
            (2, "كتاب لا يوجد له غلاف", "مؤلف مجهول", "ar", "", "")])
        conn.commit(); conn.close()
        with self.csv.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh); w.writerow(["book_id", "title", "format", "source", "cover_url", "image_url"])
            w.writerow([0, "كتاب له غلاف", "paper", "x", APPLE, APPLE]); w.writerow([1, "مزرعة الحيوان", "paper", "x", "", ""])
            w.writerow([2, "كتاب لا يوجد له غلاف", "paper", "x", "", ""])
        self.args = ["--db", str(self.db), "--csv", str(self.csv), "--report-dir", str(self.rep), "--providers", "openlibrary"]
        self.routes = {"openlibrary.org/search.json?title=%D9%85%D8%B2%D8%B1%D8%B9%D8%A9": {"docs": [
            {"title": "مزرعة الحيوان", "author_name": ["جورج أورويل"], "cover_i": 777}]}}

    def read(self, name):
        with (self.rep / name).open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    def image_urls(self):
        conn = sqlite3.connect(self.db)
        try:
            return dict(conn.execute("SELECT id, image_url FROM books"))
        finally:
            conn.close()

    def test_inventory_lists_only_books_without_a_displayable_cover(self):
        fmc.main(self.args, http=FakeHttp({}))
        rows = self.read("missing_covers.csv")
        self.assertEqual({r["id"] for r in rows}, {"1", "2"})

    def test_dry_run_reports_but_writes_nothing(self):
        fmc.main(self.args, http=FakeHttp(self.routes))
        found = self.read("covers_found.csv")
        self.assertEqual([r["id"] for r in found], ["1"])
        self.assertEqual(self.image_urls()[1], "")
        self.assertEqual(list(self.tmp.glob("*.bak-*")), [])

    def test_apply_saves_to_db_and_csv_with_backups_and_never_touches_existing_covers(self):
        fmc.main(self.args + ["--apply"], http=FakeHttp(self.routes))
        urls = self.image_urls()
        self.assertEqual(urls[1], "https://covers.openlibrary.org/b/id/777-M.jpg")
        self.assertEqual(urls[0], APPLE)
        self.assertEqual(urls[2], "")
        with self.csv.open(encoding="utf-8-sig", newline="") as fh:
            rows = {r["book_id"]: r for r in csv.DictReader(fh)}
        self.assertEqual(rows["1"]["cover_url"], "https://covers.openlibrary.org/b/id/777-M.jpg")
        self.assertEqual(rows["0"]["cover_url"], APPLE)
        self.assertEqual(len(list(self.tmp.glob("horoof*.bak-*"))) + len(list(self.tmp.glob("h.db.bak-*"))), 1)
        self.assertEqual(len(list(self.tmp.glob("books.csv.bak-*"))), 1)

    def test_resume_does_not_ask_again_and_network_errors_are_retried_not_recorded_as_not_found(self):
        first = FakeHttp(self.routes)
        fmc.main(self.args, http=first)
        n_first = len(first.calls)
        second = FakeHttp(self.routes)
        fmc.main(self.args, http=second)
        self.assertEqual(second.calls, [])                                  # book 1 found, book 2 'none': both cached
        self.assertGreaterEqual(n_first, 2)
        (self.rep / "covers_cache.json").unlink()
        broken = FakeHttp(self.routes, fail=("openlibrary.org",))
        fmc.main(self.args, http=broken)
        cache = json.loads((self.rep / "covers_cache.json").read_text(encoding="utf-8"))
        self.assertEqual(cache, {})                                         # nothing recorded: a retry will search again

    def test_youtube_is_opt_in(self):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE books SET external_url='https://www.youtube.com/watch?v=jGcxG-qHI9I' WHERE id=2"); conn.commit(); conn.close()
        fmc.main(self.args, http=FakeHttp(self.routes))
        self.assertNotIn("2", {r["id"] for r in self.read("covers_found.csv")})
        fmc.main(self.args + ["--youtube"], http=FakeHttp(self.routes))
        found = {r["id"]: r for r in self.read("covers_found.csv")}
        self.assertEqual(found["2"]["provider"], "youtube")


if __name__ == "__main__":
    unittest.main()
