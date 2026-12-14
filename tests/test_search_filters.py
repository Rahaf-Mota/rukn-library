"""Search filters (minimum rating, publication years, sort) together with text, genre and pagination.
Runs on temporary copies of the SYNTHETIC sample database; nothing else is touched and there is no network."""
import itertools
import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from horoof import create_app, db
from horoof.ml.textutil import normalize_text
from horoof.services import books as B
from horoof.services.ingest import ingest_dataset

from .helpers import SAMPLE_DIR

_T = {}


def setUpModule():
    tmp = Path(tempfile.mkdtemp(prefix="horoof_searchf_"))
    _T["tmp"] = tmp
    conn = db.connect(tmp / "base.db"); db.migrate(conn); ingest_dataset(conn, SAMPLE_DIR)
    # make the data contain the edge cases the filters must handle: unknown rating, unknown year, a BC year, equal ratings/years
    ids = [r["id"] for r in conn.execute("SELECT id FROM books ORDER BY id")]
    conn.execute("UPDATE books SET average_rating=NULL WHERE id IN (?,?)", (ids[0], ids[1]))
    conn.execute("UPDATE books SET original_publication_year=NULL WHERE id IN (?,?,?)", (ids[2], ids[3], ids[0]))
    conn.execute("UPDATE books SET original_publication_year=-380 WHERE id=?", (ids[4],))
    conn.execute("UPDATE books SET average_rating=4.0 WHERE id IN (?,?,?)", (ids[5], ids[6], ids[7]))
    conn.commit(); conn.close()


def tearDownModule():
    shutil.rmtree(_T["tmp"], ignore_errors=True)


def rows(conn):
    return conn.execute("SELECT id, title, search_text, average_rating r, original_publication_year y, ratings_count c FROM books").fetchall()


def oracle(conn, q="", genre=None, min_rating=None, year_from=None, year_to=None):
    """Independent re-implementation with plain Python, used only to cross-check the SQL."""
    words = normalize_text(q).split()[:8]
    in_genre = None
    if genre:
        in_genre = {r["book_id"] for r in conn.execute("SELECT bg.book_id FROM book_genres bg JOIN genres g ON g.id=bg.genre_id WHERE g.slug=?", (genre,))}
    out = []
    for r in rows(conn):
        if not all(w in r["search_text"] for w in words):
            continue
        if in_genre is not None and r["id"] not in in_genre:
            continue
        if min_rating is not None and not (r["r"] is not None and r["r"] >= min_rating):
            continue
        if year_from is not None and not (r["y"] is not None and r["y"] >= year_from):
            continue
        if year_to is not None and not (r["y"] is not None and r["y"] <= year_to):
            continue
        out.append(r)
    return out


def all_pages(conn, **kw):
    first = B.search_books(conn, kw.pop("q", ""), kw.pop("genre", None), 1, None, **kw)
    return first


def ids_over_pages(conn, q="", genre=None, **f):
    res = B.search_books(conn, q, genre, 1, None, **f)
    out = [c["id"] for c in res["cards"]]
    for p in range(2, res["pages"] + 1):
        out += [c["id"] for c in B.search_books(conn, q, genre, p, None, **f)["cards"]]
    return out, res["total"], res["pages"]


class ParseTests(unittest.TestCase):
    def test_valid_values_are_kept(self):
        f, probs = B.parse_search_filters({"sort": "rating", "min_rating": "4.0", "year_from": "1990", "year_to": "2015"})
        self.assertEqual((f, probs), ({"sort": "rating", "min_rating": 4.0, "year_from": 1990, "year_to": 2015}, []))
        self.assertEqual(B.parse_search_filters({})[0], {"sort": "popular", "min_rating": None, "year_from": None, "year_to": None})
        f, _ = B.parse_search_filters({"min_rating": "4", "year_from": " -380 "})
        self.assertEqual((f["min_rating"], f["year_from"]), (4.0, -380))
        f, probs = B.parse_search_filters({"min_rating": "٤", "year_from": "١٩٩٠"})          # Arabic-Indic digits mean the numbers they spell
        self.assertEqual((f["min_rating"], f["year_from"], probs), (4.0, 1990, []))

    def test_invalid_values_are_ignored_and_reported(self):
        for key, bad in (("sort", "price;DROP TABLE books"), ("sort", "RATING"), ("min_rating", "nan"), ("min_rating", "inf"), ("min_rating", "5"), ("min_rating", "3.7"),
                         ("min_rating", "abc"), ("min_rating", "-1"), ("year_from", "abc"), ("year_from", "1e3"), ("year_from", "99999"), ("year_from", "-99999"),
                         ("year_to", "1.5"), ("year_to", "2101")):
            f, probs = B.parse_search_filters({key: bad})
            self.assertEqual(probs, [key], (key, bad))
            self.assertEqual(f["sort"] if key == "sort" else f[key], "popular" if key == "sort" else None, (key, bad))

    def test_reversed_years_are_swapped_and_reported(self):
        f, probs = B.parse_search_filters({"year_from": "2010", "year_to": "1990"})
        self.assertEqual((f["year_from"], f["year_to"], probs), (1990, 2010, ["year_swapped"]))

    def test_has_filters(self):
        self.assertFalse(B.has_search_filters(B.parse_search_filters({"sort": "title"})[0]))
        for a in ({"min_rating": "3"}, {"year_from": "1900"}, {"year_to": "2000"}):
            self.assertTrue(B.has_search_filters(B.parse_search_filters(a)[0]), a)


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = db.connect(_T["tmp"] / "base.db")
        cls.genre = cls.conn.execute("SELECT g.slug FROM genres g JOIN book_genres bg ON bg.genre_id=g.id GROUP BY g.id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()["slug"]

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_every_combination_matches_the_independent_oracle(self):
        qs, genres = ("", "the", "science fiction"), (None, self.genre)
        mins, yfs, yts = (None, 3.5, 4.0), (None, 1900, -500), (None, 1999, 2100)
        n = 0
        for q, g, mn, yf, yt in itertools.product(qs, genres, mins, yfs, yts):
            want = {r["id"] for r in oracle(self.conn, q, g, mn, yf, yt)}
            got, total, _ = ids_over_pages(self.conn, q, g, min_rating=mn, year_from=yf, year_to=yt)
            self.assertEqual((set(got), total, len(got)), (want, len(want), len(want)), (q, g, mn, yf, yt))     # no duplicates, no misses
            n += 1
        self.assertEqual(n, 3 * 2 * 3 * 3 * 3)

    def test_unknown_rating_or_year_never_matches_a_filter(self):
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM books ORDER BY id")]
        with_rating = set(ids_over_pages(self.conn, min_rating=3.0)[0])
        self.assertNotIn(ids[0], with_rating); self.assertNotIn(ids[1], with_rating)
        with_year = set(ids_over_pages(self.conn, year_from=-3000)[0])
        for i in (ids[0], ids[2], ids[3]):
            self.assertNotIn(i, with_year)
        self.assertIn(ids[4], with_year)                                   # the BC year is a real value
        self.assertEqual(set(ids_over_pages(self.conn, year_to=-300)[0]), {ids[4]})

    def test_boundaries_are_inclusive(self):
        eq = {r["id"] for r in rows(self.conn) if r["r"] == 4.0}
        self.assertTrue(eq <= set(ids_over_pages(self.conn, min_rating=4.0)[0]))
        y = next(r["y"] for r in rows(self.conn) if r["y"] is not None and r["y"] > 0)
        same = {r["id"] for r in rows(self.conn) if r["y"] == y}
        self.assertEqual(set(ids_over_pages(self.conn, year_from=y, year_to=y)[0]), same)

    def test_sort_orders_are_correct_and_stable_across_pages(self):
        R = {r["id"]: r for r in rows(self.conn)}
        keys = {
            "popular": lambda i: (-R[i]["c"], -(R[i]["r"] or 0)),
            "rating": lambda i: (R[i]["r"] is None, -(R[i]["r"] or 0), -R[i]["c"]),
            "newest": lambda i: (R[i]["y"] is None, -(R[i]["y"] or 0), -R[i]["c"]),
            "oldest": lambda i: (R[i]["y"] is None, R[i]["y"] or 0, -R[i]["c"]),
            "title": lambda i: R[i]["title"].lower(),
        }
        self.assertEqual(set(keys), set(B.SEARCH_SORTS))
        for name, key in keys.items():
            got, total, pages = ids_over_pages(self.conn, sort=name)
            self.assertGreater(pages, 1)
            self.assertEqual(len(got), len(set(got)), name)
            self.assertEqual(len(got), total, name)
            ks = [key(i) for i in got]
            self.assertEqual(ks, sorted(ks), name)
        newest = ids_over_pages(self.conn, sort="newest")[0]
        known = [i for i in newest if R[i]["y"] is not None]
        self.assertEqual(newest[:len(known)], known)                       # unknown years come last, never first

    def test_pages_beyond_the_end_are_empty_not_errors(self):
        res = B.search_books(self.conn, "", None, 9999, None, min_rating=4.0)
        self.assertEqual((res["cards"], res["page"]), ([], 9999)); self.assertGreaterEqual(res["total"], 1)
        self.assertEqual(B.search_books(self.conn, "", None, -5, None, min_rating=4.0)["page"], 1)

    def test_values_travel_as_parameters_never_inside_the_sql_text(self):
        seen = []

        class Recorder:                                   # records (sql text, bound parameters) BEFORE sqlite expands them
            def __init__(self, conn): self._c = conn
            def execute(self, sql, params=()):
                seen.append((sql, list(params))); return self._c.execute(sql, params)
            def __getattr__(self, name): return getattr(self._c, name)
        hostile = "x' OR 1=1 --"
        B.search_books(Recorder(self.conn), hostile, self.genre, 1, None, sort="popular", min_rating=4.0, year_from=1234, year_to=2345)
        main = [(s, p) for s, p in seen if "FROM books b" in s]
        self.assertEqual(len(main), 2)
        for sql, params in main:
            for needle in ("OR 1=1", "1234", "2345", "4.0", self.genre, "x'"):
                self.assertNotIn(needle, sql, needle)
            self.assertIn(1234, params); self.assertIn(2345, params); self.assertIn(4.0, params); self.assertIn(self.genre, params)
            self.assertIn("ORDER BY b.ratings_count DESC" if "ORDER BY" in sql else "COUNT", sql)
        self.assertIn("%1=1%", main[0][1])               # hostile words became LIKE parameters, nothing else

    def test_a_huge_page_number_is_clamped_not_an_overflow_error(self):
        res = B.search_books(self.conn, "the", None, 10 ** 30, None)
        self.assertEqual((res["cards"], res["page"]), ([], B.MAX_PAGE))

    def test_the_old_call_style_still_works(self):
        a = B.search_books(self.conn, "the", None, 1, None)
        b = B.search_books(self.conn, "the", None, 1, None, sort="popular")
        self.assertEqual([c["id"] for c in a["cards"]], [c["id"] for c in b["cards"]])


class WebTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(dir=_T["tmp"]))
        shutil.copy(_T["tmp"] / "base.db", tmp / "t.db")
        self.app = create_app({"DATABASE": str(tmp / "t.db"), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / "art"), "LOG_DIR": str(tmp / "log"),
                               "TESTING": True, "SECRET_KEY": "k"})
        self.c = self.app.test_client(); self.conn = db.connect(tmp / "t.db")

    def tearDown(self):
        self.conn.close()

    def page_ids(self, url):
        r = self.c.get(url); self.assertEqual(r.status_code, 200, url)
        html = r.get_data(as_text=True)
        return [int(i) for i in re.findall(r'<h3><a href="/books/(\d+)"', html)], html

    def test_filter_only_browse_and_text_plus_filters(self):
        ids, html = self.page_ids("/search?min_rating=4.0")
        want = [r["id"] for r in sorted(oracle(self.conn, min_rating=4.0), key=lambda r: (-r["c"], -(r["r"] or 0), r["id"]))][:12]
        self.assertEqual(ids, want)
        ids, _ = self.page_ids("/search?q=the&min_rating=3.5&year_from=1900&sort=newest")
        want = oracle(self.conn, "the", None, 3.5, 1900, None)
        self.assertTrue(set(ids) <= {r["id"] for r in want})
        years = [next(r["y"] for r in want if r["id"] == i) for i in ids]
        self.assertEqual(years, sorted(years, reverse=True))

    def test_filters_work_with_genre_and_keep_the_form_state(self):
        g = self.conn.execute("SELECT g.slug FROM genres g JOIN book_genres bg ON bg.genre_id=g.id GROUP BY g.id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()["slug"]
        ids, html = self.page_ids(f"/search?genre={g}&min_rating=3.0&year_to=2100&sort=rating")
        self.assertTrue(set(ids) <= {r["id"] for r in oracle(self.conn, "", g, 3.0, None, 2100)})
        self.assertRegex(html, r'<option value="3\.0" selected>'); self.assertRegex(html, r'<option value="rating" selected>')
        self.assertRegex(html, r'name="year_to" value="2100"'); self.assertIn("إعادة ضبط الفلاتر", html)

    def test_pager_links_keep_every_filter(self):
        _, html = self.page_ids("/search?q=&min_rating=3.0&sort=title&year_from=1800")
        nxt = re.search(r'href="([^"]*)">التالي', html)
        self.assertIsNotNone(nxt)
        link = nxt.group(1).replace("&amp;", "&")
        for part in ("min_rating=3.0", "sort=title", "year_from=1800", "page=2"):
            self.assertIn(part, link)
        ids2, _ = self.page_ids(link)
        ids1, _ = self.page_ids("/search?q=&min_rating=3.0&sort=title&year_from=1800")
        self.assertFalse(set(ids1) & set(ids2))

    def test_bad_input_never_errors_and_is_explained(self):
        hostile = ("/search?sort=x;DROP+TABLE+books&q=a", "/search?min_rating=nan&q=a", "/search?min_rating=inf&q=a", "/search?year_from=%D9%A1%D9%A9&q=a",
                   "/search?year_from=99999999999999999999&q=a", "/search?year_to=1e9&q=a", "/search?min_rating=1&min_rating=2&q=a", "/search?sort=title&sort=rating&q=a",
                   "/search?page=abc&min_rating=4.0", "/search?page=99999999999999999999&min_rating=4.0", "/search?year_from=%00&q=a", "/search?min_rating=%27+OR+1%3D1&q=a")
        for url in hostile:
            r = self.c.get(url); self.assertEqual(r.status_code, 200, url)
        html = self.c.get("/search?min_rating=nan&q=a").get_data(as_text=True)
        self.assertIn("قيمة أقل تقييم غير صالحة", html)
        html = self.c.get("/search?year_from=2010&year_to=1990&q=a").get_data(as_text=True)
        self.assertIn("فبدّلناهما", html)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM books").fetchone()[0], len(rows(self.conn)))

    def test_no_text_no_genre_no_filter_still_shows_the_hint_and_sort_alone_does_not_browse(self):
        for url in ("/search", "/search?sort=title"):
            html = self.c.get(url).get_data(as_text=True)
            self.assertIn("اكتب كلمة للبحث", html); self.assertNotIn('class="card book"', html)

    def test_empty_results_message_mentions_filters(self):
        html = self.c.get("/search?q=zzzzqqqq&min_rating=4.5").get_data(as_text=True)
        self.assertIn("لا توجد نتائج", html); self.assertIn("خفّف الفلاتر", html)
        html = self.c.get("/search?year_from=2100&year_to=2100").get_data(as_text=True)
        self.assertIn("لا توجد نتائج", html)

    def test_the_suggestions_api_is_unchanged(self):
        d = self.c.get("/api/search?q=the").get_json()
        self.assertTrue(d["ok"] if "ok" in d else True)
        self.assertGreater(d["total"], 0)


if __name__ == "__main__":
    unittest.main()
